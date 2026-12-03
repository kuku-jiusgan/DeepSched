"""正式资源让位不因待签批分支扩展，独立产能校验仍检查其需求。"""

import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import Instrument, Project, Task, TaskDependency, TimeSlot
from app.services.approval_gate_schedule_context import ApprovalScheduleContext
from app.services.project_plan_apply_service import _load_insert_movable_tasks
from app.services.project_plan_errors import ProjectPlanInvalidError
from app.services.project_plan_feasibility_service import validate_immediate_approval_feasibility
from app.services.scheduler_data import load_unapproved_downstream_tasks
from app.services.scheduler import SchedulerService
from app.services.schedule_rule_service import sync_rules


class ApprovalResourceScopeTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False)()
        today = datetime.now().replace(hour=8, minute=30, second=0, microsecond=0)
        self.start = today + timedelta(days=7 - today.weekday())
        self.instrument = Instrument(code="APPROVAL-I", name="测试仪器")
        self.project = self._project("HIGH", priority=2)
        self.lower = self._project("LOW", priority=3, days=3)
        self.db.add(self.instrument)
        self.db.flush()
        self.writing = self._task(self.project, "方案撰写", duration=1)
        self.validation = self._downstream(self.project, self.instrument)
        self.occupied = self._task(
            self.lower, "方法开发", duration=11.5, status="paused",
            instrument=self.instrument,
        )
        self.slot = self._slot(self.occupied, self.instrument)
        sync_rules(self.db, commit=False)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _project(self, code, priority, days=0):
        project = Project(
            code=code, name=code, priority=priority, status="active",
            start_date=self.start,
            end_date=self.start.replace(hour=20, minute=0) + timedelta(days=days),
        )
        self.db.add(project)
        self.db.flush()
        return project

    def _task(self, project, name, duration, status="pending", instrument=None):
        task = Task(
            project=project, name=name, task_type="test", status=status,
            requires_human=False, requires_instrument=instrument is not None,
            instrument_ids=[instrument.id] if instrument else [],
            est_duration_hours=duration,
        )
        self.db.add(task)
        self.db.flush()
        return task

    def _downstream(self, project, instrument):
        gate = self._task(project, "方案签批", duration=0, status="waiting_external")
        gate.is_external_gate = True
        task = self._task(
            project, "方法验证", duration=4, status="waiting_external",
            instrument=instrument,
        )
        self.db.add(TaskDependency(task_id=task.id, predecessor_id=gate.id))
        self.db.flush()
        return task

    def _slot(self, task, instrument, tier="confirmed", status="paused"):
        slot = TimeSlot(
            task=task, instrument_id=instrument.id,
            plan_start=self.start, plan_end=self.start.replace(hour=20, minute=0),
            tier=tier, status=status,
        )
        self.db.add(slot)
        self.db.flush()
        return slot

    def _movable(self):
        return _load_insert_movable_tasks(self.db, self.project, [self.writing])

    def test_formal_selection_does_not_release_queue_for_pending_approval(self):
        movable = self._movable()
        self.assertNotIn(self.occupied.id, {task.id for task in movable})
        self.assertNotIn(self.validation.id, {task.id for task in movable})

        service = SchedulerService(self.db)
        start = self.start

        class Probe:
            def generate(self, **kwargs):
                return service.generate(
                    **{**kwargs, "now": start, "preview_only": True,
                       "include_failure_diagnostics": False},
                )

        arguments = dict(
            project=self.project, replan_tasks=[self.writing],
            released_slot_ids=set(), scheduler=Probe(),
        )
        with self.assertRaises(ProjectPlanInvalidError):
            validate_immediate_approval_feasibility(self.db, **arguments)

        arguments.update(
            replan_tasks=[self.writing, self.occupied],
            released_slot_ids={self.slot.id},
        )
        validate_immediate_approval_feasibility(self.db, **arguments)
        self.assertEqual("paused", self.occupied.status)
        self.assertEqual("waiting_external", self.validation.status)
        self.assertEqual(1, self.db.query(TimeSlot).count())
        self.assertEqual(self.start, self.slot.plan_start)

    def test_higher_priority_occupancy_is_not_released(self):
        self.lower.priority = 1
        self.lower.end_date = self.project.end_date
        self.db.flush()
        self.assertNotIn(self.occupied.id, {task.id for task in self._movable()})

    def test_frozen_occupancy_is_not_released(self):
        self.slot.tier = "frozen"
        self.db.flush()
        self.assertNotIn(self.occupied.id, {task.id for task in self._movable()})

    def test_running_occupancy_is_not_released(self):
        self.occupied.status = "running"
        self.slot.status = "running"
        self.slot.actual_start = self.start
        self.db.flush()
        self.assertNotIn(self.occupied.id, {task.id for task in self._movable()})

    def test_newly_moved_project_pending_branch_does_not_extend_formal_scope(self):
        second = Instrument(code="APPROVAL-II", name="第二台仪器")
        self.db.add(second)
        self.db.flush()
        downstream = self._downstream(self.lower, second)
        third = self._project("THIRD", priority=3, days=5)
        occupied = self._task(third, "第二台仪器任务", 2, "scheduled", second)
        self._slot(occupied, second, status="scheduled")
        self.db.commit()

        movable_ids = {task.id for task in self._movable()}

        self.assertNotIn(occupied.id, movable_ids)
        self.assertNotIn(downstream.id, movable_ids)

    def test_unrelated_pending_approval_does_not_expand_resource_scope(self):
        second = Instrument(code="UNRELATED-I", name="无关仪器")
        self.db.add(second)
        self.db.flush()
        unrelated = self._project("UNRELATED", priority=3, days=5)
        self._downstream(unrelated, second)
        occupied = self._task(unrelated, "无关仪器任务", 2, "scheduled", second)
        self._slot(occupied, second, status="scheduled")
        self.db.commit()

        self.assertNotIn(occupied.id, {task.id for task in self._movable()})

    def test_approval_replan_does_not_expand_through_sibling_pending_branch(self):
        second = Instrument(code="SIBLING-I", name="其他计划组仪器")
        self.db.add(second)
        self.db.flush()

        direct_conflict = self._task(
            self.lower, "直接资源冲突", 2, status="scheduled",
            instrument=self.instrument,
        )
        self._slot(direct_conflict, self.instrument, status="scheduled")
        sibling_gate = self._task(
            self.lower, "其他计划组签批", duration=0, status="waiting_external",
        )
        sibling_gate.is_external_gate = True
        sibling_downstream = self._task(
            self.lower, "其他计划组验证", 2, status="waiting_external",
            instrument=second,
        )
        self.db.add(TaskDependency(
            task_id=sibling_downstream.id,
            predecessor_id=sibling_gate.id,
        ))
        third = self._project("THIRD", priority=3, days=5)
        indirect_conflict = self._task(
            third, "间接资源冲突", 2, status="scheduled", instrument=second,
        )
        self._slot(indirect_conflict, second, status="scheduled")
        self.db.commit()

        context = ApprovalScheduleContext(
            gate_id=1,
            downstream_task_ids={self.validation.id},
            branch_task_ids={self.validation.id},
            anchor_at=self.start,
        )
        movable_ids = {
            task.id for task in _load_insert_movable_tasks(
                self.db,
                self.project,
                [self.validation],
                context,
            )
        }

        self.assertIn(direct_conflict.id, movable_ids)
        self.assertNotIn(indirect_conflict.id, movable_ids)
        occupancy = load_unapproved_downstream_tasks(
            self.db,
            occupancy_project_ids={self.lower.id},
            loaded_task_ids={direct_conflict.id},
            resource_scope_tasks=[self.validation, direct_conflict],
        )
        self.assertNotIn(sibling_downstream.id, {task.id for task in occupancy})


if __name__ == "__main__":
    unittest.main()
