"""按暂停切换的完整求解任务范围计算窗口。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from graphlib import CycleError, TopologicalSorter

from app.domain.errors import DomainConflictError
from app.services.approval_gate_graph_service import unapproved_gate_context
from app.services.schedule_rule_service import get_solver_constraints
from app.services.schedule_working_time_service import advance_working_hours
from app.services.scheduler_data import load_scheduler_data, load_task_children
from app.services.scheduler_helpers import (
    TIME_UNIT_MINUTES, build_compatibility, build_dependencies,
    time_horizon, units_to_datetime,
)
from app.services.scheduler_predecessor_bounds import load_missing_predecessor_ends
from app.services.scheduler_cross_project_setup import cross_project_setup_units
from app.services.scheduler_task_duration import remaining_workload_units
from app.services.task_pause_switch_context_service import PauseSwitchContext
from app.services.task_pause_resource_window_service import resource_release_at


_logger = logging.getLogger(__name__)


def solver_horizon_end(
    db, context: PauseSwitchContext, *, relax_project_deadlines: bool = False,
) -> datetime:
    """同时容纳项目日期、外部前置和全部剩余工时。

    使用求解器的任务加载器，不补入其他分支的待签批下游。
    从外部前置、已有资源占用及故障维护的最晚结束时刻起，按任务依赖
    和各自工作日历预留串行工时，不使用固定天数补偿等待时间。
    窗口估算不替代求解器对资源和结题日期的实际校验。
    项目时间窗启用且全部任务都有结题日期时，正式求解只需覆盖最晚结题日期。
    延期诊断和没有完整结题日期的求解使用完整工时窗口，不修改真实结题日期。
    """
    project_ids = {entry.task.project_id for entry in context.queue}
    tasks, instruments = load_scheduler_data(
        db, project_ids=sorted(project_ids), task_ids=sorted(context.task_ids),
        replan_task_ids=context.task_ids, occupancy_project_ids=project_ids,
    )
    if not tasks:
        raise ValueError("暂停切换没有可求解任务")
    horizon_start, _, _ = time_horizon(start_at=context.switch_time)
    constraints = get_solver_constraints(db)
    deadlines = [task.project.end_date for task in tasks if task.project.end_date]
    if (
        not relax_project_deadlines and constraints["project_window"].is_enabled
        and len(deadlines) == len(tasks)
    ):
        # 硬结题日期之外没有合法解，扩大这一段只会增加无用的搜索空间。
        # 已过期项目仍交给求解器校验；模型窗口本身必须保持非空。
        horizon_end = max(
            horizon_start + timedelta(minutes=TIME_UNIT_MINUTES), *deadlines,
        )
        _logger.info(
            "pause_switch_horizon queue_tasks=%s solver_tasks=%s "
            "deadline_bounded=True horizon_end=%s",
            len(context.task_ids), len(tasks), horizon_end,
        )
        return horizon_end
    compat = build_compatibility(
        tasks, instruments, constraints["capability_matching"].is_enabled,
    )
    dependencies = build_dependencies(tasks, load_task_children(db, tasks))
    release_at = max(
        _latest_release(db, tasks, dependencies, horizon_start, context.queue_end),
        resource_release_at(db, tasks, instruments, compat, constraints, context),
    )
    workload_end = _serial_workload_end(
        db, tasks, compat, dependencies, constraints, context, release_at,
    )
    horizon_end = max([workload_end, *deadlines])
    workload_units = sum(
        remaining_workload_units(task, context.remaining_duration_minutes) for task in tasks
    )
    _logger.info(
        "pause_switch_horizon queue_tasks=%s solver_tasks=%s release_at=%s "
        "workload_units=%s deadline_bounded=False horizon_end=%s",
        len(context.task_ids), len(tasks), release_at, workload_units, horizon_end,
    )
    return horizon_end


def _latest_release(db, tasks, dependencies, horizon_start, queue_end) -> datetime:
    task_ids = {task.id for task in tasks}
    predecessor_ends = load_missing_predecessor_ends(
        db, {pred_id for _, pred_id in dependencies if pred_id not in task_ids},
        horizon_start,
    )
    approval_bounds, _ = unapproved_gate_context(db, tasks)
    project_starts = [task.project.start_date for task in tasks if task.project.start_date]
    return max(
        horizon_start, queue_end, *project_starts, *approval_bounds.values(),
        *(units_to_datetime(end, horizon_start) for end in predecessor_ends.values()),
    )


def _serial_workload_end(db, tasks, compat, dependencies, constraints, context, release_at):
    """在资源全部释放后，按依赖串行预留各任务的有效工时。

    各仪器工作时段可以不同，不能把全部工时分别套用单一日历后取最大值。
    每个任务从上一任务结束时刻继续推演；候选仪器取最晚完工时间。
    """
    tasks_by_id = {task.id: task for task in tasks}
    graph = {task_id: set() for task_id in sorted(tasks_by_id)}
    if constraints["precedence"].is_enabled:
        for task_id, predecessor_id in [*dependencies, *context.queue_dependencies]:
            if task_id in graph and predecessor_id in graph:
                graph[task_id].add(predecessor_id)
    # 串行估算先完成接替任务，也满足正式模型的“接替任务先开始”。
    for task_id in graph:
        if task_id != context.target_task_id:
            graph[task_id].add(context.target_task_id)
    try:
        ordered_ids = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise DomainConflictError("暂停切换失败：任务前置依赖与切换顺序存在循环") from exc
    setup_units = cross_project_setup_units(constraints)
    cursor = release_at
    for task_id in ordered_ids:
        task = tasks_by_id[task_id]
        candidates = compat[task_id]
        if task.requires_instrument and not candidates:
            raise DomainConflictError(f"暂停切换失败：任务【{task.name}】没有可用仪器")
        units = remaining_workload_units(task, context.remaining_duration_minutes)
        cursor, _, _ = time_horizon(start_at=cursor)
        cursor += timedelta(minutes=setup_units * TIME_UNIT_MINUTES)
        resource_ids = [instrument.id for instrument in candidates] if candidates else [None]
        cursor = max(
            advance_working_hours(db, cursor, units * TIME_UNIT_MINUTES / 60, instrument_id)
            for instrument_id in resource_ids
        )
    horizon_end, _, _ = time_horizon(start_at=cursor)
    return horizon_end
