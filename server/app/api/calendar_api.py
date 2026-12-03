from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.access import require_management_user
from app.core.database import get_db
from app.models import User
from app.schemas.calendar_schemas import CalendarSyncOut
from app.services.calendar_service import CalendarInvalidError, sync_upcoming_calendar_holidays
from app.services.calendar_service import list_calendar as list_persisted_calendar


router = APIRouter(
    prefix="/api/v1/calendar",
    tags=["calendar"],
    dependencies=[Depends(require_management_user)],
)


class CalendarDayOut(BaseModel):
    id: int
    date: date
    is_working_day: bool
    holiday_name: str | None = None
    day_type: str
    source: str
    affected_task_count: int = 0
    affected_project_count: int = 0
    needs_reschedule: bool = False
    model_config = {"from_attributes": True}


@router.get("", response_model=list[CalendarDayOut])
def list_calendar(year: int = Query(...), month: int | None = None, db: Session = Depends(get_db)):
    return list_persisted_calendar(db, year, month)


@router.get("/is-workday/{dt}")
def check_workday(dt: str, db: Session = Depends(get_db)):
    day = list_persisted_calendar(db, date.fromisoformat(dt).year)
    result = next(item for item in day if item.date == date.fromisoformat(dt))
    return CalendarDayOut.model_validate(result)


@router.post("/sync-holidays", response_model=CalendarSyncOut)
def sync_holidays(response: Response, db: Session = Depends(get_db), user: User = Depends(require_management_user)):
    try:
        result = sync_upcoming_calendar_holidays(db, user.display_name)
    except CalendarInvalidError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not any(item["status"] == "success" for item in result["results"]):
        response.status_code = 400
    return result

