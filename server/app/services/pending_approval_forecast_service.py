"""待签批任务使用正式排程规则只读试算，不创建资源预留。"""

from __future__ import annotations

import logging
from datetime import datetime

from app.models import Task
from app.repositories.pending_approval_task_repository import (
    eligible_forecast_tasks,
    instrument_forecast_start_bounds, other_project_task_ids,
)
from app.services.approval_gate_errors import ApprovalGateInvalidError
from app.services.scheduler_data import INACTIVE_PROJECT_STATUSES
from app.services.pending_approval_preview_service import forecast_components, forecast_horizon_end
from app.services.pending_approval_request_service import shared_forecast
from app.services.pending_approval_forecast_errors import PartialForecastError
from app.services.pending_approval_scope_service import forecast_task_reference, ready_forecast_tasks
from app.services.task_progress_service import remaining_task_minutes


_logger = logging.getLogger(__name__)


def pending_approval_segments(db) -> list[dict]:
    """返回条件预测；没有预计签批时间时，假设前置完成后即可签批。"""
    return shared_forecast(db, lambda: _compute_segments(db))


def _compute_segments(db) -> list[dict]:
    tasks, predecessors = _forecast_tasks(db)
    segments = []
    errors = []
    succeeded = 0
    for component in forecast_components(db, tasks, predecessors):
        try:
            segments.extend(_forecast_component(db, component, predecessors))
            succeeded += 1
        except (ValueError, ApprovalGateInvalidError) as exc:
            references = "、".join(sorted({forecast_task_reference(task) for task in component}))
            errors.append(f"{references}：{exc}")
            _logger.warning("pending_approval_forecast_component_failed tasks=%s error=%s",
                            sorted(task.id for task in component), exc)
    segments.sort(key=lambda item: (item["plan_start"], item["task_id"]))
    if errors:
        message = "待签批预测失败：" + "；".join(errors)
        if succeeded:
            raise PartialForecastError(message, segments)
        raise ApprovalGateInvalidError(message)
    return segments


def _forecast_component(db, tasks: list[Task], predecessors: dict[int, set[int]]) -> list[dict]:
    # 延迟导入避免排程失败诊断与待签批预测互相导入。
    from app.services.scheduler import SchedulerService

    now = datetime.now()
    horizon_end = forecast_horizon_end(db, tasks, now)
    project_ids = {task.project_id for task in tasks}
    task_ids = {task.id for task in tasks}
    instrument_bounds = instrument_forecast_start_bounds(db, tasks, predecessors)
    earliest_start_bounds = {
        task.id: max(bound for bound in (task.earliest_start, instrument_bounds.get(task.id)) if bound)
        for task in tasks
        if task.earliest_start or task.id in instrument_bounds
    }
    result = SchedulerService(db).generate(
        task_ids=sorted(task_ids),
        excluded_task_ids=_other_project_task_ids(db, project_ids, task_ids),
        current_project_id=min(project_ids),
        approval_mode="forecast",
        now=now, preview_only=True, commit=False, planning_end_at=horizon_end,
        emit_advance_notifications=False, include_failure_diagnostics=False,
        # 预测呈现剩余产能需求，允许显示超过结题日的结果。
        project_end_date_overrides={project_id: horizon_end for project_id in project_ids},
        earliest_start_bounds=earliest_start_bounds,
        additional_dependencies=_bridge_queue_dependencies(tasks, predecessors),
        solver_time_limit=20.0,
    )
    if result["status"] != "ok":
        _logger.warning("pending_approval_forecast_failed tasks=%s message=%s", len(tasks), result.get("message"))
        if result.get("solver_status") == "UNKNOWN":
            raise ApprovalGateInvalidError("待签批预测超时，尚未找到可行排程")
        raise ApprovalGateInvalidError(f"待签批预测失败：{result.get('message', '未找到可行排程')}")
    segments = _segments(result, {task.id: task for task in tasks})
    _logger.info("pending_approval_forecast tasks=%s segments=%s", len(tasks), len(segments))
    return segments


def _forecast_tasks(db, task_ids: set[int] | None = None) -> tuple[list[Task], dict[int, set[int]]]:
    tasks = eligible_forecast_tasks(db, None, INACTIVE_PROJECT_STATUSES)
    tasks, predecessors = ready_forecast_tasks(
        db, [task for task in tasks if remaining_task_minutes(task) > 0],
    )
    if task_ids is not None:
        tasks = [task for task in tasks if task.id in task_ids]
    return tasks, predecessors


def _other_project_task_ids(db, project_ids: set[int], selected: set[int]) -> set[int]:
    # 装载器会补齐相关项目的未签批任务；已有正式槽的任务必须保持固定占用。
    return other_project_task_ids(db, project_ids, selected)


def _bridge_queue_dependencies(tasks: list[Task], predecessors: dict[int, set[int]]) -> list[tuple[int, int]]:
    """保留同负责人跨项目的报告桥接，并交由正式求解器验证仪器分配。"""
    by_id = {task.id: task for task in tasks}
    groups: dict[int, list[Task]] = {}
    for task in tasks:
        previous_instruments = {
            int(instrument_id)
            for previous_id in predecessors.get(task.id, ())
            if (previous := by_id.get(previous_id)) is not None and previous.requires_instrument
            and previous.assignee_id == task.assignee_id
            for instrument_id in previous.instrument_ids or ()
        }
        instrument_ids = task.instrument_ids if task.requires_instrument else previous_instruments
        for instrument_id in instrument_ids or ():
            groups.setdefault(int(instrument_id), []).append(task)
    edges: set[tuple[int, int]] = set()
    for items in groups.values():
        items.sort(key=lambda task: (
            int(task.project.priority or 999), task.project.end_date or datetime.max,
            task.project.code or "", task.plan_order, task.id,
        ))
        for index, task in enumerate(items):
            if task.requires_instrument or not task.requires_human or not task.assignee_id:
                continue
            following = next((item for item in items[index + 1:] if item.requires_instrument), None)
            if following is not None and following.assignee_id == task.assignee_id:
                edges.add((following.id, task.id))
    return sorted(edges)


def _segments(result: dict, tasks: dict[int, Task]) -> list[dict]:
    bridge_instruments = {item["task_id"]: item["instrument_id"] for item in result["instrument_bridges"]}
    segments = []
    indices: dict[int, int] = {}
    for slot in sorted(result["slots"], key=lambda item: (item.plan_start, item.task_id)):
        instrument_id = slot.instrument_id or bridge_instruments.get(slot.task_id)
        if instrument_id is None:
            continue
        task = tasks[slot.task_id]
        index = indices.get(task.id, 0)
        indices[task.id] = index + 1
        segments.append({
            "instrument_id": instrument_id,
            "project_id": task.project_id,
            "project_code": task.project.code,
            "project_name": task.project.name,
            "task_id": task.id, "task_name": task.name,
            "hours": round(remaining_task_minutes(task) / 60, 2),
            "segment_index": index,
            "plan_start": slot.plan_start, "plan_end": slot.plan_end,
        })
    return segments
