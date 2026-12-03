"""时间槽的资源占用规则，供求解、校验和执行入口共用。"""

from datetime import datetime
from typing import Protocol
from app.domain.execution_time import ExecutionTimeError


class OccupancySlot(Protocol):
    plan_start: datetime
    plan_end: datetime
    actual_start: datetime | None
    actual_end: datetime | None
    status: str


def execution_occupancy_range(
    actual_start: datetime,
    actual_end: datetime | None,
    plan_end: datetime,
    now: datetime,
) -> tuple[datetime, datetime]:
    return actual_start, actual_end or max(plan_end, now)


def slot_occupancy_range(
    slot: OccupancySlot, now: datetime,
) -> tuple[datetime, datetime] | None:
    if slot.status == "completed" and (
        slot.actual_start is None or slot.actual_end is None
    ):
        return None
    if slot.actual_start is not None:
        start, end = execution_occupancy_range(
            slot.actual_start, slot.actual_end, slot.plan_end, now,
        )
    else:
        start = slot.plan_start.replace(second=0, microsecond=0)
        end = slot.plan_end.replace(second=0, microsecond=0)
    if end < start:
        raise ExecutionTimeError(
            f"时间槽【{getattr(slot, 'id', '未保存')}】的资源占用结束时间早于开始时间，"
            "请检查实际执行记录"
        )
    return (start, end) if end > start else None
