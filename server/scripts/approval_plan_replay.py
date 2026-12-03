"""从有依据的历史输入回放正式签批排程，运行事实只在副本中移出。"""

from dataclasses import dataclass
from datetime import datetime

from app.models import ScheduleCalendarSnapshot, Task, TaskExecutionSegment, TimeSlot
from app.services.approval_gate_schedule_context import build_approval_schedule_context
from app.services.project_plan_apply_service import apply_project_plan
from app.services.scheduler import SchedulerService
from scripts.running_task_repair_snapshot import isolated_database, row_data


@dataclass(frozen=True)
class ApprovalRepairRequest:
    project_code: str
    gate_id: int
    task_id: int
    started_at: datetime
    affected_task_ids: frozenset[int]
    stale_gate_ids: frozenset[int]


def descendant_ids(db, gate_id: int) -> set[int]:
    return build_approval_schedule_context(db, db.get(Task, gate_id)).downstream_task_ids


def clear_stale_approval(gate) -> None:
    gate.status = "waiting_external"
    gate.gate_status = "not_submitted"
    for name in (
        "submitted_at", "approved_at", "approved_by", "approval_note",
        "approval_schedule_status", "approval_schedule_message", "approval_preview_token",
        "approval_schedule_run_id",
    ):
        setattr(gate, name, None)
    gate.approval_moved_tasks = 0
    gate.schedule_dirty = False


def validate_basis(current: dict, basis: dict, request: ApprovalRepairRequest) -> None:
    mutable_tasks = request.affected_task_ids | request.stale_gate_ids | {request.gate_id}
    for name in basis:
        old, new = basis[name], current[name]
        if name in {"schedule_epoch", "instrument_bridge_reservation"}:
            continue
        if name == "time_slot":
            old = [r for r in old if r["task_id"] not in request.affected_task_ids]
            new = [r for r in new if r["task_id"] not in request.affected_task_ids]
        if name == "task":
            old = [r for r in old if r["id"] not in mutable_tasks]
            new = [r for r in new if r["id"] not in mutable_tasks]
        if old != new:
            raise ValueError(f"历史输入与当前范围外数据不同（{name}），停止回放写入")
    task_fields = (
        "project_id", "parent_id", "plan_order", "task_type", "requires_instrument",
        "requires_human", "assignee_id", "instrument_ids", "est_duration_hours",
        "additional_planned_minutes", "allow_split", "switchover_hours",
    )
    old_tasks = {r["id"]: r for r in basis["task"]}
    new_tasks = {r["id"]: r for r in current["task"]}
    for task_id in mutable_tasks:
        if task_id not in old_tasks or task_id not in new_tasks:
            raise ValueError("历史备份缺少修复范围内的任务")
        if any(old_tasks[task_id][key] != new_tasks[task_id][key] for key in task_fields):
            raise ValueError("修复范围内的任务配置已改变，请重新核查")
    for field in ("gate_status", "approved_at", "approved_by"):
        if old_tasks[request.gate_id][field] != new_tasks[request.gate_id][field]:
            raise ValueError("目标方案的实际签批信息已改变")


def replay_formal_approval(basis: dict, request: ApprovalRepairRequest) -> dict:
    with isolated_database(basis) as db:
        gate = db.get(Task, request.gate_id)
        if gate is None or gate.project.code != request.project_code or gate.gate_status != "approved" or not gate.approved_at:
            raise ValueError("回放目标缺少有效的正式签批")
        context = build_approval_schedule_context(db, gate)
        downstream = context.downstream_task_ids
        if request.task_id not in downstream or not downstream <= request.affected_task_ids:
            raise ValueError("回放范围未完整包含目标签批下游")
        blocked_ids = set()
        for stale_id in request.stale_gate_ids:
            stale = db.get(Task, stale_id)
            if stale is None or not stale.is_external_gate or stale.project_id != gate.project_id:
                raise ValueError("待清理历史签批不属于指定项目")
            blocked_ids.update(descendant_ids(db, stale_id))
            clear_stale_approval(stale)
        if not blocked_ids <= request.affected_task_ids or blocked_ids & downstream:
            raise ValueError("待清理签批下游与指定修复范围不一致")
        reset_ids = downstream | blocked_ids
        db.query(TaskExecutionSegment).filter(TaskExecutionSegment.task_id.in_(reset_ids)).delete(synchronize_session=False)
        db.query(TimeSlot).filter(TimeSlot.task_id.in_(reset_ids)).delete(synchronize_session=False)
        for task_id in reset_ids:
            task = db.get(Task, task_id)
            task.status = "waiting_external" if task_id in blocked_ids else "pending"
            task.schedule_dirty = task_id not in blocked_ids
        db.flush()
        db.expire_all()
        gate = db.get(Task, request.gate_id)

        class ReplayScheduler:
            def generate(self, **kwargs):
                kwargs.update(now=gate.approved_at, emit_advance_notifications=False,
                              include_failure_diagnostics=False, solver_time_limit=15)
                return SchedulerService(db).generate(**kwargs)

        result = apply_project_plan(
            db, gate.project_id, approval_context=build_approval_schedule_context(db, gate),
            preserve_existing=True, scheduler=ReplayScheduler(),
        )
        if result.status != "applied" or result.moved_tasks:
            raise ValueError(result.message or "正式签批回放未得到限定范围内的方案")
        slots = db.query(TimeSlot).filter(
            TimeSlot.task_id.in_(request.affected_task_ids), TimeSlot.lifecycle_status == "active",
        ).order_by(TimeSlot.plan_start, TimeSlot.task_id).all()
        if {slot.task_id for slot in slots} != downstream:
            raise ValueError("回放结果存在未签批正式占用或缺少下游任务")
        calendar = db.query(ScheduleCalendarSnapshot).filter_by(schedule_run_id=result.schedule_run_id).one()
        return {
            "approved_at": gate.approved_at,
            "anchor_at": build_approval_schedule_context(db, gate).anchor_at,
            "blocked_task_ids": blocked_ids,
            "message": result.message,
            "calendar_snapshot": {key: value for key, value in row_data(calendar).items()
                                  if key not in {"id", "schedule_run_id", "created_at"}},
            "slots": [{key: getattr(slot, key) for key in (
                "task_id", "instrument_id", "plan_start", "plan_end",
            )} for slot in slots],
        }
