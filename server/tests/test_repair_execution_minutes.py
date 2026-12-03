"""历史时间修复必须有依据，写入前备份，重复执行不再改动。"""

import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import AuditLog, Project, Task, TaskExecutionSegment, TimeSlot
from app.models.pending_approval_snapshot import PendingApprovalChange
from scripts.repair_execution_minutes import (
    apply_repair, build_repair_plan, completion_evidence, save_backup,
)


@pytest.fixture
def record():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        task = Task(project=Project(code="REPAIR", name="修复验证项目"),
                    name="方法开发", task_type="test", status="completed")
        slot = TimeSlot(
            task=task, status="completed", lifecycle_status="active",
            plan_start=datetime(2026, 8, 19, 16, 25), plan_end=datetime(2026, 8, 19, 16, 25),
            actual_start=datetime(2026, 8, 19, 16, 25, 24),
            actual_end=datetime(2026, 8, 19, 16, 25),
            updated_at=datetime(2026, 8, 25, 9, 23, 8),
        )
        db.add(slot)
        db.commit()
        yield db, task, slot
    engine.dispose()


def add_segment(record):
    db, task, slot = record
    segment = TaskExecutionSegment(
        task=task, slot_id=slot.id, started_at=datetime(2026, 8, 19, 16, 25, 24),
        ended_at=datetime(2026, 8, 19, 16, 25, 42), end_reason="paused",
    )
    db.add(segment)
    db.commit()
    return segment


def test_preview_does_not_mutate_records(record):
    db, _, slot = record
    segment = add_segment(record)
    changes = build_repair_plan(db, {})
    assert len(changes) == 2
    assert slot.actual_start == datetime(2026, 8, 19, 16, 25, 24)
    assert slot.actual_end == datetime(2026, 8, 19, 16, 25)
    assert segment.ended_at == datetime(2026, 8, 19, 16, 25, 42)
    assert not db.dirty


def test_apply_backs_up_originals_records_audit_and_is_idempotent(record, tmp_path):
    db, _, slot = record
    segment = add_segment(record)
    changes = build_repair_plan(db, {}, lock=True)
    backup = save_backup(changes, tmp_path)
    original = json.loads(backup.read_text())
    assert backup.stat().st_mode & 0o777 == 0o600
    assert any(item["original_row"].get("ended_at") == "2026-08-19 16:25:42" for item in original)

    apply_repair(db, changes, backup)
    db.commit()

    assert slot.actual_start == slot.actual_end == segment.started_at == segment.ended_at
    assert slot.actual_start == datetime(2026, 8, 19, 16, 25)
    assert db.query(AuditLog).filter_by(action="execution_minutes_repaired").count() == 1
    assert db.query(PendingApprovalChange).count() == 1
    assert build_repair_plan(db, {}) == []


def test_unproven_or_ambiguous_repairs_fail_before_mutation(record):
    db, _, slot = record
    with pytest.raises(ValueError, match="缺少唯一"):
        build_repair_plan(db, {})
    add_segment(record)
    add_segment(record)
    with pytest.raises(ValueError, match="多条匹配"):
        build_repair_plan(db, {})
    assert not db.dirty
    assert slot.actual_start == datetime(2026, 8, 19, 16, 25, 24)


def test_successful_completion_log_proves_end_minute(record, tmp_path):
    db, _, slot = record
    path = tmp_path / "operations.log"
    path.write_text(json.dumps({
        "timestamp": "2026-08-25T09:23:08.618029", "method": "POST",
        "path": f"/api/v1/schedules/timeslots/{slot.id}/complete",
        "success": True, "detail": "HTTP 200 (263ms)",
    }) + "\n")
    events = completion_evidence([path])
    changes = build_repair_plan(db, events)
    assert changes[0].after["actual_end"] == datetime(2026, 8, 25, 9, 23)
    assert changes[0].evidence["line"] == 1

    slot.updated_at = datetime(2026, 8, 25, 9, 24)
    with pytest.raises(ValueError, match="缺少唯一"):
        build_repair_plan(db, events)


def test_failed_and_minute_crossing_completion_logs_do_not_prove_end(tmp_path):
    path = tmp_path / "operations.log"
    entries = [
        {"timestamp": "2026-08-25T09:23:00.100000", "success": True, "detail": "HTTP 200 (300ms)"},
        {"timestamp": "2026-08-25T09:23:08.100000", "success": False, "detail": "HTTP 400 (20ms)"},
    ]
    path.write_text("\n".join(json.dumps({
        **entry, "method": "POST", "path": "/api/v1/schedules/timeslots/1/complete",
    }) for entry in entries))
    assert completion_evidence([path]) == {}


def test_rollback_reverts_time_changes_and_prediction_event(record, tmp_path):
    db, _, slot = record
    segment = add_segment(record)
    changes = build_repair_plan(db, {})
    apply_repair(db, changes, save_backup(changes, tmp_path))
    db.rollback()
    assert slot.actual_start == datetime(2026, 8, 19, 16, 25, 24)
    assert segment.ended_at == datetime(2026, 8, 19, 16, 25, 42)
    assert db.query(AuditLog).count() == db.query(PendingApprovalChange).count() == 0
