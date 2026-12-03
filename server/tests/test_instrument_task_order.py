"""任务开始统一遵守排程顺序，并保留暂停前的执行记录。"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.transactions import execute_transaction
from app.core.database import Base
from app.models import Instrument, Project, Task, TaskDependency, TaskExecutionSegment, TimeSlot
from app.services.instrument_fault_interruption_service import resume_fault_interrupted_tasks
from app.repositories.task_execution_repository import earliest_unfinished_instrument_slot
from app.services.task_execution_service import (
    TaskExecutionInvalidError, paused_task_has_no_future_slot, start_task_execution,
)


@pytest.fixture
def queue():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        at = datetime(2026, 10, 22, 10)
        project = Project(name="前序项目", code="ORDER-A")
        next_project = Project(name="后续项目", code="ORDER-B")
        instrument = Instrument(name="测试仪器", code="ORDER-I")
        earlier = Task(
            project=project, name="前序任务", task_type="test",
            requires_instrument=True, status="scheduled", est_duration_hours=1,
        )
        target = Task(
            project=next_project, name="后续任务", task_type="test",
            requires_instrument=True, status="scheduled", est_duration_hours=2,
        )
        db.add_all([project, next_project, instrument, earlier, target])
        db.flush()
        previous = TimeSlot(
            task_id=earlier.id, instrument_id=instrument.id,
            plan_start=at - timedelta(hours=2), plan_end=at - timedelta(hours=1),
            status="scheduled", lifecycle_status="active",
        )
        selected = TimeSlot(
            task_id=target.id, instrument_id=instrument.id,
            plan_start=at, plan_end=at + timedelta(hours=1),
            status="scheduled", lifecycle_status="active",
        )
        db.add_all([previous, selected])
        db.commit()
        yield db, earlier, target, previous, selected
    engine.dispose()


@pytest.mark.parametrize("status", ["scheduled", "running", "paused", "blocked", "interrupted"])
@pytest.mark.parametrize("position", ["overdue", "adjacent", "overlap", "same_start"])
def test_unfinished_earlier_task_blocks_start(queue, status, position):
    db, earlier, target, previous, selected = queue
    earlier.status = previous.status = status
    if position == "adjacent":
        previous.plan_end = selected.plan_start
    elif position == "overlap":
        previous.plan_end = selected.plan_start + timedelta(minutes=30)
    elif position == "same_start":
        previous.plan_start = selected.plan_start
        previous.plan_end = selected.plan_end
    db.commit()

    with pytest.raises(TaskExecutionInvalidError, match="ORDER-A.*前序项目.*前序任务.*尚未完成"):
        execute_transaction(db, lambda: start_task_execution(db, selected.id))

    assert target.status == "scheduled"
    assert selected.status == "scheduled"
    assert selected.actual_start is None
    assert db.query(TaskExecutionSegment).count() == 0


@pytest.mark.parametrize("reason", [
    "done", "completed", "superseded", "cancelled", "ended", "zero_length",
    "other_instrument", "later",
])
def test_nonblocking_slots_allow_start(queue, reason):
    db, earlier, target, previous, selected = queue
    if reason in {"done", "completed"}:
        earlier.status = reason
    elif reason == "superseded":
        previous.lifecycle_status = "superseded"
    elif reason == "cancelled":
        previous.status = "cancelled"
    elif reason == "ended":
        earlier.status = previous.status = "paused"
        previous.actual_start = previous.plan_start
        previous.actual_end = previous.plan_end
    elif reason == "zero_length":
        previous.plan_end = previous.plan_start
    elif reason == "other_instrument":
        other = Instrument(name="另一仪器", code="ORDER-OTHER")
        db.add(other)
        db.flush()
        previous.instrument_id = other.id
    elif reason == "later":
        previous.plan_start = selected.plan_end
        previous.plan_end = selected.plan_end + timedelta(hours=1)
    db.commit()

    result = start_task_execution(db, selected.id, started_at=selected.plan_start)
    db.flush()

    assert result == {"status": "ok"}
    assert target.status == "running"
    assert db.query(TaskExecutionSegment).count() == 1


def test_same_start_later_slot_checks_resource_overlap(queue):
    db, _, _, previous, selected = queue
    previous.plan_start = selected.plan_start
    previous.plan_end = selected.plan_end
    previous.id = selected.id + 1
    db.commit()

    assert earliest_unfinished_instrument_slot(db, selected) is None
    with pytest.raises(TaskExecutionInvalidError, match="仪器排程冲突"):
        start_task_execution(db, selected.id, started_at=selected.plan_start)


def test_earliest_unfinished_task_is_reported(queue):
    db, earlier, target, previous, selected = queue
    first = Task(
        project=earlier.project, name="最早未完成任务", task_type="test",
        requires_instrument=True, status="scheduled",
    )
    db.add(first)
    db.flush()
    db.add(TimeSlot(
        task_id=first.id, instrument_id=previous.instrument_id,
        plan_start=previous.plan_start - timedelta(days=1),
        plan_end=previous.plan_start - timedelta(hours=1), status="scheduled",
    ))
    db.commit()

    with pytest.raises(TaskExecutionInvalidError, match="最早未完成任务"):
        start_task_execution(db, selected.id)


def test_earlier_slot_of_same_task_does_not_block_resume(queue):
    db, earlier, target, previous, selected = queue
    previous.task_id = target.id
    target.status = selected.status = "paused"
    db.commit()

    start_task_execution(db, selected.id, started_at=selected.plan_start)

    assert target.status == "running"


def test_paused_target_without_execution_history_still_checks_queue_order(queue):
    db, earlier, target, previous, selected = queue
    target.status = selected.status = "paused"
    db.commit()

    with pytest.raises(TaskExecutionInvalidError, match="前序任务.*尚未完成"):
        start_task_execution(db, selected.id, started_at=selected.plan_start)


def record_paused_execution(db, target, selected):
    target.status = selected.status = "paused"
    target.executed_minutes = 60
    history = TimeSlot(
        task_id=target.id, instrument_id=selected.instrument_id,
        plan_start=selected.plan_start - timedelta(days=1, hours=1),
        plan_end=selected.plan_start - timedelta(days=1),
        actual_start=selected.plan_start - timedelta(days=1, hours=1),
        actual_end=selected.plan_start - timedelta(days=1),
        status="completed", lifecycle_status="superseded",
    )
    db.add(history)
    db.flush()
    db.add(TaskExecutionSegment(
        task_id=target.id, slot_id=history.id, instrument_id=selected.instrument_id,
        started_at=history.actual_start, ended_at=history.actual_end, end_reason="pause",
    ))
    db.commit()
    return history


@pytest.mark.parametrize("history_source", ["slot", "segment", "both"])
def test_started_paused_task_obeys_unfinished_earlier_queue(queue, history_source):
    db, earlier, target, previous, selected = queue
    history = record_paused_execution(db, target, selected)
    if history_source == "slot":
        db.query(TaskExecutionSegment).delete()
    elif history_source == "segment":
        history.actual_start = history.actual_end = None
    db.commit()
    previous_plan = (previous.plan_start, previous.plan_end)

    with pytest.raises(TaskExecutionInvalidError, match="前序任务.*尚未完成"):
        execute_transaction(db, lambda: start_task_execution(db, selected.id, started_at=selected.plan_start))

    assert target.status == selected.status == "paused"
    assert selected.lifecycle_status == previous.lifecycle_status == "active"
    assert (previous.plan_start, previous.plan_end) == previous_plan
    assert selected.actual_start is None
    assert target.executed_minutes == 60
    assert db.query(TaskExecutionSegment).filter_by(ended_at=None).count() == 0


def test_paused_task_starts_after_previous_task_completes_without_replanning(queue):
    db, earlier, target, previous, selected = queue
    history = record_paused_execution(db, target, selected)
    history_times = (history.actual_start, history.actual_end)
    previous_plan = (previous.plan_start, previous.plan_end)
    selected_plan = (selected.plan_start, selected.plan_end)
    earlier.status = "done"
    db.commit()

    start_task_execution(db, selected.id, started_at=selected.plan_start)
    db.flush()

    assert target.status == selected.status == "running"
    assert target.executed_minutes == 60
    assert (history.actual_start, history.actual_end) == history_times
    assert (previous.plan_start, previous.plan_end) == previous_plan
    assert (selected.plan_start, selected.plan_end) == selected_plan
    segments = db.query(TaskExecutionSegment).filter_by(task_id=target.id).all()
    assert len(segments) == 2
    assert sum(segment.ended_at is None for segment in segments) == 1
    with pytest.raises(TaskExecutionInvalidError, match="已经开始|未结束的执行记录"):
        start_task_execution(db, selected.id, started_at=selected.plan_start)


@pytest.mark.parametrize("blocker", ["occupied", "fault", "dependency", "open_segment", "open_slot"])
def test_paused_resume_keeps_execution_safety_checks(queue, blocker):
    db, earlier, target, previous, selected = queue
    history = record_paused_execution(db, target, selected)
    if blocker == "occupied":
        earlier.status = previous.status = "running"
        previous.actual_start = previous.plan_start
        previous.plan_start = selected.plan_end
        previous.plan_end = selected.plan_end + timedelta(hours=1)
        message = "仪器当前任务.*尚未结束"
    elif blocker == "fault":
        db.get(Instrument, selected.instrument_id).status = "fault"
        message = "故障状态"
    elif blocker == "dependency":
        db.add(TaskDependency(task_id=target.id, predecessor_id=earlier.id))
        message = "前置任务.*尚未完成"
    elif blocker == "open_segment":
        db.query(TaskExecutionSegment).filter_by(task_id=target.id).one().ended_at = None
        message = "未结束的执行记录"
    else:
        history.lifecycle_status = "active"
        history.actual_end = None
        message = "暂停状态不完整"
    db.commit()

    with pytest.raises(TaskExecutionInvalidError, match=message):
        execute_transaction(db, lambda: start_task_execution(db, selected.id, started_at=selected.plan_start))

    assert target.status == selected.status == "paused"
    assert selected.actual_start is None


def test_explicit_queue_insert_can_start_after_pause(queue):
    db, earlier, target, previous, selected = queue
    earlier.status = previous.status = "paused"
    db.commit()

    start_task_execution(db, selected.id, allow_queue_insert=True, started_at=selected.plan_start)

    assert target.status == "running"


def test_fault_resume_does_not_bypass_queue_order(queue):
    db, earlier, target, previous, selected = queue
    target.status = selected.status = "paused"
    db.commit()

    resumed = resume_fault_interrupted_tasks(db, {target.id}, selected.plan_start)

    assert resumed == []
    assert target.status == "paused"
    assert selected.actual_start is None
    assert db.query(TaskExecutionSegment).count() == 0


def test_closed_slot_without_remaining_plan_requires_rescheduling(queue):
    db, earlier, target, previous, selected = queue
    earlier.status = "done"
    target.status = selected.status = "paused"
    selected.actual_start = selected.plan_start
    selected.actual_end = selected.plan_end
    db.commit()

    assert paused_task_has_no_future_slot(target, selected.plan_start)
    with pytest.raises(TaskExecutionInvalidError, match="没有可开始.*重新排程"):
        start_task_execution(db, selected.id, started_at=selected.plan_start)
    assert selected.actual_end == selected.plan_end
