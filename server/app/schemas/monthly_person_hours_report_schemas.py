from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


class MonthlyHoursEntryOut(BaseModel):
    task_id: int
    task_name: str
    actual_start: datetime
    actual_end: datetime | None
    actual_hours: float


class MonthlyDailyHoursOut(BaseModel):
    date: date
    actual_hours: float
    entries: list[MonthlyHoursEntryOut]


class MonthlyProjectHoursOut(BaseModel):
    project_key: str
    project_id: int | None
    project_kind: Literal["project", "detection"]
    project_code: str | None
    project_name: str
    actual_hours: float
    days: list[MonthlyDailyHoursOut] = Field(default_factory=list)


class MonthlyPersonHoursOut(BaseModel):
    operator_id: int | None
    operator_name: str
    actual_hours: float
    projects: list[MonthlyProjectHoursOut]


class MonthlyPersonHoursReportOut(BaseModel):
    month: str
    start_date: date
    end_date: date
    generated_at: datetime
    person_count: int
    actual_hours: float
    items: list[MonthlyPersonHoursOut]
