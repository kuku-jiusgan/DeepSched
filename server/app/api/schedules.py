from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, joinedload, selectinload
from typing import List, Optional
import json
from datetime import date, datetime
from app.core.database import get_db
from app.models import InstrumentBridgeReservation, TimeSlot, Task, Instrument, Project, AuditLog, User
from app.schemas.schemas import (
    InstrumentBridgeReservationOut, TimeSlotOut, TimeSlotUpdate, TaskStatusUpdate,
    ScheduleGenerateRequest, InsertOrderRequest, InsertOrderPreview, InsertOrderResult,
    RescheduleRequest, TaskDelayRequest, TaskDelayResponse,
    NightRunRequest, TaskActionResponse, TaskCompleteRequest, TaskCompleteResponse,
    TaskPauseRequest, TaskSwitchCandidateOut,
    ScheduleDiagnosticOut,
)
from app.services.schedule_working_time_service import working_time_spans
from app.services.scheduler import SchedulerService
from app.services.instrument_bridge_sync_service import (
    bridge_reservation_rows,
)
from app.services.schedule_delay_service import (
    report_task_delay,
)
from app.services.schedule_manual_update_service import (
    ScheduleSlotInvalidError,
    ScheduleSlotNotFoundError,
    update_time_slot,
)
from app.services.schedule_insert_service import (
    ScheduleInsertInvalidError,
    ScheduleInsertNotFoundError,
    confirm_insert as confirm_insert_service,
    preview_insert,
)
from app.services.schedule_night_run_service import (
    record_night_run,
)
from app.services.schedule_reschedule_service import reschedule as reschedule_service
from app.services.schedule_tier_service import roll_schedule_tiers
from app.services.approval_gate_service import scan_approval_deadlines
from app.services.task_execution_service import (
    start_task_execution,
)
from app.services.workspace_service import (
    WorkspaceAgendaInvalidError,
    WorkspaceAgendaPermissionError,
    get_workspace_agenda,
    get_workspace_tasks,
)
from app.services.audit_log_service import record_audit_log
from app.services.workspace_command_service import complete_workspace_task, interrupt_workspace_task
from app.services.task_pause_service import list_switch_candidates, pause_and_switch_task
from app.api.transactions import execute_transaction
from app.schemas.workspace_schemas import AgendaOut, WorkspaceTaskOut
from app.domain.task_schedule import (
    actual_task_window as _task_actual_window,
    select_actionable_segment as _select_workspace_slot,
)
from app.domain.slot_actual_window import slot_actual_window as _slot_actual_window
from app.domain.task_status import resolve_task_execution_status
from app.domain.task_hierarchy import top_level_task_name
from app.domain.errors import DomainError
from app.repositories.workspace_repository import (
    filter_workspace_tasks_by_user as _filter_workspace_tasks_by_user,
    latest_open_task_slot as _latest_open_task_slot,
)
from app.api.users import require_authenticated_user
from app.api.access import require_management_user, require_slot_operator
from app.services.schedule_diagnostic_service import get_schedule_diagnostic
from app.domain.night_run import night_slot_actual_window, night_slot_status

router = APIRouter(prefix="/api/v1/schedules", tags=["schedules"])

@router.get("/runs/{schedule_run_id}/diagnostic", response_model=ScheduleDiagnosticOut)
def schedule_diagnostic(
    schedule_run_id: str,
    db: Session = Depends(get_db),
    _user=Depends(require_management_user),
):
    diagnostic = get_schedule_diagnostic(db, schedule_run_id)
    if diagnostic is None:
        raise HTTPException(status_code=404, detail="排程运行记录不存在")
    return diagnostic

@router.get("/timeslots", response_model=List[TimeSlotOut])
def list_timeslots(
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    instrument_id: Optional[int] = Query(None),
    project_id: Optional[int] = Query(None),
    tier: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    q = db.query(TimeSlot).options(
        joinedload(TimeSlot.instrument),
        joinedload(TimeSlot.task).joinedload(Task.project),
        joinedload(TimeSlot.task).joinedload(Task.assignee),
        joinedload(TimeSlot.task).joinedload(Task.parent),
        joinedload(TimeSlot.task).selectinload(Task.execution_segments),
        joinedload(TimeSlot.task).selectinload(Task.time_slots),
    ).filter(TimeSlot.lifecycle_status == "active")
    if start_date:
        q = q.filter(TimeSlot.plan_end > start_date)
    if end_date:
        q = q.filter(TimeSlot.plan_start < end_date)
    if instrument_id:
        q = q.filter(TimeSlot.instrument_id == instrument_id)
    if project_id:
        q = q.join(Task).filter(Task.project_id == project_id)
    if tier:
        q = q.filter(TimeSlot.tier == tier)
    slots = q.order_by(TimeSlot.plan_start).all()
    delay_logs = _load_delay_logs(db, slots)
    working_context = _slots_working_context(db, slots)
    return [_enrich_slot(s, db, delay_logs, working_context) for s in slots]


def _slots_working_context(db: Session, slots: list[TimeSlot]):
    """整批时间槽共用一份工作时间上下文。

    甘特图要把每个时间槽按工作日历切成显示分段，逐个算的话每次都要重查排程规则、
    全部仪器和工作日历。范围取这批数据的最早开始到最晚结束，比逐行各建一份既快
    又完全等价。
    """
    if not slots:
        return None
    from app.services.instrument_working_time_service import load_working_time_context

    starts = [slot.plan_start for slot in slots if slot.plan_start]
    ends = [slot.plan_end for slot in slots if slot.plan_end]
    ends.extend(slot.actual_end for slot in slots if slot.actual_end)
    starts.extend(slot.actual_start for slot in slots if slot.actual_start)
    if not starts or not ends:
        return None
    return load_working_time_context(db, min(starts), max(ends))


@router.get("/instrument-bridge-reservations", response_model=List[InstrumentBridgeReservationOut])
def list_instrument_bridge_reservations(
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    db: Session = Depends(get_db),
):
    return [_enrich_bridge_row(item) for item in bridge_reservation_rows(db, start_date, end_date)]


def _enrich_bridge_row(item):
    if isinstance(item, InstrumentBridgeReservation):
        return _enrich_bridge_reservation(item)
    return _enrich_bridge_history(item)


def _enrich_bridge_reservation(item: InstrumentBridgeReservation) -> InstrumentBridgeReservationOut:
    task = item.task
    project = task.project
    return InstrumentBridgeReservationOut(
        id=item.id, schedule_run_id=item.schedule_run_id, task_id=item.task_id,
        instrument_id=item.instrument_id, previous_task_id=item.previous_task_id,
        following_task_id=item.following_task_id, plan_start=item.plan_start, plan_end=item.plan_end,
        actual_start=_bridge_actual_start(task), actual_end=_bridge_actual_end(task),
        task_name=task.name, task_type=task.task_type, project_id=task.project_id,
        project_code=project.code, project_name=project.name, assignee_id=task.assignee_id,
        assignee_name=task.assignee.display_name if task.assignee else None,
    )


def _enrich_bridge_history(item: dict) -> InstrumentBridgeReservationOut:
    task = item["task"]
    project = task.project
    return InstrumentBridgeReservationOut(
        id=item["id"], kind=item["kind"], schedule_run_id=item["schedule_run_id"],
        task_id=item["task_id"], instrument_id=item["instrument_id"],
        previous_task_id=item["previous_task_id"], following_task_id=item["following_task_id"],
        plan_start=item["plan_start"], plan_end=item["plan_end"], task_name=task.name,
        actual_start=item.get("actual_start"), actual_end=item.get("actual_end"),
        task_type=task.task_type, project_id=task.project_id, project_code=project.code,
        project_name=project.name, assignee_id=task.assignee_id,
        assignee_name=task.assignee.display_name if task.assignee else None,
    )


def _bridge_actual_start(task: Task):
    return min((segment.started_at for segment in task.execution_segments if segment.started_at), default=None)


def _bridge_actual_end(task: Task):
    if task.status not in {"completed", "done"}:
        return None
    return max((segment.ended_at for segment in task.execution_segments if segment.ended_at), default=None)

@router.put("/timeslots/{slot_id}", response_model=TimeSlotOut)
def update_timeslot(
    slot_id: int,
    data: TimeSlotUpdate,
    db: Session = Depends(get_db),
    _user=Depends(require_management_user),
):
    try:
        return _enrich_slot(update_time_slot(db, slot_id, data), db)
    except ScheduleSlotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ScheduleSlotInvalidError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/timeslots/{slot_id}/start", response_model=TaskActionResponse)
def start_task(
    slot_id: int,
    db: Session = Depends(get_db),
    user=Depends(require_slot_operator),
):
    return execute_transaction(db, lambda: start_task_execution(db, slot_id, user.id))


@router.get(
    "/timeslots/{slot_id}/switch-candidates",
    response_model=List[TaskSwitchCandidateOut],
)
def switch_candidates(
    slot_id: int,
    db: Session = Depends(get_db),
    _user=Depends(require_slot_operator),
):
    return list_switch_candidates(db, slot_id)


@router.post("/timeslots/{slot_id}/pause", response_model=TaskActionResponse)
def pause_task(
    slot_id: int,
    data: TaskPauseRequest,
    db: Session = Depends(get_db),
    user=Depends(require_slot_operator),
):
    try:
        return execute_transaction(
            db,
            lambda: pause_and_switch_task(db, slot_id, data.reason, user, data.target_slot_id),
        )
    except DomainError as exc:
        slot = db.query(TimeSlot).options(joinedload(TimeSlot.task).joinedload(Task.project)).filter(TimeSlot.id == slot_id).first()
        if slot and slot.task:
            task = slot.task
            target = " · ".join(part for part in [task.project.code if task.project else None, task.project.name if task.project else None, task.name] if part)
            record_audit_log(db, user.display_name or user.username, "task_paused", "task", task.id, {
                "category": "task", "summary": "暂停任务", "target_display": target,
                "result": "failed", "reason": str(exc), "source_slot_id": slot_id,
            })
            try:
                db.commit()
            except Exception:
                db.rollback()
        raise

@router.post("/timeslots/{slot_id}/complete", response_model=TaskCompleteResponse)
def complete_task(
    slot_id: int,
    data: TaskCompleteRequest = TaskCompleteRequest(),
    db: Session = Depends(get_db),
    _user=Depends(require_slot_operator),
):
    return execute_transaction(
        db,
        lambda: complete_workspace_task(db, slot_id, data.release_instrument),
    )

@router.post("/timeslots/{slot_id}/interrupt", response_model=TaskActionResponse)
def interrupt_task(
    slot_id: int,
    db: Session = Depends(get_db),
    _user=Depends(require_slot_operator),
):
    return execute_transaction(db, lambda: interrupt_workspace_task(db, slot_id))

@router.post("/timeslots/{slot_id}/delay", response_model=TaskDelayResponse)
def delay_task(
    slot_id: int,
    data: TaskDelayRequest,
    db: Session = Depends(get_db),
    user=Depends(require_slot_operator),
):
    return execute_transaction(
        db,
        lambda: report_task_delay(
            db, slot_id, data.delay_hours, data.reason,
            user.display_name or user.username,
        ),
    )

@router.post("/timeslots/{slot_id}/night-run", response_model=TimeSlotOut)
def night_run(
    slot_id: int,
    data: NightRunRequest,
    db: Session = Depends(get_db),
    user=Depends(require_slot_operator),
):
    slot = execute_transaction(
        db,
        lambda: record_night_run(
            db, slot_id, data.duration_hours, data.earliest_start, data.latest_end, user.id,
        ),
    )
    return _enrich_slot(slot, db)

@router.post("/generate")
def generate_schedule(
    data: ScheduleGenerateRequest,
    db: Session = Depends(get_db),
    user=Depends(require_management_user),
):
    scheduler = SchedulerService(db)
    if not data.project_ids or len(data.project_ids) != 1:
        raise HTTPException(status_code=400, detail="排程必须明确指定一个当前项目ID")
    result = scheduler.generate(
        data.project_ids,
        mode=data.mode,
        current_project_id=data.project_ids[0],
    )
    record_audit_log(
        db, user.display_name or user.username, "schedule_generated", "schedule",
        None, {"project_ids": data.project_ids or [], "mode": data.mode, "result": result.get("status")},
    )
    db.commit()
    return result

@router.post("/reschedule")
def reschedule(
    data: RescheduleRequest,
    db: Session = Depends(get_db),
    user=Depends(require_management_user),
):
    result = reschedule_service(db, data)
    record_audit_log(db, user.display_name or user.username, "schedule_rescheduled", "schedule", None, {"result": result.get("status")})
    db.commit()
    return result

@router.post("/insert-order", response_model=InsertOrderPreview)
def calculate_insert_cost(
    data: InsertOrderRequest,
    db: Session = Depends(get_db),
    _user=Depends(require_management_user),
):
    try:
        return preview_insert(db, data)
    except ScheduleInsertNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ScheduleInsertInvalidError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/insert-order/confirm", response_model=InsertOrderResult)
def confirm_insert(
    data: InsertOrderRequest,
    db: Session = Depends(get_db),
    user=Depends(require_management_user),
):
    try:
        operator_name = user.display_name or user.username
        result = confirm_insert_service(db, data, operator_name=operator_name)
        record_audit_log(
            db,
            operator_name,
            "schedule_insert_confirmed",
            "schedule",
            None,
            result.audit_detail,
        )
        db.commit()
        return result
    except ScheduleInsertNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ScheduleInsertInvalidError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/daily-roll")
def daily_roll(
    db: Session = Depends(get_db),
    _user=Depends(require_management_user),
):
    result = roll_schedule_tiers(db)
    result["approval_notifications"] = scan_approval_deadlines(db)
    return result

@router.get("/my-tasks", response_model=List[WorkspaceTaskOut])
def my_tasks(
    db: Session = Depends(get_db),
    user: User = Depends(require_authenticated_user),
):
    return get_workspace_tasks(db, user)


@router.get("/my-agenda", response_model=AgendaOut)
def my_agenda(
    start_date: date,
    end_date: date,
    assignee_id: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_authenticated_user),
):
    try:
        return get_workspace_agenda(db, user, start_date, end_date, assignee_id)
    except WorkspaceAgendaPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except WorkspaceAgendaInvalidError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

def _empty_delay_fields() -> dict:
    return {
        "delay_hours": None,
        "delay_reason": None,
        "delay_reported_at": None,
        "delay_started_at": None,
    }

def _should_include_delay_fields(slot: TimeSlot) -> bool:
    if slot.status in {"blocked", "interrupted", "completed"}:
        return True
    return slot.status == "running" and slot.actual_start is not None

def _enrich_slot(
    slot: TimeSlot,
    db: Session,
    delay_logs: dict[tuple[str, int], list[tuple[AuditLog, dict]]] | None = None,
    working_context=None,
) -> TimeSlotOut:
    current_time = datetime.now()
    task = slot.task
    inst = slot.instrument
    proj = task.project if task else None
    delay_fields = (
        _latest_delay_fields(task.id, db, slot, delay_logs)
        if task and (task.delay_status == "delayed" or _should_include_delay_fields(slot))
        else _empty_delay_fields()
    )
    task_segments = [item for item in (task.execution_segments if task else []) if item.started_at]
    task_actual_start = min((item.started_at for item in task_segments), default=None)
    task_actual_end = (
        max((item.ended_at for item in task_segments if item.ended_at), default=None)
        if task and task.status in {"done", "completed"}
        else None
    )
    actual_start, actual_end = _slot_actual_window(task, slot, current_time)
    return TimeSlotOut(
        id=slot.id, schedule_run_id=slot.schedule_run_id,
        task_id=slot.task_id, instrument_id=slot.instrument_id,
        plan_start=slot.plan_start, plan_end=slot.plan_end,
        actual_start=actual_start, actual_end=actual_end,
        task_actual_start=task_actual_start, task_actual_end=task_actual_end,
        is_night_run=bool(slot.is_night_run),
        night_run_actual_window=night_slot_actual_window(slot, current_time),
        display_spans=_slot_display_spans(db, slot, actual_start, actual_end, working_context),
        tier=slot.tier,
        status=night_slot_status(slot, current_time) if slot.is_night_run else slot.status,
        execution_status=_slot_execution_status(slot, task, current_time),
        task_name=task.name if task else None,
        top_level_task_name=top_level_task_name(task) if task else None,
        task_type=task.task_type if task else None,
        task_status=task.status if task else None,
        delay_status=task.delay_status if task else "not_delayed",
        project_code=proj.code if proj else None,
        project_name=proj.name if proj else None,
        instrument_name=inst.name if inst else None,
        instrument_code=inst.code if inst else None,
        assignee_id=task.assignee_id if task else None,
        assignee_name=task.assignee.display_name if task and task.assignee else None,
        project_id=task.project_id if task else None,
        **delay_fields,
    )


def _slot_execution_status(slot: TimeSlot, task: Task | None, now: datetime | None = None) -> str:
    if slot.is_night_run:
        return night_slot_status(slot, now or datetime.now())
    # 口径统一：时间槽的显示状态跟着任务当前状态走，历史段不按各自结果单独显示。
    # 曾经把"被暂停打断的那一段"固定成暂停，但同样跑过的、正常做到收工的段仍然
    # 跟着任务显示运行中，两种历史段一冻一跟，反而不一致。
    if task and task.status == "running":
        return "running"
    if slot.status == "running" and slot.actual_start is not None and slot.actual_end is None:
        return "running"
    if slot.status == "scheduled":
        return "scheduled"
    # 重排会把未重新生成的任务状态重置为 pending，但不能抹掉已有暂停/中断段的
    # 执行语义；首页预警和甘特图需要告诉用户任务是暂停，而不是待处理。
    if slot.status in {"paused", "interrupted"} and (
        task is None or task.status not in {"done", "completed"}
    ):
        return slot.status
    return resolve_task_execution_status(task)


def _slot_display_spans(
    db: Session,
    slot: TimeSlot,
    actual_start: datetime | None,
    actual_end: datetime | None,
    working_context=None,
) -> list[tuple[datetime, datetime]]:
    """时间槽在甘特图上应当画出来的分段。

    显示窗口取实际时间（两端都有时）否则取计划时间，再按工作日历切开：一个
    周五开始、周一才结束的槽，数据上保留完整起止，但画出来是"周五一段 +
    周一一段"，周末留空。夜间运行不切——那段时间仪器确实被占用着。
    """
    start = actual_start if actual_start and actual_end else slot.plan_start
    end = actual_end if actual_start and actual_end else slot.plan_end
    if not start or not end or end <= start:
        return []
    if slot.is_night_run:
        return [(start, end)]
    return working_time_spans(db, start, end, slot.instrument_id, working_context)


def _latest_delay_fields(
    task_id: int,
    db: Session,
    slot: TimeSlot,
    delay_logs: dict[tuple[str, int], list[tuple[AuditLog, dict]]] | None = None,
) -> dict:
    if delay_logs is not None:
        matched_logs = delay_logs.get((slot.schedule_run_id, task_id), [])
        return _delay_fields_from_logs(matched_logs)
    logs = _query_delay_logs(db)
    matched_logs: list[tuple[AuditLog, dict]] = []
    for log in logs:
        detail = _audit_detail_dict(log.detail)
        if detail.get("schedule_run_id") != slot.schedule_run_id:
            continue
        if detail.get("task_id") == task_id:
            matched_logs.append((log, detail))
    return _delay_fields_from_logs(matched_logs)


def _query_delay_logs(db: Session) -> list[AuditLog]:
    return (
        db.query(AuditLog)
        .filter(AuditLog.action == "task_delay_reported")
        .order_by(AuditLog.created_at.desc())
        .limit(500)
        .all()
    )


def _load_delay_logs(
    db: Session,
    slots: list[TimeSlot],
) -> dict[tuple[str, int], list[tuple[AuditLog, dict]]]:
    delayed_keys = {
        (slot.schedule_run_id, slot.task_id)
        for slot in slots
        if slot.task and (slot.task.delay_status == "delayed" or _should_include_delay_fields(slot))
    }
    if not delayed_keys:
        return {}
    result: dict[tuple[str, int], list[tuple[AuditLog, dict]]] = {}
    for log in _query_delay_logs(db):
        detail = _audit_detail_dict(log.detail)
        key = (detail.get("schedule_run_id"), detail.get("task_id"))
        if key in delayed_keys:
            result.setdefault(key, []).append((log, detail))
    return result


def _delay_fields_from_logs(matched_logs: list[tuple[AuditLog, dict]]) -> dict:
    if not matched_logs:
        return _empty_delay_fields()
    total_hours = sum(float(detail.get("delay_hours") or 0) for _log, detail in matched_logs)
    reasons = [str(detail["reason"]) for _log, detail in reversed(matched_logs) if detail.get("reason")]
    delay_starts = [detail.get("delay_started_at") for _log, detail in matched_logs if detail.get("delay_started_at")]
    return {
        "delay_hours": total_hours,
        "delay_reason": "；".join(dict.fromkeys(reasons)) or None,
        "delay_reported_at": matched_logs[0][0].created_at,
        "delay_started_at": min(delay_starts) if delay_starts else None,
    }

def _audit_detail_dict(detail) -> dict:
    if isinstance(detail, dict):
        return detail
    if isinstance(detail, str):
        try:
            parsed = json.loads(detail)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}
