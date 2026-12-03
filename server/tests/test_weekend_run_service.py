from datetime import datetime
from unittest.mock import patch

from app.domain.errors import DomainConflictError, DomainNotFoundError, DomainValidationError
from app.models import (
    AuditLog, InstrumentFault, InstrumentUtilizationSnapshot, MaintenanceWindow,
    SysCalendar, TaskExecutionSegment, TaskNightRun, TimeSlot, User, WeekendRun,
)
from app.services.instrument_utilization_report_service import _attach_operator_details, export_instrument_utilization_report
from app.services.instrument_utilization_service import calculate_instrument_utilization, invalidate_utilization_cache
from app.services.project_actual_hours_service import task_actual_hours_map
from app.services.weekend_run_service import create_run, delete_run, get_options, get_run_calendar, list_runs, update_run
from tests.weekend_run_test_support import WeekendRunTestCase


class WeekendRunServiceTest(WeekendRunTestCase):
    def utilization(self, start=None, end=None):
        start = start or datetime(2026, 8, 1)
        end = end or datetime(2026, 8, 3)
        rows = calculate_instrument_utilization(self.db, start, end)
        return _attach_operator_details(self.db, rows, start, end)[0]

    def test_create_counts_instrument_and_person_hours_without_task_work(self):
        before = task_actual_hours_map(self.db, [self.task.id])
        self.assertEqual(0, self.utilization().actual_run_hours)
        self.db.add(InstrumentUtilizationSnapshot(cache_key="before-weekend", payload=[]))
        self.db.commit()

        run = create_run(self.db, self.input(), self.user)

        self.assertEqual("completed", run.status)
        self.assertEqual(3, run.duration_hours)
        self.assertEqual(3, run.actual_run_hours)
        row = self.utilization()
        self.assertEqual(48, row.total_available_hours)
        self.assertEqual(3, row.actual_run_hours)
        self.assertEqual(6.2, row.actual_utilization_rate)
        self.assertEqual(0, row.scheduled_hours)
        self.assertEqual([(self.user.id, 3)], [(person.operator_id, person.actual_run_hours) for person in row.operators])
        self.assertEqual(before, task_actual_hours_map(self.db, [self.task.id]))
        self.assertEqual(0, self.db.query(TimeSlot).count())
        self.assertEqual(0, self.db.query(TaskExecutionSegment).count())
        self.assertEqual(0, self.db.query(InstrumentUtilizationSnapshot).count())
        self.assertEqual("weekend_run_created", self.db.query(AuditLog).one().action)
        from openpyxl import load_workbook
        workbook = load_workbook(export_instrument_utilization_report([row]))
        self.assertEqual(self.user.display_name, workbook["人员明细"]["C2"].value)
        self.assertEqual(3, workbook["人员明细"]["E2"].value)

    def test_update_changes_operator_and_duration_then_delete_removes_statistics(self):
        run = create_run(self.db, self.input(), self.user)
        person = User(username="other-weekend", display_name="另一位技术员", role="技术员", is_active=True)
        self.db.add(person)
        self.db.commit()

        changed = update_run(self.db, run.id, self.input(end=datetime(2026, 8, 1, 14), operator_id=person.id), self.user)

        self.assertEqual(person.display_name, changed.operator_name)
        self.assertEqual(5, self.utilization().actual_run_hours)
        self.assertEqual(person.id, self.utilization().operators[0].operator_id)
        delete_run(self.db, run.id, self.user)
        self.assertEqual([], list_runs(self.db))
        self.assertEqual(0, self.utilization().actual_run_hours)
        self.assertEqual([], self.utilization().operators)
        self.assertEqual(3, self.db.query(AuditLog).count())

    def test_valid_weekend_boundaries_and_invalid_weekdays(self):
        cases = [
            (datetime(2026, 8, 1, 23), datetime(2026, 8, 2, 2), True),
            (datetime(2026, 8, 2, 23), datetime(2026, 8, 3), False),
            (datetime(2026, 7, 31, 23), datetime(2026, 8, 1, 1), False),
            (datetime(2026, 8, 2, 23), datetime(2026, 8, 3, 0, 1), False),
            (datetime(2026, 8, 1), datetime(2026, 8, 8), False),
            (datetime(2026, 8, 1, 12), datetime(2026, 8, 1, 12), False),
            (datetime(2026, 8, 1, 12), datetime(2026, 8, 1, 11), False),
        ]
        for start, end, valid in cases:
            with self.subTest(start=start, end=end):
                if valid:
                    run = create_run(self.db, self.input(start, end), self.user)
                    delete_run(self.db, run.id, self.user)
                else:
                    with self.assertRaises(DomainValidationError):
                        create_run(self.db, self.input(start, end), self.user)

    def test_holiday_weekday_is_selectable_and_counts_without_project_hours(self):
        holiday = self.db.query(SysCalendar).filter(SysCalendar.date == datetime(2026, 8, 3).date()).one()
        holiday.day_type = "holiday"
        holiday.is_working_day = False
        self.db.commit()
        calendar = {row.date: row.is_selectable for row in get_run_calendar(self.db, 2026)}
        self.assertTrue(calendar[holiday.date])
        run = create_run(self.db, self.input(datetime(2026, 8, 3, 9), datetime(2026, 8, 3, 12)), self.user)
        self.assertEqual(3, run.duration_hours)
        self.assertEqual(3, self.utilization(datetime(2026, 8, 3), datetime(2026, 8, 4)).actual_run_hours)
        self.assertEqual({self.task.id: 0}, task_actual_hours_map(self.db, [self.task.id]))

    def test_compensating_weekend_is_not_selectable_or_accepted(self):
        day = self.db.query(SysCalendar).filter(SysCalendar.date == datetime(2026, 8, 1).date()).one()
        day.day_type = "compensate"
        day.is_working_day = True
        self.db.commit()
        calendar = {row.date: row.is_selectable for row in get_run_calendar(self.db, 2026)}
        self.assertFalse(calendar[day.date])
        with self.assertRaisesRegex(DomainValidationError, "调休补班日"):
            create_run(self.db, self.input(), self.user)

    def test_missing_calendar_is_reported_instead_of_guessing_weekdays(self):
        self.db.query(SysCalendar).delete()
        self.db.commit()
        with self.assertRaisesRegex(DomainValidationError, "工作日历缺少"):
            create_run(self.db, self.input(), self.user)

    def test_rejects_missing_or_inactive_resources(self):
        with self.assertRaises(DomainNotFoundError):
            create_run(self.db, self.input(instrument_id=999), self.user)
        with self.assertRaisesRegex(DomainValidationError, "有效的运行人员"):
            create_run(self.db, self.input(operator_id=999), self.user)
        self.user.is_active = False
        self.db.commit()
        with self.assertRaisesRegex(DomainValidationError, "有效的运行人员"):
            create_run(self.db, self.input(), self.user)
        self.user.is_active = True
        self.instrument.availability_status = "unavailable"
        self.db.commit()
        with self.assertRaisesRegex(DomainValidationError, "已停用"):
            create_run(self.db, self.input(), self.user)

    def test_overlapping_runs_are_rejected_but_touching_endpoints_are_valid(self):
        first = create_run(self.db, self.input(), self.user)
        with self.assertRaisesRegex(DomainConflictError, "已有周末运行"):
            create_run(self.db, self.input(datetime(2026, 8, 1, 11), datetime(2026, 8, 1, 13)), self.user)
        update_run(self.db, first.id, self.input(), self.user)
        create_run(self.db, self.input(datetime(2026, 8, 1, 12), datetime(2026, 8, 1, 13)), self.user)
        self.assertEqual(4, self.utilization().actual_run_hours)

    def test_rejects_maintenance_and_fault_overlaps(self):
        maintenance = MaintenanceWindow(instrument_id=self.instrument.id, start_time=datetime(2026, 8, 1, 10), end_time=datetime(2026, 8, 1, 11), mw_type="maintenance")
        self.db.add(maintenance)
        self.db.commit()
        with self.assertRaisesRegex(DomainConflictError, "维护窗口"):
            create_run(self.db, self.input(), self.user)
        self.db.delete(maintenance)
        self.db.add(InstrumentFault(instrument_id=self.instrument.id, reported_at=datetime(2026, 8, 1, 10), status="open"))
        self.db.commit()
        with self.assertRaisesRegex(DomainConflictError, "故障停机"):
            create_run(self.db, self.input(), self.user)

    def test_night_run_conflict_and_regular_cross_weekend_slot(self):
        slot = TimeSlot(task_id=self.task.id, instrument_id=self.instrument.id,
            plan_start=datetime(2026, 7, 31, 9), plan_end=datetime(2026, 8, 3, 12),
            lifecycle_status="active", status="scheduled", is_night_run=False)
        self.db.add(slot)
        self.db.commit()
        run = create_run(self.db, self.input(), self.user)
        self.assertEqual(3, self.utilization().actual_run_hours)
        delete_run(self.db, run.id, self.user)
        slot.is_night_run = True
        self.db.commit()
        with self.assertRaisesRegex(DomainConflictError, "已有排程"):
            create_run(self.db, self.input(), self.user)
        slot.lifecycle_status = "superseded"
        self.db.commit()
        create_run(self.db, self.input(), self.user)

    def test_only_elapsed_time_is_counted_and_report_window_clips_it(self):
        create_run(self.db, self.input(), self.user)
        for now, expected in [(datetime(2026, 8, 1, 8), 0), (datetime(2026, 8, 1, 10), 1), (datetime(2026, 8, 1, 13), 3)]:
            with self.subTest(now=now):
                with patch("app.services.weekend_run_utilization_service.datetime") as clock:
                    clock.now.return_value = now
                    invalidate_utilization_cache()
                    row = self.utilization()
                self.assertEqual(expected, row.actual_run_hours)
                self.assertEqual(expected, sum(person.actual_run_hours for person in row.operators))
        invalidate_utilization_cache()
        self.assertEqual(1, self.utilization(datetime(2026, 8, 1, 10), datetime(2026, 8, 1, 11)).actual_run_hours)

    def test_overlapping_legacy_night_and_weekend_ranges_are_counted_once(self):
        create_run(self.db, self.input(), self.user)
        slot = TimeSlot(task_id=self.task.id, instrument_id=self.instrument.id,
            plan_start=datetime(2026, 8, 1, 10), plan_end=datetime(2026, 8, 1, 13), is_night_run=True)
        self.db.add(slot)
        self.db.flush()
        self.db.add(TaskNightRun(task_id=self.task.id, slot_id=slot.id, instrument_id=self.instrument.id,
            operator_id=self.user.id, started_at=slot.plan_start, ended_at=slot.plan_end))
        self.db.commit()
        self.assertEqual(4, self.utilization().actual_run_hours)
        self.assertEqual(4, self.utilization().operators[0].actual_run_hours)

    def test_fault_after_registration_is_removed_from_utilization(self):
        create_run(self.db, self.input(), self.user)
        self.db.add(InstrumentFault(instrument_id=self.instrument.id, reported_at=datetime(2026, 8, 1, 10),
            resolved_at=datetime(2026, 8, 1, 11), status="resolved"))
        self.db.commit()
        self.assertEqual(2, self.utilization().actual_run_hours)
        self.assertEqual(2, self.utilization().operators[0].actual_run_hours)

    def test_options_only_return_available_instruments_and_active_people(self):
        options = get_options(self.db)
        self.assertEqual([self.instrument.id], [row.id for row in options.instruments])
        self.assertEqual([self.user.id], [row.id for row in options.operators])
        self.user.is_active = False
        self.instrument.availability_status = "unavailable"
        self.db.commit()
        options = get_options(self.db)
        self.assertEqual([], options.instruments)
        self.assertEqual([], options.operators)
