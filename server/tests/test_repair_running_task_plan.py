"""运行中计划校正必须保留执行事实，并与后续重排一起提交或回滚。"""

from dataclasses import replace
from datetime import datetime
import json
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
from app.models import (
    AuditLog, Instrument, MaintenanceWindow, Project, ScheduleEpoch,
    ScheduleSlotChangeLog, Task, TaskDependency, TaskExecutionSegment, TimeSlot,
)
from app.models.pending_approval_snapshot import PendingApprovalChange
from app.services.schedule_conflict_service import find_human_conflicts, find_instrument_conflicts
from app.services.schedule_rule_service import sync_rules
from app.models import ScheduleRule
from scripts.repair_running_task_plan import (
    RepairRequest, active_slots, apply_repair, build_repair_plan, execute,
)
from scripts.running_task_repair_snapshot import (
    capture_snapshot, fingerprint, isolated_database, row_data, save_backup,
)


START = datetime(2026, 11, 2, 9, 51)
NOW = datetime(2026, 11, 2, 14, 30)


@pytest.fixture
def record():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as db:
        sync_rules(db, commit=False)
        db.query(ScheduleRule).filter_by(code="freezing").one().params = {"freeze_days": 0, "strict": True}
        instrument = Instrument(id=1, name="验证仪器", code="REPAIR-I", status="running")
        project = Project(id=1, code="REPAIR-P", name="计划校正验证",
                          end_date=datetime(2026, 11, 20, 23, 59))
        tasks = [
            Task(id=1, project=project, name="运行中验证", task_type="test", status="running",
                 requires_instrument=True, instrument_ids=[1], requires_human=True,
                 assignee_id=1, est_duration_hours=24),
            Task(id=2, project=project, name="后续验证", task_type="test", status="scheduled",
                 requires_instrument=True, instrument_ids=[1], requires_human=True,
                 assignee_id=1, est_duration_hours=24),
            Task(id=3, project=project, name="后续报告", task_type="test", status="scheduled",
                 requires_instrument=False, requires_human=True, assignee_id=1, est_duration_hours=1),
            Task(id=4, project=project, name="当前报告", task_type="test", status="scheduled",
                 requires_instrument=False, requires_human=True, assignee_id=1, est_duration_hours=2),
        ]
        db.add_all([instrument, *tasks, ScheduleEpoch(id=1, version=7)])
        db.flush()
        windows = [
            (1, datetime(2026, 11, 4, 11), datetime(2026, 11, 4, 20)),
            (1, datetime(2026, 11, 5, 8, 30), datetime(2026, 11, 5, 20)),
            (1, datetime(2026, 11, 6, 8, 30), datetime(2026, 11, 6, 12)),
            (2, datetime(2026, 11, 6, 13, 30), datetime(2026, 11, 6, 20)),
            (2, datetime(2026, 11, 9, 8, 30), datetime(2026, 11, 9, 20)),
            (2, datetime(2026, 11, 10, 8, 30), datetime(2026, 11, 10, 14, 30)),
            (3, datetime(2026, 11, 10, 14, 30), datetime(2026, 11, 10, 15, 30)),
            (4, datetime(2026, 11, 10, 15, 30), datetime(2026, 11, 10, 17, 30)),
        ]
        for index, (task_id, start, end) in enumerate(windows):
            db.add(TimeSlot(id=index + 1, task_id=task_id, instrument_id=1 if task_id <= 2 else None,
                            plan_start=start, plan_end=end, tier="confirmed", lifecycle_status="active",
                            status="running" if index == 0 else "scheduled",
                            actual_start=START if index == 0 else None, schedule_run_id="original"))
        db.add_all([
            TaskExecutionSegment(task_id=1, slot_id=1, instrument_id=1, operator_id=1, started_at=START),
            TaskDependency(task_id=3, predecessor_id=2), TaskDependency(task_id=4, predecessor_id=1),
        ])
        db.commit()
        yield db, RepairRequest("REPAIR-P", 1, START, frozenset({2, 3, 4}))
    engine.dispose()


def test_preview_in_memory_preserves_source_database(record):
    db, request = record
    before = capture_snapshot(db)
    with isolated_database(before) as replica:
        plan = build_repair_plan(replica, request, NOW)
        assert plan.input_fingerprint == fingerprint(before)
        result = apply_repair(replica, plan, None, NOW)
        assert result["status"] == "ok"
        assert active_slots(replica, {1})[-1].plan_end == datetime(2026, 11, 4, 10, 51)
    assert capture_snapshot(db) == before
    assert db.query(AuditLog).count() == 0


def test_apply_preserves_execution_rounds_release_and_is_idempotent(record, tmp_path):
    db, request = record
    plan = build_repair_plan(db, request, NOW)
    original_segment = row_data(db.query(TaskExecutionSegment).one())
    backup = save_backup(capture_snapshot(db), tmp_path, request.task_id)
    saved = json.loads(backup.read_text())
    assert next(s for s in saved["time_slot"] if s["id"] == 1)["plan_start"] == "2026-11-04 11:00:00"
    result = apply_repair(db, plan, backup, NOW)
    db.commit()
    assert backup.stat().st_mode & 0o777 == 0o600
    assert result["status"] == "ok"
    assert row_data(db.query(TaskExecutionSegment).one()) == original_segment
    assert db.get(Task, 1).status == "running"
    assert db.get(Task, 1).executed_minutes == 0
    assert db.get(TimeSlot, 1).actual_start == START
    assert db.get(TimeSlot, 1).actual_end is None
    assert db.get(TimeSlot, 1).plan_start == START
    assert db.get(TimeSlot, 2).lifecycle_status == db.get(TimeSlot, 3).lifecycle_status == "superseded"
    assert db.get(TimeSlot, 2).status == db.get(TimeSlot, 3).status == "cancelled"
    assert active_slots(db, {1})[-1].plan_end == datetime(2026, 11, 4, 10, 51)
    assert active_slots(db, {2})[0].plan_start == datetime(2026, 11, 4, 11)
    assert active_slots(db, {4})[-1].plan_end == datetime(2026, 11, 6, 15)
    assert find_human_conflicts(db) == find_instrument_conflicts(db) == []
    assert db.query(AuditLog).count() == db.query(PendingApprovalChange).count() == 1
    assert db.query(ScheduleSlotChangeLog).filter_by(slot_id=1, change_type="updated").count() == 1
    before = capture_snapshot(db)
    second = build_repair_plan(db, request, NOW)
    assert apply_repair(db, second, backup, NOW)["status"] == "unchanged"
    assert capture_snapshot(db) == before
    assert db.query(AuditLog).count() == 1


@pytest.mark.parametrize("failure", ["solver", "validation"])
def test_failure_rolls_back_target_and_followups_together(record, tmp_path, failure):
    db, request = record
    before = capture_snapshot(db)
    plan = build_repair_plan(db, request, NOW)
    backup = save_backup(before, tmp_path, request.task_id)
    path = "scripts.repair_running_task_plan."
    kwargs = ({"return_value": {"status": "error", "message": "测试不可行"}}
              if failure == "solver" else {"side_effect": ValueError("测试校验失败")})
    name = "SchedulerService.generate" if failure == "solver" else "verify_repair"
    with patch(path + name, **kwargs), pytest.raises(ValueError):
        apply_repair(db, plan, backup, NOW)
    db.rollback()
    assert capture_snapshot(db) == before
    assert db.query(AuditLog).count() == db.query(PendingApprovalChange).count() == 0
    assert backup.exists()


def test_plan_rejects_changed_input_before_writing(record):
    db, request = record
    plan = build_repair_plan(db, request, NOW)
    db.get(Task, 2).est_duration_hours = 25
    db.flush()
    with pytest.raises(ValueError, match="输入.*变化"):
        apply_repair(db, plan, None, NOW)
    assert db.get(TimeSlot, 1).plan_start == datetime(2026, 11, 4, 11)
    assert db.get(ScheduleEpoch, 1).version == 7


@pytest.mark.parametrize("change", ["start", "scope", "closed", "extra_segment", "frozen", "maintenance"])
def test_invalid_execution_or_scope_fails_before_mutation(record, change):
    db, request = record
    if change == "start":
        request = replace(request, started_at=datetime(2026, 11, 2, 10))
    elif change == "scope":
        request = replace(request, followup_task_ids=frozenset({2, 3}))
    elif change == "closed":
        db.query(TaskExecutionSegment).one().ended_at = NOW
    elif change == "extra_segment":
        db.add(TaskExecutionSegment(task_id=1, slot_id=1, instrument_id=1, started_at=START))
    elif change == "frozen":
        db.get(TimeSlot, 2).tier = "frozen"
    elif change == "maintenance":
        db.add(MaintenanceWindow(instrument_id=1, start_time=NOW,
                                 end_time=datetime(2026, 11, 2, 16), mw_type="maintenance"))
    db.flush()
    before = capture_snapshot(db)
    with pytest.raises(ValueError):
        build_repair_plan(db, request, NOW)
    assert capture_snapshot(db) == before
    assert not db.dirty


def test_apply_entry_requires_matching_preview_and_writes_backup(record, tmp_path):
    db, request = record
    before = capture_snapshot(db)
    # 独立会话验证事务边界，避免外层测试会话替脚本回滚。
    factory = lambda: Session(db.get_bind(), autoflush=False)
    with patch("scripts.repair_running_task_plan.SessionLocal", factory):
        with pytest.raises(ValueError, match="不同于预览"):
            execute(request, True, "stale", tmp_path, NOW)
        assert list(tmp_path.iterdir()) == []
        result = execute(request, True, fingerprint(before), tmp_path, NOW)
    db.expire_all()
    assert result["status"] == "ok"
    assert len(list(tmp_path.iterdir())) == 1
    assert db.query(AuditLog).count() == 1
    assert active_slots(db, {1})[-1].plan_end == datetime(2026, 11, 4, 10, 51)


def test_apply_entry_rolls_back_on_failure_after_target_write(record, tmp_path):
    db, request = record
    before = capture_snapshot(db)
    with patch("scripts.repair_running_task_plan.SessionLocal",
               lambda: Session(db.get_bind(), autoflush=False)), patch(
        "scripts.repair_running_task_plan.SchedulerService.generate",
        return_value={"status": "error", "message": "测试求解失败"},
    ), pytest.raises(ValueError, match="测试求解失败"):
        execute(request, True, fingerprint(before), tmp_path, NOW)
    db.expire_all()
    assert capture_snapshot(db) == before
    assert db.query(AuditLog).count() == db.query(PendingApprovalChange).count() == 0
    assert len(list(tmp_path.iterdir())) == 1
