from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import AuditLog, Project, Task, TimeSlot, User
from app.services.workspace_service import get_workspace_tasks


@pytest.mark.parametrize("historical_slot_replaced", [False, True])
def test_workspace_shows_cumulative_hours_and_all_reasons(historical_slot_replaced):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        owner = User(username="owner", display_name="分析员", role="分析员", is_active=True)
        task = Task(
            project=Project(code="DISPLAY", name="延期展示项目"), assignee=owner,
            name="方案撰写", task_type="test", status="scheduled", delay_status="delayed",
            est_duration_hours=1, additional_planned_minutes=44 * 60,
        )
        historical = TimeSlot(
            task=task, plan_start=datetime(2026, 10, 20, 13, 30),
            plan_end=datetime(2026, 10, 22, 12, 30), status="scheduled",
            lifecycle_status="superseded" if historical_slot_replaced else "active",
        )
        current = TimeSlot(
            task=task, plan_start=datetime(2026, 10, 22, 13, 30),
            plan_end=datetime(2026, 10, 26, 12, 30), status="scheduled",
        )
        db.add_all([owner, task, historical, current])
        db.flush()
        for slot, hours, reason, reported_at in [
            (historical, 20, "插入样品检测", datetime(2026, 10, 20, 14, 36)),
            (current, 24, "插入单项检测", datetime(2026, 10, 22, 9)),
        ]:
            db.add(AuditLog(
                user_name="分析员", action="task_delay_reported", target_type="time_slot",
                target_id=slot.id, created_at=reported_at,
                detail={"task_id": task.id, "delay_hours": hours, "reason": reason},
            ))
        db.commit()

        result = get_workspace_tasks(db, owner, datetime(2026, 10, 22, 15))[0]

        assert result.delay.hours == 44
        assert result.delay.reason == "插入样品检测；插入单项检测"
        assert result.delay.reported_at == datetime(2026, 10, 22, 9)
        assert result.est_duration_hours == 45
        assert task.additional_planned_minutes == 44 * 60
    engine.dispose()
