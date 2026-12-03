"""按有效前置依赖确定预测范围，不以项目中的其他排程作为依据。"""

import logging
from datetime import datetime

from app.domain.task_hierarchy import top_level_task_name
from app.domain.task_status import COMPLETED_TASK_STATUSES
from app.models import Task
from app.repositories.pending_approval_task_repository import forecast_tasks_by_ids
from app.services.scheduler_data import load_task_children
from app.services.scheduler_helpers import build_dependencies
from app.services.scheduler_predecessor_bounds import load_missing_predecessor_ends


_logger = logging.getLogger(__name__)


def forecast_task_reference(task: Task) -> str:
    names = [task.project.code, top_level_task_name(task), task.name]
    return " / ".join(name for name in names if name)


def ready_forecast_tasks(db, tasks: list[Task]) -> tuple[list[Task], dict[int, set[int]]]:
    dependencies = build_dependencies(tasks, load_task_children(db, tasks))
    predecessors: dict[int, set[int]] = {}
    for task_id, previous_id in dependencies:
        predecessors.setdefault(task_id, set()).add(previous_id)
    selected = {task.id for task in tasks}
    external_ids = {previous for _, previous in dependencies} - selected
    ends = load_missing_predecessor_ends(db, external_ids, datetime.now())
    missing = forecast_tasks_by_ids(db, external_ids - ends.keys())
    # 已完成却缺少实际结束时间属于数据异常，保留到分组校验并明确报错。
    unavailable = {task_id for task_id, task in missing.items()
                   if task.status in {"pending", "waiting_external"}}
    while True:
        blocked = {task_id for task_id in selected
                   if predecessors.get(task_id, set()).intersection(unavailable)}
        if not blocked:
            break
        selected.difference_update(blocked)
        unavailable.update(blocked)
    excluded = {task.id for task in tasks} - selected
    if excluded:
        _logger.info("pending_approval_forecast_not_ready tasks=%s predecessors=%s",
                     sorted(excluded), sorted(missing))
    return [task for task in tasks if task.id in selected], predecessors


def missing_predecessor_message(db, predecessor_ids: set[int]) -> str:
    tasks = forecast_tasks_by_ids(db, predecessor_ids)
    details = []
    for task_id in sorted(predecessor_ids):
        task = tasks[task_id]
        reason = ("已完成但缺少有效实际结束时间" if task.status in COMPLETED_TASK_STATUSES
                  else "缺少有效正式排程结束时间")
        details.append(f"{forecast_task_reference(task)}：{reason}")
    return "；".join(details)
