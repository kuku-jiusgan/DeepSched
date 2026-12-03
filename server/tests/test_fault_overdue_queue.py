"""维修重排必须覆盖过期的未完成工作，并保护实际执行记录。"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from app.models import Instrument, InstrumentFault, Project, Task, TaskDependency, TaskExecutionSegment, TimeSlot, User
from app.repositories.unfinished_schedule_repository import unstarted_slots
from app.services.fault_replan_context_service import build_fault_replan_context
from app.services.instrument_fault_schedule_service import shift_faulted_instrument_slots
from app.services.instrument_fault_service import InstrumentFaultConflictError, report_fault, resolve_fault
from app.services.task_execution_service import TaskExecutionInvalidError, start_task_execution
from tests.fault_schedule_test_support import FaultScheduleTestCase, working_options


class FaultOverdueQueueTest(FaultScheduleTestCase):
    def setUp(self):
        super().setUp()
        self.reported_at = datetime(2026, 11, 5, 10)
        self.repaired_at = datetime(2026, 11, 6, 10)
        self.instrument = Instrument(code="OVERDUE-I", name="故障仪器")
        self.project = Project(code="OVERDUE-P", name="过期任务项目", end_date=datetime(2026, 12, 1))
        self.db.add_all([self.instrument, self.project])
        self.db.flush()

    def task(self, name, status="paused", hours=2, **values):
        task = Task(
            project=self.project, name=name, task_type="test", status=status,
            requires_instrument=True, requires_human=False, est_duration_hours=hours, **values,
        )
        self.db.add(task)
        self.db.flush()
        return task

    def slot(self, task, start, hours=1, **values):
        slot = TimeSlot(
            task=task, instrument=self.instrument, plan_start=start,
            plan_end=start + timedelta(hours=hours), status=task.status, **values,
        )
        self.db.add(slot)
        self.db.flush()
        return slot

    def test_overdue_paused_task_receives_remaining_work_and_can_resume(self):
        earlier = self.task("人工暂停任务", hours=4, executed_minutes=90, additional_planned_minutes=30)
        history = self.slot(
            earlier, self.reported_at - timedelta(days=12), hours=1.5,
            actual_start=self.reported_at - timedelta(days=12),
            actual_end=self.reported_at - timedelta(days=12) + timedelta(hours=1.5),
        )
        stale = self.slot(earlier, self.reported_at - timedelta(days=10))
        duplicate = self.slot(earlier, self.reported_at - timedelta(days=9), hours=5)
        later = self.task("后续任务", status="scheduled", hours=1)
        self.slot(later, self.reported_at, hours=1)
        self.db.commit()
        history_state = (history.plan_start, history.plan_end, history.actual_start, history.actual_end, history.status)

        impact = self._shift(self.instrument, self.reported_at, self.repaired_at)

        slots = unstarted_slots(self.db, {earlier.id, later.id})
        earlier_slot = next(slot for slot in slots if slot.task_id == earlier.id)
        later_slot = next(slot for slot in slots if slot.task_id == later.id)
        assert stale.lifecycle_status == duplicate.lifecycle_status == "superseded"
        assert earlier_slot.plan_end - earlier_slot.plan_start == timedelta(hours=3)
        assert earlier_slot.plan_start >= self.repaired_at
        assert later_slot.plan_start >= earlier_slot.plan_end
        assert earlier.status == "paused"
        assert history_state == (history.plan_start, history.plan_end, history.actual_start, history.actual_end, history.status)
        assert impact["affected_tasks"] == 2
        with pytest.raises(TaskExecutionInvalidError, match="人工暂停任务.*尚未完成"):
            start_task_execution(self.db, later_slot.id, started_at=later_slot.plan_start)
        start_task_execution(self.db, earlier_slot.id, started_at=earlier_slot.plan_start)
        assert earlier.status == "running"

    def test_cp_sat_replaces_wholly_overdue_scheduled_slots(self):
        task = self.task("过期待排任务", status="scheduled", hours=2)
        old = self.slot(task, self.reported_at - timedelta(days=8), hours=4)
        self.db.commit()
        with patch(
            "app.services.planning_problem.time_horizon",
            return_value=(self.reported_at, self.reported_at + timedelta(days=30), 30 * 48),
        ), patch("app.services.instrument_fault_notification_service.push_by_rule", return_value=0):
            shift_faulted_instrument_slots(self.db, self.instrument, self.reported_at, self.repaired_at)

        replacement = unstarted_slots(self.db, {task.id})
        assert old.lifecycle_status == "superseded"
        assert sum((slot.plan_end - slot.plan_start).total_seconds() / 60 for slot in replacement) == 120
        assert all(slot.plan_start >= self.repaired_at for slot in replacement)

    def test_closure_includes_overdue_work_on_related_instrument(self):
        assignee = User(username="overdue-owner", display_name="分析员", role="技术员")
        other = Instrument(code="OVERDUE-OTHER", name="关联仪器")
        self.db.add_all([assignee, other])
        self.db.flush()
        root = self.task("仪器任务", hours=1)
        root.requires_human = True
        root.assignee_id = assignee.id
        successor = self.task("关联任务", hours=1)
        successor.requires_human = True
        successor.assignee_id = assignee.id
        self.slot(root, self.reported_at)
        old = self.slot(successor, self.reported_at - timedelta(days=5))
        old.instrument = other
        self.db.add(TaskDependency(task_id=successor.id, predecessor_id=root.id))
        self.db.commit()

        impact = self._shift(self.instrument, self.reported_at, self.repaired_at)

        assert {item["task_id"] for item in impact["affected_task_details"]} == {root.id, successor.id}
        root_slot = unstarted_slots(self.db, {root.id})[0]
        successor_slot = unstarted_slots(self.db, {successor.id})[0]
        assert old.lifecycle_status == "superseded"
        assert successor_slot.plan_start >= root_slot.plan_end
        assert successor_slot.instrument_id == other.id

    def test_workload_missing_or_exhausted_rejects_fault_atomically(self):
        for hours, executed_minutes, error in ((None, 0, "预计工时"), (2, 120, "剩余工时为零")):
            task = self.task("配置异常任务", hours=hours, executed_minutes=executed_minutes)
            old = self.slot(task, self.reported_at - timedelta(days=2))
            self.db.commit()
            with patch("app.services.instrument_fault_service.datetime") as clock:
                clock.now.return_value = self.reported_at
                with pytest.raises(InstrumentFaultConflictError, match=error):
                    report_fault(self.db, self.instrument.id, "故障", self.repaired_at, None)
            assert old.lifecycle_status == "active"
            assert self.instrument.status == "idle"
            assert self.db.query(InstrumentFault).count() == 0
            task.status = "done"
            self.db.commit()

    def test_repair_rejects_incomplete_replan_and_preserves_fault(self):
        task = self.task("待恢复任务")
        old = self.slot(task, self.reported_at - timedelta(days=2))
        fault = InstrumentFault(
            instrument=self.instrument, reported_at=self.reported_at,
            estimated_resolved_at=self.repaired_at - timedelta(hours=2), status="open",
        )
        self.instrument.status = "fault"
        self.db.add(fault)
        self.db.commit()
        with patch("app.services.instrument_fault_service.datetime") as clock, patch(
            "app.services.instrument_fault_schedule_service.build_forward_slots",
            return_value=[(self.repaired_at, self.repaired_at + timedelta(minutes=30))],
        ), patch("app.services.instrument_fault_schedule_service._load_working_options", side_effect=working_options):
            clock.now.return_value = self.repaired_at
            with pytest.raises(InstrumentFaultConflictError, match="剩余工时不一致"):
                resolve_fault(self.db, self.instrument.id, fault.id)
        assert fault.status == "open" and fault.resolved_at is None
        assert self.instrument.status == "fault"
        assert old.lifecycle_status == "active"
        assert unstarted_slots(self.db, {task.id}) == [old]

    def test_context_uses_remaining_work_instead_of_old_slot_totals(self):
        task = self.task("剩余工时任务", hours=4, executed_minutes=61, additional_planned_minutes=30)
        self.slot(task, self.reported_at - timedelta(days=5), hours=8)
        context = build_fault_replan_context(self.db, {task.id}, self.reported_at, self.repaired_at)
        assert context["remaining_duration_minutes"] == {task.id: 209}
        assert context["replaceable_after"] is None

    def test_on_time_repair_replans_overdue_manual_pause(self):
        self._assert_repair_replans_overdue_manual_pause(0)

    def test_early_repair_replans_overdue_manual_pause(self):
        self._assert_repair_replans_overdue_manual_pause(2)

    def test_late_repair_replans_overdue_manual_pause(self):
        self._assert_repair_replans_overdue_manual_pause(-2)

    def _assert_repair_replans_overdue_manual_pause(self, estimated_offset):
        task = self.task("人工暂停任务", hours=2)
        old = self.slot(task, self.reported_at - timedelta(days=2))
        fault = InstrumentFault(
            instrument=self.instrument, reported_at=self.reported_at,
            estimated_resolved_at=self.repaired_at + timedelta(hours=estimated_offset), status="open",
        )
        self.instrument.status = "fault"
        self.db.add(fault)
        self.db.commit()
        with patch("app.services.instrument_fault_service.datetime") as clock, patch(
            "app.services.instrument_fault_schedule_service._load_working_options", side_effect=working_options,
        ), patch("app.services.instrument_fault_notification_service.push_by_rule", return_value=0):
            clock.now.return_value = self.repaired_at
            resolve_fault(self.db, self.instrument.id, fault.id)

        slots = unstarted_slots(self.db, {task.id})
        assert slots and all(slot.plan_start >= self.repaired_at for slot in slots)
        assert old.lifecycle_status == "superseded"
        assert task.status == "paused"
        assert sum((slot.plan_end - slot.plan_start).total_seconds() / 60 for slot in slots) == 120
        assert self.db.query(TaskExecutionSegment).count() == 0
        assert fault.status == "resolved" and self.instrument.status == "idle"

    def test_failed_early_repair_replan_is_not_silently_committed(self):
        task = self.task("未来暂停任务", hours=1)
        old = self.slot(task, self.repaired_at + timedelta(days=2))
        fault = InstrumentFault(
            instrument=self.instrument, reported_at=self.reported_at,
            estimated_resolved_at=self.repaired_at + timedelta(days=1), status="open",
        )
        self.instrument.status = "fault"
        self.db.add(fault)
        self.db.commit()
        with patch("app.services.instrument_fault_service.datetime") as clock, patch(
            "app.services.instrument_fault_service.replan_released_resource_queue",
            return_value={"status": "error", "message": "后续任务无法排入"},
        ):
            clock.now.return_value = self.repaired_at
            with pytest.raises(InstrumentFaultConflictError, match="后续任务无法排入"):
                resolve_fault(self.db, self.instrument.id, fault.id)
        assert fault.status == "open" and fault.resolved_at is None
        assert self.instrument.status == "fault"
        assert old.lifecycle_status == "active"
