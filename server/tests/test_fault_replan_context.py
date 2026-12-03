from datetime import datetime

from app.models import Project, Task, TimeSlot
from app.services.fault_replan_context_service import build_fault_replan_context
from app.services.fault_replan_result_service import build_fault_impact_details
from app.services.scheduler_result_service import supersede_replaceable_slots
from tests.fault_schedule_test_support import FaultScheduleTestCase


class FaultReplanContextTest(FaultScheduleTestCase):
    def test_fault_replan_context_uses_authoritative_remaining_workload(self):
        task = Task(project_id=1, name="上下文任务", task_type="test", status="scheduled", est_duration_hours=2, executed_minutes=60)
        self.db.add(task)
        self.db.flush()
        reported_at = datetime(2026, 8, 10, 9, 0)
        self.db.add_all([
            TimeSlot(task_id=task.id, plan_start=reported_at, plan_end=datetime(2026, 8, 10, 10, 0), status="scheduled"),
            TimeSlot(task_id=task.id, plan_start=reported_at, plan_end=datetime(2026, 8, 10, 11, 0), status="scheduled", lifecycle_status="superseded"),
        ])
        self.db.flush()
        context = build_fault_replan_context(self.db, {task.id}, reported_at, datetime(2026, 8, 12, 9, 0))
        self.assertEqual({task.id}, context["task_ids"])
        self.assertEqual(60, context["remaining_duration_minutes"][task.id])

    def test_fault_impact_details_use_active_replanned_slots(self):
        project = Project(name="风险项目", code="FAULT-DETAIL", end_date=datetime(2026, 8, 11, 9, 0))
        task = Task(project=project, name="重排任务", task_type="test", status="scheduled")
        self.db.add_all([project, task])
        self.db.flush()
        self.db.add_all([
            TimeSlot(task_id=task.id, plan_start=datetime(2026, 8, 10, 8, 30), plan_end=datetime(2026, 8, 10, 9, 30), status="scheduled", lifecycle_status="superseded"),
            TimeSlot(task_id=task.id, plan_start=datetime(2026, 8, 11, 8, 30), plan_end=datetime(2026, 8, 11, 10, 0), status="scheduled"),
        ])
        self.db.flush()
        details = build_fault_impact_details(
            self.db, {task.id}, {task.id: (datetime(2026, 8, 10, 8, 30), datetime(2026, 8, 10, 9, 30))},
        )
        self.assertEqual("2026-08-11T08:30:00", details[0]["shifted_start"])
        self.assertFalse(details[0]["can_shift"])

    def test_replan_supersedes_unstarted_slot_crossing_boundary(self):
        task = Task(project_id=1, name="跨边界计划任务", task_type="test", status="scheduled")
        self.db.add(task)
        self.db.flush()
        slot = TimeSlot(
            task_id=task.id,
            plan_start=datetime(2026, 8, 10, 8, 30),
            plan_end=datetime(2026, 8, 10, 10, 30),
            status="scheduled",
        )
        self.db.add(slot)
        self.db.flush()

        supersede_replaceable_slots(
            self.db, {task.id}, "CP-SAT局部重排", datetime(2026, 8, 10, 9, 0),
        )

        self.assertEqual("superseded", slot.lifecycle_status)
