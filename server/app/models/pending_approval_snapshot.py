"""待签批预测的持久结果与可恢复执行状态。"""

from sqlalchemy import Column, DateTime, Integer, JSON, String, Text

from app.core.database import Base


class PendingApprovalSnapshot(Base):
    __tablename__ = "pending_approval_snapshot"

    id = Column(Integer, primary_key=True)
    input_version = Column(Integer, nullable=False, default=1)
    published_version = Column(Integer, nullable=True)
    segments = Column(JSON, nullable=False, default=list)
    generated_at = Column(DateTime)
    valid_until = Column(DateTime)
    dirty_at = Column(DateTime, nullable=False)
    run_token = Column(String(64))
    lease_until = Column(DateTime)
    error = Column(Text)
    retry_after = Column(DateTime)


class PendingApprovalChange(Base):
    __tablename__ = "pending_approval_change"

    id = Column(Integer, primary_key=True, autoincrement=True)
    changed_at = Column(DateTime, nullable=False)
