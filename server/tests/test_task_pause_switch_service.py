import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.domain.errors import DomainConflictError
from app.models import Instrument, Project, Task, TaskDependency, TaskExecutionSegment, TimeSlot, User
from app.services.schedule_completion_service import complete_task_and_shift
from app.services.task_execution_service import start_task_execution
from app.services import task_execution_service as execution_service
from app.services import task_pause_service as pause_service
from app.services.task_dependency_service import create_continuous_successor
from app.services.task_pause_service import _approval_ready_time, list_switch_candidates, pause_and_switch_task


from tests.task_pause_support import TaskPauseTestCase, _next_working_day


class TaskPauseSwitchServiceTest(TaskPauseTestCase):
    def test_switch_target_starts_before_every_other_task(self):
        """接替任务必须第一个开始，任何别的活都不许插在它前面。

        人既然已经决定切过去，就是现在要做这个任务。此前靠目标函数的整体最优
        近似，线上出过这样的结果：切换之后，同一负责人另一个项目的方案撰写（不占
        仪器、所属项目结题日更早）被排在了当天最前面，接替任务被推到两个半小时
        之后才开始——从目标函数看合理，从业务上看这次切换就落空了。
        """
        self._freeze_now(self.base_day.replace(hour=10))
        now = _next_working_day().replace(hour=10)
        self.source_task.assignee_id = self.operator.id
        self.source_task.requires_human = True
        self.target_slot.plan_start = now + timedelta(hours=5)
        self.target_slot.plan_end = now + timedelta(hours=8)
        # 结题日更早、又不占仪器的人工任务：不加约束时求解器会优先把它排到最前面。
        self.project_a.end_date = self.base_day + timedelta(days=3)
        urgent = Task(
            project_id=self.project_a.id,
            name="加急方案撰写",
            task_type="QCFA_001",
            requires_human=True,
            requires_instrument=False,
            assignee_id=self.operator.id,
            status="scheduled",
            est_duration_hours=2,
        )
        self.db.add(urgent)
        self.db.flush()
        self.db.add(TimeSlot(
            task_id=urgent.id,
            instrument_id=None,
            plan_start=now + timedelta(hours=3),
            plan_end=now + timedelta(hours=5),
            status="scheduled",
            tier="confirmed",
        ))
        self.db.commit()

        pause_and_switch_task(
            self.db, self.source_slot.id, "切换任务", self.operator, self.target_slot.id,
        )
        self.db.commit()

        target_start = self._task_slots(self.target_task.id)[0].plan_start
        for task_id in (self.source_task.id, urgent.id):
            slots = self._future_slots(task_id)
            self.assertTrue(slots, "闭包内任务的时间槽不该消失")
            self.assertGreaterEqual(slots[0].plan_start, target_start)


    def test_pause_switch_replans_target_assignee_noninstrument_task_when_source_is_nonhuman(self):
        # 断言依赖"源任务已跑一段、只剩剩余部分"，必须冻结当前时刻。
        self._freeze_now(self.base_day.replace(hour=10))
        self.source_task.requires_human = False
        self.source_task.assignee_id = None
        self.source_task.est_duration_hours = 2
        self.target_task.requires_human = True
        self.target_task.assignee_id = self.operator.id
        self.target_task.est_duration_hours = 2
        switch_time = self.base_day.replace(hour=10, minute=0)
        self.source_slot.plan_start = self.base_day.replace(hour=8, minute=30)
        self.source_slot.plan_end = self.base_day.replace(hour=12, minute=0)
        self.source_slot.actual_start = self.source_slot.plan_start
        self.target_slot.plan_start = self.base_day.replace(hour=12, minute=0)
        self.target_slot.plan_end = self.base_day.replace(hour=14, minute=0)
        operator_task = Task(
            project_id=self.project_b.id,
            name="目标负责人非仪器任务",
            task_type="QCFA_001",
            requires_instrument=False,
            requires_human=True,
            assignee_id=self.operator.id,
            status="scheduled",
            est_duration_hours=1,
        )
        queue_tail = Task(
            project_id=self.project_b.id,
            name="后续仪器任务",
            task_type="FFYZ_001",
            requires_instrument=True,
            requires_human=True,
            assignee_id=self.operator.id,
            status="scheduled",
            est_duration_hours=1,
        )
        self.db.add_all([operator_task, queue_tail])
        self.db.flush()
        self.db.add_all([
            TimeSlot(
                task_id=operator_task.id, instrument_id=None,
                plan_start=self.base_day.replace(hour=14, minute=0),
                plan_end=self.base_day.replace(hour=15, minute=0), status="scheduled", tier="confirmed",
            ),
            TimeSlot(
                task_id=queue_tail.id, instrument_id=self.instrument.id,
                plan_start=self.base_day.replace(hour=15, minute=0),
                plan_end=self.base_day.replace(hour=16, minute=0), status="scheduled", tier="confirmed",
            ),
        ])
        self.db.commit()

        with patch("app.services.task_pause_service.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = switch_time
            pause_and_switch_task(
                self.db, self.source_slot.id, "切换任务", self.operator, self.target_slot.id,
            )
        self.db.commit()

        target_slots = self._task_slots(self.target_task.id)
        operator_slots = self._task_slots(operator_task.id)
        self.assertTrue(operator_slots)
        self.assertLessEqual(target_slots[-1].plan_end, operator_slots[0].plan_start)
        self.assertTrue(all(
            slot.status != "running" or slot.actual_start is not None
            for slot in self._task_slots(self.target_task.id)
        ))


    def test_pause_and_switch_reorders_future_task_after_target_queue(self):
        future_task = Task(
            project_id=self.project_a.id,
            name="后续任务",
            task_type="FFKF_001",
            requires_instrument=True,
            assignee_id=self.operator.id,
            status="scheduled",
            allow_split=False,
        )
        self.db.add(future_task)
        self.db.flush()
        future_slot = TimeSlot(
            task_id=future_task.id,
            instrument_id=self.instrument.id,
            plan_start=self.target_slot.plan_end + timedelta(days=5),
            plan_end=self.target_slot.plan_end + timedelta(days=5, hours=2),
            status="scheduled",
            tier="confirmed",
        )
        original_future_start = future_slot.plan_start
        self.db.add(future_slot)
        self.db.commit()

        pause_and_switch_task(
            self.db, self.source_slot.id, "切换任务", self.operator, self.target_slot.id,
        )

        future_slots = self._task_slots(future_task.id)
        self.assertLessEqual(self.target_slot.plan_end, future_slots[0].plan_start)
        self.assertLess(future_slots[0].plan_start, original_future_start)


    def test_pause_and_switch_allows_task_that_exceeds_project_end_date(self):
        now = datetime.now()
        self.source_task.project.end_date = (now - timedelta(days=1)).replace(
            hour=23, minute=59, second=59, microsecond=0,
        )
        self.db.commit()

        deadline = self.source_task.project.end_date
        result = pause_and_switch_task(
            self.db, self.source_slot.id, "切换任务", self.operator, self.target_slot.id,
        )
        self.db.commit()

        self.assertEqual("ok", result["status"])
        self.assertEqual("paused", self.source_task.status)
        self.assertEqual("running", self.target_task.status)
        self.assertEqual(deadline, self.source_task.project.end_date)
        self.assertGreater(self._future_slots(self.source_task.id)[-1].plan_end, deadline)


    def test_approval_gate_sets_downstream_earliest_start(self):
        expected_approval_at = datetime.now() + timedelta(days=7)
        gate = Task(
            project_id=self.project_a.id,
            name="方案签批",
            task_type="SP_GATE",
            is_external_gate=True,
            gate_status="waiting_approval",
            expected_approval_at=expected_approval_at,
            status="waiting_approval",
        )
        downstream = Task(
            project_id=self.project_a.id,
            name="方法验证",
            task_type="FFYZ_001",
            requires_instrument=True,
            status="scheduled",
        )
        self.db.add_all([gate, downstream])
        self.db.flush()
        self.db.add(TaskDependency(task_id=downstream.id, predecessor_id=gate.id))
        self.db.commit()

        self.assertEqual(expected_approval_at, _approval_ready_time(self.db, downstream))


    def test_completing_replacement_leaves_source_task_paused(self):
        """接替任务做完不替人开工，原任务保持暂停，只在提示里说明。

        暂停切换会按前置关系把接替任务的连续后续任务（方案撰写、撰写报告）一起
        排进队列。接替任务一完成就自动恢复原任务，等于跳过了那些还没开始的后续
        任务，人该干哪个也说不清。
        """
        pause_and_switch_task(
            self.db,
            self.source_slot.id,
            "紧急插单",
            self.operator,
            self.target_slot.id,
        )
        self.db.commit()

        result = complete_task_and_shift(
            self.db,
            self.target_task.id,
            actual_end_time=datetime.now(),
            completed_slot_id=self.target_slot.id,
            release_instrument=True,
        )
        self.db.commit()

        self.assertEqual("ok", result["status"])
        self.assertNotIn("resumed_task_id", result)
        self.assertEqual("paused", self.source_task.status)
        self.assertIn(self.source_task.name, result["message"])
        self.assertIn("仍处于暂停", result["message"])
        self.assertFalse([
            slot for slot in self.source_task.time_slots
            if slot.status == "running" and slot.actual_start is not None
            and slot.actual_end is None
        ])
        self.assertEqual("completed", self.target_task.status)


    def test_candidate_with_paused_predecessor_is_excluded(self):
        dependent_task = Task(
            project_id=self.project_a.id,
            name="方案撰写",
            task_type="QCFA_001",
            requires_instrument=True,
            status="scheduled",
        )
        self.db.add(dependent_task)
        self.db.flush()
        self.db.add(TaskDependency(
            task_id=dependent_task.id,
            predecessor_id=self.source_task.id,
        ))
        self.db.add(TimeSlot(
            task_id=dependent_task.id,
            instrument_id=self.instrument.id,
            plan_start=datetime.now() + timedelta(hours=5),
            plan_end=datetime.now() + timedelta(hours=6),
            status="scheduled",
            tier="confirmed",
        ))
        self.db.commit()

        candidates = list_switch_candidates(self.db, self.source_slot.id)

        self.assertEqual([self.target_task.id], [item["task_id"] for item in candidates])


    def test_switch_candidates_rejects_inconsistent_running_state(self):
        self.source_slot.status = "scheduled"
        self.source_slot.actual_start = None
        self.db.commit()

        with self.assertRaisesRegex(DomainConflictError, "任务与时间槽状态不一致"):
            list_switch_candidates(self.db, self.source_slot.id)


    def test_paused_task_can_start_with_new_execution_segment(self):
        pause_and_switch_task(self.db, self.source_slot.id, "等待样品", self.operator)
        self.db.commit()
        history_times = (self.source_slot.actual_start, self.source_slot.actual_end)
        executed_minutes = self.source_task.executed_minutes
        other_plan = (self.target_slot.plan_start, self.target_slot.plan_end)

        start_task_execution(self.db, self.source_slot.id, self.operator.id)
        self.db.commit()

        self.assertEqual("running", self.source_task.status)
        self.assertEqual(history_times, (self.source_slot.actual_start, self.source_slot.actual_end))
        self.assertEqual("superseded", self.source_slot.lifecycle_status)
        self.assertEqual(executed_minutes, self.source_task.executed_minutes)
        self.assertEqual(other_plan, (self.target_slot.plan_start, self.target_slot.plan_end))
        segments = self.db.query(TaskExecutionSegment).order_by(TaskExecutionSegment.id).all()
        self.assertEqual(2, len(segments))
        self.assertEqual(history_times[1], segments[0].ended_at)
        self.assertIsNone(segments[1].ended_at)
        self.assertNotEqual(self.source_slot.id, segments[1].slot_id)
        current = self.db.get(TimeSlot, segments[1].slot_id)
        self.assertEqual("running", current.status)
        self.assertEqual(max(self.source_slot.plan_start, history_times[1]), current.plan_start)
        self.assertEqual(self.source_slot.plan_end, current.plan_end)


    def test_resume_from_later_slot_clears_future_paused_residue(self):
        now = datetime.now()
        pause_and_switch_task(self.db, self.source_slot.id, "等待样品", self.operator)
        self.source_slot.plan_end = now - timedelta(minutes=1)
        earlier_slot = TimeSlot(
            task_id=self.source_task.id,
            instrument_id=self.instrument.id,
            plan_start=now,
            plan_end=now + timedelta(hours=2),
            status="paused",
            tier="confirmed",
        )
        later_slot = TimeSlot(
            task_id=self.source_task.id,
            instrument_id=self.instrument.id,
            plan_start=now + timedelta(hours=2),
            plan_end=now + timedelta(hours=4),
            status="paused",
            tier="confirmed",
        )
        self.db.add_all([earlier_slot, later_slot])
        self.db.commit()

        start_task_execution(self.db, later_slot.id, self.operator.id)
        self.db.commit()

        self.assertEqual("running", self.source_task.status)
        self.assertEqual("running", earlier_slot.status)
        self.assertEqual("scheduled", later_slot.status)
        self.assertIsNotNone(earlier_slot.actual_start)
        self.assertIsNone(later_slot.actual_start)
