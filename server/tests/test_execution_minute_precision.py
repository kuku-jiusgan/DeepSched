"""分钟精度下的开始、暂停、恢复、完成和异常时间校验。"""

from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.domain.execution_time import ExecutionTimeError
from app.domain.resource_occupancy import slot_occupancy_range
from app.models import Instrument, Project, Task, TaskExecutionSegment, TimeSlot, User
from app.services.schedule_completion_service import complete_task_and_shift
from app.services.task_execution_service import start_task_execution
from app.services.task_pause_service import pause_and_switch_task
from app.services.workspace_command_service import interrupt_workspace_task
from app.services.instrument_fault_interruption_service import interrupt_running_tasks_on_instrument
from app.services.execution_segment_lifecycle_service import ExecutionSegmentStateError, close_slot_execution


@pytest.fixture
def context():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        operator = User(username="minute-tech", display_name="技术员", role="技术员")
        instrument = Instrument(code="MINUTE-I", name="分钟精度测试仪器")
        task = Task(
            project=Project(code="MINUTE", name="分钟精度测试项目"),
            name="方法开发", task_type="test", status="scheduled",
            requires_instrument=True, requires_human=False, est_duration_hours=2,
        )
        slot = TimeSlot(
            task=task, instrument=instrument, status="scheduled", tier="confirmed",
            plan_start=datetime(2026, 11, 2, 16), plan_end=datetime(2026, 11, 2, 18),
        )
        db.add_all([operator, slot])
        db.commit()
        yield db, task, slot, operator
    engine.dispose()


def start(context):
    db, task, slot, operator = context
    start_task_execution(db, slot.id, operator.id, started_at=datetime(2026, 11, 2, 16, 25, 24, 123456))
    db.flush()
    return db.query(TaskExecutionSegment).filter_by(task_id=task.id).one()


def test_same_minute_pause_resume_completion_preserves_history(context):
    db, task, slot, operator = context
    first = start(context)
    minute = datetime(2026, 11, 2, 16, 25)
    assert slot.actual_start == first.started_at == minute
    with patch("app.services.task_pause_service.datetime") as clock:
        clock.now.return_value = minute.replace(second=42, microsecond=123456)
        pause_and_switch_task(db, slot.id, "等待样品", operator)
    assert slot.actual_end == first.ended_at == minute
    assert slot_occupancy_range(slot, minute) is None

    start_task_execution(db, slot.id, operator.id, started_at=minute.replace(second=50))
    resumed = db.query(TimeSlot).filter_by(task_id=task.id, status="running").one()
    result = complete_task_and_shift(
        db, task.id, actual_end_time=minute.replace(second=59),
        completed_slot_id=resumed.id, release_instrument=False,
    )
    assert result["status"] == "ok"
    assert resumed.actual_start == resumed.actual_end == minute
    assert first.ended_at == slot.actual_end == minute
    assert first.end_reason == "paused"
    assert slot.lifecycle_status == "superseded"
    assert all(segment.started_at == segment.ended_at == minute for segment in task.execution_segments)


def test_completing_a_paused_task_preserves_selected_history(context):
    db, task, slot, _ = context
    segment = start(context)
    slot.actual_end = segment.ended_at = datetime(2026, 11, 2, 16, 40)
    segment.end_reason = "paused"
    slot.status = task.status = "paused"
    db.flush()
    original = (slot.actual_start, slot.actual_end, segment.started_at, segment.ended_at)

    result = complete_task_and_shift(
        db, task.id, actual_end_time=datetime(2026, 11, 2, 17, 10, 35),
        completed_slot_id=slot.id, release_instrument=False,
    )

    assert result["status"] == "ok"
    assert (slot.actual_start, slot.actual_end, segment.started_at, segment.ended_at) == original


def test_completion_rejects_end_before_start_without_changing_state(context):
    db, task, slot, _ = context
    segment = start(context)
    with pytest.raises(ExecutionTimeError, match="结束时间不能早于"):
        complete_task_and_shift(db, task.id, actual_end_time=datetime(2026, 11, 2, 16, 24, 59))
    assert task.status == slot.status == "running"
    assert slot.actual_end is segment.ended_at is None


def test_interruption_closes_execution_record_at_same_minute(context):
    db, task, slot, _ = context
    segment = start(context)
    minute = datetime(2026, 11, 2, 16, 25)
    with patch("app.services.workspace_command_service.datetime") as clock:
        clock.now.return_value = minute.replace(second=42)
        interrupt_workspace_task(db, slot.id)
    assert slot.actual_end == segment.ended_at == minute
    assert segment.end_reason == "interrupted"
    assert task.status == "blocked"


def test_instrument_fault_uses_minute_for_slot_and_segment(context):
    db, task, slot, _ = context
    segment = start(context)
    minute = datetime(2026, 11, 2, 16, 25)
    interrupted = interrupt_running_tasks_on_instrument(
        db, slot.instrument_id, minute.replace(second=42), "仪器故障",
    )
    assert interrupted == [task]
    assert slot.actual_end == segment.ended_at == minute
    assert segment.end_reason == "instrument_fault"


def test_legacy_slot_and_segment_starts_normalize_together(context):
    db, task, slot, _ = context
    segment = start(context)
    slot.actual_start = segment.started_at = datetime(2026, 11, 2, 16, 25, 24)
    complete_task_and_shift(
        db, task.id, actual_end_time=datetime(2026, 11, 2, 16, 25, 42), release_instrument=False,
    )
    assert slot.actual_start == segment.started_at == datetime(2026, 11, 2, 16, 25)
    assert slot.actual_end == segment.ended_at == datetime(2026, 11, 2, 16, 25)


def test_negative_actual_occupancy_is_an_explicit_error(context):
    _, _, slot, _ = context
    slot.actual_start = datetime(2026, 11, 2, 16, 25)
    slot.actual_end = datetime(2026, 11, 2, 16, 24)
    with pytest.raises(ExecutionTimeError, match="资源占用结束时间早于开始时间"):
        slot_occupancy_range(slot, datetime(2026, 11, 2, 17))


def test_closed_slot_rejects_overwrite_of_actual_end(context):
    _, _, slot, _ = context
    slot.actual_start = datetime(2026, 11, 2, 16, 25)
    slot.actual_end = datetime(2026, 11, 2, 16, 40)
    with pytest.raises(ExecutionSegmentStateError, match="已经结束"):
        close_slot_execution(slot, datetime(2026, 11, 2, 17))
    assert slot.actual_end == datetime(2026, 11, 2, 16, 40)
