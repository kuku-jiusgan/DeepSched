import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import Instrument, TimeSlot
from app.services.instrument_fault_schedule_service import shift_faulted_instrument_slots


def working_options(_db, start: datetime) -> dict:
    return {
        "day_start_minutes": 0,
        "day_end_minutes": 24 * 60,
        "include_weekends": True,
        "include_holidays": True,
        "horizon_end": start + timedelta(days=30),
        "calendar_days": {},
    }



class FaultScheduleTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()

    def tearDown(self):
        self.db.close()

    def _shift(self, instrument: Instrument, reported_at: datetime, estimated_resolved_at: datetime) -> dict:
        with patch(
            "app.services.instrument_fault_schedule_service._load_working_options",
            side_effect=working_options,
        ), patch(
            "app.services.instrument_fault_notification_service.push_by_rule",
            return_value=0,
        ), patch(
            "app.services.instrument_fault_schedule_service.notify_rescheduled_tasks_delayed",
        ):
            return shift_faulted_instrument_slots(
                self.db,
                instrument,
                reported_at,
                estimated_resolved_at,
            )

    def _only_slot(self, task_id: int) -> TimeSlot:
        return self.db.query(TimeSlot).filter(
            TimeSlot.task_id == task_id,
            TimeSlot.lifecycle_status == "active",
        ).one()
