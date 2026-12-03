import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.domain.errors import DomainValidationError
from app.models import Task, TimeSlot
from app.services.workspace_command_service import complete_workspace_task


class WorkspaceCommandServiceTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()

    def tearDown(self):
        self.db.close()

    def test_unstarted_task_cannot_be_completed(self):
        task = Task(project_id=1, name="方法开发", task_type="test", status="scheduled")
        self.db.add(task)
        self.db.flush()
        slot = TimeSlot(
            task_id=task.id,
            plan_start=datetime(2026, 8, 6, 13, 30),
            plan_end=datetime(2026, 8, 6, 20, 0),
            status="scheduled",
        )
        self.db.add(slot)
        self.db.commit()

        with self.assertRaisesRegex(DomainValidationError, "任务尚未开始"):
            complete_workspace_task(self.db, slot.id, True)

    def test_paused_task_without_future_slot_can_be_completed_before_full_progress(self):
        task = Task(
            project_id=1, name="方法开发", task_type="test", status="paused",
            est_duration_hours=10, executed_minutes=586,
        )
        self.db.add(task)
        self.db.flush()
        slot = TimeSlot(
            task_id=task.id,
            plan_start=datetime(2026, 10, 19, 13, 0),
            plan_end=datetime(2026, 10, 19, 13, 30),
            actual_start=datetime(2026, 10, 19, 9, 0),
            actual_end=datetime(2026, 10, 19, 9, 30),
            status="paused",
        )
        self.db.add(slot)
        self.db.commit()

        with patch(
            "app.services.workspace_command_service.complete_task_and_shift",
            return_value={"status": "ok", "message": "任务已完成"},
        ) as complete:
            result = complete_workspace_task(self.db, slot.id, False)

        self.assertEqual("ok", result["status"])
        complete.assert_called_once()

    def test_paused_task_with_future_slot_still_requires_full_progress(self):
        task = Task(
            project_id=1, name="方法开发", task_type="test", status="paused",
            est_duration_hours=10, executed_minutes=586,
        )
        self.db.add(task)
        self.db.flush()
        slot = TimeSlot(
            task_id=task.id,
            plan_start=datetime.now() + timedelta(days=1),
            plan_end=datetime.now() + timedelta(days=1, minutes=30),
            actual_start=datetime(2026, 10, 19, 9, 0),
            actual_end=datetime(2026, 10, 19, 9, 30),
            status="paused",
        )
        self.db.add(slot)
        self.db.commit()

        with self.assertRaisesRegex(DomainValidationError, "任务尚未开始"):
            complete_workspace_task(self.db, slot.id, False)


if __name__ == "__main__":
    unittest.main()
