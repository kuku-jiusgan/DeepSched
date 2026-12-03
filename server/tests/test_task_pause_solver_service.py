from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.domain.errors import DomainConflictError
from app.models import (
    Instrument, InstrumentBridgeReservation, InstrumentFault, MaintenanceWindow,
    Project, Task, TaskDependency, TaskExecutionSegment, TimeSlot, User,
)
from app.services import scheduler
from app.services.task_pause_horizon_service import solver_horizon_end
from app.services.task_pause_service import pause_and_switch_task
from app.services.task_pause_switch_context_service import build_pause_switch_context
from app.services.task_pause_switch_diagnosis_service import diagnose_pause_switch_failure


@pytest.fixture
def switch_plan():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False)()
    tomorrow = (datetime.now() + timedelta(days=1)).replace(
        hour=10, minute=0, second=0, microsecond=0,
    )
    now = tomorrow + timedelta(days=(7 - tomorrow.weekday()) % 7)
    branch_end = now + timedelta(days=16)
    deadline = (now + timedelta(days=30)).replace(hour=23, minute=59, second=59)
    operator = User(id=1, username="source", display_name="源负责人", role="技术员")
    db.add_all([
        operator, User(id=2, username="target", display_name="接替负责人", role="技术员"),
        Instrument(id=1, code="LCMS", name="液质"),
        Instrument(id=2, code="GCMS", name="气质",
                   effective_work_start="09:00", effective_work_end="17:00"),
        Project(id=1, code="SOURCE", name="检测项目", end_date=deadline),
        Project(id=2, code="TARGET", name="多分支项目", end_date=deadline),
    ])
    db.flush()
    source = Task(
        id=1, project_id=1, name="检测", task_type="manual", status="running",
        est_duration_hours=8, requires_instrument=True, requires_human=True,
        instrument_ids=[1], assignee_id=1,
    )
    target = Task(
        id=2, project_id=2, name="方法开发", task_type="manual", status="scheduled",
        est_duration_hours=4, requires_instrument=True, requires_human=True,
        instrument_ids=[1], assignee_id=2,
    )
    drafting = Task(
        id=3, project_id=2, name="另一分支方案撰写", task_type="manual",
        status="scheduled", est_duration_hours=1, requires_human=True, assignee_id=2,
    )
    gate = Task(
        id=4, project_id=2, name="另一分支方案签批", task_type="approval_gate",
        status="waiting_external", is_external_gate=True, gate_status="not_submitted",
        requires_human=False,
    )
    validation = Task(
        id=5, project_id=2, name="另一分支方法验证", task_type="manual",
        status="waiting_external", est_duration_hours=16, requires_instrument=True,
        requires_human=True, instrument_ids=[2], assignee_id=2,
    )
    report = Task(
        id=6, project_id=2, name="另一分支报告撰写", task_type="manual",
        status="waiting_external", est_duration_hours=2, requires_human=True,
        assignee_id=2,
    )
    db.add_all([source, target, drafting, gate, validation, report])
    db.flush()
    source_slot = TimeSlot(
        id=1, task_id=1, instrument_id=1, status="running", tier="confirmed",
        plan_start=now - timedelta(hours=1), plan_end=now + timedelta(hours=7),
        actual_start=now - timedelta(hours=1),
    )
    target_slot = TimeSlot(
        id=2, task_id=2, instrument_id=1, status="scheduled", tier="confirmed",
        plan_start=now + timedelta(hours=7), plan_end=now + timedelta(hours=11),
    )
    db.add_all([
        source_slot, target_slot,
        TimeSlot(id=3, task_id=3, status="scheduled", tier="confirmed",
                 plan_start=branch_end - timedelta(hours=1), plan_end=branch_end),
        TaskDependency(task_id=4, predecessor_id=3),
        TaskDependency(task_id=5, predecessor_id=4),
        TaskDependency(task_id=6, predecessor_id=5),
        TaskExecutionSegment(task_id=1, slot_id=1, instrument_id=1, operator_id=1,
                             started_at=now - timedelta(hours=1)),
    ])
    db.commit()
    yield db, now, branch_end, operator, source_slot, target_slot
    db.close()
    engine.dispose()


def _switch(plan):
    db, now, _, operator, source_slot, target_slot = plan
    with patch("app.services.task_pause_service.datetime") as clock:
        clock.now.return_value = now
        return pause_and_switch_task(db, source_slot.id, "切换", operator, target_slot.id)


@pytest.mark.parametrize("deadline_state", ["within", "missing", "exceeded"])
def test_switch_excludes_pending_branch_without_changing_deadlines(switch_plan, deadline_state):
    db, _, branch_end, _, source_slot, target_slot = switch_plan
    if deadline_state == "missing":
        for project in db.query(Project).all():
            project.end_date = None
        db.commit()
    elif deadline_state == "exceeded":
        db.get(Project, 2).end_date = branch_end - timedelta(days=1)
        db.commit()
    deadlines = {project.id: project.end_date for project in db.query(Project).all()}
    fixed_slot = db.get(TimeSlot, 3)
    fixed_window = (fixed_slot.plan_start, fixed_slot.plan_end)

    with patch(
        "app.services.scheduler.build_task_variables", wraps=scheduler.build_task_variables,
    ) as solver_input:
        result = _switch(switch_plan)

    assert result["status"] == "ok"
    assert {task.id for task in solver_input.call_args.kwargs["tasks"]} == {1, 2}
    assert source_slot.task.status == "paused"
    assert target_slot.task.status == "running"
    source_slots = db.query(TimeSlot).filter(
        TimeSlot.task_id == source_slot.task_id, TimeSlot.lifecycle_status == "active",
        TimeSlot.actual_start.is_(None),
    ).all()
    assert source_slots
    assert sum((slot.plan_end - slot.plan_start).total_seconds() / 60
               for slot in source_slots) == 7 * 60
    assert {project.id: project.end_date for project in db.query(Project).all()} == deadlines
    assert (fixed_slot.plan_start, fixed_slot.plan_end) == fixed_window
    assert fixed_slot.plan_end == branch_end
    assert db.query(TimeSlot).filter(TimeSlot.task_id.in_([4, 5, 6])).count() == 0
    assert db.get(Task, 5).status == "waiting_external"
    assert db.get(Task, 6).status == "waiting_external"


def test_formal_horizon_is_independent_of_pending_approval_date(switch_plan):
    db, now, branch_end, _, source_slot, target_slot = switch_plan
    for project in db.query(Project).all():
        project.end_date = None
    context = build_pause_switch_context(db, source_slot, target_slot, now)
    before = solver_horizon_end(db, context)
    # 其他分支的预计签批日期不扩大正式切换的计算窗口。
    approval_at = branch_end + timedelta(days=2, hours=7)
    db.get(Task, 4).expected_approval_at = approval_at
    db.flush()

    horizon_end = solver_horizon_end(db, context)

    assert approval_at.weekday() == 4
    assert horizon_end == before
    result = _switch(switch_plan)
    assert result["status"] == "ok"


def test_late_branch_deadline_overrun_is_not_a_horizon_conflict(switch_plan):
    db, now, branch_end, _, source_slot, target_slot = switch_plan
    db.get(Project, 1).end_date = now + timedelta(days=2)
    db.get(Project, 2).end_date = branch_end - timedelta(days=1)
    db.commit()
    deadlines = {project.id: project.end_date for project in db.query(Project).all()}

    failure = diagnose_pause_switch_failure(db, source_slot, target_slot, now)

    assert failure["pause_switch_failure"]["kind"] == "project_deadline_overrun"
    overruns = failure["pause_switch_failure"]["overruns"]
    assert [row["project_id"] for row in overruns] == [2]
    assert overruns[0]["blocking_task_name"] == "另一分支报告撰写"
    assert {project.id: project.end_date for project in db.query(Project).all()} == deadlines
    assert source_slot.task.status == "running"
    assert target_slot.task.status == "scheduled"


def test_switch_records_minutes_at_a_half_hour_boundary(switch_plan):
    db, now, branch_end, operator, source_slot, target_slot = switch_plan
    switch_time = now + timedelta(seconds=27)

    result = _switch((db, switch_time, branch_end, operator, source_slot, target_slot))
    db.flush()

    assert result["status"] == "ok"
    assert source_slot.actual_end == now
    running = db.query(TimeSlot).filter(
        TimeSlot.task_id == target_slot.task_id, TimeSlot.lifecycle_status == "active",
        TimeSlot.status == "running",
    ).one()
    assert running.actual_start == now
    assert running.plan_start == now


@pytest.fixture
def occupied_branch_plan(switch_plan):
    """另一分支同时遇到故障、仪器占用和负责人占用，且任务不允许拆分。"""
    db, now, _, _, _, _ = switch_plan
    for project in db.query(Project).all():
        project.end_date = now + timedelta(days=2)
    drafting = db.get(TimeSlot, 3)
    drafting.plan_start = now - timedelta(hours=2)
    drafting.plan_end = now - timedelta(hours=1)
    db.add_all([
        User(id=3, username="other", display_name="其他负责人", role="技术员"),
        Project(id=3, code="OTHER", name="已有排程项目"),
    ])
    db.flush()
    db.add_all([
        Task(id=7, project_id=3, name="已有仪器任务", task_type="manual",
             status="scheduled", requires_instrument=True, instrument_ids=[2],
             requires_human=True, assignee_id=3, est_duration_hours=60),
        Task(id=8, project_id=3, name="已有报告撰写", task_type="manual",
             status="scheduled", requires_human=True, assignee_id=2,
             est_duration_hours=16),
        InstrumentFault(instrument_id=2, status="open", reported_at=now,
                        estimated_resolved_at=(now + timedelta(days=2)).replace(hour=9)),
    ])
    db.flush()
    db.get(Instrument, 2).status = "fault"
    instrument_windows = [(2, 10, 17), (3, 9, 17)]
    instrument_windows.extend((day, 9, 17) for day in range(8, 12))
    for day, start_hour, end_hour in instrument_windows:
        date = now + timedelta(days=day)
        db.add(TimeSlot(
            task_id=7, instrument_id=2, status="scheduled", tier="confirmed",
            plan_start=date.replace(hour=start_hour), plan_end=date.replace(hour=end_hour),
        ))
    friday = now + timedelta(days=4)
    db.add(TimeSlot(task_id=7, instrument_id=2, status="scheduled", tier="confirmed",
                    plan_start=friday.replace(hour=9), plan_end=friday.replace(hour=9, minute=30)))
    for day, end_hour in [(7, 20), (8, 13)]:
        date = now + timedelta(days=day)
        db.add(TimeSlot(
            task_id=8, status="scheduled", tier="confirmed",
            plan_start=date.replace(hour=8, minute=30), plan_end=date.replace(hour=end_hour),
        ))
    db.commit()
    return switch_plan


def test_switch_succeeds_after_fixed_occupancy_without_moving_other_projects(occupied_branch_plan):
    db, _, _, _, source_slot, target_slot = occupied_branch_plan
    fixed_slots = db.query(TimeSlot).filter(TimeSlot.task_id.in_([7, 8])).all()
    before = {slot.id: (slot.plan_start, slot.plan_end) for slot in fixed_slots}
    deadlines = {project.id: project.end_date for project in db.query(Project).all()}

    result = _switch(occupied_branch_plan)

    assert result["status"] == "ok"
    assert source_slot.task.status == "paused"
    assert target_slot.task.status == "running"
    assert {slot.id: (slot.plan_start, slot.plan_end) for slot in fixed_slots} == before
    assert {project.id: project.end_date for project in db.query(Project).all()} == deadlines
    assert db.get(Task, 5).status == "waiting_external"
    assert db.query(TimeSlot).filter(TimeSlot.task_id.in_([5, 6])).count() == 0


def test_occupied_branch_diagnosis_reports_overrun_and_rolls_back(occupied_branch_plan):
    db, now, _, _, source_slot, target_slot = occupied_branch_plan
    before = {
        slot.id: (slot.plan_start, slot.plan_end, slot.status, slot.lifecycle_status)
        for slot in db.query(TimeSlot).all()
    }

    result = diagnose_pause_switch_failure(db, source_slot, target_slot, now)

    assert result["pause_switch_failure"]["kind"] == "project_deadline_overrun"
    assert any(row["project_id"] == 2 for row in result["pause_switch_failure"]["overruns"])
    assert {
        slot.id: (slot.plan_start, slot.plan_end, slot.status, slot.lifecycle_status)
        for slot in db.query(TimeSlot).all()
    } == before
    assert source_slot.task.status == "running"
    assert target_slot.task.status == "scheduled"


@pytest.mark.parametrize("occupancy", ["human", "instrument", "bridge", "maintenance", "fault"])
def test_horizon_reads_resource_occupancy_beyond_old_window(switch_plan, occupancy):
    db, now, branch_end, _, source_slot, target_slot = switch_plan
    busy_until = branch_end + timedelta(days=30)
    db.add(Project(id=3, code="OTHER", name="窗口外项目"))
    db.flush()
    busy = Task(id=7, project_id=3, name="已有占用", task_type="manual",
                status="scheduled", requires_human=True, assignee_id=2)
    db.add(busy)
    db.flush()
    if occupancy in {"human", "instrument"}:
        db.add(TimeSlot(task_id=7, instrument_id=1 if occupancy == "instrument" else None,
                        status="scheduled", tier="confirmed", plan_start=branch_end,
                        plan_end=busy_until))
    elif occupancy == "bridge":
        db.add(InstrumentBridgeReservation(
            task_id=7, instrument_id=1, schedule_run_id="fixed",
            previous_task_id=1, following_task_id=2,
            plan_start=branch_end, plan_end=busy_until,
        ))
    elif occupancy == "maintenance":
        db.add(MaintenanceWindow(instrument_id=1, start_time=branch_end,
                                 end_time=busy_until, mw_type="maintenance"))
    else:
        db.add(InstrumentFault(instrument_id=1, status="open", reported_at=now,
                               estimated_resolved_at=busy_until))
        db.get(Instrument, 1).status = "fault"
    db.commit()
    context = build_pause_switch_context(db, source_slot, target_slot, now)

    horizon_end = solver_horizon_end(db, context, relax_project_deadlines=True)

    assert horizon_end > busy_until


def test_horizon_excludes_occupancy_on_unrelated_resources(switch_plan):
    db, now, branch_end, _, source_slot, target_slot = switch_plan
    context = build_pause_switch_context(db, source_slot, target_slot, now)
    before = solver_horizon_end(db, context, relax_project_deadlines=True)
    db.add_all([
        User(id=3, username="other", display_name="其他负责人", role="技术员"),
        Instrument(id=3, code="OTHER", name="其他仪器"),
        Project(id=3, code="OTHER", name="其他项目"),
    ])
    db.flush()
    db.add(Task(id=7, project_id=3, name="无关占用", task_type="manual", status="scheduled",
                requires_instrument=True, instrument_ids=[3], requires_human=True,
                assignee_id=3))
    db.flush()
    db.add(TimeSlot(task_id=7, instrument_id=3, status="scheduled", tier="confirmed",
                    plan_start=branch_end, plan_end=branch_end + timedelta(days=100)))
    db.commit()

    assert solver_horizon_end(db, context, relax_project_deadlines=True) == before


def test_real_fixed_resource_conflict_remains_infeasible(occupied_branch_plan):
    db, now, _, _, source_slot, target_slot = occupied_branch_plan
    db.add_all([
        Task(id=task_id, project_id=3, name=f"重叠的固定任务{task_id}", task_type="manual",
             status="scheduled", requires_instrument=True, instrument_ids=[1],
             requires_human=True, assignee_id=3, est_duration_hours=1)
        for task_id in (9, 10)
    ])
    db.flush()
    # 跨过切换时刻的已有占用保持固定，不进入未来可移动队列。
    db.add_all([
        TimeSlot(task_id=task_id, instrument_id=1, status="scheduled", tier="confirmed",
                 plan_start=now - timedelta(hours=1), plan_end=now + timedelta(hours=1))
        for task_id in (9, 10)
    ])
    db.commit()

    result = diagnose_pause_switch_failure(db, source_slot, target_slot, now)

    failure = result["pause_switch_failure"]
    assert failure["kind"] == "scheduling_conflict"
    assert "当前计算窗口" in failure["reason"]
    assert failure["planning_end_at"]
    assert source_slot.task.status == "running"
    assert target_slot.task.status == "scheduled"


def test_horizon_rejects_dependency_cycle(switch_plan):
    db, now, _, _, source_slot, target_slot = switch_plan
    db.add(TaskDependency(task_id=2, predecessor_id=1))
    db.commit()
    context = build_pause_switch_context(db, source_slot, target_slot, now)

    with pytest.raises(DomainConflictError, match="任务前置依赖与切换顺序存在循环"):
        solver_horizon_end(db, context, relax_project_deadlines=True)
