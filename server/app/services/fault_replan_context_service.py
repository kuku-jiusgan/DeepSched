from __future__ import annotations

from datetime import datetime

from app.domain.instrument_fault import InstrumentFaultScheduleConflict
from app.models import Task
from app.services.task_progress_service import remaining_task_minutes


def fault_remaining_minutes(task: Task) -> int:
    if task.est_duration_hours is None or task.est_duration_hours <= 0:
        raise InstrumentFaultScheduleConflict(f"任务【{task.name}】缺少有效的预计工时，无法重排", {})
    remaining = remaining_task_minutes(task)
    if remaining <= 0:
        raise InstrumentFaultScheduleConflict(f"任务【{task.name}】剩余工时为零，请先确认任务完成状态", {})
    return remaining


def build_fault_replan_context(
    db,
    task_ids: set[int],
    reported_at: datetime,
    estimated_resolved_at: datetime,
) -> dict:
    if not task_ids:
        return {
            "task_ids": set(),
            "remaining_duration_minutes": {},
            "earliest_start_bounds": {},
            "planning_start_at": reported_at,
            "replaceable_after": reported_at,
        }
    tasks = db.query(Task).filter(Task.id.in_(task_ids)).order_by(Task.id).all()
    if {task.id for task in tasks} != task_ids:
        raise InstrumentFaultScheduleConflict("故障重排任务不存在", {})
    remaining = {task.id: fault_remaining_minutes(task) for task in tasks}
    return {
        "task_ids": set(task_ids),
        "remaining_duration_minutes": remaining,
        "earliest_start_bounds": {task_id: estimated_resolved_at for task_id in task_ids},
        "planning_start_at": reported_at,
        # 未执行的过期槽也要替换，已发生的时间槽由实际时间字段保护。
        "replaceable_after": None,
    }
