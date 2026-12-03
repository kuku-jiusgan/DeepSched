"""故障重排写入后的工时、时间槽和资源一致性校验。"""

from datetime import datetime

from app.domain.instrument_fault import InstrumentFaultScheduleConflict
from app.models import Task
from app.repositories.unfinished_schedule_repository import instrument_unfinished_slots, unstarted_slots
from app.services.fault_replan_context_service import fault_remaining_minutes
from app.services.schedule_conflict_service import find_human_conflicts, find_instrument_conflicts
from app.services.scheduler_helpers import TIME_UNIT_MINUTES


def ensure_fault_instrument_queue_complete(db, instrument_id: int, repaired_at: datetime) -> None:
    slots = instrument_unfinished_slots(db, instrument_id)
    tasks = {slot.task_id: slot.task for slot in slots if slot.actual_start is None}
    ensure_fault_replan_complete(db, set(tasks), repaired_at, {task.id: fault_remaining_minutes(task) for task in tasks.values()})


def ensure_fault_replan_complete(
    db, task_ids: set[int], repaired_at: datetime, remaining_minutes: dict[int, int],
) -> None:
    db.flush()
    slots_by_task = {task_id: [] for task_id in task_ids}
    for slot in unstarted_slots(db, task_ids):
        slots_by_task[slot.task_id].append(slot)
    tasks = db.query(Task).filter(Task.id.in_(task_ids)).order_by(Task.id).all()
    for task in tasks:
        slots = slots_by_task[task.id]
        if not slots or any(slot.plan_start < repaired_at for slot in slots):
            raise InstrumentFaultScheduleConflict(f"任务【{task.name}】缺少有效的维修后排程", {})
        planned = sum((slot.plan_end - slot.plan_start).total_seconds() / 60 for slot in slots)
        required = remaining_minutes[task.id]
        if not required <= planned < required + TIME_UNIT_MINUTES:
            raise InstrumentFaultScheduleConflict(f"任务【{task.name}】重排工时与剩余工时不一致", {})
    _ensure_resources_consistent(db, task_ids, repaired_at)


def _ensure_resources_consistent(db, task_ids: set[int], repaired_at: datetime) -> None:
    for resource, find_conflicts in (("仪器", find_instrument_conflicts), ("人员", find_human_conflicts)):
        conflicts = find_conflicts(db)
        if any(
            (item["first_task_id"] in task_ids or item["second_task_id"] in task_ids)
            and datetime.fromisoformat(item["overlap_end"]) > repaired_at
            for item in conflicts
        ):
            raise InstrumentFaultScheduleConflict(f"故障重排后仍存在{resource}排程冲突", {})
