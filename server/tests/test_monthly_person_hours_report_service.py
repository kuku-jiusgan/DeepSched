import asyncio
import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from fastapi import FastAPI
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.exception_handlers import register_domain_exception_handlers
from app.api.monthly_person_hours_reports import router
from app.api.users import require_authenticated_user
from app.core.database import Base, get_db
from app.domain.errors import DomainConflictError, DomainValidationError
from app.models import Instrument, Project, SysCalendar, Task, TaskExecutionSegment, TimeSlot, User
from app.services.monthly_person_hours_report_service import (
    build_monthly_person_hours_report,
    export_monthly_person_hours_report,
    monthly_hours_window,
)


class MonthlyPersonHoursReportTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        self.director = User(id=1, username="director", display_name="所长", role="分析所所长")
        self.alice = User(id=2, username="alice", display_name="张三", role="技术员")
        self.bob = User(id=3, username="bob", display_name="李四", role="技术员")
        self.db.add_all([
            self.director, self.alice, self.bob,
            Instrument(id=1, code="I-001", name="检测仪", effective_work_start="08:30", effective_work_end="20:00"),
            Project(id=1, code="P-001", name="方法开发项目", manager_id=1),
            Project(id=2, code="P-002", name="方法验证项目", manager_id=1),
            Project(id=3, code="D-001", name="水样检测", project_kind="detection", manager_id=1),
            Project(id=4, code="D-002", name="土样检测", project_kind="detection", manager_id=1),
        ])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _task(self, project_id=1, **kwargs):
        task = Task(
            project_id=project_id, name="执行任务", task_type="manual",
            assignee_id=2, status="running", **kwargs,
        )
        self.db.add(task)
        self.db.flush()
        return task

    def _execution(self, task, start, end, operator_id=2, **slot_kwargs):
        slot = TimeSlot(
            task_id=task.id, instrument_id=1, plan_start=start,
            plan_end=end or start + timedelta(hours=1), actual_start=start, actual_end=end,
            status="completed" if end else "running", **slot_kwargs,
        )
        self.db.add(slot)
        self.db.flush()
        segment = TaskExecutionSegment(
            task_id=task.id, slot_id=slot.id, instrument_id=1,
            operator_id=operator_id, started_at=start, ended_at=end,
        )
        self.db.add(segment)
        self.db.flush()
        return slot, segment

    def _report(self, month="2026-09", user=None, now=datetime(2026, 10, 17, 12)):
        with patch("app.services.monthly_person_hours_report_service.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            return build_monthly_person_hours_report(self.db, user or self.director, month)

    def test_cross_month_execution_is_clipped_at_both_month_boundaries(self):
        task = self._task()
        self._execution(task, datetime(2026, 8, 31, 19), datetime(2026, 9, 1, 10))
        self._execution(task, datetime(2026, 9, 30, 19), datetime(2026, 10, 1, 10))

        report = self._report()

        self.assertEqual(2.5, report.actual_hours)
        self.assertEqual("2026-09-01", report.start_date.isoformat())
        self.assertEqual("2026-09-30", report.end_date.isoformat())
        self.assertEqual(2.5, report.items[0].projects[0].actual_hours)
        self.assertEqual(1, report.person_count)
        days = report.items[0].projects[0].days
        self.assertEqual(["2026-09-01", "2026-09-30"], [day.date.isoformat() for day in days])
        self.assertEqual([1.5, 1], [day.actual_hours for day in days])
        self.assertEqual(datetime(2026, 9, 1, 8, 30), days[0].entries[0].actual_start)
        self.assertEqual(datetime(2026, 9, 1, 10), days[0].entries[0].actual_end)
        self.assertEqual(datetime(2026, 9, 30, 20), days[1].entries[0].actual_end)

    def test_cross_day_details_use_counted_work_start_instead_of_midnight(self):
        task = self._task()
        self._execution(task, datetime(2026, 11, 30, 19), datetime(2026, 12, 1, 8, 36))

        report = self._report("2026-12", now=datetime(2026, 12, 3, 12))

        day = report.items[0].projects[0].days[0]
        entry = day.entries[0]
        self.assertEqual("2026-12-01", day.date.isoformat())
        self.assertEqual(datetime(2026, 12, 1, 8, 30), entry.actual_start)
        self.assertEqual(datetime(2026, 12, 1, 8, 36), entry.actual_end)
        self.assertEqual(0.1, entry.actual_hours)
        self.assertEqual(0.1, day.actual_hours)
        self.assertEqual(0.1, report.actual_hours)

    def test_execution_spanning_entire_month_uses_month_work_calendar(self):
        task = self._task()
        self._execution(task, datetime(2026, 8, 31, 19), datetime(2026, 10, 1, 10))
        self.db.add(SysCalendar(date=datetime(2026, 9, 1).date(), is_working_day=False, day_type="holiday"))

        # September has 22 weekdays. One is excluded by the work calendar.
        report = self._report()
        self.assertEqual(21 * 11.5, report.actual_hours)
        days = report.items[0].projects[0].days
        self.assertEqual(21, len(days))
        self.assertNotIn(datetime(2026, 9, 1).date(), [day.date for day in days])
        self.assertTrue(all(day.date.weekday() < 5 for day in days))

    def test_daily_times_follow_instrument_working_time_configuration(self):
        self.db.get(Instrument, 1).effective_work_start = "10:15"
        task = self._task()
        self._execution(task, datetime(2026, 11, 30, 19), datetime(2026, 12, 1, 10, 21))

        entry = self._report("2026-12", now=datetime(2026, 12, 3, 12)).items[0].projects[0].days[0].entries[0]

        self.assertEqual(datetime(2026, 12, 1, 10, 15), entry.actual_start)
        self.assertEqual(datetime(2026, 12, 1, 10, 21), entry.actual_end)
        self.assertEqual(0.1, entry.actual_hours)

    def test_exact_month_boundaries_do_not_leak_adjacent_month_hours(self):
        task = self._task()
        self._execution(task, datetime(2026, 8, 31, 10), datetime(2026, 9, 1))
        self._execution(task, datetime(2026, 10, 1), datetime(2026, 10, 1, 10))

        self.assertEqual([], self._report().items)

    def test_pauses_and_night_hours_are_excluded(self):
        task = self._task()
        self._execution(task, datetime(2026, 9, 1, 8, 30), datetime(2026, 9, 1, 10))
        self._execution(task, datetime(2026, 9, 1, 14), datetime(2026, 9, 1, 22))
        self._execution(task, datetime(2026, 9, 1, 20), datetime(2026, 9, 2, 8, 30), is_night_run=True)

        report = self._report()
        self.assertEqual(7.5, report.actual_hours)
        days = report.items[0].projects[0].days
        self.assertEqual(1, len(days))
        self.assertEqual([1.5, 6], [entry.actual_hours for entry in days[0].entries])
        self.assertEqual([datetime(2026, 9, 1, 10), datetime(2026, 9, 1, 20)], [entry.actual_end for entry in days[0].entries])

    def test_detection_tasks_merge_per_person_while_projects_remain_separate(self):
        for project_id, hours in [(1, 1), (1, 2), (2, 3), (3, 1), (4, 2)]:
            task = self._task(project_id)
            self._execution(task, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 9 + hours))
        other = self._task(3)
        self._execution(other, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 13), operator_id=3)

        report = self._report()
        people = {person.operator_id: person for person in report.items}
        projects = {item.project_key: item for item in people[2].projects}

        self.assertEqual(2, report.person_count)
        self.assertEqual(13, report.actual_hours)
        self.assertEqual(9, people[2].actual_hours)
        self.assertEqual(3, projects["project:1"].actual_hours)
        self.assertEqual(3, projects["project:2"].actual_hours)
        self.assertEqual(3, projects["detection"].actual_hours)
        self.assertEqual("检测任务", projects["detection"].project_name)
        self.assertIsNone(projects["detection"].project_id)
        self.assertEqual(4, people[3].projects[0].actual_hours)
        self.assertEqual(2, len(projects["detection"].days[0].entries))
        self.assertEqual(3, projects["detection"].days[0].actual_hours)
        self.assertEqual(1, len(people[3].projects[0].days[0].entries))

    def test_days_and_execution_entries_are_sorted_without_merging_pauses(self):
        task = self._task()
        task.name = "方法开发"
        for day, hour in [(2, 14), (1, 14), (1, 9)]:
            self._execution(task, datetime(2026, 9, day, hour), datetime(2026, 9, day, hour + 1))

        days = self._report().items[0].projects[0].days

        self.assertEqual([1, 2], [day.date.day for day in days])
        self.assertEqual([9, 14], [entry.actual_start.hour for entry in days[0].entries])
        self.assertEqual([2, 1], [day.actual_hours for day in days])
        self.assertTrue(all(entry.task_name == "方法开发" for day in days for entry in day.entries))
        self.assertTrue(all(entry.task_id == task.id for day in days for entry in day.entries))

    def test_execution_operator_receives_hours_after_task_reassignment(self):
        task = self._task()
        self._execution(task, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 10), operator_id=2)
        self._execution(task, datetime(2026, 9, 1, 11), datetime(2026, 9, 1, 13), operator_id=3)
        task.assignee_id = 1

        self.assertEqual({2: 1, 3: 2}, {item.operator_id: item.actual_hours for item in self._report().items})

    def test_parent_tasks_and_external_gates_do_not_duplicate_hours(self):
        parent = self._task()
        child = self._task(parent_id=parent.id)
        gate = self._task(is_external_gate=True)
        for task in [parent, child, gate]:
            self._execution(task, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 11))

        self.assertEqual(2, self._report().actual_hours)

    def test_running_execution_stops_at_query_time_in_current_month(self):
        task = self._task()
        self._execution(task, datetime(2026, 8, 31, 19), None)

        report = self._report(now=datetime(2026, 9, 1, 10))

        self.assertEqual(1.5, report.actual_hours)
        self.assertEqual(datetime(2026, 9, 1, 10), report.generated_at)
        entry = report.items[0].projects[0].days[0].entries[0]
        self.assertEqual(datetime(2026, 9, 1, 8, 30), entry.actual_start)
        self.assertIsNone(entry.actual_end)

    def test_running_execution_stops_at_month_end_in_historical_month(self):
        task = self._task()
        self._execution(task, datetime(2026, 9, 30, 19), None)

        report = self._report()
        self.assertEqual(1, report.actual_hours)
        self.assertEqual(datetime(2026, 9, 30, 20), report.items[0].projects[0].days[0].entries[0].actual_end)

    def test_completed_task_with_open_execution_is_rejected(self):
        task = self._task()
        self._execution(task, datetime(2026, 9, 1, 9), None)
        task.status = "done"

        with self.assertRaisesRegex(DomainConflictError, "已完成.*未结束"):
            self._report()

    def test_legacy_slots_use_assignee_but_do_not_duplicate_execution_records(self):
        legacy_task = self._task()
        self.db.add(TimeSlot(
            task_id=legacy_task.id, plan_start=datetime(2026, 8, 31, 19),
            plan_end=datetime(2026, 9, 1, 11), actual_start=datetime(2026, 8, 31, 19),
            actual_end=datetime(2026, 9, 1, 10), status="completed",
        ))
        task = self._task()
        slot, _ = self._execution(task, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 10))
        slot.actual_end = datetime(2026, 9, 1, 12)

        self.assertEqual(2.5, self._report().actual_hours)

    def test_legacy_night_slots_do_not_count(self):
        task = self._task()
        self.db.add(TimeSlot(
            task_id=task.id, plan_start=datetime(2026, 9, 1, 19), plan_end=datetime(2026, 9, 1, 22),
            actual_start=datetime(2026, 9, 1, 19), actual_end=datetime(2026, 9, 1, 22),
            is_night_run=True, status="completed",
        ))

        self.assertEqual([], self._report().items)

    def test_missing_operator_is_reported_without_guessing_task_assignee(self):
        task = self._task()
        self._execution(task, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 10), operator_id=None)

        person = self._report().items[0]

        self.assertIsNone(person.operator_id)
        self.assertEqual("未分配", person.operator_name)
        self.assertEqual(1, person.actual_hours)

    def test_project_visibility_matches_existing_reports(self):
        own = self._task(1)
        self._execution(own, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 10))
        hidden = self._task(2)
        hidden.assignee_id = 3
        self._execution(hidden, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 12), operator_id=3)
        hidden_detection = self._task(3)
        hidden_detection.assignee_id = 3
        self._execution(hidden_detection, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 11), operator_id=3)

        self.assertEqual(1, self._report(user=self.alice).actual_hours)
        self.assertEqual(6, self._report().actual_hours)

    def test_rounding_occurs_after_tasks_are_aggregated(self):
        for _ in range(3):
            task = self._task()
            self._execution(task, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 9, 1))

        self.assertEqual(0.05, self._report().actual_hours)

    def test_excel_contains_person_totals_and_merged_project_hours(self):
        for project_id in [1, 3, 4]:
            task = self._task(project_id)
            self._execution(task, datetime(2026, 9, 1, 9), datetime(2026, 9, 1, 10))
        report = self._report()

        workbook = load_workbook(export_monthly_person_hours_report(report))

        self.assertEqual(["人员汇总", "人员项目工时", "每日工时明细"], workbook.sheetnames)
        self.assertEqual(("2026-09", "张三", 3), tuple(workbook["人员汇总"].values)[1])
        details = list(workbook["人员项目工时"].values)
        self.assertEqual(("2026-09", "张三", None, "检测任务", 2), details[2])
        self.assertEqual(3, details[-1][-1])

    def test_excel_daily_sheet_contains_all_entries_and_counts_each_day_total_once(self):
        task = self._task()
        task.name = "方法开发"
        for day, hour in [(2, 9), (1, 14), (1, 9)]:
            self._execution(task, datetime(2026, 9, day, hour), datetime(2026, 9, day, hour + 1))
        for project_id in [3, 4]:
            detection = self._task(project_id)
            detection.name = f"检测-{project_id}"
            self._execution(detection, datetime(2026, 9, 1, 10), datetime(2026, 9, 1, 11))
        other = self._task(2)
        self._execution(other, datetime(2026, 9, 1, 11), datetime(2026, 9, 1, 12), operator_id=3)

        workbook = load_workbook(export_monthly_person_hours_report(self._report()))
        sheet = workbook["每日工时明细"]
        rows = list(sheet.values)

        self.assertEqual((
            "统计月份", "日期", "人员", "项目编号", "项目名称", "任务",
            "实际开始时间", "实际结束时间", "实际工时(h)", "当日合计(h)",
        ), rows[0])
        self.assertEqual(8, len(rows))
        project_rows = [row for row in rows[1:-1] if row[3] == "P-001"]
        self.assertEqual([1, 1, 2], [row[1].day for row in project_rows])
        self.assertEqual([9, 14, 9], [row[6].hour for row in project_rows])
        self.assertEqual([2, None, 1], [row[9] for row in project_rows])
        self.assertTrue(all(row[2] == "张三" and row[5] == "方法开发" for row in project_rows))
        detection_rows = [row for row in rows[1:-1] if row[4] == "检测任务"]
        self.assertEqual({"检测-3", "检测-4"}, {row[5] for row in detection_rows})
        self.assertTrue(all(row[3] is None for row in detection_rows))
        self.assertEqual({"张三", "李四"}, {row[2] for row in rows[1:-1]})
        self.assertEqual(6, sum(row[8] for row in rows[1:-1]))
        self.assertEqual(6, sum(row[9] or 0 for row in rows[1:-1]))
        self.assertEqual(6, rows[-1][8])
        self.assertEqual("A2", sheet.freeze_panes)
        self.assertEqual("A1:J7", sheet.auto_filter.ref)
        self.assertEqual("yyyy-mm-dd", sheet["B2"].number_format)
        self.assertEqual("yyyy-mm-dd hh:mm", sheet["G2"].number_format)
        self.assertEqual("yyyy-mm-dd hh:mm", sheet["H2"].number_format)
        self.assertEqual("0.00", sheet["I2"].number_format)
        self.assertEqual("0.00", sheet["J2"].number_format)

    def test_excel_daily_sheet_preserves_cross_month_working_time_boundaries(self):
        task = self._task()
        self._execution(task, datetime(2026, 11, 30, 19), datetime(2026, 12, 1, 8, 36))

        report = self._report("2026-12", now=datetime(2026, 12, 3, 12))
        workbook = load_workbook(export_monthly_person_hours_report(report))
        row = list(workbook["每日工时明细"].values)[1]

        self.assertEqual("2026-12", row[0])
        self.assertEqual(datetime(2026, 12, 1), row[1])
        self.assertEqual(datetime(2026, 12, 1, 8, 30), row[6])
        self.assertEqual(datetime(2026, 12, 1, 8, 36), row[7])
        self.assertEqual((0.1, 0.1), row[8:])

    def test_excel_daily_sheet_leaves_open_execution_end_blank(self):
        task = self._task()
        self._execution(task, datetime(2026, 9, 1, 9), None)

        report = self._report(now=datetime(2026, 9, 1, 10))
        workbook = load_workbook(export_monthly_person_hours_report(report))
        row = list(workbook["每日工时明细"].values)[1]

        self.assertEqual(datetime(2026, 9, 1, 9), row[6])
        self.assertIsNone(row[7])
        self.assertEqual((1, 1), row[8:])

    def test_empty_report_can_be_exported(self):
        report = self._report()

        self.assertEqual(0, report.actual_hours)
        self.assertEqual(0, report.person_count)
        workbook = load_workbook(export_monthly_person_hours_report(report))
        self.assertEqual(2, workbook["人员汇总"].max_row)
        sheet = workbook["每日工时明细"]
        self.assertEqual(2, sheet.max_row)
        self.assertEqual(0, sheet["I2"].value)
        self.assertEqual("A1:J1", sheet.auto_filter.ref)

    def test_month_validation_and_leap_year_boundaries(self):
        self.assertEqual((datetime(2024, 2, 1), datetime(2024, 3, 1)), monthly_hours_window("2024-02"))
        self.assertEqual((datetime(2025, 12, 1), datetime(2026, 1, 1)), monthly_hours_window("2025-12"))
        for month in ["2026-9", "2026-13", "2026-00", "2026-09-01", "0000-01", "9999-12"]:
            with self.subTest(month=month), self.assertRaises(DomainValidationError):
                monthly_hours_window(month)
        with self.assertRaisesRegex(DomainValidationError, "不能晚于本月"):
            self._report("2026-11")

    def test_api_requires_month_and_returns_business_errors(self):
        self.assertEqual(422, self._api_get("")[0])
        status, _, body = self._api_get("?month=2026-13")
        self.assertEqual(400, status)
        self.assertIn("统计月份", json.loads(body)["detail"])
        status, _, body = self._api_get("?month=2026-09")
        self.assertEqual(200, status)
        self.assertEqual("2026-09", json.loads(body)["month"])
        status, headers, body = self._api_get("/export?month=2026-09")
        self.assertEqual(200, status)
        self.assertIn("filename*=UTF-8''", headers["content-disposition"])
        self.assertTrue(body.startswith(b"PK"))

    def _api_get(self, suffix):
        app = FastAPI()
        register_domain_exception_handlers(app)
        app.include_router(router)
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[require_authenticated_user] = lambda: self.director
        path, _, query = ("/api/v1/reports/monthly-person-hours" + suffix).partition("?")
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        asyncio.run(app({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": query.encode(),
            "root_path": "", "headers": [], "server": ("test", 80), "client": ("test", 1),
        }, receive, send))
        start = next(message for message in messages if message["type"] == "http.response.start")
        headers = {key.decode(): value.decode() for key, value in start["headers"]}
        body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
        return start["status"], headers, body
