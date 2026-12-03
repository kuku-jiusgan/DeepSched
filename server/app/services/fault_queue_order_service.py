"""故障顺延时保留资源队列，并先安排业务前置任务。"""

from datetime import datetime

from app.domain.instrument_fault import InstrumentFaultScheduleConflict
from app.models import Task


def ordered_fault_snapshots(snapshots_by_task: dict, tasks: dict[int, Task]) -> list[list[dict]]:
    remaining = dict(snapshots_by_task)
    ordered = []
    while remaining:
        ready = [
            task_id for task_id in remaining
            if not any(dependency.predecessor_id in remaining for dependency in tasks[task_id].predecessors)
        ]
        if not ready:
            raise InstrumentFaultScheduleConflict("故障重排任务存在循环依赖", {})
        task_id = min(ready, key=lambda value: (remaining[value][0]["plan_start"], value))
        ordered.append(remaining.pop(task_id))
    return ordered


def _resource_keys(task: Task, snapshots: list[dict]) -> set[tuple[str, int]]:
    instrument_ids = {snapshot["instrument_id"] for snapshot in snapshots if snapshot["instrument_id"] is not None}
    if len(instrument_ids) > 1:
        raise InstrumentFaultScheduleConflict(f"任务【{task.name}】分配了多台仪器，无法确定故障顺延队列", {})
    keys = {("instrument", instrument_id) for instrument_id in instrument_ids}
    if task.requires_human and task.assignee_id is not None:
        keys.add(("assignee", task.assignee_id))
    return keys


def resource_ready_at(task: Task, snapshots: list[dict], resource_ends: dict, repaired_at: datetime) -> datetime:
    return max([repaired_at, *(resource_ends[key] for key in _resource_keys(task, snapshots) if key in resource_ends)])


def reserve_resources(task: Task, snapshots: list[dict], resource_ends: dict, end: datetime) -> None:
    for key in _resource_keys(task, snapshots):
        resource_ends[key] = end
