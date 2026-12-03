"""预测候选任务统一查询，读取旧结果时可限定任务范围。"""

from sqlalchemy import select
from sqlalchemy.orm import aliased, joinedload

from app.models import Instrument, Project, Task, TaskDependency, TimeSlot


def forecast_tasks_by_ids(db, task_ids):
    return {
        task.id: task
        for task in db.query(Task).options(joinedload(Task.parent)).filter(Task.id.in_(task_ids)).all()
    }


def eligible_forecast_tasks(db, task_ids, inactive_project_statuses):
    blocked = select(Task.id.label("task_id")).where(
        Task.is_external_gate.is_(True), Task.gate_status != "approved",
    ).cte("pending_approval_descendants", recursive=True)
    # UNION 去重，依赖图异常成环时也能终止遍历。
    blocked = blocked.union(select(TaskDependency.task_id).join(
        blocked, TaskDependency.predecessor_id == blocked.c.task_id,
    ))
    child = aliased(Task)
    scheduled = select(TimeSlot.id).where(
        TimeSlot.task_id == Task.id, TimeSlot.lifecycle_status == "active",
    ).correlate(Task).exists()
    has_children = select(child.id).where(child.parent_id == Task.id).correlate(Task).exists()
    query = db.query(Task).join(Project).filter(
        Task.id.in_(select(blocked.c.task_id)), ~scheduled, ~has_children,
        Project.status.notin_(inactive_project_statuses), Task.is_external_gate.is_(False),
        Task.status.notin_(["completed", "done", "cancelled"]),
    )
    if task_ids is not None:
        query = query.filter(Task.id.in_(task_ids))
    return query.all()


def other_project_task_ids(db, project_ids, selected):
    return {task_id for task_id, in db.query(Task.id).filter(
        Task.project_id.in_(project_ids), ~Task.id.in_(selected),
    ).all()}


def instrument_forecast_start_bounds(db, tasks, predecessors):
    """Bound each forecast task by the last formal slot on its possible instrument."""
    all_instrument_ids = {instrument_id for instrument_id, in db.query(Instrument.id).all()}
    by_id = {task.id: task for task in tasks}
    instrument_ids_by_task = {}
    relevant_instrument_ids = set()
    for task in tasks:
        instrument_ids = {int(item) for item in task.instrument_ids or ()}
        if task.requires_instrument and not instrument_ids:
            instrument_ids = all_instrument_ids
        elif not task.requires_instrument:
            instrument_ids = {
                int(instrument_id)
                for previous_id in predecessors.get(task.id, ())
                if (previous := by_id.get(previous_id)) is not None
                for instrument_id in previous.instrument_ids or ()
            }
        instrument_ids_by_task[task.id] = instrument_ids
        relevant_instrument_ids.update(instrument_ids)
    if not relevant_instrument_ids:
        return {}
    rows = db.query(TimeSlot.instrument_id, TimeSlot.plan_end).filter(
        TimeSlot.instrument_id.in_(relevant_instrument_ids),
        TimeSlot.lifecycle_status == "active",
        TimeSlot.status.in_(["scheduled", "running", "paused", "blocked", "interrupted"]),
        TimeSlot.tier.in_(["frozen", "confirmed"]),
        TimeSlot.plan_end.isnot(None),
    ).all()
    ends = {}
    for instrument_id, plan_end in rows:
        ends[instrument_id] = max(ends.get(instrument_id, plan_end), plan_end)
    return {
        task_id: max(ends[instrument_id] for instrument_id in instrument_ids if instrument_id in ends)
        for task_id, instrument_ids in instrument_ids_by_task.items()
        if any(instrument_id in ends for instrument_id in instrument_ids)
    }
