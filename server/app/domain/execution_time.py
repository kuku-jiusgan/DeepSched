"""实际执行时间统一截到分钟；同一分钟内的执行允许零时长。"""

from datetime import datetime

from app.domain.errors import DomainValidationError


class ExecutionTimeError(DomainValidationError, ValueError):
    pass


def execution_minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def execution_window(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    start, end = execution_minute(start), execution_minute(end)
    if end < start:
        raise ExecutionTimeError("实际结束时间不能早于实际开始时间")
    return start, end
