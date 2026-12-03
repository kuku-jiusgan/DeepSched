from __future__ import annotations

from datetime import datetime

from app.domain.errors import DomainConflictError
from app.domain.execution_time import execution_window
from app.models import Task, TaskExecutionSegment


class ExecutionSegmentStateError(DomainConflictError):
    pass


def ensure_no_open_execution_segment(task: Task) -> None:
    open_segments = _open_segments(task)
    if open_segments:
        raise ExecutionSegmentStateError(
            f"任务【{task.name}】已有未结束的执行记录，不能重复开始"
        )


def close_open_execution_segment(
    task: Task,
    ended_at: datetime,
    end_reason: str,
    pause_reason: str | None = None,
) -> TaskExecutionSegment | None:
    open_segments = _open_segments(task)
    if len(open_segments) > 1:
        raise ExecutionSegmentStateError(
            f"任务【{task.name}】存在多条未结束的执行记录，请先修复执行数据"
        )
    if not open_segments:
        return None
    segment = open_segments[0]
    try:
        started_at, ended_at = execution_window(segment.started_at, ended_at)
    except ValueError as exc:
        raise ExecutionSegmentStateError(
            f"任务【{task.name}】的执行结束时间早于开始时间"
        ) from exc
    segment.started_at = started_at
    segment.ended_at = ended_at
    segment.end_reason = end_reason
    segment.pause_reason = pause_reason
    return segment


def close_slot_execution(slot, ended_at: datetime) -> None:
    if slot.actual_start is None:
        raise ExecutionSegmentStateError("时间槽尚未实际开始，不能写入实际结束时间")
    if slot.actual_end is not None:
        raise ExecutionSegmentStateError("时间槽已经结束，不能重复写入实际结束时间")
    slot.actual_start, slot.actual_end = execution_window(slot.actual_start, ended_at)


def _open_segments(task: Task) -> list[TaskExecutionSegment]:
    return sorted(
        (segment for segment in task.execution_segments if segment.ended_at is None),
        key=lambda segment: (segment.started_at, segment.id or 0),
    )
