from __future__ import annotations

from datetime import datetime

from app.models import Project, Task
from app.services.project_plan_errors import ProjectPlanInvalidError


def validate_immediate_approval_feasibility(
    db,
    *,
    project: Project,
    replan_tasks: list[Task],
    released_slot_ids: set[int],
    scheduler=None,
    solver_time_limit: float | None = None,
    planning_end_at: datetime | None = None,
    resource_scoped_occupancy: bool = False,
) -> None:
    """Probe the replan with pending approval work treated as immediate."""
    # 检测任务是独立任务，不包含普通项目的方案签批门；将其纳入“立即签批”
    # 探测会把方法验证等任务错误地当成签批后的下游任务，产生不适用的结题
    # 日期错误提示。
    if project.project_kind == "detection":
        return
    if not replan_tasks:
        return
    from app.services.scheduler import SchedulerService

    scheduler = scheduler or SchedulerService(db)

    task_ids = {task.id for task in replan_tasks}
    project_ids = {task.project_id for task in replan_tasks if task.project_id}
    # 试排只应纳入本次重排涉及的项目。无关项目的待签批任务不属于当前
    # 请求的硬约束，否则任意一个全局不可排项目都会阻断本项目签批。
    occupancy_project_ids = {project.id, *project_ids}
    probe_savepoint = db.begin_nested()
    try:
        result = scheduler.generate(
            project_ids=sorted(project_ids),
            task_ids=sorted(task_ids),
            current_project_id=project.id,
            replaceable_task_ids=task_ids,
            released_slot_ids=released_slot_ids,
            commit=False,
            feasibility_only=True,
            approval_mode="immediate",
            emit_advance_notifications=False,
            include_failure_diagnostics=True,
            solver_time_limit=30.0 if solver_time_limit is None else solver_time_limit,
            planning_end_at=planning_end_at,
            occupancy_project_ids=occupancy_project_ids,
            occupancy_resource_scoped=resource_scoped_occupancy,
        )
    finally:
        probe_savepoint.rollback()
    if result.get("status") == "ok":
        return
    failure = result.get("schedule_failure")
    raise ProjectPlanInvalidError(
        _immediate_approval_failure_message(project, result),
        schedule_failure=_immediate_approval_failure_diagnostic(project, failure),
    )


def _immediate_approval_failure_message(project: Project, result: dict) -> str:
    label = f"{project.code} {project.name}" if project.code else project.name
    deadline = (
        project.end_date.strftime("%Y-%m-%d %H:%M")
        if project.end_date else "当前结题日期"
    )
    failure = result.get("schedule_failure") or {}
    task_name = (failure.get("window") or {}).get("task_name")
    workload_label = f"任务【{task_name}】及后续任务" if task_name else "方法验证及后续任务"
    return (
        f"项目【{label}】即使立即完成签批，{workload_label}也无法在 "
        f"{deadline} 结题日前完成，请先延长项目结题日期或调整排程资源。"
    )


def _immediate_approval_failure_diagnostic(project: Project, failure: dict | None) -> dict | None:
    """Add the immediate-approval context while retaining solver diagnostics."""
    if not failure:
        return None
    diagnostic = dict(failure)
    diagnostic["title"] = "立即签批校验未通过"
    diagnostic["summary"] = (
        f"项目【{project.name}】即使立即完成签批，方法验证及后续任务仍无法在结题日前完成。"
    )
    diagnostic["project_id"] = project.id
    diagnostic["project_label"] = (
        f"{project.code} · {project.name}" if project.code else project.name
    )
    return diagnostic
