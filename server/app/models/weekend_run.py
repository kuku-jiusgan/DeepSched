"""独立的周末仪器运行记录，不关联项目任务或人工执行流水。"""

from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer
from sqlalchemy.orm import relationship

from app.core.database import Base


class WeekendRun(Base):
    __tablename__ = "weekend_run"
    __table_args__ = (Index("ix_weekend_run_instrument_window", "instrument_id", "started_at", "ended_at"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    instrument_id = Column(Integer, ForeignKey("instrument.id"), nullable=False)
    operator_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    started_at = Column(DateTime, nullable=False)
    ended_at = Column(DateTime, nullable=False)
    created_by_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now)
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)

    instrument = relationship("Instrument")
    operator = relationship("User", foreign_keys=[operator_id])
