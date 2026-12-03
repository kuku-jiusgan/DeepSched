import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.domain.errors import DomainConflictError
from app.models import AuditLog, Project, Task, TaskDependency, TimeSlot, User
from app.schemas.approval_gate_schemas import ApprovalGateCreate, ApprovalGateSubmit
from app.services.approval_gate_service import (
    ApprovalGateInvalidError,
    ApprovalGatePermissionError,
    approve_approval_gate,
    create_approval_gate,
    list_approval_gates,
    submit_approval_gate,
    unapproved_gate_context,
)
from app.services.approval_gate_schedule_context import build_approval_schedule_context


class ApprovalGateServiceTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        self.manager = User(id=1, username="manager", display_name="项目负责人", role="分析员")
        self.viewer = User(id=2, username="viewer", display_name="其他分析员", role="分析员")
        self.project_admin = User(id=3, username="project-admin", display_name="项目管理员", role="项目管理员")
        self.system_admin = User(id=4, username="system-admin", display_name="系统管理员", role="系统管理员")
        self.project_member = User(id=5, username="member", display_name="项目成员", role="分析员")
        self.project = Project(id=1, name="项目一", code="P-001", manager_id=1, end_date=datetime(2026, 8, 1, 18, 0))
        self.plan = Task(id=1, project_id=1, name="方案编写", task_type="manual", requires_instrument=False, assignee_id=1, status="pending")
        self.validation = Task(id=2, project_id=1, name="方法验证", task_type="instrument", requires_instrument=True, assignee_id=5, status="pending")
        self.db.add_all([
            self.manager, self.viewer, self.project_admin, self.system_admin, self.project_member,
            self.project, self.plan, self.validation,
        ])
        self.db.add(TaskDependency(task_id=2, predecessor_id=1))
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_create_gate_connects_predecessor_and_unlock_task(self):
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )

        self.assertTrue(gate.is_external_gate if hasattr(gate, "is_external_gate") else True)
        stored = self.db.query(Task).filter(Task.is_external_gate.is_(True)).one()
        dependencies = self.db.query(TaskDependency).filter(
            (TaskDependency.task_id == stored.id) | (TaskDependency.predecessor_id == stored.id)
        ).all()
        self.assertEqual({1}, {item.predecessor_id for item in dependencies if item.task_id == stored.id})
        self.assertEqual({2}, {item.task_id for item in dependencies if item.predecessor_id == stored.id})
        self.assertEqual("waiting_external", self.db.get(Task, 2).status)
        self.assertEqual(self.manager.id, stored.assignee_id)
        self.assertEqual(self.manager.id, gate.assignee_id)
        self.assertEqual(self.manager.display_name, gate.assignee_name)
        self.assertEqual("方案编写", gate.top_level_task_name)
        self.assertEqual(0, self.db.query(TimeSlot).count())

    def test_create_gate_uses_selected_assignee(self):
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(
                predecessor_task_id=1,
                unlock_task_ids=[2],
                assignee_id=self.project_member.id,
            ),
            self.manager,
        )

        stored = self.db.query(Task).filter(Task.is_external_gate.is_(True)).one()
        self.assertEqual(self.project_member.id, stored.assignee_id)
        self.assertEqual(self.project_member.id, gate.assignee_id)
        self.assertEqual(self.project_member.display_name, gate.assignee_name)

    def test_create_gate_without_predecessor_keeps_downstream_waiting(self):
        gate = create_approval_gate(
            self.db, 1, ApprovalGateCreate(unlock_task_ids=[2]), self.manager,
        )

        self.assertEqual([], gate.predecessor_tasks)
        self.assertEqual([], gate.incomplete_predecessor_names)
        self.assertEqual([2], [task.id for task in gate.unlock_tasks])
        self.assertEqual("waiting_external", self.db.get(Task, 2).status)
        self.assertEqual(0, self.db.query(TimeSlot).count())

    def test_create_gate_rejects_unknown_predecessor(self):
        with self.assertRaisesRegex(ApprovalGateInvalidError, "不属于当前项目"):
            create_approval_gate(
                self.db, 1,
                ApprovalGateCreate(predecessor_task_id=999, unlock_task_ids=[2]),
                self.manager,
            )

    def test_gate_output_shows_predecessor_top_level_task_name(self):
        top_level_task = Task(
            id=4,
            project_id=1,
            name="LCMS方法开发",
            task_type="manual",
            requires_instrument=False,
            assignee_id=1,
            status="pending",
        )
        self.plan.parent_id = top_level_task.id
        self.db.add(top_level_task)
        self.db.commit()

        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )

        self.assertEqual("LCMS方法开发", gate.top_level_task_name)

    def test_non_manager_cannot_operate_gate(self):
        with self.assertRaises(ApprovalGatePermissionError):
            create_approval_gate(
                self.db,
                1,
                ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
                self.viewer,
            )

    def test_expected_approval_becomes_solver_lower_bound(self):
        gate = Task(
            id=3,
            project_id=1,
            name="方案签批",
            task_type="approval_gate",
            is_external_gate=True,
            gate_status="waiting_approval",
            expected_approval_at=datetime(2026, 7, 20, 9, 0),
            status="waiting_approval",
        )
        self.db.add(gate)
        self.db.add(TaskDependency(task_id=2, predecessor_id=3))
        self.db.commit()

        bounds, forecast_ids = unapproved_gate_context(self.db, [self.validation])

        self.assertEqual(datetime(2026, 7, 20, 9, 0), bounds[2])
        self.assertEqual({2}, forecast_ids)

    def test_schedule_context_uses_current_branch_anchor_only(self):
        gate_out = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        branch_done_at = datetime(2026, 7, 1, 10, 0)
        other_branch_end = datetime(2026, 7, 5, 10, 0)
        other_branch_task = Task(
            id=4,
            project_id=1,
            name="其他顶级任务",
            task_type="manual",
            requires_instrument=False,
            assignee_id=1,
            status="scheduled",
        )
        self.plan.status = "done"
        self.db.add(other_branch_task)
        self.db.add_all([
            TimeSlot(
                schedule_run_id="run-branch",
                task_id=1,
                plan_start=branch_done_at - timedelta(hours=1),
                plan_end=branch_done_at,
                actual_start=branch_done_at - timedelta(hours=1),
                actual_end=branch_done_at,
                status="completed",
            ),
            TimeSlot(
                schedule_run_id="run-other",
                task_id=4,
                plan_start=other_branch_end - timedelta(hours=1),
                plan_end=other_branch_end,
                status="scheduled",
            ),
        ])
        self.db.commit()

        context = build_approval_schedule_context(self.db, self.db.get(Task, gate_out.id))

        self.assertEqual({2}, context.downstream_task_ids)
        self.assertIn(1, context.branch_task_ids)
        self.assertIn(gate_out.id, context.branch_task_ids)
        self.assertNotIn(4, context.branch_task_ids)
        self.assertEqual(branch_done_at, context.anchor_at)

    def test_approved_context_ignores_downstream_task_own_future_running_slot(self):
        gate = Task(
            id=3,
            project_id=1,
            name="方案签批",
            task_type="approval_gate",
            is_external_gate=True,
            gate_status="approved",
            status="completed",
        )
        old_plan_end = datetime.now() + timedelta(days=6)
        self.validation.instrument_ids = [1]
        self.db.add_all([
            gate,
            TaskDependency(task_id=2, predecessor_id=3),
            TimeSlot(
                schedule_run_id="old-run",
                task_id=2,
                instrument_id=1,
                plan_start=datetime.now() + timedelta(days=6, hours=-2),
                plan_end=old_plan_end,
                actual_start=datetime.now(),
                status="running",
                lifecycle_status="active",
            ),
        ])
        self.db.commit()

        before = datetime.now()
        context = build_approval_schedule_context(self.db, gate)
        after = datetime.now()

        self.assertEqual({2}, context.downstream_task_ids)
        self.assertGreaterEqual(context.anchor_at, before)
        self.assertLessEqual(context.anchor_at, after)
        self.assertLess(context.anchor_at, old_plan_end)

    def test_approved_context_without_active_resource_has_stable_anchor(self):
        """影响预览和确认之间不能因当前时间变化而令令牌失效。"""
        approved_at = datetime(2026, 7, 15, 10, 30)
        gate = Task(
            id=3,
            project_id=1,
            name="方案签批",
            task_type="approval_gate",
            is_external_gate=True,
            gate_status="approved",
            status="completed",
            approved_at=approved_at,
        )
        self.validation.instrument_ids = []
        self.db.add_all([gate, TaskDependency(task_id=2, predecessor_id=3)])
        self.db.commit()

        first = build_approval_schedule_context(self.db, gate)
        second = build_approval_schedule_context(self.db, gate)

        self.assertEqual(approved_at, first.anchor_at)
        self.assertEqual(first.anchor_at, second.anchor_at)

    @patch("app.services.project_plan_apply_service.apply_project_plan")
    def test_submit_records_expected_date(self, apply_project_plan):
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        self.plan.status = "done"
        self.db.commit()
        result = submit_approval_gate(
            self.db,
            gate.id,
            ApprovalGateSubmit(expected_approval_at=datetime.now() + timedelta(days=3)),
            self.manager,
        )

        self.assertEqual("waiting_approval", result.gate.gate_status)
        self.assertEqual("pending_approval", result.schedule_status)
        self.assertIsNotNone(result.gate.expected_approval_at)
        # 签批通过前不生成任何排程，下游任务状态必须保持不变。
        apply_project_plan.assert_not_called()
        self.assertEqual("waiting_external", self.validation.status)
        self.assertFalse(self.validation.schedule_dirty)

    @patch("app.services.project_plan_apply_service.apply_project_plan")
    def test_submit_allows_expected_date_before_predecessor_completion(self, apply_project_plan):
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )

        result = submit_approval_gate(
            self.db,
            gate.id,
            ApprovalGateSubmit(expected_approval_at=datetime.now() + timedelta(days=3)),
            self.manager,
        )

        self.assertEqual("waiting_approval", result.gate.gate_status)
        apply_project_plan.assert_not_called()

    @patch("app.services.project_plan_apply_service.apply_project_plan")
    def test_submit_allows_expected_time_before_recorded_predecessor_completion(self, apply_project_plan):
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        completed_at = datetime.now() + timedelta(days=2)
        self.plan.status = "done"
        self.db.add(TimeSlot(
            schedule_run_id="run-completed",
            task_id=self.plan.id,
            plan_start=completed_at - timedelta(hours=1),
            plan_end=completed_at,
            actual_start=completed_at - timedelta(hours=1),
            actual_end=completed_at,
            status="completed",
        ))
        self.db.commit()

        result = submit_approval_gate(
            self.db,
            gate.id,
            ApprovalGateSubmit(expected_approval_at=datetime.now() + timedelta(days=1)),
            self.manager,
        )

        self.assertEqual("waiting_approval", result.gate.gate_status)
        apply_project_plan.assert_not_called()

    def test_workspace_gate_exposes_predecessor_status_and_completion_time(self):
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        completed_at = datetime.now()
        self.plan.status = "done"
        self.db.add(TimeSlot(
            schedule_run_id="run-workspace",
            task_id=self.plan.id,
            plan_start=completed_at - timedelta(hours=1),
            plan_end=completed_at,
            actual_start=completed_at - timedelta(hours=1),
            actual_end=completed_at,
            status="completed",
        ))
        self.db.commit()

        result = list_approval_gates(self.db, self.manager, workspace_only=True)

        predecessor = result.items[0].predecessor_tasks[0]
        self.assertEqual("completed", predecessor.status)
        self.assertEqual(completed_at, predecessor.completed_at)
        self.assertEqual([], result.items[0].incomplete_predecessor_names)

    @patch("app.services.project_plan_apply_service.apply_project_plan")
    def test_approve_rejects_incomplete_predecessor(self, apply_project_plan):
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )

        self.assertEqual(["方案编写"], gate.incomplete_predecessor_names)
        with self.assertRaisesRegex(ApprovalGateInvalidError, "方案编写.*尚未完成"):
            approve_approval_gate(self.db, gate.id, None, self.manager)

        apply_project_plan.assert_not_called()

    def test_list_pending_and_approved_counts(self):
        create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )

        result = list_approval_gates(self.db, self.manager, status="pending")

        self.assertEqual(1, result.total)
        self.assertEqual(1, result.pending_count)
        self.assertEqual(0, result.approved_count)

    def test_workspace_cards_only_include_gates_assigned_to_current_user(self):
        gate_out = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        gate = self.db.get(Task, gate_out.id)
        gate.assignee_id = self.viewer.id
        self.db.commit()

        manager_result = list_approval_gates(self.db, self.manager, workspace_only=True)
        assignee_result = list_approval_gates(self.db, self.viewer, workspace_only=True)
        member_result = list_approval_gates(self.db, self.project_member, workspace_only=True)
        project_admin_result = list_approval_gates(self.db, self.project_admin, workspace_only=True)
        system_admin_result = list_approval_gates(self.db, self.system_admin, workspace_only=True)

        self.assertEqual(0, manager_result.total)
        self.assertEqual(1, assignee_result.total)
        self.assertTrue(assignee_result.items[0].can_operate)
        self.assertEqual(self.viewer.id, assignee_result.items[0].assignee_id)
        self.assertEqual(0, member_result.total)
        self.assertEqual(0, project_admin_result.total)
        self.assertEqual(1, system_admin_result.total)

    @patch("app.services.project_plan_apply_service.apply_project_plan")
    def test_project_member_can_approve_gate(self, apply_project_plan):
        apply_project_plan.return_value = type("Result", (), {
            "status": "applied", "message": "正式排程已更新", "preview_token": None,
            "schedule_run_id": "run-member-approve", "moved_tasks": 0,
        })()
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        self.plan.status = "done"
        self.db.commit()

        result = approve_approval_gate(self.db, gate.id, None, self.project_member)

        self.assertEqual("approved", result.gate.gate_status)
        self.assertEqual(self.project_member.display_name, result.gate.approved_by_name)

    @patch("app.services.project_plan_apply_service.apply_project_plan")
    def test_approved_gate_uses_actual_time_and_is_not_forecast(self, apply_project_plan):
        apply_project_plan.return_value = type("Result", (), {
            "status": "applied", "message": "正式排程已更新", "preview_token": None,
            "schedule_run_id": "run-2", "moved_tasks": 0,
        })()
        gate_out = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        gate = self.db.get(Task, gate_out.id)
        gate.gate_status = "waiting_approval"
        gate.status = "waiting_approval"
        gate.expected_approval_at = datetime.now() + timedelta(days=3)
        self.plan.status = "done"
        self.db.commit()

        result = approve_approval_gate(self.db, gate.id, None, self.manager)
        refreshed_validation = self.db.get(Task, 2)
        bounds, forecast_ids = unapproved_gate_context(self.db, [refreshed_validation])

        self.assertEqual("approved", result.gate.gate_status)
        self.assertEqual(result.gate.approved_at, bounds[2])
        self.assertEqual(set(), forecast_ids)

    @patch("app.services.project_plan_apply_service.apply_project_plan")
    def test_not_submitted_gate_can_be_confirmed_complete_directly(self, apply_project_plan):
        apply_project_plan.return_value = type("Result", (), {
            "status": "applied", "message": "正式排程已更新", "preview_token": None,
            "schedule_run_id": "run-direct", "moved_tasks": 0,
        })()
        gate = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        self.plan.status = "done"
        self.db.commit()

        result = approve_approval_gate(self.db, gate.id, None, self.manager)

        self.assertEqual("approved", result.gate.gate_status)
        self.assertIsNotNone(result.gate.submitted_at)
        self.assertEqual(result.gate.submitted_at, result.gate.approved_at)

    @patch("app.services.approval_gate_service.apply_gate_schedule")
    def test_schedule_failure_does_not_mark_gate_approved(self, apply_gate_schedule):
        apply_gate_schedule.side_effect = DomainConflictError("排程计算正在进行中，请稍后重试")
        gate_out = create_approval_gate(
            self.db,
            1,
            ApprovalGateCreate(predecessor_task_id=1, unlock_task_ids=[2]),
            self.manager,
        )
        gate = self.db.get(Task, gate_out.id)
        gate.gate_status = "waiting_approval"
        gate.status = "waiting_approval"
        self.plan.status = "done"
        self.db.commit()

        with self.assertRaisesRegex(ApprovalGateInvalidError, "签批未完成.*排程计算正在进行中"):
            approve_approval_gate(self.db, gate.id, None, self.manager)

        self.db.expire_all()
        failed_gate = self.db.get(Task, gate.id)
        self.assertEqual("waiting_approval", failed_gate.gate_status)
        self.assertEqual("waiting_approval", failed_gate.status)
        self.assertIsNone(failed_gate.approved_at)
        self.assertIsNone(failed_gate.approved_by)
        self.assertEqual("schedule_failed", failed_gate.approval_schedule_status)
        approved_audit = self.db.query(AuditLog).filter(
            AuditLog.target_id == gate.id,
            AuditLog.action == "approval_gate_approved",
        ).count()
        self.assertEqual(0, approved_audit)
        failed_audit = self.db.query(AuditLog).filter(
            AuditLog.target_id == gate.id,
            AuditLog.action == "approval_gate_schedule_failed",
        ).one()
        self.assertIn("排程计算正在进行中", failed_audit.detail["reason"])


if __name__ == "__main__":
    unittest.main()
