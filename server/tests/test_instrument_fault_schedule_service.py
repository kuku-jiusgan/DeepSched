from datetime import datetime, timedelta
from unittest.mock import patch

from app.models import AuditLog, Instrument, InstrumentFault, Project, Task, TaskDependency, TaskExecutionSegment, TimeSlot, User
from app.services.instrument_fault_service import list_open_faults
from app.services.instrument_fault_schedule_service import (
    _fault_replan_fallback_reasons,
    evaluate_fault_impact,
    shift_faulted_instrument_slots,
)
from tests.fault_schedule_test_support import FaultScheduleTestCase, working_options


class InstrumentFaultScheduleServiceTest(FaultScheduleTestCase):
    def test_fault_shifts_pending_slots_on_faulted_instrument(self):
        project = Project(
            name="故障顺延项目",
            code="FAULT-PENDING",
            end_date=datetime(2026, 8, 31, 23, 59, 59),
        )
        instrument = Instrument(code="ZBYY-002-0001", name="三重四极液质联用仪")
        task = Task(
            project=project,
            name="方法开发",
            task_type="test",
            status="paused",
            requires_instrument=True,
            est_duration_hours=23,
        )
        self.db.add_all([project, instrument, task])
        self.db.flush()
        self.db.add_all([
            TimeSlot(
                task_id=task.id,
                instrument_id=instrument.id,
                plan_start=datetime(2026, 8, 10, 8, 30),
                plan_end=datetime(2026, 8, 10, 20, 0),
                status="pending",
                tier="confirmed",
            ),
            TimeSlot(
                task_id=task.id,
                instrument_id=instrument.id,
                plan_start=datetime(2026, 8, 11, 8, 30),
                plan_end=datetime(2026, 8, 11, 20, 0),
                status="pending",
                tier="confirmed",
            ),
        ])
        self.db.commit()

        impact = self._shift(instrument, datetime(2026, 8, 10, 9, 32), datetime(2026, 8, 12, 9, 32))

        shifted_slots = self.db.query(TimeSlot).filter(
            TimeSlot.task_id == task.id,
            TimeSlot.lifecycle_status == "active",
        ).order_by(TimeSlot.plan_start).all()
        self.assertEqual(1, len(shifted_slots))
        self.assertEqual(datetime(2026, 8, 12, 10, 0), shifted_slots[0].plan_start)
        self.assertEqual("pending", shifted_slots[0].status)
        self.assertEqual(2, impact["shifted_slots"])
        self.assertEqual(1, impact["affected_tasks"])
        self.assertEqual(0, impact["risk_tasks"])

    def test_fault_uses_cp_sat_for_rebuildable_scheduled_slots(self):
        assignee = User(username="solver", display_name="求解员", role="技术员", is_active=True)
        reported_at = datetime(2026, 8, 10, 8, 45)
        estimated_resolved_at = datetime(2026, 8, 11, 8, 45)
        project = Project(
            name="求解器故障项目", code="FAULT-SOLVER", estimated_hours=2,
            start_date=datetime(2026, 8, 10, 8, 30),
            end_date=datetime(2026, 8, 20, 18, 0),
        )
        instrument = Instrument(
            code="ZBYY-002-0009", name="故障仪器",
            availability_status="available", status="fault",
        )
        task = Task(
            project=project, name="待重排任务", task_type="test", status="scheduled",
            est_duration_hours=2,
            requires_instrument=True, requires_human=True, assignee=assignee,
        )
        self.db.add_all([assignee, project, instrument, task])
        self.db.flush()
        self.db.add(TimeSlot(
            task_id=task.id, instrument_id=instrument.id,
            plan_start=datetime(2026, 8, 10, 8, 30),
            plan_end=datetime(2026, 8, 10, 10, 30), status="scheduled",
        ))
        self.db.add(InstrumentFault(
            instrument_id=instrument.id, reported_at=reported_at,
            estimated_resolved_at=estimated_resolved_at, status="open",
        ))
        self.db.commit()

        with patch(
            "app.services.planning_problem.time_horizon",
            return_value=(reported_at, reported_at + timedelta(days=30), 30 * 24 * 2),
        ), patch(
            "app.services.instrument_fault_notification_service.push_by_rule", return_value=0,
        ), patch(
            "app.services.instrument_fault_schedule_service.notify_rescheduled_tasks_delayed",
        ):
            impact = shift_faulted_instrument_slots(
                self.db, instrument, reported_at, estimated_resolved_at,
            )

        self.assertEqual(1, impact["shifted_slots"])
        old_slot = self.db.query(TimeSlot).filter(
            TimeSlot.task_id == task.id,
            TimeSlot.lifecycle_status == "superseded",
        ).one()
        active_slot = self._only_slot(task.id)
        self.assertLess(old_slot.plan_start, reported_at)
        self.assertGreaterEqual(active_slot.plan_start, estimated_resolved_at)

    def test_fault_includes_unslotted_pending_successor_in_cp_sat_closure(self):
        assignee = User(username="closure", display_name="闭包技术员", role="技术员", is_active=True)
        project = Project(name="故障闭包项目", code="FAULT-CLOSURE")
        instrument = Instrument(code="ZBYY-002-0010", name="故障闭包仪器")
        root_task = Task(
            project=project, name="仪器任务", task_type="test", status="scheduled",
            est_duration_hours=2,
            requires_instrument=True, requires_human=True, assignee=assignee,
        )
        successor = Task(
            project=project, name="未排后继任务", task_type="test", status="pending",
            est_duration_hours=1,
            requires_human=True, assignee=assignee,
        )
        self.db.add_all([assignee, project, instrument, root_task, successor])
        self.db.flush()
        self.db.add_all([
            TaskDependency(task_id=successor.id, predecessor_id=root_task.id),
            TimeSlot(
                task_id=root_task.id, instrument_id=instrument.id,
                plan_start=datetime(2026, 8, 10, 8, 30),
                plan_end=datetime(2026, 8, 10, 10, 30), status="scheduled",
            ),
        ])
        self.db.commit()

        with patch(
            "app.services.instrument_fault_schedule_service.replan_resource_closure",
            return_value={"status": "ok", "schedule_run_id": "closure-test"},
        ) as replan, patch(
            "app.services.instrument_fault_schedule_service.build_fault_impact_details",
            return_value=[],
        ), patch(
            "app.services.instrument_fault_schedule_service.ensure_fault_replan_complete",
        ), patch(
            "app.services.instrument_fault_notification_service.push_by_rule", return_value=0,
        ), patch(
            "app.services.instrument_fault_schedule_service.notify_rescheduled_tasks_delayed",
        ):
            shift_faulted_instrument_slots(
                self.db, instrument, datetime(2026, 8, 10, 8, 45), datetime(2026, 8, 11, 8, 45),
            )

        self.assertEqual({root_task.id, successor.id}, replan.call_args.kwargs["seed_task_ids"])

    def test_fault_keeps_blocked_task_out_of_cp_sat_replan(self):
        project = Project(name="阻塞故障项目", code="FAULT-BLOCKED")
        instrument = Instrument(code="ZBYY-002-0012", name="阻塞故障仪器")
        task = Task(
            project=project, name="阻塞任务", task_type="test", status="blocked",
            est_duration_hours=2,
            requires_instrument=True, requires_human=False,
        )
        self.db.add_all([project, instrument, task])
        self.db.flush()
        self.db.add(TimeSlot(
            task_id=task.id, instrument_id=instrument.id,
            plan_start=datetime(2026, 8, 10, 8, 30),
            plan_end=datetime(2026, 8, 10, 10, 30), status="scheduled",
        ))
        self.db.commit()

        with patch(
            "app.services.instrument_fault_schedule_service.replan_resource_closure",
        ) as replan, patch(
            "app.services.instrument_fault_schedule_service._load_working_options",
            side_effect=working_options,
        ), patch(
            "app.services.instrument_fault_notification_service.push_by_rule", return_value=0,
        ), patch(
            "app.services.instrument_fault_schedule_service.notify_rescheduled_tasks_delayed",
        ):
            shift_faulted_instrument_slots(
                self.db, instrument, datetime(2026, 8, 10, 8, 45), datetime(2026, 8, 11, 8, 45),
            )

        self.assertFalse(replan.called)
        self.db.refresh(task)
        self.assertEqual("blocked", task.status)

    def test_fault_fallback_reasons_identify_execution_and_metadata(self):
        project = Project(name="故障回退诊断项目", code="FAULT-DIAGNOSTIC")
        instrument = Instrument(code="ZBYY-002-0013", name="回退诊断仪器")
        task = Task(
            project=project, name="回退诊断任务", task_type="test",
            status="paused", requires_instrument=True, requires_human=True,
        )
        self.db.add_all([project, instrument, task])
        self.db.flush()
        slot = TimeSlot(
            task_id=task.id, instrument_id=instrument.id,
            plan_start=datetime(2026, 8, 10, 8, 30),
            plan_end=datetime(2026, 8, 10, 10, 30), status="paused",
            actual_start=datetime(2026, 8, 10, 8, 30),
        )
        self.db.add(slot)
        self.db.flush()

        reasons = _fault_replan_fallback_reasons(self.db, {task.id}, [slot])

        self.assertEqual(
            [
                "actual_execution_slot",
                "missing_assignee",
                "non_rebuildable_task_status",
                "non_scheduled_slot",
            ],
            reasons,
        )

    def test_fault_preview_uses_same_resource_closure_as_replan(self):
        assignee = User(username="preview", display_name="预览技术员", role="技术员", is_active=True)
        project = Project(name="故障预览项目", code="FAULT-PREVIEW")
        instrument = Instrument(code="ZBYY-002-0011", name="故障预览仪器")
        root_task = Task(
            project=project, name="故障根任务", task_type="test", status="scheduled",
            requires_instrument=True, requires_human=True, assignee=assignee,
        )
        same_owner_task = Task(
            project=project, name="同负责人任务", task_type="test", status="scheduled",
            requires_human=True, assignee=assignee,
        )
        self.db.add_all([assignee, project, instrument, root_task, same_owner_task])
        self.db.flush()
        self.db.add_all([
            TimeSlot(
                task_id=root_task.id, instrument_id=instrument.id,
                plan_start=datetime(2026, 8, 10, 8, 30),
                plan_end=datetime(2026, 8, 10, 10, 30), status="scheduled",
            ),
            TimeSlot(
                task_id=same_owner_task.id,
                plan_start=datetime(2026, 8, 10, 10, 30),
                plan_end=datetime(2026, 8, 10, 11, 30), status="scheduled",
            ),
        ])
        self.db.commit()

        impact = evaluate_fault_impact(
            self.db, instrument, datetime(2026, 8, 10, 8, 45), datetime(2026, 8, 11, 8, 45),
        )

        self.assertEqual({root_task.id, same_owner_task.id}, {
            detail["task_id"] for detail in impact["affected_task_details"]
        })

    def test_fault_cascades_to_dependencies_but_not_manual_same_owner_task(self):
        assignee = User(
            username="analyst",
            display_name="分析员",
            role="技术员",
            is_active=True,
        )
        project = Project(
            name="级联顺延项目",
            code="FAULT-CASCADE",
            end_date=datetime(2026, 8, 31, 23, 59, 59),
        )
        faulted_instrument = Instrument(code="ZBYY-002-0001", name="故障仪器")
        other_instrument = Instrument(code="ZBYY-002-0002", name="关联仪器")
        root_task = Task(
            project=project,
            name="故障仪器任务",
            est_duration_hours=1,
            task_type="test",
            status="scheduled",
            requires_instrument=True,
            requires_human=True,
            assignee=assignee,
        )
        dependency_task = Task(
            project=project,
            name="后继依赖任务",
            est_duration_hours=1,
            task_type="test",
            status="scheduled",
            requires_instrument=True,
        )
        same_owner_task = Task(
            project=project,
            name="同负责人方案撰写",
            est_duration_hours=1,
            task_type="test",
            status="scheduled",
            requires_instrument=False,
            requires_human=True,
            assignee=assignee,
        )
        self.db.add_all([
            assignee,
            project,
            faulted_instrument,
            other_instrument,
            root_task,
            dependency_task,
            same_owner_task,
        ])
        self.db.flush()
        self.db.add(TaskDependency(task_id=dependency_task.id, predecessor_id=root_task.id))
        self.db.add_all([
            TimeSlot(
                task_id=root_task.id,
                instrument_id=faulted_instrument.id,
                plan_start=datetime(2026, 8, 10, 8, 30),
                plan_end=datetime(2026, 8, 10, 9, 30),
                status="scheduled",
            ),
            TimeSlot(
                task_id=same_owner_task.id,
                instrument_id=None,
                plan_start=datetime(2026, 8, 12, 9, 0),
                plan_end=datetime(2026, 8, 12, 10, 0),
                status="scheduled",
            ),
            TimeSlot(
                task_id=dependency_task.id,
                instrument_id=other_instrument.id,
                plan_start=datetime(2026, 8, 10, 12, 0),
                plan_end=datetime(2026, 8, 10, 13, 0),
                status="scheduled",
            ),
        ])
        self.db.commit()

        impact = self._shift(faulted_instrument, datetime(2026, 8, 10, 8, 45), datetime(2026, 8, 12, 8, 45))

        root_slot = self._only_slot(root_task.id)
        same_owner_slot = self._only_slot(same_owner_task.id)
        dependency_slot = self._only_slot(dependency_task.id)
        self.assertGreaterEqual(root_slot.plan_start, datetime(2026, 8, 12, 8, 45))
        self.assertGreaterEqual(same_owner_slot.plan_start, root_slot.plan_end)
        self.assertGreaterEqual(dependency_slot.plan_start, root_slot.plan_end)
        self.assertEqual(3, impact["affected_tasks"])

    def test_fault_allows_shift_past_project_end_and_marks_risk(self):
        project = Project(
            name="截止项目",
            code="FAULT-RISK",
            end_date=datetime(2026, 8, 12, 9, 0),
        )
        instrument = Instrument(code="ZBYY-002-0001", name="故障仪器")
        task = Task(
            project=project,
            name="超期任务",
            est_duration_hours=2,
            task_type="test",
            status="scheduled",
            requires_instrument=True,
        )
        self.db.add_all([project, instrument, task])
        self.db.flush()
        self.db.add(TimeSlot(
            task_id=task.id,
            instrument_id=instrument.id,
            plan_start=datetime(2026, 8, 10, 8, 30),
            plan_end=datetime(2026, 8, 10, 10, 30),
            status="scheduled",
        ))
        self.db.commit()

        impact = self._shift(instrument, datetime(2026, 8, 10, 8, 45), datetime(2026, 8, 12, 8, 45))

        shifted = self._only_slot(task.id)
        self.assertGreater(shifted.plan_end, project.end_date)
        self.assertEqual(1, impact["risk_tasks"])
        self.assertFalse(impact["affected_task_details"][0]["can_shift"])
        self.assertIn("超期风险", impact["affected_task_details"][0]["reason"])

    def test_fault_pauses_running_task_between_slots(self):
        project = Project(name="运行中故障项目", code="FAULT-RUNNING")
        instrument = Instrument(code="ZBYY-002-0001", name="故障仪器")
        task = Task(
            project=project,
            name="方法开发",
            task_type="test",
            status="running",
            requires_instrument=True,
            est_duration_hours=12,
        )
        self.db.add_all([project, instrument, task])
        self.db.flush()
        executed_slot = TimeSlot(
            task_id=task.id,
            instrument_id=instrument.id,
            plan_start=datetime(2026, 8, 12, 8, 30),
            plan_end=datetime(2026, 8, 12, 12, 0),
            actual_start=datetime(2026, 8, 12, 8, 30),
            actual_end=datetime(2026, 8, 12, 12, 0),
            status="completed",
        )
        future_slot = TimeSlot(
            task_id=task.id,
            instrument_id=instrument.id,
            plan_start=datetime(2026, 8, 13, 8, 30),
            plan_end=datetime(2026, 8, 13, 10, 30),
            status="scheduled",
        )
        self.db.add_all([executed_slot, future_slot])
        self.db.flush()
        self.db.add(TaskExecutionSegment(
            task_id=task.id,
            slot_id=executed_slot.id,
            instrument_id=instrument.id,
            started_at=datetime(2026, 8, 12, 8, 30),
        ))
        self.db.commit()

        self._shift(instrument, datetime(2026, 8, 13, 8, 0), datetime(2026, 8, 14, 8, 0))

        self.db.refresh(task)
        segment = self.db.query(TaskExecutionSegment).filter(
            TaskExecutionSegment.task_id == task.id,
        ).one()
        self.assertEqual("paused", task.status)
        self.assertEqual(datetime(2026, 8, 13, 8, 0), segment.ended_at)
        self.assertEqual("instrument_fault", segment.end_reason)
        self.assertGreater(task.executed_minutes, 0)
        shifted = self.db.query(TimeSlot).filter(
            TimeSlot.task_id == task.id,
            TimeSlot.lifecycle_status == "active",
            TimeSlot.actual_start.is_(None),
        ).all()
        self.assertEqual(1, len(shifted))
        self.assertGreaterEqual(shifted[0].plan_start, datetime(2026, 8, 14, 8, 0))

    def test_fault_pauses_and_keeps_unworked_remainder_of_running_slot(self):
        project = Project(name="故障打断项目", code="FAULT-CUT")
        instrument = Instrument(code="ZBYY-002-0002", name="故障仪器")
        task = Task(
            project=project,
            name="方法开发",
            task_type="test",
            status="running",
            requires_instrument=True,
            est_duration_hours=8,
        )
        self.db.add_all([project, instrument, task])
        self.db.flush()
        running_slot = TimeSlot(
            task_id=task.id,
            instrument_id=instrument.id,
            plan_start=datetime(2026, 8, 12, 8, 30),
            plan_end=datetime(2026, 8, 12, 16, 30),
            actual_start=datetime(2026, 8, 12, 8, 30),
            status="running",
        )
        self.db.add(running_slot)
        self.db.flush()
        self.db.add(TaskExecutionSegment(
            task_id=task.id,
            slot_id=running_slot.id,
            instrument_id=instrument.id,
            started_at=datetime(2026, 8, 12, 8, 30),
        ))
        self.db.commit()

        self._shift(instrument, datetime(2026, 8, 12, 10, 10), datetime(2026, 8, 13, 9, 0))

        self.db.refresh(task)
        self.db.refresh(running_slot)
        self.assertEqual("paused", task.status)
        self.assertEqual(datetime(2026, 8, 12, 10, 10), running_slot.actual_end)
        self.assertEqual(datetime(2026, 8, 12, 10, 30), running_slot.plan_end)
        self.assertEqual("completed", running_slot.status)
        remainder = self.db.query(TimeSlot).filter(
            TimeSlot.task_id == task.id,
            TimeSlot.lifecycle_status == "active",
            TimeSlot.actual_start.is_(None),
        ).all()
        self.assertEqual(1, len(remainder))
        self.assertEqual(
            timedelta(hours=6, minutes=20),
            remainder[0].plan_end - remainder[0].plan_start,
        )
        self.assertGreaterEqual(remainder[0].plan_start, datetime(2026, 8, 13, 9, 0))

    def test_fault_list_uses_stored_reschedule_impact(self):
        instrument = Instrument(code="ZBYY-002-0001", name="故障仪器", status="fault")
        self.db.add(instrument)
        self.db.flush()
        fault = InstrumentFault(
            instrument_id=instrument.id,
            reported_at=datetime(2026, 8, 13, 8, 0),
            estimated_resolved_at=datetime(2026, 8, 15, 8, 0),
            status="open",
        )
        self.db.add(fault)
        self.db.flush()
        stored_detail = {
            "task_id": 48,
            "original_start": "2026-08-13T08:30:00",
            "shifted_start": "2026-08-17T08:30:00",
            "can_shift": True,
        }
        self.db.add(AuditLog(
            user_name="system",
            action="instrument_fault_rescheduled",
            target_type="instrument_fault",
            target_id=fault.id,
            detail={
                "impact": {
                    "affected_tasks": 1,
                    "affected_task_details": [stored_detail],
                },
            },
        ))
        self.db.commit()

        listed_fault = list_open_faults(self.db)[0]

        self.assertEqual([stored_detail], listed_fault.affected_tasks)
        self.assertEqual(1, listed_fault.schedule_impact["affected_tasks"])
