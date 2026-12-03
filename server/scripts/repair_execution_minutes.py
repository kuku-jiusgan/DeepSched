"""统一实际执行时间到分钟。默认预览；--apply 备份后提交，并请求更新预测。"""

import argparse
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import or_, text

from app.core.database import SessionLocal
from app.domain.execution_time import execution_minute, execution_window
from app.models import AuditLog, TaskExecutionSegment, TimeSlot
from app.models.pending_approval_snapshot import PendingApprovalChange


_logger = logging.getLogger(__name__)


@dataclass
class TimeChange:
    row: object
    before: dict
    after: dict
    evidence: dict


def completion_evidence(paths: list[Path]) -> dict[int, list[dict]]:
    events: dict[int, list[dict]] = {}
    for path in paths:
        with path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                entry = json.loads(line)
                match = re.fullmatch(r"/api/v1/schedules/timeslots/(\d+)/complete", entry.get("path", ""))
                duration = re.fullmatch(r"HTTP 200 \((\d+)ms\)", entry.get("detail", ""))
                if not match or not duration or entry.get("success") is not True or entry.get("method") != "POST":
                    continue
                finished = datetime.fromisoformat(entry["timestamp"])
                started = finished - timedelta(milliseconds=int(duration[1]))
                # 请求跨越分钟边界时，日志不能证明操作在哪一分钟执行。
                if execution_minute(started) != execution_minute(finished):
                    continue
                events.setdefault(int(match[1]), []).append({
                    "ended_at": execution_minute(finished),
                    "log": str(path.resolve()), "line": line_number,
                })
    return events


def _repair_end(slot, segments: list, events: dict[int, list[dict]]) -> tuple[datetime, dict]:
    if slot.status != "completed" or any(segment.ended_at is None for segment in segments):
        raise ValueError(f"时间槽【{slot.id}】尚未完整结束，停止修复")
    matches = [segment for segment in segments if (
        execution_minute(segment.started_at) == execution_minute(slot.actual_start)
        and segment.ended_at is not None and segment.ended_at >= segment.started_at
    )]
    if len(matches) == 1:
        return matches[0].ended_at, {"segment_id": matches[0].id}
    if matches:
        raise ValueError(f"时间槽【{slot.id}】有多条匹配执行记录，停止修复")
    proof = [event for event in events.get(slot.id, []) if (
        slot.status == "completed" and slot.updated_at is not None
        and event["ended_at"] == execution_minute(slot.updated_at)
        and event["ended_at"] >= execution_minute(slot.actual_start)
    )]
    if len(proof) != 1:
        raise ValueError(f"时间槽【{slot.id}】缺少唯一的执行记录或完成日志依据，停止修复")
    return proof[0]["ended_at"], proof[0]


def _change(row, fields: dict, evidence: dict) -> TimeChange | None:
    before = {name: getattr(row, name) for name in fields}
    if before == fields:
        return None
    return TimeChange(row, before, fields, evidence)


def build_repair_plan(db, events: dict[int, list[dict]], lock: bool = False) -> list[TimeChange]:
    segment_query = db.query(TaskExecutionSegment).order_by(TaskExecutionSegment.id)
    slot_query = db.query(TimeSlot).filter(or_(
        TimeSlot.actual_start.isnot(None), TimeSlot.actual_end.isnot(None),
    )).order_by(TimeSlot.id)
    if lock:
        segment_query, slot_query = segment_query.with_for_update(), slot_query.with_for_update()
    segments = segment_query.all()
    by_slot: dict[int, list] = {}
    changes = []
    for segment in segments:
        by_slot.setdefault(segment.slot_id, []).append(segment)
        if segment.ended_at is not None and segment.ended_at < segment.started_at:
            raise ValueError(f"执行记录【{segment.id}】结束早于开始，停止修复")
        fields = {
            "started_at": execution_minute(segment.started_at),
            "ended_at": execution_minute(segment.ended_at) if segment.ended_at is not None else None,
        }
        change = _change(segment, fields, {"rule": "minute_precision"})
        if change:
            changes.append(change)
    for slot in slot_query.all():
        if slot.actual_start is None:
            raise ValueError(f"时间槽【{slot.id}】有实际结束但无实际开始，停止修复")
        end = slot.actual_end
        evidence = {"rule": "minute_precision"}
        if end is not None and end < slot.actual_start:
            end, evidence = _repair_end(slot, by_slot.get(slot.id, []), events)
        start = execution_minute(slot.actual_start)
        if end is not None:
            start, end = execution_window(start, end)
        change = _change(slot, {"actual_start": start, "actual_end": end}, evidence)
        if change:
            changes.append(change)
    return changes


def change_data(change: TimeChange) -> dict:
    return {
        "table": change.row.__tablename__, "id": change.row.id,
        "task_id": change.row.task_id, "before": change.before,
        "after": change.after, "evidence": change.evidence,
    }


def save_backup(changes: list[TimeChange], directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"execution-minutes-{datetime.now():%Y%m%d%H%M%S%f}.json"
    data = [{
        **change_data(change),
        "original_row": {
            column.name: getattr(change.row, column.name)
            for column in change.row.__table__.columns
        },
    } for change in changes]
    with path.open("x", encoding="utf-8") as stream:
        path.chmod(0o600)
        json.dump(data, stream, ensure_ascii=False, indent=2, default=str)
    return path


def apply_repair(db, changes: list[TimeChange], backup: Path) -> None:
    for change in changes:
        for name, value in change.after.items():
            setattr(change.row, name, value)
    db.add(AuditLog(
        user_name="系统修复", action="execution_minutes_repaired", target_type="system",
        detail={
            "summary": "统一实际执行时间到分钟并修复历史时间倒置",
            "category": "task", "result": "success", "backup": str(backup),
            "slot_count": sum(isinstance(change.row, TimeSlot) for change in changes),
            "segment_count": sum(isinstance(change.row, TaskExecutionSegment) for change in changes),
        },
    ))
    db.add(PendingApprovalChange(changed_at=datetime.now()))
    db.flush()


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--completion-log", type=Path, action="append", default=[])
    parser.add_argument("--backup-dir", type=Path,
                        default=Path(__file__).resolve().parents[2] / ".runtime" / "repairs")
    return parser.parse_args()


def main():
    args = parse_args()
    events = completion_evidence(args.completion_log)
    with SessionLocal() as db:
        try:
            if not args.apply and db.get_bind().dialect.name == "mysql":
                db.execute(text("START TRANSACTION READ ONLY"))
            changes = build_repair_plan(db, events, lock=args.apply)
            backup = None
            if args.apply and changes:
                backup = save_backup(changes, args.backup_dir)
                apply_repair(db, changes, backup)
                db.commit()
                _logger.info("execution_minutes_repaired rows=%s backup=%s", len(changes), backup)
            else:
                db.rollback()
            print(json.dumps({
                "status": "applied" if args.apply else "preview", "backup": backup,
                "count": len(changes), "changes": [change_data(change) for change in changes],
            }, ensure_ascii=False, indent=2, default=str))
        except Exception:
            db.rollback()
            raise


if __name__ == "__main__":
    main()
