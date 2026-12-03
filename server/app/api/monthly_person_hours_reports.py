from urllib.parse import quote

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.users import require_authenticated_user
from app.core.database import get_db
from app.models import User
from app.schemas.monthly_person_hours_report_schemas import MonthlyPersonHoursReportOut
from app.services.monthly_person_hours_report_service import (
    build_monthly_person_hours_report,
    export_monthly_person_hours_report,
)


router = APIRouter(prefix="/api/v1/reports/monthly-person-hours", tags=["reports"])


@router.get("", response_model=MonthlyPersonHoursReportOut)
def monthly_person_hours_report(
    month: str = Query(..., max_length=7),
    user: User = Depends(require_authenticated_user), db: Session = Depends(get_db),
):
    return build_monthly_person_hours_report(db, user, month)


@router.get("/export", response_model=None, response_class=StreamingResponse)
def export_monthly_person_hours(
    month: str = Query(..., max_length=7),
    user: User = Depends(require_authenticated_user), db: Session = Depends(get_db),
):
    report = build_monthly_person_hours_report(db, user, month)
    filename = quote(f"月度人员工时报表-{report.month}.xlsx")
    return StreamingResponse(
        export_monthly_person_hours_report(report),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )
