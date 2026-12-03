"""重排一个尚未执行的任务。默认只读预览；--apply 保存备份后原子写入。"""

import argparse
import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from app.core.database import SessionLocal
from app.models import AuditLog, Project, Task, TaskExecutionSegment, TimeSlot
from app.repositories.task_execution_repository import start_resource_slots
from app.services.scheduler import SchedulerService


def row_data(row) -> dict:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def load_target(db, project_code: str, task_name: str, lock: bool):
    project = db.query(Project).filter(Project.code == project_code).one_or_none()
    if project is None or project.end_date is None:
        raise ValueError("项目不存在或未设置结题日期")
    task_query = db.query(Task).filter(
        Task.project_id == project.id, Task.name == task_name,
    )
    tasks = (task_query.with_for_update() if lock else task_query).all()
    if len(tasks) != 1:
        raise ValueError("项目内任务名称不存在或不唯一，请指定唯一任务名称")
    task = tasks[0]
    slots = db.query(TimeSlot).filter(
        TimeSlot.task_id == task.id, TimeSlot.lifecycle_status == "active",
    ).order_by(TimeSlot.plan_start, TimeSlot.id).all()
    if task.children or task.status != "scheduled" or task.executed_minutes or not slots:
        raise ValueError("仅允许修复已有排程、尚未执行的叶子任务")
    if any(
        slot.actual_start or slot.actual_end or slot.tier == "frozen"
        or slot.status != "scheduled" for slot in slots
    ) or db.query(TaskExecutionSegment).filter(TaskExecutionSegment.task_id == task.id).first():
        raise ValueError("任务存在执行记录、冻结槽或异常状态，停止修复")
    return project, task, slots


def save_backup(project, task, slots, resource_slots, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"resource-order-{task.id}-{datetime.now():%Y%m%d%H%M%S%f}.json"
    data = {
        "project": row_data(project), "task": row_data(task),
        "slots": [row_data(slot) for slot in slots],
        "resource_slots": [row_data(slot) for slot in resource_slots],
    }
    with path.open("x", encoding="utf-8") as stream:
        path.chmod(0o600)
        json.dump(data, stream, ensure_ascii=False, indent=2, default=str)
    return path


def repair(db, project_code: str, task_name: str, apply: bool, backup_dir: Path):
    project, task, slots = load_target(db, project_code, task_name, lock=apply)
    resources = start_resource_slots(
        db, task, {slot.instrument_id for slot in slots if slot.instrument_id is not None},
    )
    unchanged = {slot.id: row_data(slot) for slot in resources}
    backup = save_backup(project, task, slots, resources, backup_dir) if apply else None
    result = SchedulerService(db).generate(
        task_ids=[task.id], current_project_id=project.id,
        replaceable_task_ids={task.id}, released_slot_ids={slot.id for slot in slots},
        preview_only=not apply, commit=False, rollback_on_conflict=False,
        emit_advance_notifications=False, include_failure_diagnostics=False,
        advance_notification_reason="修复资源队列顺序", solver_time_limit=15,
    )
    if result.get("status") != "ok":
        raise ValueError(result.get("message") or "任务无法在原结题日期内排程")
    if not apply:
        return {"status": "preview", "slots": [row.__dict__ for row in result["slots"]]}
    db.expire_all()
    if any(row_data(db.get(TimeSlot, slot_id)) != before for slot_id, before in unchanged.items()):
        raise ValueError("修复影响了其他任务的时间槽，停止提交")
    new_slots = db.query(TimeSlot).filter(
        TimeSlot.task_id == task.id, TimeSlot.lifecycle_status == "active",
    ).order_by(TimeSlot.plan_start).all()
    if not new_slots or any(slot.plan_end > project.end_date for slot in new_slots):
        raise ValueError("新排程为空或超出原结题日期，停止提交")
    db.add(AuditLog(
        user_name="系统修复", action="schedule_resource_order_repaired",
        target_type="task", target_id=task.id,
        detail={
            "summary": "修复资源队列顺序", "result": "success", "category": "schedule",
            "target_display": f"{project.code} · {project.name} · {task.name}",
            "schedule_run_id": result["schedule_run_id"], "backup": str(backup),
            "before_slots": [slot.id for slot in slots],
            "after_slots": [slot.id for slot in new_slots],
        },
    ))
    return {
        **result, "backup": str(backup),
        "slots": [row_data(slot) for slot in new_slots],
    }


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-code", required=True)
    parser.add_argument("--task-name", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--backup-dir", type=Path,
        default=Path(__file__).resolve().parents[2] / ".runtime" / "repairs",
    )
    return parser.parse_args()


def execute_repair(args):
    with SessionLocal() as db:
        try:
            if not args.apply:
                db.execute(text("START TRANSACTION READ ONLY"))
            result = repair(db, args.project_code, args.task_name, args.apply, args.backup_dir)
            if args.apply:
                db.commit()
            else:
                db.rollback()
            return result
        except Exception:
            db.rollback()
            raise


def main():
    args = parse_args()
    result = execute_repair(args)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
