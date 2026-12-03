"""同项目任务按计划顶层顺序占用同一台仪器。"""

from __future__ import annotations


def add_same_project_plan_order_constraints(
    model,
    *,
    tasks,
    task_starts,
    task_ends,
    presences,
    task_dependencies=(),
) -> None:
    """同项目不同顶层任务组共享仪器时，按 ``plan_order`` 串行执行。

    显式依赖优先：如果后序任务是前序任务的前置（含传递依赖），保留依赖定义，
    不添加相反的计划顺序约束。
    """
    successors: dict[int, set[int]] = {}
    for task_id, predecessor_id in task_dependencies:
        successors.setdefault(predecessor_id, set()).add(task_id)

    def depends_on(task_id: int, predecessor_id: int) -> bool:
        pending = list(successors.get(predecessor_id, ()))
        visited = set()
        while pending:
            current_id = pending.pop()
            if current_id == task_id:
                return True
            if current_id not in visited:
                visited.add(current_id)
                pending.extend(successors.get(current_id, ()))
        return False

    ordered = sorted(
        tasks,
        key=lambda task: (
            task.project_id if task.project_id is not None else -1,
            task.top_level_plan_order,
            task.plan_order,
            task.top_level_task_id or task.id,
            task.id,
        ),
    )
    for index, earlier in enumerate(ordered):
        if earlier.id not in task_starts or earlier.id not in task_ends:
            continue
        for later in ordered[index + 1:]:
            if later.id not in task_starts or later.id not in task_ends:
                continue
            if earlier.project_id != later.project_id:
                continue
            earlier_order = (earlier.top_level_plan_order, earlier.plan_order)
            later_order = (later.top_level_plan_order, later.plan_order)
            if earlier_order >= later_order:
                continue
            if depends_on(earlier.id, later.id):
                continue
            shared_instruments = sorted(
                instrument_id
                for task_id, instrument_id in presences
                if task_id == earlier.id
                and (later.id, instrument_id) in presences
            )
            for instrument_id in shared_instruments:
                model.Add(
                    task_ends[earlier.id] <= task_starts[later.id]
                ).OnlyEnforceIf([
                    presences[(earlier.id, instrument_id)],
                    presences[(later.id, instrument_id)],
                ])
