"""按共享资源拆分独立预测，限制求解范围。"""

from datetime import datetime, timedelta

from app.services.approval_gate_graph_service import unapproved_gate_context
from app.services.instrument_working_time_service import load_working_time_context
from app.services.scheduler_data import load_instruments, load_task_children
from app.services.scheduler_predecessor_bounds import load_missing_predecessor_ends
from app.services.scheduler_fixed_slots import (
    _fixed_slot_range, load_fixed_slots, load_fixed_bridge_reservations,
)
from app.services.scheduler_helpers import (
    TIME_UNIT_MINUTES, build_compatibility, build_dependencies, build_maintenance_windows,
)
from app.services.scheduler_task_duration import remaining_workload_units
from app.services.scheduler_cross_project_setup import cross_project_setup_units
from app.services.schedule_rule_service import get_solver_constraints
from app.services.schedule_working_time_service import working_time_chunks, MAX_ADVANCE_DAYS
from app.services.pending_approval_scope_service import missing_predecessor_message


def forecast_components(db, tasks, predecessors):
    rules = get_solver_constraints(db, read_only=True)
    compatibility = build_compatibility(tasks, load_instruments(db), rules["capability_matching"].is_enabled)
    candidates = {task_id: {instrument.id for instrument in rows} for task_id, rows in compatibility.items()}
    pending = {task.id: task for task in tasks}
    while pending:
        first = pending.pop(min(pending))
        component = [first]
        instruments = set(candidates[first.id])
        assignees = {first.assignee_id} if first.requires_human and first.assignee_id else set()
        selected = {first.id}
        while True:
            matches = [task for task in pending.values() if (
                instruments.intersection(candidates[task.id])
                or (task.requires_human and task.assignee_id in assignees)
                or predecessors.get(task.id, set()).intersection(selected)
                or any(task.id in predecessors.get(task_id, ()) for task_id in selected)
            )]
            if not matches:
                break
            for task in matches:
                component.append(pending.pop(task.id))
                selected.add(task.id)
                instruments.update(candidates[task.id])
                if task.requires_human and task.assignee_id:
                    assignees.add(task.assignee_id)
        yield component


def forecast_horizon_end(db, tasks, now: datetime) -> datetime:
    """用固定占用与串行工时上界限定视野，独立任务仍可在空闲处提前安排。"""
    instruments = load_instruments(db)
    instrument_ids = {int(i) for task in tasks for i in task.instrument_ids or ()}
    # 未指定仪器的能力匹配任务可能使用任意仪器。
    if any(task.requires_instrument and not task.instrument_ids for task in tasks):
        instrument_ids.update(instrument.id for instrument in instruments)
    assignees = {task.assignee_id for task in tasks if task.requires_human and task.assignee_id}
    slots = load_fixed_slots(db, {task.id for task in tasks}, instrument_ids, assignees)
    bridges = load_fixed_bridge_reservations(db, {task.id for task in tasks}, instrument_ids)
    approval_bounds, _ = unapproved_gate_context(db, tasks)
    selected = {task.id for task in tasks}
    dependencies = build_dependencies(tasks, load_task_children(db, tasks))
    predecessor_ids = {previous for _, previous in dependencies} - selected
    predecessor_ends = load_missing_predecessor_ends(db, predecessor_ids, now)
    if predecessor_ids - predecessor_ends.keys():
        raise ValueError(missing_predecessor_message(db, predecessor_ids - predecessor_ends.keys()))
    rules = get_solver_constraints(db, read_only=True)
    maintenance_ends = [
        now + timedelta(minutes=end * TIME_UNIT_MINUTES)
        for instrument_id, (_, end) in build_maintenance_windows(instruments, now)
        if instrument_id in instrument_ids
    ] if rules["maintenance_avoidance"].is_enabled else []
    anchor = max([
        now, *approval_bounds.values(),
        *(now + timedelta(minutes=end * TIME_UNIT_MINUTES) for end in predecessor_ends.values()),
        *maintenance_ends,
        *(task.project.start_date for task in tasks if task.project.start_date),
        *(task.earliest_start for task in tasks if task.earliest_start),
        *(occupancy[1] for slot in [*slots, *bridges]
          if (occupancy := _fixed_slot_range(slot, now)) is not None),
    ])
    setup_hours = cross_project_setup_units(rules) * TIME_UNIT_MINUTES / 60
    hours = sum(remaining_workload_units(task) * TIME_UNIT_MINUTES / 60 for task in tasks)
    hours += setup_hours * (len(tasks) + 1)
    rule = rules["working_hours"]
    context = load_working_time_context(
        db, now, anchor + timedelta(days=MAX_ADVANCE_DAYS), instruments,
        rule_params=rule.params or {}, rule_enabled=rule.is_enabled,
    )
    ends = [working_time_chunks(db, anchor, hours, instrument_id, context)[-1][1]
            for instrument_id in [None, *sorted(instrument_ids)]]
    return max(ends) + timedelta(days=1)
