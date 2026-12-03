import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.access import require_configured_operation
from app.api.calendar_api import router
from app.api.users import require_authenticated_user
from app.core.database import Base, get_db
from app.models import RolePermission, User
from app.services.calendar_service import CalendarInvalidError


@pytest.fixture
def context():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(username="calendar-admin", display_name="日历管理员", role="系统管理员", is_active=True)
        db.add(user)
        db.commit()
        app = FastAPI()
        app.include_router(router, dependencies=[Depends(require_configured_operation)])
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[require_authenticated_user] = lambda: user
        yield app, db, user
    engine.dispose()


def post_sync(app):
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    path = "/api/v1/calendar/sync-holidays"
    asyncio.run(app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "POST", "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": [],
        "server": ("test", 80), "client": ("test", 1),
    }, receive, send))
    status = next(message["status"] for message in messages if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
    return SimpleNamespace(status_code=status, data=json.loads(body))


def test_sync_endpoint_passes_authenticated_operator(context):
    app, db, _user = context
    result = {"detail": "2026年同步完成；2027年同步失败：无数据", "years": [2026, 2027], "results": [
        {"year": 2026, "status": "success", "detail": "同步完成"},
        {"year": 2027, "status": "failed", "detail": "同步失败：无数据"},
    ]}
    with patch("app.api.calendar_api.sync_upcoming_calendar_holidays", return_value=result) as sync:
        response = post_sync(app)
    assert response.status_code == 200
    assert response.data == result
    sync.assert_called_once_with(db, "日历管理员")


def test_sync_endpoint_returns_specific_chinese_error(context):
    app, _db, _user = context
    with patch("app.api.calendar_api.sync_upcoming_calendar_holidays", side_effect=CalendarInvalidError("2027年同步失败：未找到2027年节假日数据")):
        response = post_sync(app)
    assert response.status_code == 400
    assert response.data["detail"] == "2027年同步失败：未找到2027年节假日数据"


def test_sync_endpoint_returns_failure_when_both_years_fail(context):
    app, _db, _user = context
    result = {"detail": "两年请求均超时", "years": [2026, 2027], "results": [
        {"year": year, "status": "failed", "detail": "同步失败：节假日服务请求超时"}
        for year in [2026, 2027]
    ]}
    with patch("app.api.calendar_api.sync_upcoming_calendar_holidays", return_value=result):
        response = post_sync(app)
    assert response.status_code == 400
    assert response.data == result


def test_sync_permission_is_enforced(context):
    app, db, user = context
    user.role = "技术员"
    db.add(RolePermission(role="技术员", page_key="/system/calendar", can_view=True,
        can_operate=False, action_permissions={"sync": False}))
    db.commit()
    with patch("app.api.calendar_api.sync_upcoming_calendar_holidays") as sync:
        response = post_sync(app)
    assert response.status_code == 403
    sync.assert_not_called()


def test_sync_requires_authentication(context):
    app, _db, _user = context
    app.dependency_overrides.pop(require_authenticated_user)
    with patch("app.api.calendar_api.sync_upcoming_calendar_holidays") as sync:
        response = post_sync(app)
    assert response.status_code == 401
    sync.assert_not_called()
