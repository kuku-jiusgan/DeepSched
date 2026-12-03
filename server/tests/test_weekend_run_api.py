import asyncio
import json
from datetime import date
from types import SimpleNamespace

from fastapi import Depends, FastAPI

from app.api.access import require_configured_operation
from app.api.exception_handlers import register_domain_exception_handlers
from app.api.users import require_authenticated_user
from app.api.weekend_runs import router
from app.core.database import get_db
from app.models import RolePermission, SysCalendar
from tests.weekend_run_test_support import WeekendRunTestCase


class WeekendRunApiTest(WeekendRunTestCase):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        register_domain_exception_handlers(app)
        app.include_router(router, dependencies=[Depends(require_configured_operation)])
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[require_authenticated_user] = lambda: self.user
        self.app = app
        self.client = SimpleNamespace(
            get=lambda path: self.request("GET", path),
            post=lambda path, json: self.request("POST", path, json),
            put=lambda path, json: self.request("PUT", path, json),
            delete=lambda path: self.request("DELETE", path),
        )
        self.payload = self.input().model_dump(mode="json")

    def request(self, method, path, payload=None):
        messages = []
        path, _, query = path.partition("?")

        async def receive():
            return {"type": "http.request", "body": json.dumps(payload).encode() if payload else b"", "more_body": False}

        async def send(message):
            messages.append(message)

        asyncio.run(self.app({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": method, "scheme": "http", "path": path,
            "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
            "headers": [(b"content-type", b"application/json")],
            "server": ("test", 80), "client": ("test", 1),
        }, receive, send))
        start = next(message for message in messages if message["type"] == "http.response.start")
        body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
        return SimpleNamespace(status_code=start["status"], text=body.decode(), json=lambda: json.loads(body))

    def test_technician_can_register_list_edit_delete(self):
        self.assertEqual(200, self.client.get("/api/v1/weekend-runs/options").status_code)
        response = self.client.post("/api/v1/weekend-runs", json=self.payload)
        self.assertEqual(201, response.status_code, response.text)
        run_id = response.json()["id"]
        response = self.client.get("/api/v1/weekend-runs")
        self.assertEqual(1, len(response.json()))
        response = self.client.put(f"/api/v1/weekend-runs/{run_id}", json={**self.payload, "ended_at": "2026-08-01T14:00:00"})
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(5, response.json()["duration_hours"])
        self.assertEqual(204, self.client.delete(f"/api/v1/weekend-runs/{run_id}").status_code)
        self.assertEqual([], self.client.get("/api/v1/weekend-runs").json())

    def test_business_validation_and_conflicts_return_chinese_errors(self):
        response = self.client.post("/api/v1/weekend-runs", json={**self.payload, "ended_at": "2026-08-01T08:00:00"})
        self.assertEqual(400, response.status_code)
        self.assertIn("结束时间必须晚于开始时间", response.json()["detail"])
        self.assertEqual(201, self.client.post("/api/v1/weekend-runs", json=self.payload).status_code)
        response = self.client.post("/api/v1/weekend-runs", json=self.payload)
        self.assertEqual(409, response.status_code)
        self.assertIn("已有周末运行记录", response.json()["detail"])
        self.assertEqual(404, self.client.delete("/api/v1/weekend-runs/999").status_code)

    def test_calendar_and_registration_use_the_same_holiday_rules(self):
        holiday = self.db.query(SysCalendar).filter(SysCalendar.date == date(2026, 8, 3)).one()
        holiday.day_type, holiday.is_working_day = "holiday", False
        compensate = self.db.query(SysCalendar).filter(SysCalendar.date == date(2026, 8, 2)).one()
        compensate.day_type, compensate.is_working_day = "compensate", True
        self.db.commit()
        response = self.client.get("/api/v1/weekend-runs/calendar?year=2026")
        self.assertEqual(200, response.status_code, response.text)
        days = {row["date"]: row["is_selectable"] for row in response.json()}
        self.assertTrue(days["2026-08-01"])
        self.assertFalse(days["2026-08-02"])
        self.assertTrue(days["2026-08-03"])
        self.assertFalse(days["2026-08-04"])
        holiday_payload = {**self.payload, "started_at": "2026-08-03T09:00:00", "ended_at": "2026-08-03T12:00:00"}
        response = self.client.post("/api/v1/weekend-runs", json=holiday_payload)
        self.assertEqual(201, response.status_code, response.text)
        run_id = response.json()["id"]
        for start, end in [("2026-08-04T09:00:00", "2026-08-04T12:00:00"),
                           ("2026-08-02T09:00:00", "2026-08-02T12:00:00"),
                           ("2026-08-01T09:00:00", "2026-08-03T12:00:00")]:
            with self.subTest(start=start):
                response = self.client.put(f"/api/v1/weekend-runs/{run_id}", json={**self.payload, "started_at": start, "ended_at": end})
                self.assertEqual(400, response.status_code, response.text)
                self.assertIn("周末和节假日", response.json()["detail"])

    def test_page_and_button_permissions_are_enforced(self):
        permission = RolePermission(role="技术员", page_key="/tasks/weekend-runs", can_view=True,
            can_operate=False, action_permissions={"create": False, "edit": False, "delete": False})
        self.db.add(permission)
        self.db.commit()
        self.assertEqual(200, self.client.get("/api/v1/weekend-runs").status_code)
        self.assertEqual(403, self.client.post("/api/v1/weekend-runs", json=self.payload).status_code)
        self.assertEqual(403, self.client.put("/api/v1/weekend-runs/1", json=self.payload).status_code)
        self.assertEqual(403, self.client.delete("/api/v1/weekend-runs/1").status_code)
        permission.can_view = False
        self.db.commit()
        self.assertEqual(403, self.client.get("/api/v1/weekend-runs").status_code)
        self.assertEqual(403, self.client.get("/api/v1/weekend-runs/options").status_code)
        self.assertEqual(403, self.client.get("/api/v1/weekend-runs/calendar?year=2026").status_code)
