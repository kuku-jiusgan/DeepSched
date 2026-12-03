"""在业务写入的同一事务内更新预测版本，覆盖 ORM、批量及原生 SQL。"""

import re
from datetime import datetime

from sqlalchemy import event, insert

from app.models.pending_approval_snapshot import PendingApprovalChange


INPUT_TABLES = frozenset({
    "project", "milestone", "task", "task_dependency", "task_capability_requirement",
    "instrument", "instrument_capability", "maintenance_window", "instrument_fault",
    "time_slot", "instrument_bridge_reservation", "task_execution_segment", "task_night_run",
    "user", "schedule_rule", "task_type_config", "sys_calendar",
})
_WRITE = re.compile(
    r'^\s*(?:INSERT\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+'
    r'(?:[`"]?\w+[`"]?\.)?[`"]?(\w+)', re.IGNORECASE,
)


def install_invalidation(engine):
    if not event.contains(engine, "before_cursor_execute", _before_write):
        event.listen(engine, "before_cursor_execute", _before_write)


def _before_write(connection, cursor, statement, parameters, context, executemany):
    match = _WRITE.match(statement)
    if match is None or match.group(1).lower() not in INPUT_TABLES:
        return
    # 每次业务写入只追加事务事件，不争用预测状态行锁。
    # 业务回滚时事件一起回滚，后台只能看到已提交的事件。
    connection.execute(insert(PendingApprovalChange).values(changed_at=datetime.now()))
