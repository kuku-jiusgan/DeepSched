from datetime import datetime


def slot_actual_window(task, slot, now: datetime | None = None):
    if slot.actual_start and slot.actual_end:
        return slot.actual_start, slot.actual_end
    if task:
        for segment in task.execution_segments:
            if segment.slot_id == slot.id and segment.started_at and segment.ended_at:
                return segment.started_at, segment.ended_at
        current_time = now or datetime.now()
        if _is_running_continuation(task, slot, current_time):
            open_segment = _open_prior_segment(task, slot, current_time)
            if open_segment:
                start = max(slot.plan_start, open_segment.started_at)
                # An open execution segment can span calendar-split slots. Close
                # only a historical slot when a later active slot exists. The
                # last slot stays open because the task may be running late.
                end = (
                    slot.plan_end
                    if slot.plan_end <= current_time and _has_later_active_slot(task, slot)
                    else None
                )
                return start, end
    return slot.actual_start, slot.actual_end


def _is_running_continuation(task, slot, current_time: datetime) -> bool:
    return (
        task.status == "running"
        and slot.lifecycle_status == "active"
        and slot.status == "scheduled"
        and slot.plan_start <= current_time
    )


def _open_prior_segment(task, slot, current_time: datetime):
    return next((
        segment for segment in task.execution_segments
        if segment.slot_id != slot.id
        and segment.started_at
        and segment.started_at <= current_time
        and segment.ended_at is None
    ), None)


def _has_later_active_slot(task, slot) -> bool:
    return any(
        candidate.id != slot.id
        and candidate.lifecycle_status == "active"
        and candidate.plan_start > slot.plan_start
        and candidate.plan_end > candidate.plan_start
        for candidate in getattr(task, "time_slots", ())
    )
