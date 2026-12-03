"""保存计划校正的输入快照，并在独立内存数据库中预演。"""

import hashlib
import json
import os
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import Date, DateTime, create_engine, select
from sqlalchemy.orm import Session

from app.core.database import Base


INPUT_TABLES = (
    "project", "milestone", "task", "task_dependency",
    "task_capability_requirement", "instrument", "instrument_capability",
    "maintenance_window", "instrument_fault", "time_slot",
    "instrument_bridge_reservation", "schedule_rule", "sys_calendar",
    "task_execution_segment", "task_night_run", "schedule_epoch",
)


def row_data(row) -> dict:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def capture_snapshot(db) -> dict:
    snapshot = {}
    for name in INPUT_TABLES:
        table = Base.metadata.tables[name]
        query = select(table).order_by(*table.primary_key.columns)
        if name == "time_slot":
            query = query.where(table.c.lifecycle_status == "active")
        snapshot[name] = [dict(row) for row in db.execute(query).mappings()]
    return snapshot


def fingerprint(snapshot: dict) -> str:
    payload = json.dumps(snapshot, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def save_backup(snapshot: dict, directory: Path, task_id: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"running-plan-{task_id}-{datetime.now():%Y%m%d%H%M%S%f}.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(snapshot, stream, ensure_ascii=False, indent=2, default=str)
        stream.flush()
        os.fsync(stream.fileno())
    return path


def load_backup(path: Path) -> dict:
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if set(snapshot) != set(INPUT_TABLES):
        raise ValueError("备份的排程输入表不完整")
    for name, rows in snapshot.items():
        for row in rows:
            for column in Base.metadata.tables[name].columns:
                value = row[column.name]
                if value is not None and isinstance(column.type, DateTime):
                    row[column.name] = datetime.fromisoformat(value)
                elif value is not None and isinstance(column.type, Date):
                    row[column.name] = date.fromisoformat(value)
    return snapshot


@contextmanager
def isolated_database(snapshot: dict):
    engine = create_engine("sqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            for name, rows in snapshot.items():
                if rows:
                    connection.execute(Base.metadata.tables[name].insert(), rows)
        with Session(engine, autoflush=False) as db:
            yield db
            db.rollback()
    finally:
        engine.dispose()
