"""区分正式排程、待签批预测和立即签批产能校验的任务范围。"""

from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Literal

from app.services.approval_gate_graph_service import unapproved_gate_context
from app.services.planning_problem import TaskView, build_task_views
from app.services.scheduler_data import load_scheduler_data


ApprovalPlanningMode = Literal["formal", "forecast", "immediate"]
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ApprovalTaskScope:
    tasks: tuple[TaskView, ...]
    bounds: dict[int, datetime]
    forecast_task_ids: set[int]
    blocked_task_names: tuple[str, ...]


def load_approval_task_scope(
    db,
    *,
    approval_mode: ApprovalPlanningMode,
    project_ids,
    task_ids,
    excluded_task_ids,
    replaceable_task_ids,
    occupancy_project_ids,
    occupancy_resource_scoped: bool,
) -> ApprovalTaskScope:
    if approval_mode not in {"formal", "forecast", "immediate"}:
        raise ValueError("未知的签批排程模式")
    tasks, _ = load_scheduler_data(
        db, project_ids, task_ids, excluded_task_ids, replaceable_task_ids,
        occupancy_project_ids=occupancy_project_ids,
        occupancy_resource_scoped=occupancy_resource_scoped,
        include_pending_approval_tasks=approval_mode != "formal",
    )
    bounds, forecast_ids = unapproved_gate_context(
        db, tasks, assume_immediate_approval=approval_mode == "immediate",
    )
    if forecast_ids:
        _logger.info(
            "scheduler_approval_scope mode=%s pending_tasks=%s",
            approval_mode, sorted(forecast_ids),
        )
    blocked_names = ()
    if approval_mode == "formal":
        selected_ids = set(task_ids or ())
        blocked_names = tuple(task.name for task in tasks if task.id in selected_ids & forecast_ids)
        # 依据签批依赖判断，不能仅凭任务状态放行历史 pending 任务。
        tasks = [task for task in tasks if task.id not in forecast_ids]
        bounds = {task_id: bound for task_id, bound in bounds.items() if task_id not in forecast_ids}
        forecast_ids = set()
    return ApprovalTaskScope(build_task_views(tasks), bounds, forecast_ids, blocked_names)
