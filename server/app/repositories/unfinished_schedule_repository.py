"""启动顺序和故障重排共用的未完成排程查询。"""

from app.domain.task_status import COMPLETED_TASK_STATUSES
from app.models import Task, TimeSlot


UNFINISHED_SLOT_STATUSES = ("pending", "scheduled", "running", "paused", "blocked", "interrupted")


def unfinished_slot_query(db):
    return db.query(TimeSlot).join(Task, Task.id == TimeSlot.task_id).filter(
        TimeSlot.lifecycle_status == "active",
        TimeSlot.status.in_(UNFINISHED_SLOT_STATUSES),
        TimeSlot.actual_end.is_(None),
        TimeSlot.plan_end > TimeSlot.plan_start,
        Task.status.notin_(COMPLETED_TASK_STATUSES),
    )


def unstarted_slots(db, task_ids: set[int]) -> list[TimeSlot]:
    return unfinished_slot_query(db).filter(
        TimeSlot.task_id.in_(task_ids), TimeSlot.actual_start.is_(None),
    ).order_by(TimeSlot.plan_start, TimeSlot.id).all()


def instrument_unfinished_slots(db, instrument_id: int) -> list[TimeSlot]:
    return unfinished_slot_query(db).filter(
        TimeSlot.instrument_id == instrument_id,
    ).order_by(TimeSlot.plan_start, TimeSlot.id).all()
