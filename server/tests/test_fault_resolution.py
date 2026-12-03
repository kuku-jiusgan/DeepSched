from datetime import datetime, timedelta
from unittest.mock import patch

from app.models import Instrument, InstrumentFault, Project, Task, TaskExecutionSegment, TimeSlot
from app.services.instrument_fault_service import resolve_fault
from tests.fault_schedule_test_support import FaultScheduleTestCase, working_options


class FaultResolutionTest(FaultScheduleTestCase):
    def test_resolve_fault_resumes_interrupted_task_and_replans_it(self):
        # 维修比预计提前完成，走的是"资源提前释放"那条重排。
        reported_at = datetime.now() - timedelta(hours=2)
        project = Project(name="维修完成项目", code="FAULT-RESUME")
        instrument = Instrument(code="ZBYY-002-0003", name="故障仪器", status="fault")
        interrupted = Task(
            project=project,
            name="方法开发",
            task_type="test",
            status="paused",
            requires_instrument=True,
            est_duration_hours=4,
            executed_minutes=120,
        )
        waiting_for_sample = Task(
            project=project,
            name="方法验证",
            task_type="test",
            status="paused",
            requires_instrument=True,
        )
        self.db.add_all([project, instrument, interrupted, waiting_for_sample])
        self.db.flush()
        fault = InstrumentFault(
            instrument_id=instrument.id,
            description="信号不稳定",
            reported_at=reported_at,
            estimated_resolved_at=datetime.now() + timedelta(days=1),
            status="open",
        )
        self.db.add(fault)
        self.db.flush()
        worked_slot = TimeSlot(
            task_id=interrupted.id,
            instrument_id=instrument.id,
            plan_start=reported_at - timedelta(hours=2),
            plan_end=reported_at,
            actual_start=reported_at - timedelta(hours=2),
            actual_end=reported_at,
            status="completed",
        )
        remaining_slot = TimeSlot(
            task_id=interrupted.id,
            instrument_id=instrument.id,
            plan_start=datetime.now() + timedelta(days=1),
            plan_end=datetime.now() + timedelta(days=1, hours=2),
            status="scheduled",
        )
        self.db.add_all([worked_slot, remaining_slot])
        self.db.flush()
        self.db.add_all([
            TaskExecutionSegment(
                task_id=interrupted.id,
                slot_id=worked_slot.id,
                instrument_id=instrument.id,
                started_at=reported_at - timedelta(hours=2),
                ended_at=reported_at,
                end_reason="instrument_fault",
                pause_reason="仪器【ZBYY-002-0003 故障仪器】故障",
            ),
            TaskExecutionSegment(
                task_id=waiting_for_sample.id,
                slot_id=worked_slot.id,
                instrument_id=instrument.id,
                started_at=reported_at - timedelta(days=1),
                ended_at=reported_at - timedelta(days=1) + timedelta(hours=1),
                end_reason="paused",
                pause_reason="等待客户寄样",
            ),
        ])
        self.db.commit()

        with patch(
            "app.services.instrument_fault_service.replan_released_resource_queue",
            return_value={"status": "ok"},
        ) as replan:
            resolve_fault(self.db, instrument.id, fault.id)

        self.db.refresh(interrupted)
        self.db.refresh(waiting_for_sample)
        # 仪器修好了，这次故障暂停的任务自动接着干；等样品那个不属于这次故障，不动。
        self.assertEqual("running", interrupted.status)
        self.assertEqual("paused", waiting_for_sample.status)
        self.assertTrue(
            any(
                segment.ended_at is None
                for segment in interrupted.execution_segments
            )
        )
        # 剩余工时也要跟着按真实维修完成时间前移。
        self.assertEqual(
            {interrupted.id}, replan.call_args.kwargs["extra_task_ids"],
        )

    def test_resolve_fault_shifts_slots_when_actual_resolution_is_late(self):
        project = Project(name="延期维修项目", code="FAULT-LATE")
        instrument = Instrument(code="ZBYY-002-0001", name="故障仪器", status="fault")
        task = Task(
            project=project,
            name="方法开发",
            task_type="test",
            status="scheduled",
            est_duration_hours=2,
            requires_instrument=True,
        )
        self.db.add_all([project, instrument, task])
        self.db.flush()
        fault = InstrumentFault(
            instrument_id=instrument.id,
            reported_at=datetime(2026, 8, 10, 9, 30),
            estimated_resolved_at=datetime(2026, 8, 12, 9, 30),
            status="open",
        )
        self.db.add_all([
            fault,
            TimeSlot(
                task_id=task.id,
                instrument_id=instrument.id,
                plan_start=datetime(2026, 8, 12, 10, 0),
                plan_end=datetime(2026, 8, 12, 12, 0),
                status="scheduled",
            ),
        ])
        self.db.commit()
        actual_resolved_at = datetime(2026, 8, 12, 15, 30)

        with patch(
            "app.services.instrument_fault_service.datetime",
        ) as mocked_datetime, patch(
            "app.services.instrument_fault_schedule_service._load_working_options",
            side_effect=working_options,
        ), patch(
            "app.services.instrument_fault_notification_service.push_by_rule",
            return_value=0,
        ), patch(
            "app.services.instrument_fault_schedule_service.notify_rescheduled_tasks_delayed",
        ):
            mocked_datetime.now.return_value = actual_resolved_at
            resolved = resolve_fault(self.db, instrument.id, fault.id)

        shifted = self._only_slot(task.id)
        self.assertEqual(actual_resolved_at, resolved.resolved_at)
        self.assertGreaterEqual(shifted.plan_start, actual_resolved_at)
        self.assertEqual("resolved", resolved.status)
