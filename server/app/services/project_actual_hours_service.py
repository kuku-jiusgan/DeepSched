from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta

from app.domain.errors import DomainConflictError
from app.repositories.actual_hours_repository import load_actual_hours_records
from app.services.instrument_working_time_service import load_working_time_context
from app.services.scheduler_helpers import is_allowed_calendar_day


TimeRange = tuple[datetime, datetime]


@dataclass(frozen=True)
class ActualWorkRange:
    start: datetime
    end: datetime
    instrument_id: int | None
    operator_id: int | None
    is_running: bool = False


@dataclass(frozen=True)
class ActualHoursDetail:
    task_id: int
    operator_id: int | None
    actual_start: datetime
    actual_end: datetime | None
    actual_hours: float


def project_actual_hours_map(db, projects) -> dict[int, float]:
    project_list = list(projects)
    task_project = {
        task.id: project.id
        for project in project_list
        for task in project.tasks
        if not task.children
    }
    totals = {project.id: 0.0 for project in project_list}
    if not task_project:
        return totals

    task_ids = set(task_project)
    task_totals = task_actual_hours_map(db, task_ids)
    for task_id, hours in task_totals.items():
        totals[task_project[task_id]] += hours
    return {project_id: round(hours, 2) for project_id, hours in totals.items()}


def task_actual_hours_map(db, task_ids) -> dict[int, float]:
    by_operator = task_operator_actual_hours_map(db, task_ids)
    return {
        task_id: round(sum(hours.values()), 2)
        for task_id, hours in by_operator.items()
    }


def task_operator_actual_hours_map(
    db,
    task_ids,
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    as_of: datetime | None = None,
) -> dict[int, dict[int | None, float]]:
    task_ids = set(task_ids)
    totals: dict[int, dict[int | None, float]] = {task_id: {} for task_id in task_ids}
    details = task_actual_hours_details(
        db, task_ids, window_start=window_start, window_end=window_end, as_of=as_of,
    )
    for item in details:
        person = totals[item.task_id]
        person[item.operator_id] = person.get(item.operator_id, 0.0) + item.actual_hours
    return totals


def task_actual_hours_details(
    db,
    task_ids,
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    as_of: datetime | None = None,
) -> list[ActualHoursDetail]:
    task_ids = set(task_ids)
    if not task_ids:
        return []
    tasks, segments, slots = load_actual_hours_records(db, task_ids)
    completed_task_ids = {
        task.id for task in tasks if task.status in {"done", "completed"}
    }
    ranges_by_task = _actual_ranges_by_task(
        {task.id: task for task in tasks}, segments, slots, completed_task_ids, as_of,
    )
    ranges_by_task = _clip_actual_ranges(ranges_by_task, window_start, window_end)
    all_ranges = [item for ranges in ranges_by_task.values() for item in ranges]
    if not all_ranges:
        return []

    overall_start = min(item.start for item in all_ranges)
    overall_end = max(item.end for item in all_ranges)
    context = load_working_time_context(db, overall_start, overall_end)
    working_ranges: dict[int | None, list[TimeRange]] = {}
    details = []
    for task_id, actual_ranges in ranges_by_task.items():
        for item in actual_ranges:
            instrument_id = item.instrument_id
            if instrument_id not in working_ranges:
                working_ranges[instrument_id] = _working_ranges(
                    context, overall_start, overall_end, instrument_id,
                )
            details.extend(_daily_actual_hours(task_id, item, working_ranges[instrument_id]))
    return details


def _daily_actual_hours(task_id, item: ActualWorkRange, boundaries: list[TimeRange]):
    details = []
    for boundary_start, boundary_end in boundaries:
        hours = _hours_within([(item.start, item.end)], [(boundary_start, boundary_end)])
        if hours <= 0:
            continue
        start = max(item.start, boundary_start)
        end = min(item.end, boundary_end)
        details.append(ActualHoursDetail(
            task_id=task_id, operator_id=item.operator_id, actual_start=start,
            actual_end=None if item.is_running and end == item.end else end,
            actual_hours=hours,
        ))
    return details


def _clip_actual_ranges(ranges_by_task, window_start, window_end):
    result = {}
    for task_id, ranges in ranges_by_task.items():
        result[task_id] = []
        for item in ranges:
            start = max(item.start, window_start) if window_start else item.start
            end = min(item.end, window_end) if window_end else item.end
            if end > start:
                result[task_id].append(ActualWorkRange(
                    start, end, item.instrument_id, item.operator_id,
                    item.is_running and end == item.end,
                ))
    return result


def _actual_ranges_by_task(
    tasks,
    segments,
    slots,
    completed_task_ids: set[int] | None = None,
    as_of: datetime | None = None,
) -> dict[int, list[ActualWorkRange]]:
    now = as_of if as_of is not None else datetime.now()
    completed_task_ids = completed_task_ids or set()
    result = {task_id: [] for task_id in tasks}
    slots_by_id = {slot.id: slot for slot in slots}
    segmented_task_ids = set()
    for segment in segments:
        segmented_task_ids.add(segment.task_id)
        slot = slots_by_id.get(segment.slot_id)
        if slot is not None and slot.is_night_run:
            continue
        if segment.ended_at is None and segment.task_id in completed_task_ids:
            task = segment.task
            project = task.project if task else None
            project_label = " · ".join(
                value for value in [project.code if project else None, project.name if project else None]
                if value
            )
            task_label = task.name if task else str(segment.task_id)
            raise DomainConflictError(
                f"项目【{project_label or '未归属项目'}】任务【{task_label}】已完成，"
                "但仍有未结束的执行记录，请联系系统管理员修复"
            )
        instrument_id = segment.instrument_id
        if instrument_id is None and segment.slot_id in slots_by_id:
            instrument_id = slots_by_id[segment.slot_id].instrument_id
        result[segment.task_id].append(ActualWorkRange(
            segment.started_at, segment.ended_at or now, instrument_id, segment.operator_id,
            segment.ended_at is None,
        ))
    for slot in slots:
        # Execution segments are the authoritative source. Slot ranges are
        # retained only for legacy tasks that have no execution history.
        if slot.task_id in segmented_task_ids or slot.is_night_run or slot.status not in {"completed", "running"} or not slot.actual_start:
            continue
        start = max(slot.actual_start, slot.plan_start)
        end = slot.actual_end or now
        if end > start:
            result[slot.task_id].append(ActualWorkRange(
                start, end, slot.instrument_id, tasks[slot.task_id].assignee_id,
                slot.actual_end is None,
            ))
    return result


def _working_ranges(context, window_start: datetime, window_end: datetime, instrument_id: int | None) -> list[TimeRange]:
    policy = context.policy_for(instrument_id)
    day_start_minutes = policy.day_start_minutes
    day_end_minutes = policy.day_end_minutes
    calendar_days = context.calendar_days
    ranges = []
    current_date = window_start.date()
    while current_date <= window_end.date():
        if is_allowed_calendar_day(
            current_date, calendar_days, policy.include_weekends, policy.include_holidays,
        ):
            day = datetime.combine(current_date, time.min)
            start = max(window_start, day + timedelta(minutes=day_start_minutes))
            end = min(window_end, day + timedelta(minutes=day_end_minutes))
            if end > start:
                ranges.append((start, end))
        current_date += timedelta(days=1)
    return ranges


def _hours_within(ranges: list[TimeRange], boundaries: list[TimeRange]) -> float:
    overlaps = []
    for start, end in ranges:
        for boundary_start, boundary_end in boundaries:
            overlap_start = max(start, boundary_start)
            overlap_end = min(end, boundary_end)
            if overlap_end > overlap_start:
                overlaps.append((overlap_start, overlap_end))
    if not overlaps:
        return 0
    ordered = sorted(overlaps)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        previous_start, previous_end = merged[-1]
        if start <= previous_end:
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return sum((end - start).total_seconds() / 3600 for start, end in merged)
