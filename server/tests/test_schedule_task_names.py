from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.schedules import list_timeslots
from app.core.database import Base
from app.domain.errors import DomainConflictError
from app.domain.task_hierarchy import top_level_task_name
from app.models import Instrument, Project, Task, TimeSlot


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_timeslot_keeps_task_name_and_returns_top_level_name(depth):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with sessionmaker(bind=engine)() as db:
            project = Project(code="TEST", name="测试项目")
            instrument = Instrument(code="I-1", name="测试仪器")
            db.add_all([project, instrument])
            db.flush()
            parent = None
            for index in range(depth):
                parent = Task(
                    project_id=project.id,
                    name="GCMS" if index == 0 else "验证阶段",
                    task_type="group", parent=parent,
                )
                db.add(parent)
            task = Task(
                project_id=project.id, name="方法开发", task_type="test", parent=parent,
            )
            db.add(task)
            db.flush()
            db.add(TimeSlot(
                task_id=task.id, instrument_id=instrument.id,
                plan_start=datetime(2026, 10, 15, 8, 30),
                plan_end=datetime(2026, 10, 15, 12, 30),
                status="scheduled", tier="confirmed",
            ))
            db.commit()
            db.expire_all()

            output = list_timeslots(
                start_date=None, end_date=None, instrument_id=None,
                project_id=None, tier=None, db=db,
            )

            assert len(output) == 1
            assert output[0].task_name == "方法开发"
            expected_name = "GCMS" if depth else None
            assert output[0].model_dump()["top_level_task_name"] == expected_name
    finally:
        engine.dispose()


def test_task_hierarchy_rejects_cycles():
    first = Task(id=1, name="GCMS", task_type="group", project_id=1)
    second = Task(id=2, name="方法开发", task_type="test", project_id=1)
    first.parent = second
    second.parent = first

    with pytest.raises(DomainConflictError, match="循环"):
        top_level_task_name(second)
