from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, NaiveDatetime


class WeekendRunInput(BaseModel):
    instrument_id: int = Field(gt=0)
    operator_id: int = Field(gt=0)
    started_at: NaiveDatetime
    ended_at: NaiveDatetime


class WeekendRunOut(WeekendRunInput):
    id: int
    instrument_code: str
    instrument_name: str
    operator_name: str
    duration_hours: float
    actual_run_hours: float
    status: Literal["scheduled", "running", "completed"]
    created_at: datetime


class WeekendRunInstrumentOption(BaseModel):
    id: int
    code: str
    name: str


class WeekendRunOperatorOption(BaseModel):
    id: int
    display_name: str


class WeekendRunOptions(BaseModel):
    instruments: list[WeekendRunInstrumentOption]
    operators: list[WeekendRunOperatorOption]


class WeekendRunCalendarDay(BaseModel):
    date: date
    is_selectable: bool
