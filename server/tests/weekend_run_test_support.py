import unittest
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models import Instrument, Project, Task, User
from app.schemas.weekend_run_schemas import WeekendRunInput
from app.services.instrument_utilization_service import invalidate_utilization_cache
from app.services.calendar_service import ensure_calendar_year


class WeekendRunTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        ensure_calendar_year(self.db, 2026)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)
        invalidate_utilization_cache()
        self.addCleanup(invalidate_utilization_cache)
        self.instrument = Instrument(code="WK-001", name="液相色谱仪", availability_status="available")
        self.user = User(username="weekend", display_name="周末技术员", role="技术员", is_active=True)
        self.project = Project(code="WK-P", name="周末工时测试项目")
        self.db.add_all([self.instrument, self.user, self.project])
        self.db.flush()
        self.task = Task(project_id=self.project.id, name="方法开发", task_type="test", status="running", assignee_id=self.user.id)
        self.db.add(self.task)
        self.db.commit()

    def input(self, start=None, end=None, **changes):
        return WeekendRunInput(
            instrument_id=changes.get("instrument_id", self.instrument.id),
            operator_id=changes.get("operator_id", self.user.id),
            started_at=start or datetime(2026, 8, 1, 9),
            ended_at=end or datetime(2026, 8, 1, 12),
        )
