"""按正式签批流程纠正计划，保留实际执行；默认在内存副本中预演。"""

import argparse
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import AuditLog, Instrument, ScheduleCalendarSnapshot, ScheduleSlotChangeLog, Task, TaskDependency
from app.models.pending_approval_snapshot import PendingApprovalChange
from app.services.instrument_bridge_sync_service import rebuild_instrument_bridge_reservations
from app.services.schedule_epoch_service import claim, current_epoch
from app.services.schedule_replan_validation_service import ensure_replan_consistent
from app.services.schedule_slot_change_log_service import supersede_slot
from app.services.scheduler_persistence import _create_slot
from app.services.scheduler_result_service import new_schedule_run_id
from app.services.task_progress_service import planned_task_minutes
from scripts.approval_plan_replay import (
    ApprovalRepairRequest, clear_stale_approval, descendant_ids,
    replay_formal_approval, validate_basis,
)
from scripts.repair_running_task_plan import (
    RepairRequest, active_slots, lock_repair_inputs, validate_target,
)
from scripts.running_task_repair_snapshot import (
    capture_snapshot, fingerprint, isolated_database, load_backup, row_data, save_backup,
)


_logger = logging.getLogger(__name__)


def execution_request(request):
    return RepairRequest(request.project_code, request.task_id, request.started_at,
                         request.affected_task_ids - {request.task_id})


def layout(slots):
    fields = ("task_id", "instrument_id", "plan_start", "plan_end")
    rows = [{key: getattr(s, key) for key in fields} for s in slots]
    return sorted(rows, key=lambda row: (row["task_id"], row["plan_start"]))


def validate_live(db, request, replay, now):
    task, anchor, _ = validate_target(db, execution_request(request), now)
    gate = db.get(Task, request.gate_id)
    if gate is None or gate.project_id != task.project_id or gate.gate_status != "approved" or gate.approved_at != replay["approved_at"]:
        raise ValueError("目标方案当前签批状态与回放不一致")
    blocked = set()
    for gate_id in request.stale_gate_ids:
        stale = db.get(Task, gate_id)
        if stale is None or not stale.is_external_gate or stale.project_id != task.project_id:
            raise ValueError("指定的历史签批不属于当前项目")
        if stale.gate_status not in {"approved", "not_submitted"}:
            raise ValueError("待清理签批状态已发生变化，请重新核查")
        blocked.update(descendant_ids(db, gate_id))
    if blocked != replay["blocked_task_ids"]:
        raise ValueError("待清理签批的下游范围已经变化")
    for task_id in request.affected_task_ids - {request.task_id}:
        candidate = db.get(Task, task_id)
        if candidate is None or candidate.project_id != task.project_id or candidate.children or candidate.executed_minutes or candidate.execution_segments:
            raise ValueError("修复范围包含已执行任务或不属于当前项目的任务")
        if candidate.status not in {"scheduled", "waiting_external"}:
            raise ValueError("后续任务当前状态不允许校正")
        if any(s.actual_start or s.actual_end or s.tier == "frozen" or s.is_night_run
               or s.status != "scheduled" for s in active_slots(db, {task_id})):
            raise ValueError("修复范围包含受保护或异常时间槽")
    return task, anchor, gate


def is_unchanged(db, request, replay):
    expected = sorted(replay["slots"], key=lambda row: (row["task_id"], row["plan_start"]))
    return layout(active_slots(db, set(request.affected_task_ids))) == expected and all(
        db.get(Task, gate_id).gate_status == "not_submitted"
        and all(getattr(db.get(Task, gate_id), field) is None for field in (
            "submitted_at", "approved_at", "approved_by", "approval_schedule_run_id",
        )) for gate_id in request.stale_gate_ids
    ) and all(db.get(Task, task_id).status == "waiting_external" for task_id in replay["blocked_task_ids"])


def reset_stale_branches(db, request, replay):
    for gate_id in request.stale_gate_ids:
        gate = db.get(Task, gate_id)
        before = json.loads(json.dumps(row_data(gate), default=str))
        clear_stale_approval(gate)
        db.add(AuditLog(
            user_name="系统修复", action="stale_approval_cleared", target_type="approval_gate",
            target_id=gate_id, detail={
                "summary": "按用户确认清除当前分组沿用的历史签批", "result": "success",
                "category": "schedule", "before": before,
            },
        ))
    for task_id in replay["blocked_task_ids"]:
        task = db.get(Task, task_id)
        task.status = "waiting_external"
        task.schedule_dirty = False
        task.delay_status = "not_delayed"


def persist_layout(db, request, replay, anchor, now, run_id):
    rows = [row for row in replay["slots"] if row["task_id"] == request.task_id]
    if not rows or rows[0]["instrument_id"] != anchor.instrument_id:
        raise ValueError("正式签批回放缺少目标任务或改变了实际运行仪器")
    before_start, before_end = anchor.plan_start, anchor.plan_end
    for slot in active_slots(db, set(request.affected_task_ids)):
        if slot.id != anchor.id:
            supersede_slot(db, slot, "按正式签批回放纠正计划")
    anchor.plan_start, anchor.plan_end = rows[0]["plan_start"], rows[0]["plan_end"]
    anchor.schedule_run_id = run_id
    db.add(ScheduleSlotChangeLog(
        schedule_run_id=run_id, slot_id=anchor.id, task_id=anchor.task_id,
        project_id=anchor.task.project_id, instrument_id=anchor.instrument_id,
        change_type="updated", reason_type="approval_plan_repair",
        before_start=before_start, before_end=before_end,
        after_start=anchor.plan_start, after_end=anchor.plan_end,
        before_status=anchor.status, after_status=anchor.status,
        detail={"summary": "按正式签批流程校正计划，保留实际执行", "gate_id": request.gate_id},
    ))
    db.flush()
    for row in replay["slots"]:
        if row == rows[0]:
            continue
        instrument = db.get(Instrument, row["instrument_id"]) if row["instrument_id"] is not None else None
        _create_slot(db, db.get(Task, row["task_id"]), instrument, row["plan_start"], row["plan_end"],
                     now, now + timedelta(days=get_settings().CONFIRMED_DAYS), run_id)
    rebuild_instrument_bridge_reservations(db, run_id)


def verify_correction(db, request, replay, before, run_id):
    db.flush()
    after = capture_snapshot(db)
    for name in ("task_execution_segment", "task_night_run"):
        if before[name] != after[name]:
            raise ValueError("校正改变了实际执行记录，停止提交")
    expected = sorted(replay["slots"], key=lambda row: (row["task_id"], row["plan_start"]))
    if layout(active_slots(db, set(request.affected_task_ids))) != expected:
        raise ValueError("保存后的时间槽与正式签批回放不同")
    mutable = request.affected_task_ids | request.stale_gate_ids | {request.gate_id}
    for name, key, ids in (("task", "id", mutable), ("time_slot", "task_id", request.affected_task_ids)):
        if [r for r in before[name] if r[key] not in ids] != [r for r in after[name] if r[key] not in ids]:
            raise ValueError("校正改变了指定范围外的任务或时间槽")
    old_target = next(r for r in before["task"] if r["id"] == request.task_id)
    if row_data(db.get(Task, request.task_id)) != old_target:
        raise ValueError("校正改变了运行任务状态或累计工时")
    for task_id in request.affected_task_ids:
        task = db.get(Task, task_id)
        slots = active_slots(db, {task_id})
        if task_id in replay["blocked_task_ids"]:
            if slots or task.status != "waiting_external":
                raise ValueError("未签批分支仍存在正式排程")
            continue
        minutes = sum((s.plan_end - s.plan_start).total_seconds() / 60 for s in slots)
        if not slots or minutes != planned_task_minutes(task) or max(s.plan_end for s in slots) > task.project.end_date:
            raise ValueError("签批后计划工作量或截止时间不一致")
    dependencies = [tuple(row) for row in db.query(TaskDependency.task_id, TaskDependency.predecessor_id).filter(
        TaskDependency.task_id.in_(request.affected_task_ids),
    )]
    ensure_replan_consistent(db, run_id, dependencies, [])


def apply_correction(db, request, basis, now, backup=None):
    before = capture_snapshot(db)
    validate_basis(before, basis, request)
    replay = replay_formal_approval(basis, request)
    task, anchor, gate = validate_live(db, request, replay, now)
    if is_unchanged(db, request, replay):
        return {"status": "unchanged", "fingerprint": fingerprint(before)}
    claim(db, current_epoch(db))
    run_id = new_schedule_run_id()
    reset_stale_branches(db, request, replay)
    persist_layout(db, request, replay, anchor, now, run_id)
    gate.approval_schedule_status = "applied"
    gate.approval_schedule_run_id = run_id
    gate.approval_schedule_message = replay["message"]
    gate.approval_moved_tasks = 0
    calendar = dict(replay["calendar_snapshot"])
    calendar["replan_diagnostic"] = {"basis": "formal_approval_replay", "gate_id": request.gate_id,
                                     "stale_gate_ids": sorted(request.stale_gate_ids)}
    db.add(ScheduleCalendarSnapshot(schedule_run_id=run_id, **calendar))
    verify_correction(db, request, replay, before, run_id)
    db.add(AuditLog(
        user_name="系统修复", action="approval_plan_repaired", target_type="task", target_id=task.id,
        detail={"summary": "按正式签批流程纠正计划并清理未签批正式占用", "result": "success",
                "category": "schedule", "schedule_run_id": run_id, "gate_id": request.gate_id,
                "approved_at": str(replay["approved_at"]), "backup": str(backup) if backup else None,
                "basis_fingerprint": fingerprint(basis), "input_fingerprint": fingerprint(before),
                "affected_task_ids": sorted(request.affected_task_ids),
                "cleared_stale_gate_ids": sorted(request.stale_gate_ids)},
    ))
    db.add(PendingApprovalChange(changed_at=now))
    db.flush()
    return {"status": "ok", "fingerprint": fingerprint(before), "schedule_run_id": run_id,
            "backup": str(backup) if backup else None, "slots": layout(active_slots(db, set(request.affected_task_ids))),
            "blocked_task_ids": sorted(replay["blocked_task_ids"])}


def execute_correction(request, basis_path, apply=False, expected_fingerprint=None, backup_dir=None):
    basis = load_backup(basis_path)
    now = datetime.now()
    with SessionLocal() as db:
        try:
            if not apply:
                db.execute(text("START TRANSACTION READ ONLY"))
                snapshot = capture_snapshot(db)
                db.rollback()
                with isolated_database(snapshot) as replica:
                    return {**apply_correction(replica, request, basis, now), "mode": "preview"}
            if not expected_fingerprint or backup_dir is None:
                raise ValueError("正式校正必须提供预览指纹和备份目录")
            lock_repair_inputs(db, execution_request(request))
            snapshot = capture_snapshot(db)
            if fingerprint(snapshot) != expected_fingerprint:
                raise ValueError("当前数据已不同于预览，请重新核查")
            backup = save_backup(snapshot, backup_dir, request.task_id)
            result = apply_correction(db, request, basis, now, backup)
            db.commit()
            _logger.warning("approval_plan_repair_committed task_id=%s backup=%s", request.task_id, backup)
            return {**result, "mode": "apply"}
        except Exception:
            db.rollback()
            _logger.exception("approval_plan_repair_failed task_id=%s apply=%s", request.task_id, apply)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-code", required=True)
    parser.add_argument("--gate-id", type=int, required=True)
    parser.add_argument("--task-id", type=int, required=True)
    parser.add_argument("--expected-started-at", type=datetime.fromisoformat, required=True)
    parser.add_argument("--affected-task-ids", type=int, nargs="+", required=True)
    parser.add_argument("--stale-gate-ids", type=int, nargs="*", default=[])
    parser.add_argument("--basis-backup", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-fingerprint")
    parser.add_argument("--backup-dir", type=Path, default=Path(__file__).resolve().parents[2] / ".runtime" / "repairs")
    args = parser.parse_args()
    request = ApprovalRepairRequest(args.project_code, args.gate_id, args.task_id, args.expected_started_at,
                                    frozenset(args.affected_task_ids), frozenset(args.stale_gate_ids))
    result = execute_correction(request, args.basis_backup, args.apply, args.expected_fingerprint, args.backup_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
