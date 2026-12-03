"""故障查询只读、历史快照缺失和故障写入事务的回归测试。"""

import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.exception_handlers import register_domain_exception_handlers
from app.api.instruments import router
from app.core.database import Base, get_db
from app.models import AuditLog, Instrument, InstrumentFault, Project, Task, TaskExecutionSegment, TimeSlot
from app.services.execution_segment_lifecycle_service import ExecutionSegmentStateError
from app.services.instrument_fault_interruption_service import interrupt_running_tasks_on_instrument
from app.services.instrument_fault_schedule_service import evaluate_fault_impact
from app.services.instrument_fault_service import InstrumentFaultConflictError, report_fault


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:", poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False)() as session:
        yield session
    engine.dispose()


@pytest.fixture
def running_context(db):
    instrument = Instrument(code="FAULT-QUERY", name="故障查询仪器", status="running")
    task = Task(
        project=Project(code="FAULT-QUERY-PROJECT", name="故障查询项目"),
        name="方法开发", task_type="test", status="running",
        requires_instrument=True, requires_human=False,
        est_duration_hours=8, executed_minutes=90,
    )
    started_at = datetime(2026, 10, 19, 10, 42)
    slot = TimeSlot(
        task=task, instrument=instrument, status="running", tier="confirmed",
        plan_start=started_at, plan_end=started_at + timedelta(hours=8),
        actual_start=started_at,
    )
    db.add(slot)
    db.flush()
    segment = TaskExecutionSegment(
        task=task, slot_id=slot.id, instrument_id=instrument.id,
        started_at=started_at,
    )
    fault = InstrumentFault(
        instrument=instrument, description="历史故障",
        reported_at=datetime(2026, 8, 11, 10, 21, 7),
        estimated_resolved_at=datetime(2026, 8, 12, 10, 20, 52),
        resolved_at=datetime(2026, 8, 13, 9, 58, 24), status="resolved",
    )
    db.add_all([segment, fault])
    db.commit()
    return task, slot, segment, fault


def execution_state(db):
    return {
        model.__tablename__: db.execute(select(model.__table__)).all()
        for model in (Instrument, Task, TimeSlot, TaskExecutionSegment, InstrumentFault, AuditLog)
    }


@contextmanager
def captured_writes(db):
    statements = []

    def capture(_connection, _cursor, statement, _parameters, context, _many):
        if context.isinsert or context.isupdate or context.isdelete:
            statements.append(statement)

    event.listen(db.bind, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(db.bind, "before_cursor_execute", capture)


def fault_get(db, path):
    app = FastAPI()
    register_domain_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "headers": [], "server": ("test", 80), "client": ("test", 1),
    }, receive, send))
    start = next(message for message in messages if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
    return start["status"], json.loads(body)


@pytest.mark.parametrize("path", ["/api/v1/instruments/faults", "/api/v1/instruments/faults/open"])
@pytest.mark.parametrize("status", ["open", "resolved"])
def test_fault_queries_preserve_execution_without_history_snapshot(db, running_context, path, status):
    _, _, _, fault = running_context
    fault.status = status
    if status == "open":
        fault.resolved_at = None
    db.commit()
    before = execution_state(db)

    with captured_writes(db) as writes:
        response_status, items = fault_get(db, path)

    assert response_status == 200, items
    if status == "resolved" and path.endswith("/open"):
        assert items == []
    else:
        assert len(items) == 1
        assert items[0]["schedule_impact"] is None
        assert items[0]["affected_tasks"] is None
    assert not db.dirty and not db.new and not db.deleted
    assert execution_state(db) == before
    assert writes == []


@pytest.mark.parametrize("action", ["instrument_fault_rescheduled", "instrument_fault_history_rescheduled"])
@pytest.mark.parametrize("wrapped", [True, False])
def test_fault_queries_return_stored_impact_without_recalculation(db, running_context, action, wrapped):
    _, _, _, fault = running_context
    impact = {
        "shifted_slots": 1, "affected_tasks": 1, "notified_users": 0, "risk_tasks": 0,
        "affected_task_details": [{"task_id": 42, "task_name": "历史受影响任务"}],
    }
    db.add(AuditLog(
        user_name="system", action=action, target_type="instrument_fault", target_id=fault.id,
        detail={"impact": impact} if wrapped else impact,
    ))
    db.commit()
    before = execution_state(db)

    with captured_writes(db) as writes:
        response_status, items = fault_get(db, "/api/v1/instruments/faults")

    assert response_status == 200, items
    item = items[0]
    assert item["schedule_impact"] == impact
    assert item["affected_tasks"] == impact["affected_task_details"]
    assert not db.dirty and not db.new and not db.deleted
    assert execution_state(db) == before
    assert writes == []


@pytest.mark.parametrize("reported_at", [datetime(2026, 8, 11, 10, 21), datetime(2026, 10, 19, 12)])
def test_fault_preview_does_not_interrupt_current_execution(db, running_context, reported_at):
    _, slot, _, _ = running_context
    before = execution_state(db)

    with captured_writes(db) as writes:
        evaluate_fault_impact(db, slot.instrument, reported_at, reported_at + timedelta(days=1))

    assert not db.dirty and not db.new and not db.deleted
    assert execution_state(db) == before
    assert writes == []


def test_fault_interruption_still_rejects_end_before_start(db, running_context):
    _, slot, _, fault = running_context
    before = execution_state(db)

    with pytest.raises(ExecutionSegmentStateError, match="执行结束时间早于开始时间"):
        interrupt_running_tasks_on_instrument(db, slot.instrument_id, fault.reported_at, "仪器故障")

    assert execution_state(db) == before


def test_failed_fault_report_rolls_back_execution_and_slots(db, running_context):
    _, slot, _, _ = running_context
    instrument_id = slot.instrument_id
    before = execution_state(db)
    reported_at = datetime(2026, 10, 19, 12)

    with patch("app.services.instrument_fault_service.datetime") as clock, patch(
        "app.services.instrument_fault_schedule_service.build_forward_slots", return_value=[],
    ):
        clock.now.return_value = reported_at
        with pytest.raises(InstrumentFaultConflictError, match="找到可用工作时段"):
            report_fault(db, instrument_id, "新故障", reported_at + timedelta(days=1), None)

    assert execution_state(db) == before


def test_fault_report_commits_interruption_and_impact_snapshot(db, running_context):
    task, slot, segment, _ = running_context
    instrument_id = slot.instrument_id
    reported_at = datetime(2026, 10, 19, 12)
    repaired_at = reported_at + timedelta(days=1)

    with patch("app.services.instrument_fault_service.datetime") as clock, patch(
        "app.services.instrument_fault_schedule_service.build_forward_slots",
        side_effect=lambda _db, _task, _instrument, minutes, *_args, **_kwargs: [(repaired_at, repaired_at + timedelta(minutes=minutes))],
    ), patch("app.services.instrument_fault_notification_service.push_by_rule", return_value=0):
        clock.now.return_value = reported_at
        fault = report_fault(db, instrument_id, "新故障", repaired_at, None)

    db.expire_all()
    assert fault.reported_at == reported_at
    assert fault.instrument.status == "fault"
    assert task.status == "paused"
    assert segment.ended_at == slot.actual_end == reported_at
    assert segment.end_reason == "instrument_fault"
    log = db.query(AuditLog).filter_by(target_type="instrument_fault", target_id=fault.id).one()
    assert log.detail["impact"] == fault.schedule_impact
    assert log.detail["impact"]["affected_tasks"] == 1
    response_status, items = fault_get(db, "/api/v1/instruments/faults/open")
    assert response_status == 200, items
    assert items[0]["affected_tasks"][0]["task_id"] == task.id


@pytest.mark.parametrize("is_archived", [False, True])
def test_fault_report_without_affected_tasks_preserves_known_zero(db, is_archived):
    instrument = Instrument(code="FAULT-EMPTY", name="空闲仪器", status="idle")
    db.add(instrument)
    db.commit()
    reported_at = datetime(2026, 10, 19, 12)
    with patch("app.services.instrument_fault_service.datetime") as clock:
        clock.now.return_value = reported_at
        fault = report_fault(
            db, instrument.id, "无排程影响的故障", reported_at + timedelta(days=1),
            reported_at if is_archived else None,
        )

    response_status, items = fault_get(db, "/api/v1/instruments/faults")

    assert response_status == 200, items
    assert items[0]["id"] == fault.id
    assert items[0]["schedule_impact"]["affected_tasks"] == 0
    assert items[0]["schedule_impact"]["risk_tasks"] == 0
    assert items[0]["affected_tasks"] == []
