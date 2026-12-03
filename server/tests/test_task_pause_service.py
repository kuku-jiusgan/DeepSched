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


class TaskPauseServiceTest(TaskPauseTestCase):
    def test_pause_releases_instrument_without_completing_task(self):
        result = pause_and_switch_task(
            self.db, self.source_slot.id, "等待样品", self.operator,
        )
        self.db.commit()

        self.assertEqual("ok", result["status"])
        self.assertEqual("paused", self.source_task.status)
        self.assertEqual("paused", self.source_slot.status)
        self.assertIsNotNone(self.source_slot.actual_end)
        segment = self.db.query(TaskExecutionSegment).one()
        self.assertEqual("paused", segment.end_reason)
        self.assertEqual("等待样品", segment.pause_reason)


    def test_pause_ignores_superseded_running_slot(self):
        stale = TimeSlot(
            task_id=self.source_task.id,
            instrument_id=self.instrument.id,
            plan_start=self.source_slot.plan_start,
            plan_end=self.source_slot.plan_end,
            status="running",
            lifecycle_status="superseded",
            actual_start=datetime.now() - timedelta(minutes=5),
        )
        self.db.add(stale)
        self.db.commit()

        pause_and_switch_task(self.db, self.source_slot.id, "等待样品", self.operator)

        self.assertEqual("paused", self.source_task.status)
        self.assertEqual("paused", self.source_slot.status)


    def test_pause_and_switch_ignores_superseded_open_occupancy(self):
        stale = TimeSlot(
            task_id=self.source_task.id,
            instrument_id=self.instrument.id,
            plan_start=self.source_slot.plan_start,
            plan_end=self.source_slot.plan_end,
            status="running",
            lifecycle_status="superseded",
            actual_start=datetime.now() - timedelta(minutes=5),
        )
        self.db.add(stale)
        self.db.commit()

        pause_and_switch_task(
            self.db, self.source_slot.id, "紧急切换", self.operator, self.target_slot.id,
        )

        self.assertEqual("paused", self.source_task.status)
        self.assertEqual("running", self.target_task.status)


    def test_pause_records_progress_and_reorder_uses_remaining_ledger(self):
        self.source_task.est_duration_hours = 35
        self.source_task.executed_minutes = 120
        self.source_slot.plan_start = datetime.now() - timedelta(minutes=1)
        self.source_slot.plan_end = datetime.now() + timedelta(minutes=1)
        self.db.commit()

        pause_and_switch_task(
            self.db, self.source_slot.id, "等待样品", self.operator, self.target_slot.id,
        )
        self.db.commit()

        self.assertEqual(120, self.source_task.executed_minutes)
        source_minutes = self._total_minutes(self._future_slots(self.source_task.id))
        self.assertEqual(35 * 60 - 120, source_minutes)


    def test_pause_reorder_keeps_delay_added_workload(self):
        self.source_task.est_duration_hours = 1
        self.source_task.additional_planned_minutes = 44 * 60
        self.source_task.executed_minutes = 60
        self.source_slot.plan_start = datetime.now() - timedelta(minutes=1)
        self.source_slot.plan_end = datetime.now() + timedelta(minutes=1)
        self.db.commit()

        pause_and_switch_task(
            self.db, self.source_slot.id, "等待样品", self.operator, self.target_slot.id,
        )
        self.db.commit()

        source_minutes = self._total_minutes(self._future_slots(self.source_task.id))
        self.assertEqual(44 * 60, source_minutes)


    def test_pause_marks_continuous_running_slots_as_paused(self):
        followup_slot = TimeSlot(
            task_id=self.source_task.id,
            instrument_id=self.instrument.id,
            plan_start=self.source_slot.plan_end,
            plan_end=self.source_slot.plan_end + timedelta(hours=3),
            status="running",
            tier="confirmed",
        )
        self.db.add(followup_slot)
        self.db.commit()

        pause_and_switch_task(self.db, self.source_slot.id, "等待样品", self.operator)
        self.db.commit()

        self.assertEqual("paused", self.source_slot.status)
        self.assertEqual("paused", followup_slot.status)
        self.assertIsNotNone(self.source_slot.actual_end)
        self.assertIsNone(followup_slot.actual_end)


    def test_pause_marks_future_running_slots_on_other_instruments_as_paused(self):
        other_instrument = Instrument(code="LCMS-02", name="液质联用仪2")
        self.db.add(other_instrument)
        self.db.flush()
        followup_slot = TimeSlot(
            task_id=self.source_task.id,
            instrument_id=other_instrument.id,
            plan_start=self.source_slot.plan_end,
            plan_end=self.source_slot.plan_end + timedelta(hours=3),
            status="running",
            tier="confirmed",
        )
        self.db.add(followup_slot)
        self.db.commit()

        pause_and_switch_task(self.db, self.source_slot.id, "等待样品", self.operator)
        self.db.commit()

        self.assertEqual("paused", self.source_task.status)
        self.assertEqual("paused", self.source_slot.status)
        self.assertEqual("paused", followup_slot.status)


    def test_pause_and_switch_starts_selected_candidate(self):
        self._freeze_now(self.base_day.replace(hour=10))
        original_target_start = self.target_slot.plan_start
        pause_and_switch_task(
            self.db,
            self.source_slot.id,
            "紧急插单",
            self.operator,
            self.target_slot.id,
        )
        self.db.commit()

        self.assertEqual("paused", self.source_task.status)
        self.assertEqual("running", self.target_task.status)
        running_slot = next(
            slot for slot in self.target_task.time_slots
            if slot.lifecycle_status == "active" and slot.status == "running"
        )
        self.assertIsNotNone(running_slot.actual_start)
        self.assertIsNone(running_slot.actual_end)
        self.assertLess(running_slot.plan_start, original_target_start)
        self.assertLess(
            abs(running_slot.actual_start - running_slot.plan_start),
            timedelta(minutes=30),
        )
        self.assertEqual("superseded", self.target_slot.lifecycle_status)
        self.assertIsNone(self.target_slot.actual_start)
        target_segment = self.db.query(TaskExecutionSegment).filter(
            TaskExecutionSegment.task_id == self.target_task.id,
            TaskExecutionSegment.ended_at.is_(None),
        ).one()
        self.assertEqual(running_slot.id, target_segment.slot_id)
        self.assertEqual(2, self.db.query(TaskExecutionSegment).count())


    def test_pause_and_switch_moves_the_whole_target_before_source_remainder(self):
        # 断言依赖"源任务已跑一段、只剩剩余部分"，必须冻结当前时刻。
        self._freeze_now(self.base_day.replace(hour=10))
        target_followup = TimeSlot(
            task_id=self.target_task.id,
            instrument_id=self.instrument.id,
            plan_start=self.target_slot.plan_end,
            plan_end=self.target_slot.plan_end + timedelta(hours=2),
            status="scheduled",
            tier="confirmed",
        )
        source_followup = TimeSlot(
            task_id=self.source_task.id,
            instrument_id=self.instrument.id,
            plan_start=self.target_slot.plan_end + timedelta(hours=2),
            plan_end=self.target_slot.plan_end + timedelta(hours=4),
            status="running",
            tier="confirmed",
        )
        self.db.add_all([target_followup, source_followup])
        self.db.commit()

        pause_and_switch_task(
            self.db,
            self.source_slot.id,
            "切换任务",
            self.operator,
            self.target_slot.id,
        )
        self.db.commit()

        target_slots = self._task_slots(self.target_task.id)
        source_slots = self._future_slots(self.source_task.id)
        self.assertEqual(300, self._total_minutes(target_slots))
        self.assertEqual(240, self._total_minutes(source_slots))
        self.assertLessEqual(target_slots[-1].plan_end, source_slots[0].plan_start)
        self.assertEqual("running", target_slots[0].status)
        self.assertTrue(all(slot.status == "scheduled" for slot in target_slots[1:]))
        self.assertTrue(all(slot.status == "paused" for slot in source_slots))


    def test_pause_and_switch_resumes_source_before_target_followup(self):
        switch_time = self.base_day.replace(hour=10, minute=0)
        self.source_task.est_duration_hours = 4
        self.source_task.assignee_id = self.operator.id
        self.target_task.est_duration_hours = 3
        self.target_task.assignee_id = self.operator.id
        self.source_slot.plan_start = self.base_day.replace(hour=8, minute=30)
        self.source_slot.plan_end = self.base_day.replace(hour=11, minute=30)
        self.source_slot.actual_start = self.source_slot.plan_start
        self.target_slot.plan_start = self.source_slot.plan_end
        self.target_slot.plan_end = self.base_day.replace(hour=14, minute=30)
        # 连续后续依赖要求两个任务同属一个顶级任务分组（is_valid_continuous_successor）。
        # 早先这里直接 new 一个 TaskDependency，绕过了 create_continuous_successor 的
        # 校验，造出一条系统判定为无效的依赖——暂停切换会把它过滤掉并打
        # pause_switch_invalid_continuous_successor 警告，后续任务根本没进排序集合，
        # 断言的顺序约束自然无从谈起。这里补上分组，并改用工厂函数构造。
        group_task = Task(
            project_id=self.project_b.id,
            name="标准计划B",
            task_type="manual",
            status="scheduled",
            plan_order=1,
        )
        self.db.add(group_task)
        self.db.flush()
        self.target_task.parent_id = group_task.id
        followup_task = Task(
            project_id=self.project_b.id,
            parent_id=group_task.id,
            name="方案撰写",
            task_type="QCFA_001",
            requires_human=True,
            assignee_id=self.operator.id,
            status="scheduled",
            est_duration_hours=1,
            plan_order=2,
        )
        self.db.add(followup_task)
        self.db.flush()
        self.db.add(create_continuous_successor(self.target_task, followup_task))
        self.db.add(TimeSlot(
            task_id=followup_task.id,
            instrument_id=None,
            plan_start=self.target_slot.plan_end,
            plan_end=self.target_slot.plan_end + timedelta(hours=1),
            status="scheduled",
            tier="confirmed",
        ))
        self.db.commit()

        with patch("app.services.task_pause_service.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = switch_time
            pause_and_switch_task(
                self.db, self.source_slot.id, "优先处理目标项目", self.operator, self.target_slot.id,
            )
        self.db.commit()

        target_slots = self._task_slots(self.target_task.id)
        followup_slots = self._task_slots(followup_task.id)
        source_slots = self._future_slots(self.source_task.id)
        self.assertLessEqual(target_slots[-1].plan_end, source_slots[0].plan_start)
        self.assertLessEqual(target_slots[-1].plan_end, followup_slots[0].plan_start)
        self.assertLessEqual(followup_slots[-1].plan_end, source_slots[0].plan_start)


    def test_pause_and_switch_does_not_create_weekend_ranges(self):
        friday = datetime(2026, 8, 7, 19, 30)
        self.source_slot.plan_start = friday - timedelta(hours=1)
        self.source_slot.plan_end = friday + timedelta(hours=2)
        self.source_slot.actual_start = friday - timedelta(minutes=30)
        self.target_slot.plan_start = datetime(2026, 8, 10, 8, 30)
        self.target_slot.plan_end = datetime(2026, 8, 10, 12, 30)
        self.db.commit()

        from app.services.task_pause_service import _insert_target_into_source_schedule

        _insert_target_into_source_schedule(
            self.db,
            self.source_slot,
            self.target_slot,
            friday,
        )
        self.db.flush()

        future_slots = self._future_slots(self.target_task.id) + self._future_slots(self.source_task.id)
        self.assertTrue(future_slots)
        self.assertTrue(all(slot.plan_start.weekday() < 5 for slot in future_slots))
        self.assertTrue(all(slot.plan_end.weekday() < 5 for slot in future_slots))


    def test_pause_and_switch_shifts_all_slots_of_intermediate_tasks(self):
        # 断言依赖"源任务已跑一段、只剩剩余部分"，必须冻结当前时刻。
        self._freeze_now(self.base_day.replace(hour=10))
        now = _next_working_day().replace(hour=10)
        self.source_task.assignee_id = self.operator.id
        self.source_task.requires_human = True
        self.target_slot.plan_start = now + timedelta(hours=5)
        self.target_slot.plan_end = now + timedelta(hours=8)
        intermediate_task = Task(
            project_id=self.project_a.id,
            name="中间任务",
            task_type="FFKF_001",
            requires_human=True,
            requires_instrument=False,
            assignee_id=self.operator.id,
            status="scheduled",
        )
        self.db.add(intermediate_task)
        self.db.flush()
        self.db.add_all([
            TimeSlot(
                task_id=intermediate_task.id,
                instrument_id=None,
                plan_start=now + timedelta(hours=3),
                plan_end=now + timedelta(hours=4),
                status="scheduled",
                tier="confirmed",
            ),
            TimeSlot(
                task_id=intermediate_task.id,
                instrument_id=None,
                plan_start=now + timedelta(hours=8),
                plan_end=now + timedelta(hours=9),
                status="scheduled",
                tier="confirmed",
            ),
        ])
        self.db.commit()

        pause_and_switch_task(
            self.db,
            self.source_slot.id,
            "切换任务",
            self.operator,
            self.target_slot.id,
        )
        self.db.commit()

        target_slots = self._task_slots(self.target_task.id)
        source_slots = self._future_slots(self.source_task.id)
        intermediate_slots = self._task_slots(intermediate_task.id)
        self.assertEqual(120, self._total_minutes(intermediate_slots))
        self.assertLessEqual(target_slots[-1].plan_end, source_slots[0].plan_start)
        # 中间任务不占仪器、也没有任何前置关系，重排后完全可以挪到源任务之前：
        # 队列锁只管同一台仪器上的排队，不再把不相干的人工任务钉在原位。这里要
        # 保住的是它的时间槽一个不少地被重排，且不和同一个负责人的源任务撞车。
        for slot in intermediate_slots:
            for busy in source_slots:
                self.assertFalse(
                    slot.plan_start < busy.plan_end and busy.plan_start < slot.plan_end,
                    f"中间任务 {slot.plan_start}~{slot.plan_end} 与源任务 "
                    f"{busy.plan_start}~{busy.plan_end} 重叠",
                )
