"""开始执行前校验实际占用和后续计划，失败时由调用方回滚事务。"""

import logging
from datetime import datetime

from app.domain.errors import DomainConflictError
from app.domain.resource_occupancy import execution_occupancy_range, slot_occupancy_range
from app.repositories.task_execution_repository import start_resource_slots


_logger = logging.getLogger(__name__)


def ensure_start_resources_available(db, task, anchor, started_at: datetime) -> None:
    instrument_ids = {
        slot.instrument_id for slot in task.time_slots
        if slot.lifecycle_status == "active" and slot.instrument_id is not None
    }
    candidates = start_resource_slots(db, task, instrument_ids)
    for slot in task.time_slots:
        if slot.lifecycle_status != "active" or slot.status == "completed":
            continue
        occupancy = (
            execution_occupancy_range(started_at, None, slot.plan_end, started_at)
            if slot.id == anchor.id else slot_occupancy_range(slot, started_at)
        )
        if occupancy is None or occupancy[1] <= started_at:
            continue
        for candidate in candidates:
            conflict = slot_occupancy_range(candidate, started_at)
            if conflict is None or max(started_at, occupancy[0], conflict[0]) >= min(occupancy[1], conflict[1]):
                continue
            resource = _shared_resource(task, slot, candidate)
            if resource:
                _raise_start_conflict(task, candidate, resource)


def _shared_resource(task, slot, candidate) -> str | None:
    if (
        task.requires_instrument and slot.instrument_id is not None
        and slot.instrument_id == candidate.instrument_id
    ):
        return "仪器"
    if (
        task.requires_human and task.assignee_id is not None
        and candidate.task.requires_human
        and task.assignee_id == candidate.task.assignee_id
    ):
        return "人员"
    return None


def _raise_start_conflict(task, candidate, resource: str) -> None:
    project = candidate.task.project
    project_name = f"{project.code} · {project.name}" if project else "未归属项目"
    _logger.warning(
        "task_start_rejected task_id=%s conflict_task_id=%s resource=%s reason=occupancy",
        task.id, candidate.task_id, resource,
    )
    raise DomainConflictError(
        f"{resource}排程冲突：项目【{project_name}】任务【{candidate.task.name}】"
        f"与【{task.name}】的执行时间重叠，请先调整排程"
    )
