from __future__ import annotations

from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import AuditLog, Task, TimeSlot
from app.domain.execution_time import execution_minute, execution_window
from app.services.instrument_status_service import refresh_instrument_status
from app.services.instrument_bridge_sync_service import rebuild_instrument_bridge_reservations
from app.services.schedule_advance_notification_service import notify_advanced_task_assignees
from app.services.schedule_early_completion_replan_service import (
    replan_released_resource_queue,
)
from app.services.schedule_queue_replan_support import (
    load_working_options as _load_working_options,
)
from app.services.project_status_service import calculate_project_status
from app.services.task_delay_status_service import mark_task_delayed
from app.services.schedule_delay_propagation_service import propagate_actual_delay
from app.services.schedule_run_lock_service import ScheduleBusyError
from app.services.schedule_delay_service import ScheduleDelayInvalidError
from app.services.task_progress_service import planned_task_minutes
from app.services.execution_segment_lifecycle_service import close_open_execution_segment, close_slot_execution

def complete_task_and_shift(
    db: Session,
    task_id: int,
    actual_end_time: datetime | None = None,
    completed_slot_id: int | None = None,
    release_instrument: bool = True,
) -> dict:
    end_time = execution_minute(actual_end_time or datetime.now())
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        return {"status": "error", "message": "未找到指定任务"}
    if task.status in {"completed", "done"}:
        return {"status": "error", "message": "任务已经完成，不能重复执行完成操作"}

    task_slots = (
        db.query(TimeSlot)
        .filter(TimeSlot.task_id == task_id, TimeSlot.lifecycle_status == "active")
        .order_by(TimeSlot.plan_start, TimeSlot.id)
        .all()
    )
    if not task_slots:
        return {"status": "error", "message": "任务没有排程时段"}
    if not any(slot.actual_start is not None for slot in task_slots):
        return {"status": "error", "message": "任务尚未开始，不能直接完成"}

    for slot in task_slots:
        if slot.actual_start is not None and slot.actual_end is None:
            execution_window(slot.actual_start, end_time)
    planned_end = max(slot.plan_end for slot in task_slots)
    task.status = "completed"
    _close_running_execution_segment(db, task.id, end_time)
    if end_time > planned_end:
        mark_task_delayed(task)
    completed_slot = _select_completed_slot(task_slots, completed_slot_id)
    affected_instrument_ids = {slot.instrument_id for slot in task_slots if slot.instrument_id}
    _mark_task_slots_completed(db, task_slots, completed_slot, end_time)
    # Completion can supersede future manual slots. Keep the derived bridge
    # occupancy synchronized before any released-resource replan is evaluated.
    rebuild_instrument_bridge_reservations(db)
    delay_result = _propagate_delay_safely(db, task, planned_end, end_time)
    if task.project:
        task.project.status = calculate_project_status(task.project)

    for instrument_id in affected_instrument_ids:
        refresh_instrument_status(db, instrument_id)

    db.flush()
    if not release_instrument:
        return {
            "status": "ok",
            "message": "任务已完成，未释放仪器，后续排程保持不变",
            "moved_tasks": 0,
            "released_instrument": False,
            "delayed_slots": delay_result["shifted_slots"],
            "delay_affected_tasks": delay_result["affected_tasks"],
        }
    paused_source_hint = _paused_switch_source_hint(db, task.id)
    # Early completion is a released-resource event, not a project-wide replan.
    # The resource closure preserves dependencies without pulling unrelated
    # top-level branches (and their independent approval gates) into the solve.
    if delay_result.get("skipped_reason") == "unreported_delay":
        # The forward queue solver can also postpone overdue slots. Preserve
        # the schedule through both completion replan paths without a report.
        result = {
            "status": "ok",
            "message": "任务已完成，未申报延期，后续排程保持不变",
            "moved_tasks": 0,
        }
    elif delay_result.get("replan_failed"):
        # The delay replan already tried this downstream closure. Running a
        # second queue replan here can race the recommendation job created by
        # the first failure and roll back the completion itself.
        result = {
            "status": "ok",
            "message": "任务已完成，延期后的后续排程未调整",
            "moved_tasks": 0,
        }
    else:
        try:
            result = _forward_shift_instrument_queue(
                db, completed_slot.instrument_id, end_time, task.assignee_id, task.project_id,
            )
        except ScheduleBusyError as exc:
            result = {"status": "busy", "message": str(exc), "moved_tasks": 0}
    replan_warning = None
    if result.get("status") != "ok":
        replan_warning = result.get("message") or "后续任务未能自动前移，已保留原排程"
        result = {
            "status": "ok",
            "message": "任务已完成，后续任务未自动前移",
            "moved_tasks": 0,
            "moved_task_details": [],
        }
    moved_task_details = result.pop("moved_task_details", [])
    notify_advanced_task_assignees(db, task, end_time, planned_end, moved_task_details)
    db.flush()
    delay_warning = delay_result.get("warning")
    result["message"] = "；".join(filter(None, [
        delay_warning,
        paused_source_hint,
        replan_warning,
        result["message"],
    ]))
    result["released_instrument"] = True
    result["delayed_slots"] = delay_result["shifted_slots"]
    result["delay_affected_tasks"] = delay_result["affected_tasks"]
    return result


def _paused_switch_source_hint(db: Session, completed_task_id: int) -> str | None:
    """当初为这个任务让路而暂停的那个任务，完成时只提示、不替人开工。

    以前这里会直接把它重新开起来。但暂停切换同时会按前置关系把接替任务的连续
    后续任务（方案撰写、撰写报告）一起排进队列，接替任务一完成就抢先恢复原任务，
    等于跳过了那些还没开始的后续任务，人到底该干哪个也说不清。改成只告诉人
    「它还停着」，接下来做什么由人在工作台上自己点。
    """
    for log in _recent_pause_switch_logs(db):
        detail = log.detail if isinstance(log.detail, dict) else {}
        if detail.get("target_task_id") != completed_task_id:
            continue
        source_task = db.query(Task).filter(
            Task.id == detail.get("source_task_id", log.target_id),
        ).first()
        if not source_task or source_task.status != "paused":
            continue
        return f"原暂停任务【{source_task.name}】仍处于暂停，请在工作台上手动继续"
    return None


def _recent_pause_switch_logs(db: Session) -> list[AuditLog]:
    return (
        db.query(AuditLog)
        .filter(AuditLog.action == "task_paused")
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(100)
        .all()
    )


def _close_running_execution_segment(db, task_id: int, ended_at: datetime) -> None:
    task = db.query(Task).filter(Task.id == task_id).first()
    if task:
        close_open_execution_segment(task, ended_at, "completed")


def _propagate_delay_safely(
    db: Session,
    task: Task,
    planned_end: datetime,
    actual_end: datetime,
) -> dict:
    try:
        with db.begin_nested():
            return propagate_actual_delay(db, task, planned_end, actual_end)
    except ScheduleBusyError as exc:
        return {
            "shifted_slots": 0,
            "affected_tasks": 0,
            "warning": f"任务已延期完成，但后续任务未自动顺延：{exc}",
            "replan_failed": True,
        }
    except ScheduleDelayInvalidError as exc:
        return {
            "shifted_slots": 0,
            "affected_tasks": 0,
            "warning": f"任务已延期完成，但后续任务无法自动顺延：{exc}",
            "replan_failed": True,
        }


def _select_completed_slot(
    slots: list[TimeSlot],
    completed_slot_id: int | None,
) -> TimeSlot:
    running_slot = next(
        (
            slot for slot in slots
            if slot.actual_start is not None and slot.actual_end is None
        ),
        None,
    )
    if running_slot:
        return running_slot
    if completed_slot_id is not None:
        matched = next(
            (
                slot for slot in slots
                if slot.id == completed_slot_id and slot.actual_start is not None
            ),
            None,
        )
        if matched:
            return matched
    started_slots = [slot for slot in slots if slot.actual_start is not None]
    if started_slots:
        return max(started_slots, key=lambda slot: (slot.actual_start, slot.id))
    return slots[0]


def _mark_task_slots_completed(
    db: Session,
    slots: list[TimeSlot],
    completed_slot: TimeSlot,
    end_time: datetime,
) -> None:
    for slot in slots:
        if slot.actual_start is None:
            slot.lifecycle_status = "superseded"
            slot.status = "cancelled"
            slot.superseded_at = end_time
            slot.superseded_reason = "任务完成时该时段未实际执行"
            continue
        slot.status = "completed"
        # 已结束的执行槽保留原值，包括从暂停状态直接完成时选中的历史槽。
        if slot.actual_end is None:
            close_slot_execution(slot, end_time)


def _forward_shift_instrument_queue(
    db: Session,
    instrument_id: int | None,
    released_at: datetime,
    assignee_id: int | None = None,
    previous_project_id: int | None = None,
) -> dict:
    return replan_released_resource_queue(
        db,
        instrument_id,
        released_at,
        assignee_id,
        previous_project_id,
    )
