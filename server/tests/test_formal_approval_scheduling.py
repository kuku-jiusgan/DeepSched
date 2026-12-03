"""未签批预测不能抢占已签批任务的正式资源位置。"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import Instrument, Project, Task, TaskDependency, TimeSlot, User
from app.services.approval_gate_service import approve_approval_gate
from app.services.pending_approval_forecast_service import pending_approval_segments
from app.services.project_plan_apply_service import apply_project_plan
from app.services.project_plan_errors import ProjectPlanInvalidError
from app.services.project_plan_feasibility_service import validate_immediate_approval_feasibility
from app.services.scheduler import SchedulerService
from app.services.schedule_rule_service import sync_rules


@pytest.fixture
def approval_plan():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False)()
    now = datetime(2026, 11, 2, 9, 49, 16)
    user = User(username="analyst", display_name="分析员", role="分析员")
    instrument = Instrument(code="APPROVAL", name="签批测试仪器")
    project = Project(
        code="APPROVAL-ORDER", name="签批排程测试项目", estimated_hours=60,
        start_date=now.replace(hour=0, minute=0, second=0),
        end_date=datetime(2026, 11, 20, 20), status="active",
    )
    db.add_all([user, instrument, project])
    db.flush()
    project.manager_id = user.id
    branches = []
    for order in range(2):
        group = Task(
            project=project, name=f"计划组{order}", task_type="group",
            requires_human=False, plan_order=order,
        )
        db.add(group)
        db.flush()
        gate = Task(
            project=project, parent_id=group.id, name=f"签批{order}",
            task_type="approval_gate", is_external_gate=True,
            gate_status="not_submitted", status="waiting_external",
            requires_human=False, assignee_id=user.id, plan_order=0,
        )
        verify = Task(
            project=project, parent_id=group.id, name=f"验证{order}",
            task_type="FFYZ_001", requires_instrument=True, requires_human=True,
            instrument_ids=[instrument.id], assignee_id=user.id,
            est_duration_hours=24, status="waiting_external", plan_order=1,
        )
        db.add_all([gate, verify])
        db.flush()
        db.add(TaskDependency(task_id=verify.id, predecessor_id=gate.id))
        branches.append((gate, verify))
    sync_rules(db, commit=False)
    db.commit()
    with patch("app.services.scheduler.datetime", wraps=datetime) as scheduler_clock, \
         patch("app.services.approval_gate_service.datetime", wraps=datetime) as approval_clock, \
         patch("app.services.schedule_conflict_service.datetime", wraps=datetime) as conflict_clock, \
         patch("app.services.pending_approval_forecast_service.datetime", wraps=datetime) as forecast_clock:
        for clock in (scheduler_clock, approval_clock, conflict_clock, forecast_clock):
            clock.now.return_value = now
        yield db, now, user, instrument, project, branches
    db.close()
    engine.dispose()


def _slots(db, task):
    return db.query(TimeSlot).filter_by(task_id=task.id, lifecycle_status="active").order_by(
        TimeSlot.plan_start,
    ).all()


def _approve(db, gate, now):
    gate.gate_status = "approved"
    gate.status = "completed"
    gate.approved_at = now
    for dependency in db.query(TaskDependency).filter_by(predecessor_id=gate.id).all():
        db.get(Task, dependency.task_id).status = "pending"
    db.flush()


@pytest.mark.parametrize("expected_at", [None, datetime(2027, 1, 1, 9)])
def test_signing_later_branch_uses_free_instrument_immediately(approval_plan, expected_at):
    db, now, user, _instrument, _project, branches = approval_plan
    pending_gate, pending = branches[0]
    gate, verify = branches[1]
    pending_gate.expected_approval_at = expected_at
    db.commit()

    result = approve_approval_gate(db, gate.id, None, user)

    assert result.schedule_status == "applied"
    assert _slots(db, verify)[0].plan_start == now.replace(hour=10, minute=0, second=0)
    assert sum((slot.plan_end - slot.plan_start).total_seconds() for slot in _slots(db, verify)) == 24 * 3600
    assert pending_gate.gate_status == "not_submitted"
    assert pending.status == "waiting_external"
    assert _slots(db, pending) == []


def test_later_approval_preserves_existing_signed_schedule(approval_plan):
    db, _now, user, _instrument, _project, branches = approval_plan
    pending_gate, pending = branches[0]
    gate, verify = branches[1]
    approve_approval_gate(db, gate.id, None, user)
    before = [(slot.id, slot.plan_start, slot.plan_end) for slot in _slots(db, verify)]

    result = approve_approval_gate(db, pending_gate.id, None, user)

    assert result.schedule_status == "applied"
    assert before == [(slot.id, slot.plan_start, slot.plan_end) for slot in _slots(db, verify)]
    assert _slots(db, pending)[0].plan_start >= before[-1][2]


@pytest.mark.parametrize("expected_at", [None, datetime(2026, 11, 5, 14)])
def test_pending_forecast_follows_formal_schedule_without_writes(approval_plan, expected_at):
    db, now, user, _instrument, _project, branches = approval_plan
    pending_gate, pending = branches[0]
    gate, verify = branches[1]
    approve_approval_gate(db, gate.id, None, user)
    formal = [(slot.id, slot.plan_start, slot.plan_end) for slot in _slots(db, verify)]
    pending_gate.expected_approval_at = expected_at
    db.commit()
    writes = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            writes.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", record)
    try:
        segments = pending_approval_segments(db)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", record)

    assert segments
    assert {segment["task_id"] for segment in segments} == {pending.id}
    if expected_at:
        assert min(segment["plan_start"] for segment in segments) >= expected_at
    assert min(segment["plan_start"] for segment in segments) >= formal[-1][2]
    assert writes == []
    assert formal == [(slot.id, slot.plan_start, slot.plan_end) for slot in _slots(db, verify)]
    assert _slots(db, pending) == []


def test_unreachable_pending_deadline_does_not_block_formal_signing(approval_plan):
    db, now, user, _instrument, project, branches = approval_plan
    _pending_gate, pending = branches[0]
    gate, verify = branches[1]
    project.end_date = datetime(2026, 11, 2, 20)
    verify.est_duration_hours = 2
    pending.est_duration_hours = 48
    db.commit()

    result = approve_approval_gate(db, gate.id, None, user)

    assert result.schedule_status == "applied"
    assert _slots(db, verify)[0].plan_start == now.replace(hour=10, minute=0, second=0)
    segments = pending_approval_segments(db)
    assert max(segment["plan_end"] for segment in segments) > project.end_date
    with pytest.raises(ProjectPlanInvalidError, match="即使立即完成签批"):
        validate_immediate_approval_feasibility(
            db, project=project, replan_tasks=[pending], released_slot_ids=set(),
        )


def test_formal_replan_excludes_legacy_pending_descendants(approval_plan):
    db, now, _user, _instrument, project, branches = approval_plan
    _pending_gate, pending = branches[0]
    gate, verify = branches[1]
    _approve(db, gate, now)
    # 历史状态异常不能绕过上游签批条件。
    pending.status = "pending"
    db.commit()

    result = SchedulerService(db).generate(
        project_ids=[project.id], current_project_id=project.id, commit=False,
        now=now, solver_time_limit=5,
    )

    assert result["status"] == "ok"
    assert _slots(db, pending) == []
    assert _slots(db, verify)[0].plan_start == now.replace(hour=10, minute=0, second=0)


def test_explicit_dependency_on_unapproved_branch_is_not_bypassed(approval_plan):
    db, now, _user, _instrument, project, branches = approval_plan
    _pending_gate, pending = branches[0]
    gate, verify = branches[1]
    _approve(db, gate, now)
    db.add(TaskDependency(task_id=verify.id, predecessor_id=pending.id))
    db.commit()

    result = SchedulerService(db).generate(
        task_ids=[verify.id], current_project_id=project.id, commit=False, now=now,
    )

    assert result["timeslots_created"] == 0
    assert result["status"] == "error"
    assert "未签批的前置方案" in result["message"]
    assert _slots(db, verify) == []


def test_running_occupancy_still_protects_instrument(approval_plan):
    db, now, user, instrument, _project, branches = approval_plan
    other = Project(code="RUNNING", name="运行任务", end_date=now + timedelta(days=10))
    busy = Task(
        project=other, name="仪器运行", task_type="test", status="running",
        requires_instrument=True, requires_human=True, assignee_id=user.id,
        instrument_ids=[instrument.id], est_duration_hours=4,
    )
    occupied = TimeSlot(
        task=busy, instrument_id=instrument.id, plan_start=now.replace(hour=8, minute=30),
        plan_end=now.replace(hour=14, minute=0, second=0),
        actual_start=now.replace(hour=8, minute=30), status="running", tier="confirmed",
    )
    db.add(occupied)
    db.commit()
    gate, verify = branches[1]

    result = approve_approval_gate(db, gate.id, None, user)

    assert result.schedule_status == "applied"
    assert _slots(db, verify)[0].plan_start >= occupied.plan_end
    assert occupied.status == "running"
    assert occupied.actual_end is None


def test_formal_plan_save_does_not_run_immediate_approval_probe(approval_plan):
    db, now, _user, _instrument, project, branches = approval_plan
    gate, verify = branches[1]
    _approve(db, gate, now)
    project.end_date = now.replace(hour=20, minute=0, second=0)
    verify.est_duration_hours = 2
    db.commit()

    result = apply_project_plan(db, project.id)

    assert result.status == "applied"
    assert _slots(db, verify)[0].plan_start == now.replace(hour=10, minute=0, second=0)
