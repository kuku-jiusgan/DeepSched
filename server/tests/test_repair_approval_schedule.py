"""计划应由正式签批流程生成，未签批分支不能保留正式时间槽。"""

from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

import pytest

from app.models import AuditLog, ScheduleCalendarSnapshot, Task, TaskDependency, TaskExecutionSegment
from app.models.pending_approval_snapshot import PendingApprovalChange
from app.services.calendar_service import ensure_calendar_range
from app.services.scheduler_helpers import time_horizon
from scripts.approval_plan_replay import ApprovalRepairRequest, replay_formal_approval
from scripts.repair_approval_schedule import apply_correction
from scripts.repair_running_task_plan import active_slots, apply_repair, build_repair_plan
from scripts.running_task_repair_snapshot import capture_snapshot, load_backup, row_data, save_backup
from test_repair_running_task_plan import record


NOW = datetime(2026, 11, 2, 14, 30)
APPROVED = datetime(2026, 11, 2, 9, 49, 16)


@pytest.fixture
def correction(record):
    db, old_request = record
    db.add_all([
        Task(id=5, project_id=1, name="当前方案签批", task_type="approval_gate", is_external_gate=True,
             requires_instrument=False, requires_human=False, status="completed", gate_status="approved",
             approved_at=APPROVED, approved_by=1),
        Task(id=6, project_id=1, name="沿用历史方案签批", task_type="approval_gate", is_external_gate=True,
             requires_instrument=False, requires_human=False, status="completed", gate_status="approved",
             approved_at=datetime(2026, 8, 18, 8, 36), approved_by=2),
    ])
    db.add_all([TaskDependency(task_id=1, predecessor_id=5), TaskDependency(task_id=2, predecessor_id=6)])
    ensure_calendar_range(db, NOW.date(), time_horizon(now=NOW)[1].date())
    db.commit()
    basis = capture_snapshot(db)
    apply_repair(db, build_repair_plan(db, old_request, NOW), None, NOW)
    db.commit()
    request = ApprovalRepairRequest("REPAIR-P", 5, 1, old_request.started_at,
                                    frozenset({1, 2, 3, 4}), frozenset({6}))
    yield db, request, basis


def test_replay_uses_actual_approval_time_and_solver_granularity(correction):
    db, request, basis = correction
    before = capture_snapshot(db)
    replay = replay_formal_approval(basis, request)
    target = [row for row in replay["slots"] if row["task_id"] == 1]
    report = [row for row in replay["slots"] if row["task_id"] == 4]
    assert replay["approved_at"] == APPROVED
    assert target[0]["plan_start"] == datetime(2026, 11, 2, 10)
    assert target[-1]["plan_end"] == datetime(2026, 11, 4, 11)
    assert sum((row["plan_end"] - row["plan_start"]).total_seconds() / 60 for row in target) == 1440
    assert report[0]["plan_start"] == datetime(2026, 11, 4, 11)
    assert report[0]["plan_end"] == datetime(2026, 11, 4, 13)
    assert {row["task_id"] for row in replay["slots"]} == {1, 4}
    assert capture_snapshot(db) == before


def test_correction_removes_unapproved_slots_preserves_execution_and_is_idempotent(correction, tmp_path):
    db, request, basis = correction
    original = row_data(db.query(TaskExecutionSegment).one())
    backup = save_backup(capture_snapshot(db), tmp_path, request.task_id)
    assert load_backup(backup) == capture_snapshot(db)
    result = apply_correction(db, request, basis, NOW, backup)
    db.commit()
    assert result["status"] == "ok"
    assert row_data(db.query(TaskExecutionSegment).one()) == original
    assert db.get(Task, 1).status == "running"
    assert db.get(Task, 1).executed_minutes == 0
    assert active_slots(db, {1})[0].actual_start == datetime(2026, 11, 2, 9, 51)
    assert active_slots(db, {1})[0].plan_start == datetime(2026, 11, 2, 10)
    assert active_slots(db, {1})[-1].plan_end == datetime(2026, 11, 4, 11)
    assert active_slots(db, {2, 3}) == []
    assert db.get(Task, 2).status == db.get(Task, 3).status == "waiting_external"
    assert db.get(Task, 6).gate_status == "not_submitted"
    assert db.get(Task, 6).approved_at is db.get(Task, 6).approved_by is None
    assert db.get(Task, 5).approved_at == APPROVED
    assert db.get(Task, 5).approval_schedule_run_id == result["schedule_run_id"]
    assert db.query(ScheduleCalendarSnapshot).filter_by(schedule_run_id=result["schedule_run_id"]).count() == 1
    before = capture_snapshot(db)
    assert apply_correction(db, request, basis, NOW, backup)["status"] == "unchanged"
    assert capture_snapshot(db) == before
    assert db.query(AuditLog).filter_by(action="approval_plan_repaired").count() == 1


def test_failure_rolls_back_stale_approval_and_target_layout_together(correction):
    db, request, basis = correction
    before = capture_snapshot(db)
    old_audits = db.query(AuditLog).count()
    old_events = db.query(PendingApprovalChange).count()
    with patch("scripts.repair_approval_schedule.verify_correction", side_effect=ValueError("校验失败")), pytest.raises(ValueError):
        apply_correction(db, request, basis, NOW)
    db.rollback()
    assert capture_snapshot(db) == before
    assert db.query(AuditLog).count() == old_audits
    assert db.query(PendingApprovalChange).count() == old_events


@pytest.mark.parametrize("change", ["scope", "outside", "executed_branch", "wrong_approval"])
def test_changed_inputs_fail_without_mutation(correction, change):
    db, request, basis = correction
    if change == "scope":
        request = replace(request, affected_task_ids=frozenset({1, 2, 4}))
    elif change == "outside":
        db.get(Task, 5).project.name = "已改变的项目配置"
    elif change == "executed_branch":
        db.add(TaskExecutionSegment(task_id=2, slot_id=active_slots(db, {2})[0].id,
                                    instrument_id=1, started_at=NOW))
    elif change == "wrong_approval":
        db.get(Task, 5).approved_at = datetime(2026, 11, 2, 11)
    db.flush()
    before = capture_snapshot(db)
    with pytest.raises(ValueError):
        apply_correction(db, request, basis, NOW)
    assert capture_snapshot(db) == before
