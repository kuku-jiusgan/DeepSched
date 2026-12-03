from datetime import date, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import AuditLog, Project, Task, TaskExecutionSegment, TimeSlot, User
from app.services.schedule_delay_service import ScheduleDelayInvalidError, report_task_delay
from app.services.workspace_service import get_workspace_agenda, get_workspace_tasks


@pytest.fixture
def delay_task():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        owner = User(username="delay-owner", display_name="分析员", role="分析员", is_active=True)
        project = Project(code="DELAY-START", name="延期校验项目")
        task = Task(project=project, assignee=owner, name="方法验证", task_type="test", status="scheduled")
        slot = TimeSlot(
            task=task, plan_start=datetime(2026, 7, 13, 8, 30),
            plan_end=datetime(2026, 7, 13, 9, 30), status="scheduled",
        )
        db.add_all([owner, project, task, slot])
        db.commit()
        yield db, task, slot, owner
    engine.dispose()


@pytest.mark.parametrize("status", ["scheduled", "pending", "running", "paused", "interrupted"])
def test_no_actual_start_rejected_before_mutation(delay_task, status):
    db, task, slot, _ = delay_task
    task.status = status
    db.commit()
    original_end = slot.plan_end
    with patch("app.services.schedule_delay_service.mark_task_delayed") as mark:
        with pytest.raises(ScheduleDelayInvalidError, match="任务尚未开始，不能延期使用"):
            report_task_delay(db, slot.id, 24, "插入样品检测")
    mark.assert_not_called()
    assert task.status == status
    assert task.delay_status == "not_delayed"
    assert task.additional_planned_minutes == 0
    assert slot.plan_end == original_end
    assert db.query(AuditLog).count() == 0
    assert db.query(TimeSlot).count() == 1


@pytest.mark.parametrize("evidence", ["slot", "execution_segment"])
def test_started_task_can_delay_future_continuation(delay_task, evidence):
    db, task, continuation, _ = delay_task
    history = TimeSlot(
        task=task, plan_start=datetime(2026, 7, 10, 8, 30),
        plan_end=datetime(2026, 7, 10, 9, 30), status="completed",
        lifecycle_status="superseded",
    )
    db.add(history)
    db.flush()
    if evidence == "slot":
        history.actual_start = history.plan_start
        history.actual_end = history.plan_end
    else:
        db.add(TaskExecutionSegment(
            task=task, slot_id=history.id, started_at=history.plan_start,
            ended_at=history.plan_end, end_reason="paused",
        ))
    task.status = "paused"
    db.commit()
    result = report_task_delay(db, continuation.id, 1, "实验延期")
    assert result["status"] == "ok"
    assert task.additional_planned_minutes == 60
    assert task.status == "paused"


@pytest.mark.parametrize("started", [False, True])
def test_workspace_and_agenda_share_delay_eligibility(delay_task, started):
    db, task, slot, owner = delay_task
    if started:
        slot.actual_start = slot.plan_start
    db.commit()
    workspace = get_workspace_tasks(db, owner, now=datetime(2026, 7, 13, 10))
    agenda = get_workspace_agenda(db, owner, date(2026, 7, 13), date(2026, 7, 13))
    assert workspace[0].can_report_delay is started
    assert agenda.items[0].can_report_delay is started
