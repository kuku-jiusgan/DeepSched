from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import Instrument, Project, Task, TaskExecutionSegment, TimeSlot, User
from app.services.schedule_night_run_service import record_night_run, ScheduleNightRunInvalidError
from app.services.workspace_service import get_workspace_tasks


@pytest.fixture
def early_start_context():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        owner = User(id=1, username="analyst", display_name="负责人", role="技术员", is_active=True)
        task = Task(id=1, project_id=1, name="方法开发", task_type="test", status="running", assignee_id=1)
        source = TimeSlot(
            id=1, task_id=1, instrument_id=1, status="running",
            plan_start=datetime(2026, 11, 10, 11, 30),
            plan_end=datetime(2026, 11, 10, 20),
            actual_start=datetime(2026, 11, 10, 11, 19),
        )
        tomorrow = TimeSlot(
            id=2, task_id=1, instrument_id=1, status="scheduled",
            plan_start=datetime(2026, 11, 11, 8, 30),
            plan_end=datetime(2026, 11, 11, 20),
        )
        db.add_all([
            owner, Project(id=1, code="TEST", name="测试项目"), task,
            Instrument(id=1, code="I-1", name="测试仪器", effective_work_end="20:00"),
            source, tomorrow,
            TaskExecutionSegment(task_id=1, slot_id=1, instrument_id=1, started_at=source.actual_start),
        ])
        db.commit()
        yield db, task, source, tomorrow, owner
    engine.dispose()


@pytest.mark.parametrize("now", [datetime(2026, 11, 10, 11, 19), datetime(2026, 11, 10, 11, 20)])
def test_early_started_slot_enables_workspace_action_and_registration(early_start_context, now):
    db, _, source, _, owner = early_start_context

    output = get_workspace_tasks(db, owner, now)[0]

    assert output.night_run.is_eligible
    assert output.night_run.slot_id == source.id
    assert output.night_run.start_at == datetime(2026, 11, 10, 20)
    night = record_night_run(db, source.id, 8, "20:00", "次日 08:30", now=now)
    assert night.plan_start == datetime(2026, 11, 10, 20)
    assert night.plan_end == datetime(2026, 11, 11, 4)
    assert night.status == "scheduled"
    assert source.plan_start == datetime(2026, 11, 10, 11, 30)
    assert source.actual_start == datetime(2026, 11, 10, 11, 19)


@pytest.mark.parametrize("state", ["not_started", "future_actual_start", "already_ended", "superseded"])
def test_future_slot_without_active_actual_execution_remains_disabled(early_start_context, state):
    db, _, source, _, owner = early_start_context
    now = datetime(2026, 11, 10, 11, 20)
    if state == "not_started":
        source.status = "scheduled"
        source.actual_start = None
    elif state == "future_actual_start":
        source.actual_start = datetime(2026, 11, 10, 11, 25)
    elif state == "already_ended":
        source.actual_end = now
    else:
        source.lifecycle_status = "superseded"

    output = get_workspace_tasks(db, owner, now)[0]

    assert not output.night_run.is_eligible
    assert output.night_run.slot_id is None
    with pytest.raises(ScheduleNightRunInvalidError, match="今日计划时段"):
        record_night_run(db, source.id, 8, "20:00", "次日 08:30", now=now)


def test_future_date_slot_is_rejected_after_early_start(early_start_context):
    db, _, _, tomorrow, _ = early_start_context

    with pytest.raises(ScheduleNightRunInvalidError, match="当天"):
        record_night_run(
            db, tomorrow.id, 8, "20:00", "次日 08:30", now=datetime(2026, 11, 10, 11, 20),
        )
