"""在现有后端进程内生成预测；租约和结果保存在数据库。"""

import logging
import threading
import uuid
from datetime import datetime, timedelta
from time import monotonic

from app.core.database import SessionLocal, engine
from app.repositories.pending_approval_snapshot_repository import (
    claim_snapshot, initialize_snapshot_store, publish_snapshot,
    release_snapshot, renew_snapshot_lease,
)
from app.schemas.approval_gate_schemas import PendingApprovalSegmentOut
from app.services.pending_approval_forecast_service import pending_approval_segments
from app.services.pending_approval_forecast_errors import PartialForecastError
from app.services.scheduler_helpers import TIME_UNIT_MINUTES
from app.services.schedule_run_lock_service import current_activity


_logger = logging.getLogger(__name__)
_stop = threading.Event()
_thread = None
POLL_SECONDS = 3
HEARTBEAT_SECONDS = 20


def initialize_pending_approval_snapshot_store():
    initialize_snapshot_store(engine)


def start_pending_approval_snapshot_worker():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="pending-approval-forecast", daemon=True)
    _thread.start()


def stop_pending_approval_snapshot_worker():
    _stop.set()
    if _thread:
        _thread.join(timeout=2)


def _loop():
    while not _stop.is_set():
        try:
            # 正式排程已经运行时，后台预测等下一轮，避免争用求解资源。
            if current_activity() is None:
                refresh_pending_approval_snapshot()
        except Exception:
            _logger.exception("待签批预测后台任务失败")
        _stop.wait(POLL_SECONDS)


def next_forecast_boundary(now):
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    unit = timedelta(minutes=TIME_UNIT_MINUTES)
    return start + (int((now - start) / unit) + 1) * unit


def _heartbeat(token, finished, session_factory):
    while not finished.wait(HEARTBEAT_SECONDS):
        try:
            with session_factory() as db:
                if not renew_snapshot_lease(db, token, datetime.now()):
                    return
        except Exception:
            _logger.exception("待签批预测租约续期失败")
            return


def refresh_pending_approval_snapshot(session_factory=SessionLocal):
    token = uuid.uuid4().hex
    with session_factory() as db:
        state = claim_snapshot(db, token, datetime.now())
    if state is None:
        return False
    finished = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat, args=(token, finished, session_factory), daemon=True,
        name="pending-approval-forecast-lease",
    )
    heartbeat.start()
    started = monotonic()
    try:
        calculated_at = datetime.now()
        # MySQL 使用一致性读，整个求解期间不提交业务事务。
        with session_factory() as db:
            if db.get_bind().dialect.name == "mysql":
                db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            error = None
            try:
                segments = pending_approval_segments(db)
            except PartialForecastError as exc:
                segments, error = exc.segments, str(exc)
            segments = [PendingApprovalSegmentOut.model_validate(segment).model_dump(mode="json")
                        for segment in segments]
        valid_until = next_forecast_boundary(calculated_at)
        with session_factory() as db:
            if valid_until <= datetime.now():
                release_snapshot(db, token)
                published = False
            else:
                published = publish_snapshot(
                    db, token, state["input_version"], segments, calculated_at, valid_until,
                    error=error,
                )
        _logger.info("pending_approval_snapshot version=%s published=%s segments=%s duration=%.3fs",
                     state["input_version"], published, len(segments), monotonic() - started)
        return published
    except Exception as exc:
        _logger.exception("待签批预测生成失败 version=%s", state["input_version"])
        from app.services.approval_gate_errors import ApprovalGateInvalidError

        error = str(exc) if isinstance(exc, ApprovalGateInvalidError) else "待签批预测生成失败，请稍后重试"
        with session_factory() as db:
            release_snapshot(db, token, error=error, version=state["input_version"])
        return False
    finally:
        finished.set()
        heartbeat.join(timeout=2)
