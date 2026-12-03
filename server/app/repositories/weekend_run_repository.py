from sqlalchemy.orm import joinedload

from app.models import (
    DashboardStatsSnapshot, Instrument, InstrumentFault, InstrumentUtilizationSnapshot,
    MaintenanceWindow, SysCalendar, TimeSlot, User,
)
from app.models.weekend_run import WeekendRun


def initialize_weekend_run_store(engine):
    WeekendRun.__table__.create(engine, checkfirst=True)


def list_weekend_runs(db):
    return db.query(WeekendRun).options(
        joinedload(WeekendRun.instrument), joinedload(WeekendRun.operator),
    ).order_by(WeekendRun.started_at.desc(), WeekendRun.id.desc()).all()


def get_weekend_run(db, run_id):
    return db.query(WeekendRun).filter(WeekendRun.id == run_id).with_for_update().first()


def lock_instrument(db, instrument_id):
    return db.query(Instrument).filter(Instrument.id == instrument_id).with_for_update().first()


def get_operator(db, operator_id):
    return db.get(User, operator_id)


def run_options(db):
    instruments = db.query(Instrument).filter(Instrument.availability_status == "available").order_by(Instrument.code).all()
    operators = db.query(User).filter(User.is_active.is_(True)).order_by(User.display_name, User.id).all()
    return instruments, operators


def calendar_days(db, start, end):
    return db.query(SysCalendar).filter(SysCalendar.date >= start, SysCalendar.date <= end).order_by(SysCalendar.date).all()


def overlapping_weekend_run(db, instrument_id, start, end, excluded_id):
    return db.query(WeekendRun).filter(
        WeekendRun.instrument_id == instrument_id,
        WeekendRun.id != excluded_id if excluded_id is not None else True,
        WeekendRun.started_at < end, WeekendRun.ended_at > start,
    ).first()


def overlapping_slots(db, instrument_id, start, end):
    return db.query(TimeSlot).filter(
        TimeSlot.instrument_id == instrument_id, TimeSlot.lifecycle_status == "active",
        TimeSlot.status != "cancelled", TimeSlot.plan_start < end, TimeSlot.plan_end > start,
    ).all()


def overlapping_unavailability(db, instrument_id, start, end):
    maintenance = db.query(MaintenanceWindow).filter(
        MaintenanceWindow.instrument_id == instrument_id,
        MaintenanceWindow.start_time < end, MaintenanceWindow.end_time > start,
    ).first()
    fault = db.query(InstrumentFault).filter(
        InstrumentFault.instrument_id == instrument_id, InstrumentFault.reported_at < end,
        InstrumentFault.resolved_at.is_(None) | (InstrumentFault.resolved_at > start),
    ).first()
    return maintenance, fault


def utilization_weekend_runs(db, start, end):
    return db.query(WeekendRun).options(joinedload(WeekendRun.operator)).filter(
        WeekendRun.started_at < end, WeekendRun.ended_at > start,
    ).all()


def invalidate_utilization_snapshots(db):
    db.query(InstrumentUtilizationSnapshot).delete(synchronize_session=False)
    db.query(DashboardStatsSnapshot).delete(synchronize_session=False)
