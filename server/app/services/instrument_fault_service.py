from __future__ import annotations

import logging
from datetime import datetime

from app.models import AuditLog, Instrument, InstrumentFault
from app.services.instrument_fault_schedule_service import (
    InstrumentFaultScheduleConflict,
    shift_faulted_instrument_slots,
)
from app.services.instrument_fault_interruption_service import (
    fault_interrupted_task_ids,
    resume_fault_interrupted_tasks,
)
from app.services.schedule_early_completion_replan_service import replan_released_resource_queue
from app.services.fault_replan_validation_service import ensure_fault_instrument_queue_complete


_logger = logging.getLogger(__name__)


class InstrumentFaultInvalidError(Exception):
    pass


class InstrumentFaultConflictError(Exception):
    def __init__(self, message: str, impact: dict):
        super().__init__(message)
        self.impact = impact


def list_open_faults(db):
    faults = (
        db.query(InstrumentFault)
        .filter(InstrumentFault.status == "open")
        .order_by(InstrumentFault.reported_at.desc())
        .all()
    )
    for fault in faults:
        _attach_fault_impact(db, fault)
    return faults


def list_faults(db):
    faults = (
        db.query(InstrumentFault)
        .order_by(InstrumentFault.reported_at.desc())
        .all()
    )
    for fault in faults:
        _attach_fault_impact(db, fault)
    return faults


def report_fault(db, instrument_id: int, description: str, estimated_resolved_at, resolved_at):
    instrument = db.query(Instrument).filter(Instrument.id == instrument_id).first()
    if not instrument:
        return None

    now = datetime.now()
    if not resolved_at and estimated_resolved_at <= now:
        raise InstrumentFaultInvalidError("预计维修完成时间必须晚于当前时间")

    is_resolved = resolved_at is not None
    instrument.status = "idle" if is_resolved else "fault"
    fault = InstrumentFault(
        instrument_id=instrument_id,
        description=description,
        reported_at=now,
        estimated_resolved_at=estimated_resolved_at,
        resolved_at=resolved_at,
        status="resolved" if is_resolved else "open",
    )
    db.add(fault)
    impact = {
        "shifted_slots": 0, "affected_tasks": 0, "notified_users": 0,
        "risk_tasks": 0, "affected_task_details": [],
    }
    if not is_resolved:
        try:
            impact = shift_faulted_instrument_slots(
                db,
                instrument,
                now,
                estimated_resolved_at,
            )
        except InstrumentFaultScheduleConflict as exc:
            _logger.warning(
                "instrument_fault_report_replan_failed instrument_id=%s", instrument_id,
                exc_info=True,
            )
            db.rollback()
            raise InstrumentFaultConflictError(str(exc), exc.impact) from exc
    db.flush()
    _record_fault_impact(db, fault.id, impact)
    db.commit()
    db.refresh(fault)
    fault.schedule_impact = impact
    fault.affected_tasks = impact.get("affected_task_details", [])
    return fault


def _attach_fault_impact(db, fault: InstrumentFault) -> None:
    impact = _stored_fault_impact(db, fault.id)
    # 历史影响只使用当时保存的快照。缺失时返回 null，不能用当前排程重算。
    fault.schedule_impact = impact
    fault.affected_tasks = None if impact is None else impact.get("affected_task_details", [])


def _stored_fault_impact(db, fault_id: int) -> dict | None:
    log = (
        db.query(AuditLog)
        .filter(
            AuditLog.target_type == "instrument_fault",
            AuditLog.target_id == fault_id,
            AuditLog.action.in_([
                "instrument_fault_rescheduled",
                "instrument_fault_history_rescheduled",
            ]),
        )
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .first()
    )
    if not log or not isinstance(log.detail, dict):
        return None
    impact = log.detail.get("impact", log.detail)
    return impact if isinstance(impact, dict) else None


def _record_fault_impact(db, fault_id: int, impact: dict) -> None:
    db.add(AuditLog(
        user_name="system",
        action="instrument_fault_rescheduled",
        target_type="instrument_fault",
        target_id=fault_id,
        detail={"impact": impact},
    ))


def resolve_fault(db, instrument_id: int, fault_id: int, operator_id: int | None = None):
    fault = db.query(InstrumentFault).filter(
        InstrumentFault.id == fault_id,
        InstrumentFault.instrument_id == instrument_id,
    ).first()
    if not fault:
        return None

    try:
        _apply_fault_resolution(db, fault, datetime.now(), operator_id)
        db.commit()
    except InstrumentFaultScheduleConflict as exc:
        db.rollback()
        raise InstrumentFaultConflictError(str(exc), exc.impact) from exc
    except Exception:
        db.rollback()
        _logger.exception("fault_resolution_failed instrument_id=%s fault_id=%s", instrument_id, fault_id)
        raise
    db.refresh(fault)
    _attach_fault_impact(db, fault)
    return fault


def _apply_fault_resolution(db, fault: InstrumentFault, resolved_at: datetime, operator_id: int | None) -> None:
    fault.resolved_at = resolved_at
    fault.status = "resolved"
    instrument = db.query(Instrument).filter(Instrument.id == fault.instrument_id).first()
    if instrument:
        instrument.status = "idle"
    db.flush()
    # 这次故障暂停的任务，剩余工时先跟着下面的重排走到真实的维修完成时间上，
    # 再自动恢复为进行中——不能留在按预计维修时间排出来的位置，也不该让人再点一次继续。
    interrupted_task_ids = fault_interrupted_task_ids(db, fault.instrument_id, fault.reported_at)
    if instrument:
        # 所有维修完成路径都先处理过期的未执行排程，包括准时完成和提前完成。
        shift_faulted_instrument_slots(
            db, instrument, min(fault.estimated_resolved_at or resolved_at, resolved_at), resolved_at,
        )
        if fault.estimated_resolved_at and resolved_at < fault.estimated_resolved_at:
            result = replan_released_resource_queue(
                db, instrument.id, resolved_at, extra_task_ids=interrupted_task_ids,
            )
            if result.get("status") != "ok":
                raise InstrumentFaultScheduleConflict(result.get("message", "维修完成后无法重排任务队列"), {})
        ensure_fault_instrument_queue_complete(db, instrument.id, resolved_at)
    resume_fault_interrupted_tasks(db, interrupted_task_ids, resolved_at, operator_id)
