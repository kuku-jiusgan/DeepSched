from datetime import date, datetime, timedelta

from app.domain.errors import DomainValidationError


def is_weekend_run_day(day_type: str, is_working_day: bool) -> bool:
    return day_type in {"weekend", "holiday"} and not is_working_day


def validate_weekend_window(start: datetime, end: datetime, calendar_days: dict[date, bool]) -> None:
    if end <= start:
        raise DomainValidationError("周末运行结束时间必须晚于开始时间")
    current_date = start.date()
    last_date = end.date()
    while current_date <= last_date:
        if current_date not in calendar_days:
            raise DomainValidationError(f"工作日历缺少 {current_date.isoformat()}，请先维护工作日历")
        if not calendar_days[current_date]:
            raise DomainValidationError("开始时间、结束时间及运行区间只能包含周末和节假日，不能包含工作日或调休补班日")
        current_date += timedelta(days=1)


def elapsed_run_range(start: datetime, end: datetime, window_start: datetime, window_end: datetime, now: datetime):
    actual_start = max(start, window_start)
    actual_end = min(end, window_end, now)
    return (actual_start, actual_end) if actual_end > actual_start else None
