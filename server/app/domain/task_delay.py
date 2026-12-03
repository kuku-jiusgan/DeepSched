from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models import Task


def has_task_started(task: Task) -> bool:
    """Use actual execution records across all task slots, including replaced slots."""
    return any(segment.started_at is not None for segment in task.execution_segments) or any(
        slot.actual_start is not None for slot in task.time_slots
    )
