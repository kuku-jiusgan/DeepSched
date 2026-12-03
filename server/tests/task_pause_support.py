import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.domain.errors import DomainConflictError
from app.models import Instrument, Project, Task, TaskDependency, TaskExecutionSegment, TimeSlot, User
from app.services.schedule_completion_service import complete_task_and_shift
from app.services.task_execution_service import start_task_execution
from app.services import task_execution_service as execution_service
from app.services import task_pause_service as pause_service
from app.services.task_dependency_service import create_continuous_successor
from app.services.task_pause_service import _approval_ready_time, list_switch_candidates, pause_and_switch_task


def _next_working_day() -> datetime:
    """明天起的第一个工作日（零点）。

    用例里的时间槽必须落在工作日的 8:30-20:00 之内。写死日期会随着时间推移
    变成过去，排程不会往回排；直接用"明天"则在周五、周六运行时落到休息日，
    排程被推到下周一，断言随之失败。
    """
    day = (datetime.now() + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


class _FrozenDatetime(datetime):
    """把暂停服务里的"当前时刻"冻结到用例基准时刻。

    暂停用真实的 datetime.now() 计算已执行工时和切换时刻。用例把时间槽放在
    未来的工作日上以避开周末，若不冻结，"任务已经跑了一段"这个前提就不成立，
    已执行工时会被算成 0，被暂停任务的剩余时长断言随之失真。
    """

    frozen: datetime | None = None

    @classmethod
    def now(cls, tz=None):
        return cls.frozen or datetime.now(tz)


class TaskPauseTestCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine, autoflush=False)()
        self.operator = User(username="tech", display_name="技术员", role="技术员")
        self.instrument = Instrument(code="LCMS-01", name="液质联用仪")
        self.project_a = Project(code="A", name="项目A")
        self.project_b = Project(code="B", name="项目B")
        self.db.add_all([self.operator, self.instrument, self.project_a, self.project_b])
        self.db.flush()
        self.base_day = _next_working_day()
        now = self.base_day.replace(hour=10)
        self.source_task = Task(
            project_id=self.project_a.id,
            name="方法开发A",
            task_type="FFKF_001",
            requires_instrument=True,
            assignee_id=self.operator.id,
            status="scheduled",
        )
        self.target_task = Task(
            project_id=self.project_b.id,
            name="方法开发B",
            task_type="FFKF_001",
            requires_instrument=True,
            assignee_id=self.operator.id,
            status="scheduled",
        )
        self.db.add_all([self.source_task, self.target_task])
        self.db.flush()
        self.source_slot = TimeSlot(
            task_id=self.source_task.id,
            instrument_id=self.instrument.id,
            plan_start=now - timedelta(hours=1),
            plan_end=now + timedelta(hours=2),
            status="scheduled",
            tier="confirmed",
        )
        self.target_slot = TimeSlot(
            task_id=self.target_task.id,
            instrument_id=self.instrument.id,
            plan_start=now + timedelta(hours=2),
            plan_end=now + timedelta(hours=5),
            status="scheduled",
            tier="confirmed",
        )
        self.db.add_all([self.source_slot, self.target_slot])
        self.db.commit()
        start_task_execution(self.db, self.source_slot.id, self.operator.id)
        self.db.commit()


    def _freeze_now(self, moment: datetime) -> None:
        """把暂停服务里的"当前时刻"冻结到指定时刻。

        暂停用真实的 datetime.now() 计算已执行工时。用例把时间槽放在未来的
        工作日上以避开周末，因此凡是断言"已经跑了一段、只剩多少"的用例，都必须
        冻结当前时刻，否则已执行工时会被算成 0。不需要这个前提的用例不要冻结，
        它们依赖真实时间判断任务是否正在运行。
        """
        _FrozenDatetime.frozen = moment
        # 暂停会调用执行服务去启动接替任务，两边必须冻在同一时刻，否则接替任务
        # 的实际开始时间落在计划之外，会留下零长度的锚点时间槽。
        for module in (pause_service, execution_service):
            freezer = patch.object(module, "datetime", _FrozenDatetime)
            freezer.start()
            self.addCleanup(freezer.stop)


    def tearDown(self):
        self.db.close()


    def _future_slots(self, task_id: int) -> list[TimeSlot]:
        return (
            self.db.query(TimeSlot)
            .filter(
                TimeSlot.task_id == task_id,
                TimeSlot.actual_start.is_(None),
                TimeSlot.lifecycle_status == "active",
            )
            .order_by(TimeSlot.plan_start, TimeSlot.id)
            .all()
        )


    def _task_slots(self, task_id: int) -> list[TimeSlot]:
        return (
            self.db.query(TimeSlot)
            .filter(TimeSlot.task_id == task_id, TimeSlot.lifecycle_status == "active")
            .order_by(TimeSlot.plan_start, TimeSlot.id)
            .all()
        )


    @staticmethod
    def _total_minutes(slots: list[TimeSlot]) -> int:
        return sum(int((slot.plan_end - slot.plan_start).total_seconds() / 60) for slot in slots)
