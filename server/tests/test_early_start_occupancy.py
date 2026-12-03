"""提前开始后，插单不能穿过实际占用或正在执行任务的后续队列。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from ortools.sat.python import cp_model
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
from app.models import Project, Task, TaskExecutionSegment, TimeSlot
from app.services.planning_problem import to_slot_views
from app.services.schedule_conflict_service import find_human_conflicts, find_instrument_conflicts
from app.services.scheduler_fixed_slots import add_instrument_capacity_constraints
from app.services.task_execution_service import TaskExecutionInvalidError, start_task_execution


NOW = datetime(2026, 10, 30, 16, 30)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def make_slot(task_id, start, end, **kwargs):
    return TimeSlot(
        task_id=task_id, instrument_id=1, plan_start=start, plan_end=end,
        status=kwargs.pop("status", "scheduled"), tier=kwargs.pop("tier", "confirmed"),
        lifecycle_status="active", **kwargs,
    )


@pytest.mark.parametrize("allow_split", [False, True])
@pytest.mark.parametrize("protected_status", ["running", "frozen"])
def test_value_slots_protect_entire_remaining_instrument_queue(allow_split, protected_status):
    anchor = make_slot(
        1, NOW + timedelta(hours=2), NOW + timedelta(hours=3), id=1,
        actual_start=NOW - timedelta(hours=1) if protected_status == "running" else None,
        status="running" if protected_status == "running" else "scheduled",
        tier="frozen" if protected_status == "frozen" else "confirmed",
    )
    continuation = make_slot(1, NOW + timedelta(hours=4), NOW + timedelta(hours=5), id=2)
    model = cp_model.CpModel()
    start = model.NewIntVar(0, 15, "start")
    end = model.NewIntVar(1, 16, "end")
    presence = model.NewBoolVar("presence")
    model.Add(presence == 1)
    model.Add(end == start + 1)
    interval = model.NewOptionalIntervalVar(start, 1, end, presence, "insert")
    unit_presences = {}
    if allow_split:
        for unit in range(16):
            unit_presence = model.NewBoolVar(f"unit_{unit}")
            model.Add(start == unit).OnlyEnforceIf(unit_presence)
            unit_presences[(2, 1, unit)] = unit_presence
        model.Add(sum(unit_presences.values()) == 1)
    add_instrument_capacity_constraints(
        model, [SimpleNamespace(id=1)], [SimpleNamespace(id=2, allow_split=allow_split)],
        {1: [interval]}, {(2, 1): presence}, {(2, 1): start}, {(2, 1): end},
        unit_presences, to_slot_views([anchor, continuation]), NOW, 16, True, 0, now=NOW,
    )
    model.Minimize(start)
    solver = cp_model.CpSolver()
    assert solver.Solve(model) == cp_model.OPTIMAL
    assert solver.Value(start) == 10  # 后续槽结束前的空档也不能插入。


def test_early_started_future_slot_creates_instrument_and_human_conflicts(db):
    db.add(Project(id=1, name="占用项目", code="P1"))
    for task_id in (1, 2):
        db.add(Task(
            id=task_id, project_id=1, name=f"任务{task_id}", task_type="test",
            requires_human=True, assignee_id=1,
        ))
    db.add_all([
        make_slot(1, NOW + timedelta(days=3), NOW + timedelta(days=3, hours=2),
                  actual_start=NOW - timedelta(hours=7), status="running"),
        make_slot(2, NOW, NOW + timedelta(hours=2)),
    ])
    db.commit()
    assert len(find_instrument_conflicts(db)) == 1
    assert len(find_human_conflicts(db)) == 1


@pytest.mark.parametrize("resource", ["仪器", "人员"])
def test_start_rejects_conflicting_reservation_and_rolls_back(db, resource):
    db.add(Project(id=1, name="占用项目", code="P1"))
    task = Task(
        id=1, project_id=1, name="提前开始任务", task_type="test", status="scheduled",
        requires_instrument=resource == "仪器", requires_human=True, assignee_id=1,
    )
    other = Task(
        id=2, project_id=1, name="已有计划任务", task_type="test", status="scheduled",
        requires_instrument=resource == "仪器", requires_human=True, assignee_id=1,
    )
    anchor = make_slot(1, NOW + timedelta(hours=2), NOW + timedelta(hours=3))
    # 同起点下后创建的槽不属于“前序”，但仍与提前执行后的占用冲突。
    conflicting = make_slot(2, anchor.plan_start, anchor.plan_end)
    if resource == "人员":
        anchor.instrument_id = conflicting.instrument_id = None
    db.add_all([task, other, anchor])
    db.flush()
    db.add(conflicting)
    db.commit()
    with pytest.raises(TaskExecutionInvalidError, match=f"{resource}排程冲突"):
        start_task_execution(db, anchor.id, started_at=NOW)
    db.rollback()
    assert task.status == "scheduled"
    assert anchor.actual_start is None
    assert db.query(TaskExecutionSegment).count() == 0


def test_early_start_keeps_original_plan_and_records_actual_occupancy(db):
    db.add(Project(id=1, name="项目", code="P1"))
    task = Task(
        id=1, project_id=1, name="提前开始任务", task_type="test", status="scheduled",
        requires_instrument=False, requires_human=False,
    )
    anchor = make_slot(1, NOW + timedelta(days=3), NOW + timedelta(days=3, hours=2))
    db.add_all([task, anchor])
    db.commit()
    start_task_execution(db, anchor.id, started_at=NOW)
    db.commit()
    assert anchor.plan_start == NOW + timedelta(days=3)
    assert anchor.actual_start == NOW
    assert db.query(TaskExecutionSegment).one().started_at == NOW
