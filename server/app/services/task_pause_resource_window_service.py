"""暂停切换涉及的资源在已有占用之后的释放时刻。"""

from __future__ import annotations

import logging

from app.services.scheduler_fixed_slots import (
    _fixed_slot_range, load_fixed_bridge_reservations, load_fixed_slots,
)
from app.services.scheduler_helpers import (
    build_maintenance_windows, time_horizon, units_to_datetime,
)


_logger = logging.getLogger(__name__)


def resource_release_at(db, tasks, instruments, compat, constraints, context):
    """读取完整占用，不按尚未确定的计算窗口裁剪。

    固定时间槽、桥接占用和故障维护沿用求解器的读取及时间解释规则。
    从这些占用之后预留串行工时，避免把零散空档当成不可拆分任务的容量。
    """
    task_ids = {task.id for task in tasks}
    instrument_ids = {
        instrument.id for candidates in compat.values() for instrument in candidates
    }
    assignee_ids = {
        task.assignee_id for task in tasks
        if task.requires_human and task.assignee_id is not None
    }
    slots = load_fixed_slots(db, task_ids, instrument_ids, assignee_ids)
    slots = [slot for slot in slots if slot.id != context.target_slot_id]
    bridges = load_fixed_bridge_reservations(db, task_ids, instrument_ids)
    ends = [context.switch_time]
    for slot in [*slots, *bridges]:
        occupancy = _fixed_slot_range(slot, context.switch_time)
        if occupancy is None:
            continue
        start, end = occupancy
        if end > start:
            ends.append(end)
    horizon_start, _, _ = time_horizon(start_at=context.switch_time)
    maintenance_windows = []
    if constraints["maintenance_avoidance"].is_enabled:
        maintenance_windows = build_maintenance_windows(
            [instrument for instrument in instruments if instrument.id in instrument_ids],
            horizon_start,
        )
        ends.extend(
            units_to_datetime(end, horizon_start)
            for _, (_, end) in maintenance_windows
        )
    release_at, _, _ = time_horizon(start_at=max(ends))
    _logger.info(
        "pause_switch_resource_release source_task_id=%s target_task_id=%s "
        "fixed_slots=%s bridges=%s maintenance_windows=%s release_at=%s",
        context.source_task_id, context.target_task_id,
        len(slots), len(bridges), len(maintenance_windows), release_at,
    )
    return release_at
