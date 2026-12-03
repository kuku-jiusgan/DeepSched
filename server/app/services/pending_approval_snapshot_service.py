"""甘特图只读取已保存的预测，不在请求中调用求解器。"""

from datetime import datetime

from app.domain.errors import DomainConflictError
from app.domain.task_hierarchy import top_level_task_name
from app.repositories.pending_approval_snapshot_repository import read_snapshot, request_snapshot_retry
from app.repositories.pending_approval_task_repository import forecast_tasks_by_ids
from app.schemas.approval_gate_schemas import PendingApprovalSnapshotOut
from app.services.pending_approval_forecast_service import _forecast_tasks


def get_pending_approval_snapshot(db):
    state = read_snapshot(db)
    now = datetime.now()
    current = (state["published_version"] == state["input_version"]
               and state["retry_after"] is None
               and state["valid_until"] is not None and state["valid_until"] > now)
    active = state["lease_until"] is not None and state["lease_until"] > now
    status = "error" if state["error"] else "ready" if current else "running" if active else "pending"
    segments = state["segments"]
    if segments and not current:
        # 只排除已不再属于待签批范围的任务，不在读接口推测新的资源位置。
        tasks, _ = _forecast_tasks(db, {segment["task_id"] for segment in segments})
        eligible = {task.id for task in tasks}
        segments = [segment for segment in segments if segment["task_id"] in eligible]
    return PendingApprovalSnapshotOut(
        status=status, input_version=state["input_version"],
        result_version=state["published_version"], generated_at=state["generated_at"],
        error=state["error"], segments=_segment_task_names(db, segments),
    )


def _segment_task_names(db, segments):
    if not segments:
        return []
    tasks = forecast_tasks_by_ids(db, {segment["task_id"] for segment in segments})
    missing = {segment["task_id"] for segment in segments} - tasks.keys()
    if missing:
        raise DomainConflictError("预测时间槽对应的任务不存在，无法读取二级任务名称")
    names = {task_id: top_level_task_name(task) for task_id, task in tasks.items()}
    return [{**segment, "top_level_task_name": names[segment["task_id"]]} for segment in segments]


def retry_pending_approval_snapshot(db):
    request_snapshot_retry(db)
    return get_pending_approval_snapshot(db)
