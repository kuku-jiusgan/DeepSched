from sqlalchemy.orm import joinedload

from app.models import Task, TaskExecutionSegment, TimeSlot, User


def load_actual_hours_records(db, task_ids: set[int]):
    segments = db.query(TaskExecutionSegment).options(
        joinedload(TaskExecutionSegment.task).joinedload(Task.project),
    ).filter(TaskExecutionSegment.task_id.in_(task_ids)).all()
    slots = db.query(TimeSlot).filter(TimeSlot.task_id.in_(task_ids)).all()
    tasks = db.query(Task).filter(Task.id.in_(task_ids)).all()
    return tasks, segments, slots


def load_operator_names(db, operator_ids: set[int]) -> dict[int, str]:
    if not operator_ids:
        return {}
    users = db.query(User).filter(User.id.in_(operator_ids)).all()
    return {user.id: user.display_name for user in users}
