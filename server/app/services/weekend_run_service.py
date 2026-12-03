import logging
from datetime import datetime

from app.domain.errors import DomainConflictError, DomainNotFoundError, DomainValidationError
from app.domain.night_run import night_run_status
from app.domain.weekend_run import elapsed_run_range, is_weekend_run_day, validate_weekend_window
from app.models.weekend_run import WeekendRun
from app.repositories import weekend_run_repository as repository
from app.schemas.weekend_run_schemas import WeekendRunCalendarDay, WeekendRunInput, WeekendRunOptions, WeekendRunOut
from app.services.audit_log_service import record_audit_log, structured_audit_detail
from app.services.calendar_service import list_calendar
from app.services.instrument_utilization_service import (
    _effective_work_ranges, _intersections, invalidate_utilization_cache,
)


_logger = logging.getLogger(__name__)


def list_runs(db) -> list[WeekendRunOut]:
    now = datetime.now()
    return [present_run(row, now) for row in repository.list_weekend_runs(db)]


def get_options(db) -> WeekendRunOptions:
    instruments, operators = repository.run_options(db)
    return WeekendRunOptions(
        instruments=[{"id": row.id, "code": row.code, "name": row.name} for row in instruments],
        operators=[{"id": row.id, "display_name": row.display_name} for row in operators],
    )


def get_run_calendar(db, year: int) -> list[WeekendRunCalendarDay]:
    return [WeekendRunCalendarDay(date=row.date, is_selectable=is_weekend_run_day(row.day_type, row.is_working_day))
            for row in list_calendar(db, year)]


def create_run(db, data: WeekendRunInput, user) -> WeekendRunOut:
    _validate_input(db, data)
    row = WeekendRun(**data.model_dump(), created_by_id=user.id)
    db.add(row)
    db.flush()
    result = present_run(row, datetime.now())
    _save_change(db, row, user, "created", "登记", after=result)
    return result


def update_run(db, run_id: int, data: WeekendRunInput, user) -> WeekendRunOut:
    row = _require_run(db, run_id)
    before = present_run(row, datetime.now())
    _validate_input(db, data, excluded_id=row.id)
    for key, value in data.model_dump().items():
        setattr(row, key, value)
    db.flush()
    db.refresh(row)
    result = present_run(row, datetime.now())
    _save_change(db, row, user, "updated", "修改", before=before, after=result)
    return result


def delete_run(db, run_id: int, user) -> None:
    row = _require_run(db, run_id)
    repository.lock_instrument(db, row.instrument_id)
    before = present_run(row, datetime.now())
    db.delete(row)
    _save_change(db, row, user, "deleted", "删除", before=before)


def _require_run(db, run_id):
    row = repository.get_weekend_run(db, run_id)
    if row is None:
        raise DomainNotFoundError("周末运行记录不存在")
    return row


def _validate_input(db, data, excluded_id=None):
    days = repository.calendar_days(db, data.started_at.date(), data.ended_at.date())
    validate_weekend_window(data.started_at, data.ended_at, {
        row.date: is_weekend_run_day(row.day_type, row.is_working_day) for row in days
    })
    instrument = repository.lock_instrument(db, data.instrument_id)
    if instrument is None:
        raise DomainNotFoundError("仪器不存在")
    if instrument.availability_status != "available":
        raise DomainValidationError("该仪器已停用，不能登记周末运行")
    operator = repository.get_operator(db, data.operator_id)
    if operator is None or not operator.is_active:
        raise DomainValidationError("请选择有效的运行人员")
    _validate_instrument_window(db, data, excluded_id)


def _validate_instrument_window(db, data, excluded_id):
    start, end = data.started_at, data.ended_at
    if repository.overlapping_weekend_run(db, data.instrument_id, start, end, excluded_id):
        raise DomainConflictError("该仪器在所选时间已有周末运行记录")
    maintenance, fault = repository.overlapping_unavailability(db, data.instrument_id, start, end)
    if maintenance:
        raise DomainConflictError("运行时间与该仪器的维护窗口重叠")
    if fault:
        raise DomainConflictError("运行时间与该仪器的故障停机时间重叠")
    slots = repository.overlapping_slots(db, data.instrument_id, start, end)
    boundaries = _effective_work_ranges(db, start, end, data.instrument_id) if slots else []
    for slot in slots:
        ranges = [(max(start, slot.plan_start), min(end, slot.plan_end))]
        if slot.is_night_run or _intersections(ranges, boundaries):
            raise DomainConflictError("运行时间与该仪器的已有排程重叠")


def present_run(row, now: datetime) -> WeekendRunOut:
    actual = elapsed_run_range(row.started_at, row.ended_at, row.started_at, row.ended_at, now)
    return WeekendRunOut(
        id=row.id, instrument_id=row.instrument_id, operator_id=row.operator_id,
        instrument_code=row.instrument.code, instrument_name=row.instrument.name,
        operator_name=row.operator.display_name, started_at=row.started_at, ended_at=row.ended_at,
        duration_hours=round((row.ended_at - row.started_at).total_seconds() / 3600, 2),
        actual_run_hours=round((actual[1] - actual[0]).total_seconds() / 3600, 2) if actual else 0,
        status=night_run_status(row.started_at, row.ended_at, now), created_at=row.created_at,
    )


def _save_change(db, row, user, action, verb, *, before=None, after=None):
    record_audit_log(db, user.display_name, f"weekend_run_{action}", "weekend_run", row.id,
        structured_audit_detail("task", f"{verb}周末运行", f"{row.instrument.code} · {row.instrument.name}",
            context={"before": before.model_dump(mode="json") if before else None,
                     "after": after.model_dump(mode="json") if after else None}))
    repository.invalidate_utilization_snapshots(db)
    db.commit()
    invalidate_utilization_cache()
    _logger.info("周末运行已保存 action=%s run_id=%s instrument_id=%s", action, row.id, row.instrument_id)
