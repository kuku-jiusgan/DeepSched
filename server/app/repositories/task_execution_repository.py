from sqlalchemy import and_, or_
from sqlalchemy.orm import joinedload

from app.models import Task, TimeSlot
from app.repositories.unfinished_schedule_repository import unfinished_slot_query


def lock_task(db, task_id: int):
    """Lock one task for execution-state transitions.

    SQLite does not support SELECT FOR UPDATE, so unit tests use a plain query.
    Production MySQL keeps the row lock until the surrounding transaction ends.
    """
    query = db.query(Task).filter(Task.id == task_id)
    if db.get_bind().dialect.name == "sqlite":
        return query.first()
    return query.with_for_update().first()


def earliest_unfinished_instrument_slot(db, slot: TimeSlot) -> TimeSlot | None:
    """查询同一仪器上排在目标之前、尚未执行结束的有效时间槽。"""
    return (
        unfinished_slot_query(db)
        .filter(
            TimeSlot.instrument_id == slot.instrument_id,
            TimeSlot.task_id != slot.task_id,
            or_(
                TimeSlot.plan_start < slot.plan_start,
                and_(TimeSlot.plan_start == slot.plan_start, TimeSlot.id < slot.id),
            ),
        )
        .order_by(TimeSlot.plan_start, TimeSlot.id)
        .first()
    )


def start_resource_slots(db, task: Task, instrument_ids: set[int]) -> list[TimeSlot]:
    resources = []
    if task.requires_instrument and instrument_ids:
        resources.append(TimeSlot.instrument_id.in_(instrument_ids))
    if task.requires_human and task.assignee_id is not None:
        resources.append(and_(
            Task.requires_human.is_(True), Task.assignee_id == task.assignee_id,
        ))
    if not resources:
        return []
    return db.query(TimeSlot).join(Task).options(joinedload(TimeSlot.task)).filter(
        or_(*resources),
        TimeSlot.task_id != task.id,
        TimeSlot.lifecycle_status == "active",
        TimeSlot.status.in_(["scheduled", "running", "paused", "blocked", "interrupted"]),
        Task.status.notin_(["done", "completed"]),
    ).order_by(TimeSlot.plan_start, TimeSlot.id).all()
