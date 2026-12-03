"""预测存储、事务版本与数据库执行租约。"""

from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.models.pending_approval_snapshot import PendingApprovalSnapshot as Snapshot
from app.models.pending_approval_snapshot import PendingApprovalChange as Change
from app.repositories.pending_approval_invalidation import install_invalidation


LEASE_SECONDS = 90
DEBOUNCE_SECONDS = 2


def initialize_snapshot_store(engine):
    Snapshot.__table__.create(engine, checkfirst=True)
    Change.__table__.create(engine, checkfirst=True)
    with engine.begin() as connection:
        exists = connection.execute(select(Snapshot.id).where(Snapshot.id == 1)).first()
        if not exists:
            try:
                with connection.begin_nested():
                    connection.execute(insert(Snapshot).values(
                        id=1, input_version=1, segments=[], dirty_at=datetime.now(),
                    ))
            except IntegrityError:
                pass  # 另一个后端进程已经完成初始化。
    install_invalidation(engine)


def read_snapshot(db):
    row = db.execute(select(Snapshot).where(Snapshot.id == 1)).scalar_one()
    state = {column.name: getattr(row, column.name) for column in Snapshot.__table__.columns}
    count, changed_at = db.execute(select(func.count(Change.id), func.max(Change.changed_at))).one()
    state["input_version"] += count
    if count:
        state.update(dirty_at=max(state["dirty_at"], changed_at), error=None, retry_after=None)
    return state


def _due(now):
    return or_(Snapshot.published_version.is_(None),
               Snapshot.published_version != Snapshot.input_version,
               Snapshot.valid_until <= now, Snapshot.retry_after.isnot(None),
               select(Change.id).exists())


def claim_snapshot(db, token, now):
    changes = db.execute(select(Change.id, Change.changed_at)).all()
    if changes and max(change.changed_at for change in changes) > now - timedelta(seconds=DEBOUNCE_SECONDS):
        db.rollback()
        return None
    claimed = db.execute(update(Snapshot).where(
        Snapshot.id == 1, _due(now),
        or_(Snapshot.lease_until.is_(None), Snapshot.lease_until <= now),
        or_(Snapshot.retry_after.is_(None), Snapshot.retry_after <= now, select(Change.id).exists()),
        Snapshot.dirty_at <= now - timedelta(seconds=DEBOUNCE_SECONDS),
    ).values(run_token=token, lease_until=now + timedelta(seconds=LEASE_SECONDS), error=None,
             input_version=Snapshot.input_version + len(changes)))
    if claimed.rowcount and changes:
        db.execute(delete(Change).where(Change.id.in_([change.id for change in changes])))
    db.commit()
    if not claimed.rowcount:
        return None
    state = read_snapshot(db)
    db.rollback()
    return state


def renew_snapshot_lease(db, token, now):
    result = db.execute(update(Snapshot).where(
        Snapshot.id == 1, Snapshot.run_token == token, Snapshot.lease_until > now,
    ).values(lease_until=now + timedelta(seconds=LEASE_SECONDS)))
    db.commit()
    return bool(result.rowcount)


def publish_snapshot(db, token, version, segments, generated_at, valid_until, *, error=None):
    result = db.execute(update(Snapshot).where(
        Snapshot.id == 1, Snapshot.run_token == token,
        Snapshot.lease_until > datetime.now(), Snapshot.input_version == version,
        ~select(Change.id).exists(),
    ).values(
        segments=segments, published_version=version, generated_at=generated_at,
        valid_until=valid_until, run_token=None, lease_until=None, error=error,
        retry_after=datetime.now() + timedelta(minutes=1) if error else None,
    ))
    db.commit()
    if not result.rowcount:
        release_snapshot(db, token)
    return bool(result.rowcount)


def release_snapshot(db, token, error=None, version=None):
    condition = and_(Snapshot.id == 1, Snapshot.run_token == token)
    if error is not None:
        condition = and_(condition, Snapshot.input_version == version, ~select(Change.id).exists())
    db.execute(update(Snapshot).where(condition).values(
        run_token=None, lease_until=None, error=error,
        retry_after=datetime.now() + timedelta(minutes=1) if error else None,
    ))
    db.commit()
    if error is not None:
        # 输入在失败期间变化时，只释放租约，不把旧错误写到新版本。
        release_snapshot(db, token)


def request_snapshot_retry(db):
    db.execute(insert(Change).values(changed_at=datetime.now()))
    db.commit()
