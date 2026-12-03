from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.users import require_authenticated_user
from app.core.database import get_db
from app.models import User
from app.schemas.weekend_run_schemas import WeekendRunCalendarDay, WeekendRunInput, WeekendRunOptions, WeekendRunOut
from app.services import weekend_run_service as service
from app.services.role_permission_service import permission_for
from app.services.user_role_service import user_roles


def require_run_access(user: User = Depends(require_authenticated_user), db: Session = Depends(get_db)):
    if not any(permission_for(db, role, "/tasks/weekend-runs")["can_view"] for role in user_roles(user)):
        raise HTTPException(status_code=403, detail="当前角色无权查看周末运行")
    return user


router = APIRouter(prefix="/api/v1/weekend-runs", tags=["weekend-runs"], dependencies=[Depends(require_run_access)])


@router.get("", response_model=list[WeekendRunOut])
def list_runs(db: Session = Depends(get_db)):
    return service.list_runs(db)


@router.get("/options", response_model=WeekendRunOptions)
def run_options(db: Session = Depends(get_db)):
    return service.get_options(db)


@router.get("/calendar", response_model=list[WeekendRunCalendarDay])
def run_calendar(year: int = Query(..., ge=1, le=9998), db: Session = Depends(get_db)):
    return service.get_run_calendar(db, year)


@router.post("", response_model=WeekendRunOut, status_code=201)
def create_run(data: WeekendRunInput, user: User = Depends(require_run_access), db: Session = Depends(get_db)):
    return service.create_run(db, data, user)


@router.put("/{run_id}", response_model=WeekendRunOut)
def update_run(run_id: int, data: WeekendRunInput, user: User = Depends(require_run_access), db: Session = Depends(get_db)):
    return service.update_run(db, run_id, data, user)


@router.delete("/{run_id}", response_model=None, status_code=204)
def delete_run(run_id: int, user: User = Depends(require_run_access), db: Session = Depends(get_db)):
    service.delete_run(db, run_id, user)
    return Response(status_code=204)
