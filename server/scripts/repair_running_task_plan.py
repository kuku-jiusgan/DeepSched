"""校正连续运行任务的历史计划。默认在内存副本预演；--apply 原子写入。"""

import argparse
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select, text

from app.core.config import get_settings
from app.core.database import Base, SessionLocal
from app.models import (
    AuditLog, Instrument, Project, ScheduleEpoch, ScheduleSlotChangeLog,
    Task, TaskDependency, TaskExecutionSegment, TaskNightRun, TimeSlot,
)
from app.models.pending_approval_snapshot import PendingApprovalChange
from app.services.instrument_bridge_sync_service import rebuild_instrument_bridge_reservations
from app.services.instrument_working_time_service import load_working_time_context
from app.services.schedule_epoch_service import claim, current_epoch
from app.services.schedule_replan_closure_service import collect_replan_task_ids
from app.services.schedule_replan_validation_service import ensure_replan_consistent
from app.services.schedule_slot_change_log_service import supersede_slot
from app.services.schedule_rule_service import get_solver_constraints
from app.services.schedule_working_time_service import working_time_chunks
from app.services.scheduler import SchedulerService
from app.services.scheduler_helpers import time_horizon
from app.services.scheduler_persistence import _create_slot
from app.services.scheduler_result_service import new_schedule_run_id
from app.services.task_execution_service import ensure_predecessors_completed
from app.services.task_progress_service import planned_task_minutes
from scripts.running_task_repair_snapshot import (
    capture_snapshot, fingerprint, isolated_database, row_data, save_backup,
)


_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RepairRequest:
    project_code: str
    task_id: int
    started_at: datetime
    followup_task_ids: frozenset[int]


@dataclass
class RepairPlan:
    task: Task
    anchor: TimeSlot
    slots: list[TimeSlot]
    chunks: list[tuple[datetime, datetime]]
    followups: list[Task]
    queue_dependencies: list[tuple[int, int]]
    input_fingerprint: str
    is_unchanged: bool


def active_slots(db, task_ids: set[int]) -> list[TimeSlot]:
    return db.query(TimeSlot).filter(
        TimeSlot.task_id.in_(task_ids), TimeSlot.lifecycle_status == "active",
    ).order_by(TimeSlot.plan_start, TimeSlot.id).all()


def validate_target(db, request: RepairRequest, now: datetime):
    task = db.get(Task, request.task_id)
    if task is None or task.project.code != request.project_code:
        raise ValueError("任务与指定项目不匹配")
    if task.children or task.status != "running" or task.is_external_gate:
        raise ValueError("仅允许校正运行中的叶子任务")
    if task.executed_minutes or task.allow_split or task.switchover_hours:
        raise ValueError("仅支持无已结算执行工时、无切换工时的连续运行任务")
    segments = db.query(TaskExecutionSegment).filter_by(task_id=task.id).all()
    if len(segments) != 1 or segments[0].ended_at is not None:
        raise ValueError("任务必须只有一条未结束的执行段")
    segment = segments[0]
    slots = active_slots(db, {task.id})
    anchors = [slot for slot in slots if slot.actual_start is not None]
    if len(anchors) != 1:
        raise ValueError("任务必须只有一个实际运行锚点")
    anchor = anchors[0]
    if (
        segment.slot_id != anchor.id or segment.started_at != request.started_at
        or anchor.actual_start != request.started_at or anchor.actual_end is not None
        or anchor.status != "running" or segment.instrument_id != anchor.instrument_id
        or request.started_at > now or request.started_at.second
        or request.started_at.microsecond
    ):
        raise ValueError("实际开始时间或执行段与预期不一致，停止修复")
    if any(
        slot.is_night_run or slot.instrument_id != anchor.instrument_id
        or slot.actual_end is not None or slot.tier == "frozen"
        or (slot.id != anchor.id and slot.status != "scheduled") for slot in slots
    ) or db.query(TaskNightRun).filter(
        TaskNightRun.task_id == task.id, TaskNightRun.lifecycle_status == "active",
    ).first():
        raise ValueError("任务存在冻结、夜间运行或不一致的续接槽")
    if task.requires_instrument and anchor.instrument_id not in (task.instrument_ids or []):
        raise ValueError("运行仪器与任务配置不一致")
    if task.requires_human and task.assignee_id is None:
        raise ValueError("人工任务缺少负责人")
    ensure_predecessors_completed(task)
    return task, anchor, slots


def target_chunks(db, task, anchor, now):
    minutes = planned_task_minutes(task)
    if minutes <= 0:
        raise ValueError("计划工作量必须大于零")
    rule = get_solver_constraints(db, read_only=True)["working_hours"]
    context = load_working_time_context(
        db, anchor.actual_start, time_horizon(now=anchor.actual_start)[1],
        rule_params=rule.params, rule_enabled=rule.is_enabled,
    )
    chunks = working_time_chunks(db, anchor.actual_start, minutes / 60, anchor.instrument_id, context=context)
    if not chunks or chunks[0][0] != anchor.actual_start or now >= chunks[0][1]:
        raise ValueError("仅支持首个工作时段内、从有效工作时间开始的连续运行校正")
    deadline = task.latest_due or task.project.end_date
    if task.project.end_date is None or chunks[-1][1] > min(deadline, task.project.end_date):
        raise ValueError("校正计划超过任务或项目截止时间")
    if anchor.instrument_id is not None:
        instrument = db.get(Instrument, anchor.instrument_id)
        if instrument is None or instrument.status == "fault" or instrument.availability_status != "available":
            raise ValueError("运行仪器不可用，停止修复")
        if any(max(start, window.start_time) < min(end, window.end_time)
               for start, end in chunks for window in instrument.maintenance_windows):
            raise ValueError("校正计划与仪器维护窗口重叠")
    return chunks


def followup_scope(db, request, task, anchor):
    instrument_ids = {anchor.instrument_id} if anchor.instrument_id is not None else set()
    assignee_ids = {task.assignee_id} if task.requires_human and task.assignee_id is not None else set()
    closure = collect_replan_task_ids(db, {task.id}, instrument_ids, assignee_ids, anchor.actual_start)
    candidates = db.query(Task).filter(Task.id.in_(closure - {task.id})).all()
    movable = []
    for candidate in candidates:
        slots = active_slots(db, {candidate.id})
        if not slots and candidate.status == "waiting_external":
            continue
        if (
            not slots or candidate.status != "scheduled" or candidate.executed_minutes
            or candidate.project_id != task.project_id or candidate.execution_segments
            or any(s.tier == "frozen" or s.status != "scheduled" or s.actual_start
                   or s.actual_end or s.is_night_run for s in slots)
        ):
            raise ValueError("受影响队列包含无法无损替换的任务，停止修复")
        movable.append(candidate)
    if {candidate.id for candidate in movable} != set(request.followup_task_ids):
        raise ValueError("受影响任务范围与指定范围不一致，请重新预览")
    return sorted(movable, key=lambda item: (active_slots(db, {item.id})[0].plan_start, item.id))


def queue_dependencies(db, tasks):
    groups = {}
    for task in tasks:
        instruments = {s.instrument_id for s in active_slots(db, {task.id}) if s.instrument_id is not None}
        for instrument_id in instruments:
            groups.setdefault(("instrument", instrument_id), []).append(task.id)
        if task.requires_human and task.assignee_id is not None:
            groups.setdefault(("assignee", task.assignee_id), []).append(task.id)
    return sorted({(current, previous) for ids in groups.values() for previous, current in zip(ids, ids[1:])})


def build_repair_plan(db, request: RepairRequest, now: datetime) -> RepairPlan:
    snapshot_hash = fingerprint(capture_snapshot(db))
    task, anchor, slots = validate_target(db, request, now)
    chunks = target_chunks(db, task, anchor, now)
    unchanged = [(s.plan_start, s.plan_end) for s in slots] == chunks
    followups = followup_scope(db, request, task, anchor)
    return RepairPlan(task, anchor, slots, chunks, followups,
                      queue_dependencies(db, followups), snapshot_hash, unchanged)


def align_target(db, plan: RepairPlan, now: datetime) -> str:
    run_id = new_schedule_run_id()
    anchor = plan.anchor
    before = row_data(anchor)
    anchor.plan_start, anchor.plan_end = plan.chunks[0]
    anchor.schedule_run_id = run_id
    db.add(ScheduleSlotChangeLog(
        schedule_run_id=run_id, slot_id=anchor.id, task_id=anchor.task_id,
        project_id=plan.task.project_id, instrument_id=anchor.instrument_id,
        change_type="updated", reason_type="running_plan_repair",
        before_start=before["plan_start"], before_end=before["plan_end"],
        after_start=anchor.plan_start, after_end=anchor.plan_end,
        before_status=before["status"], after_status=anchor.status,
        detail={"summary": "校正运行中任务计划", "previous_schedule_run_id": before["schedule_run_id"]},
    ))
    for slot in plan.slots:
        if slot.id != anchor.id:
            supersede_slot(db, slot, "运行中任务计划校正")
    db.flush()
    for start, end in plan.chunks[1:]:
        _create_slot(db, plan.task, db.get(Instrument, anchor.instrument_id) if anchor.instrument_id else None,
                     start, end, now, now + timedelta(days=get_settings().CONFIRMED_DAYS), run_id)
    db.flush()
    return run_id


def replan_followups(db, plan: RepairPlan, now: datetime) -> str | None:
    if not plan.followups:
        rebuild_instrument_bridge_reservations(db)
        return None
    ids = {task.id for task in plan.followups}
    slots = active_slots(db, ids)
    release, _, _ = time_horizon(start_at=plan.chunks[-1][1])
    fixed = {}
    for task in plan.followups:
        if task.requires_instrument:
            instruments = {s.instrument_id for s in slots if s.task_id == task.id}
            if len(instruments) != 1 or None in instruments:
                raise ValueError("后续任务的原仪器不唯一，停止修复")
            fixed[task.id] = instruments.pop()
    result = SchedulerService(db).generate(
        task_ids=sorted(ids), current_project_id=plan.task.project_id,
        replaceable_task_ids=ids, released_slot_ids={slot.id for slot in slots},
        earliest_start_bounds={task_id: release for task_id in ids},
        additional_dependencies=plan.queue_dependencies, fixed_instrument_ids=fixed,
        commit=False, rollback_on_conflict=False, emit_advance_notifications=False,
        include_failure_diagnostics=False, now=now, solver_time_limit=15,
    )
    if result.get("status") != "ok" or not result.get("schedule_run_id"):
        raise ValueError(result.get("message") or "后续队列重排失败")
    return result["schedule_run_id"]


def verify_repair(db, plan, target_run_id, followup_run_id, before):
    db.flush()
    scope = {plan.task.id, *(task.id for task in plan.followups)}
    after = capture_snapshot(db)
    for table in (
        "project", "milestone", "task_dependency", "task_capability_requirement",
        "instrument", "instrument_capability", "maintenance_window", "instrument_fault",
        "schedule_rule", "task_execution_segment", "task_night_run",
    ):
        if before[table] != after[table]:
            raise ValueError(f"修复改变了执行记录或基础配置（{table}），停止提交")
    if [row for row in before["time_slot"] if row["task_id"] not in scope] != [
        row for row in after["time_slot"] if row["task_id"] not in scope
    ]:
        raise ValueError("修复影响了指定范围外的时间槽，停止提交")
    if [row for row in before["task"] if row["id"] not in scope] != [
        row for row in after["task"] if row["id"] not in scope
    ]:
        raise ValueError("修复影响了指定范围外的任务，停止提交")
    if row_data(plan.task) != next(row for row in before["task"] if row["id"] == plan.task.id):
        raise ValueError("修复改变了运行任务状态或累计工时，停止提交")
    for task_id in scope:
        task = db.get(Task, task_id)
        slots = active_slots(db, {task_id})
        minutes = sum((s.plan_end - s.plan_start).total_seconds() / 60 for s in slots)
        if not slots or minutes != planned_task_minutes(task) or max(s.plan_end for s in slots) > task.project.end_date:
            raise ValueError("修复后工作量或项目截止时间不一致")
    dependencies = [tuple(row) for row in db.query(TaskDependency.task_id, TaskDependency.predecessor_id).filter(
        TaskDependency.task_id.in_(scope),
    ).all()]
    ensure_replan_consistent(db, target_run_id, dependencies, [])
    if followup_run_id:
        ensure_replan_consistent(db, followup_run_id, dependencies, plan.queue_dependencies)


def apply_repair(db, plan: RepairPlan, backup: Path | None, now: datetime):
    if plan.is_unchanged:
        return {"status": "unchanged", "fingerprint": plan.input_fingerprint}
    before = capture_snapshot(db)
    if fingerprint(before) != plan.input_fingerprint:
        raise ValueError("排程输入在计划生成后发生变化，停止修复")
    claim(db, current_epoch(db))
    target_run_id = align_target(db, plan, now)
    followup_run_id = replan_followups(db, plan, now)
    verify_repair(db, plan, target_run_id, followup_run_id, before)
    db.add(AuditLog(
        user_name="系统修复", action="running_task_plan_repaired", target_type="task",
        target_id=plan.task.id, detail={
            "summary": "校正运行中任务计划并前移后续队列", "result": "success",
            "category": "schedule", "backup": str(backup) if backup else None,
            "input_fingerprint": plan.input_fingerprint,
            "target_display": f"{plan.task.project.code} · {plan.task.name}",
            "schedule_run_id": target_run_id, "followup_schedule_run_id": followup_run_id,
            "affected_task_ids": [plan.task.id, *(task.id for task in plan.followups)],
        },
    ))
    db.add(PendingApprovalChange(changed_at=now))
    db.flush()
    scope = {plan.task.id, *(task.id for task in plan.followups)}
    return {
        "status": "ok", "fingerprint": plan.input_fingerprint, "backup": str(backup) if backup else None,
        "schedule_run_id": target_run_id, "followup_schedule_run_id": followup_run_id,
        "slots": [row_data(slot) for slot in active_slots(db, scope)],
    }


def lock_repair_inputs(db, request):
    # 数据库版本锁覆盖独立脚本与服务进程；任务行锁阻止执行状态同时改变。
    epoch = db.query(ScheduleEpoch).filter_by(id=1).with_for_update().one_or_none()
    if epoch is None:
        raise ValueError("排程版本记录不存在，停止修复")
    project = db.query(Project).filter_by(code=request.project_code).with_for_update().one_or_none()
    if project is None:
        raise ValueError("指定项目不存在")
    db.query(Task).filter(Task.project_id == project.id).order_by(Task.id).with_for_update().all()
    scope = {request.task_id, *request.followup_task_ids}
    for model in (TimeSlot, TaskExecutionSegment, TaskNightRun):
        db.query(model).filter(model.task_id.in_(scope)).order_by(model.id).with_for_update().all()
    # 规则、工作日历和仪器配置在本次事务内保持不变。
    for name in ("schedule_rule", "sys_calendar", "instrument", "maintenance_window", "instrument_fault"):
        table = Base.metadata.tables[name]
        db.execute(select(table).order_by(*table.primary_key.columns).with_for_update()).all()


def execute(request, apply=False, expected_fingerprint=None, backup_dir=None, now=None):
    now = now or datetime.now()
    with SessionLocal() as db:
        try:
            if not apply:
                db.execute(text("START TRANSACTION READ ONLY"))
                snapshot = capture_snapshot(db)
                db.rollback()
                with isolated_database(snapshot) as replica:
                    plan = build_repair_plan(replica, request, now)
                    result = apply_repair(replica, plan, None, now)
                    return {**result, "mode": "preview"}
            if not expected_fingerprint or backup_dir is None:
                raise ValueError("正式写入必须提供预览指纹和备份目录")
            lock_repair_inputs(db, request)
            plan = build_repair_plan(db, request, now)
            if plan.input_fingerprint != expected_fingerprint:
                raise ValueError("数据已不同于预览输入，请重新预览")
            backup = None if plan.is_unchanged else save_backup(capture_snapshot(db), backup_dir, request.task_id)
            result = apply_repair(db, plan, backup, now)
            db.commit()
            _logger.warning("running_task_plan_repair_committed task_id=%s status=%s backup=%s",
                            request.task_id, result["status"], backup)
            return {**result, "mode": "apply"}
        except Exception:
            db.rollback()
            _logger.exception("running_task_plan_repair_failed task_id=%s apply=%s", request.task_id, apply)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-code", required=True)
    parser.add_argument("--task-id", type=int, required=True)
    parser.add_argument("--expected-started-at", type=datetime.fromisoformat, required=True)
    parser.add_argument("--followup-task-ids", type=int, nargs="*", default=[])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-fingerprint")
    parser.add_argument("--backup-dir", type=Path,
                        default=Path(__file__).resolve().parents[2] / ".runtime" / "repairs")
    args = parser.parse_args()
    request = RepairRequest(args.project_code, args.task_id, args.expected_started_at,
                            frozenset(args.followup_task_ids))
    print(json.dumps(execute(request, args.apply, args.expected_fingerprint, args.backup_dir),
                     ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
