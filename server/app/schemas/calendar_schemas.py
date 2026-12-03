from typing import Literal

from pydantic import BaseModel


class CalendarYearSyncOut(BaseModel):
    year: int
    status: Literal["success", "failed"]
    detail: str


class CalendarSyncOut(BaseModel):
    detail: str
    years: list[int]
    results: list[CalendarYearSyncOut]
