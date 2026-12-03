from __future__ import annotations

from sqlalchemy import and_, not_, or_, select
from sqlalchemy.orm import joinedload, selectinload

from app.models import Instrument, Project, Task, TaskDependency


def load_scheduler_data(
    db,
    project_ids=None,
    task_ids=None,
    excluded_task_ids: set[int] | None = None,
    replan_task_ids: set[int] | None = None,
    occupancy_project_ids: set[int] | None = None,
    occupancy_resource_scoped: bool = False,
    include_pending_approval_tasks: bool = False,
):
    child_parent_ids = select(Task.parent_id).where(Task.parent_id.isnot(None))
    # waiting_external 候选交由签批范围服务判断：正式排程排除未签批下游，
    # 预测和产能校验保留其工时。签批节点本身不占用仪器与人员。
    # 暂停和中断的任务也要载入求解：它们只是现在没在做，位置照样该参与重排，
    # 不载入的话它们的时间槽就钉死在原地，别的任务只能绕着排。状态由
    # scheduler_persistence 保住，不会被改写成待排。
    schedulable_status = or_(
        Task.status.in_(["pending", "ready", "paused", "interrupted"]),
        and_(
            Task.status == "waiting_external",
            Task.predecessors.any(),
        ),
    )
    replan_task_ids = replan_task_ids or set()
    query = db.query(Task).filter(
        or_(schedulable_status, Task.id.in_(replan_task_ids)),
        Task.is_external_gate.is_(False),
        not_(Task.id.in_(child_parent_ids)),
    ).options(
        selectinload(Task.project),
        selectinload(Task.milestone),
        selectinload(Task.parent).selectinload(Task.parent),
        # 建依赖关系时要读 dependency.predecessor，只预加载 predecessors 是不够的
        # ——每个任务的每条依赖各会再发一条 SQL 去取前置任务，递归穿过签批门时
        # 还会逐层放大。写法照 approval_gate_query_service 里已有的那条。
        selectinload(Task.predecessors).joinedload(TaskDependency.predecessor).selectinload(Task.parent).selectinload(Task.parent),
        selectinload(Task.capability_requirements),
    )
    if project_ids:
        query = query.filter(Task.project_id.in_(project_ids))
    if task_ids:
        query = query.filter(Task.id.in_(task_ids))
    if excluded_task_ids:
        query = query.filter(~Task.id.in_(excluded_task_ids))
    tasks = query.order_by(Task.priority_weight.desc(), Task.created_at, Task.id).all()
    # 只有预测和产能校验补齐未签批分支。正式排程不能由预测需求扩大占用。
    occupancy_tasks = load_unapproved_downstream_tasks(
        db,
        occupancy_project_ids={
            *(occupancy_project_ids or ()),
            *(task.project_id for task in tasks),
        },
        loaded_task_ids={task.id for task in tasks},
        excluded_task_ids=excluded_task_ids,
        resource_scope_tasks=tasks if occupancy_resource_scoped else None,
    ) if include_pending_approval_tasks else []
    tasks.extend(occupancy_tasks)

    return tasks, load_instruments(db)


def load_instruments(db) -> list[Instrument]:
    """参与排程的仪器。按 id 定序——它决定模型里一大批变量和约束的创建顺序。"""
    return db.query(Instrument).filter(
        Instrument.availability_status == "available",
        Instrument.status.in_(["idle", "running", "fault"]),
    ).options(
        selectinload(Instrument.capabilities),
        selectinload(Instrument.faults),
        selectinload(Instrument.maintenance_windows),
    ).order_by(Instrument.id).all()


# 项目一旦收尾，其未签批的下游任务不再占用产能。
INACTIVE_PROJECT_STATUSES = ("completed", "cancelled", "archived")


def load_unapproved_downstream_tasks(
    db,
    occupancy_project_ids: set[int] | None,
    loaded_task_ids: set[int],
    excluded_task_ids: set[int] | None = None,
    resource_scope_tasks: list[Task] | None = None,
):
    """按 task_ids 求解时，补齐本次所涉项目中状态为 waiting_external 的任务。

    主查询按 task_ids 收窄后会漏掉同项目里其他等待外部事件的任务，它们同样要
    占用仪器与人员，漏掉会让产能看起来比实际宽松。

    预测与立即签批探测按真实资源和依赖建模这些任务；签批前不生成正式槽。
    未提供预计签批时间时，不额外假设等待时长；立即签批探测忽略预计签批时间。

    范围是"本次求解实际涉及的项目"，而不是全厂：与本次排程无关的项目若也
    放不下自己的工时，会把整个模型压成不可解，让任何项目都排不了程。那部分
    跨项目占用由 load_diagnostic_resource_tasks 在失败诊断中呈现，不作硬约束。
    """
    if not occupancy_project_ids:
        return []
    query = db.query(Task).join(Project, Task.project_id == Project.id).filter(
        Task.project_id.in_(occupancy_project_ids),
        Task.status == "waiting_external",
        Task.is_external_gate.is_(False),
        Task.predecessors.any(),
        Project.status.notin_(INACTIVE_PROJECT_STATUSES),
    ).options(
        selectinload(Task.project),
        selectinload(Task.milestone),
        # 建依赖关系时要读 dependency.predecessor，只预加载 predecessors 是不够的
        # ——每个任务的每条依赖各会再发一条 SQL 去取前置任务，递归穿过签批门时
        # 还会逐层放大。写法照 approval_gate_query_service 里已有的那条。
        selectinload(Task.predecessors).joinedload(TaskDependency.predecessor),
        selectinload(Task.capability_requirements),
    )
    if loaded_task_ids:
        query = query.filter(~Task.id.in_(loaded_task_ids))
    if excluded_task_ids:
        query = query.filter(~Task.id.in_(excluded_task_ids))
    tasks = query.order_by(Task.created_at, Task.id).all()
    if resource_scope_tasks is None:
        return tasks
    instrument_ids = {
        int(instrument_id)
        for task in resource_scope_tasks
        for instrument_id in (task.instrument_ids or [])
    }
    assignee_ids = {
        task.assignee_id
        for task in resource_scope_tasks
        if task.requires_human and task.assignee_id is not None
    }
    return [
        task for task in tasks
        if (
            task.requires_instrument
            and instrument_ids.intersection(task.instrument_ids or [])
        ) or (
            task.requires_human
            and task.assignee_id in assignee_ids
        )
    ]


def load_task_children(db, tasks) -> dict[int, list[int]]:
    project_ids = sorted({task.project_id for task in tasks})
    if not project_ids:
        return {}
    rows = db.query(Task.id, Task.parent_id).filter(
        Task.project_id.in_(project_ids),
        Task.parent_id.isnot(None),
    ).order_by(Task.parent_id, Task.id).all()
    children_by_parent: dict[int, list[int]] = {}
    for task_id, parent_id in rows:
        children_by_parent.setdefault(parent_id, []).append(task_id)
    return children_by_parent


def load_diagnostic_resource_tasks(
    db,
    excluded_task_ids: set[int] | None = None,
    current_project_id: int | None = None,
):
    """Load resource work omitted from the solver input for failure diagnostics."""
    conditions = [
        Task.requires_instrument.is_(True),
        Task.status.notin_(["done", "completed"]),
    ]
    # 等待签批的下游任务（方法验证等）还没有时间槽，但签批通过后一定会占用
    # 仪器。只按"有没有时间槽"来判定，会让占用分析里其他项目的预测工时恒为 0。
    occupies_resource = or_(Task.time_slots.any(), Task.status == "waiting_external")
    if current_project_id is None:
        conditions.append(occupies_resource)
    else:
        # 保留其他项目已有的资源占用，并纳入当前项目等待签批的后续任务。
        conditions.append(or_(occupies_resource, Task.project_id == current_project_id))
    query = db.query(Task).filter(*conditions).options(
        selectinload(Task.project),
        selectinload(Task.time_slots),
        # 建依赖关系时要读 dependency.predecessor，只预加载 predecessors 是不够的
        # ——每个任务的每条依赖各会再发一条 SQL 去取前置任务，递归穿过签批门时
        # 还会逐层放大。写法照 approval_gate_query_service 里已有的那条。
        selectinload(Task.predecessors).joinedload(TaskDependency.predecessor),
        selectinload(Task.capability_requirements),
        # 下面这几项是诊断专用的，不预加载就是逐任务发 SQL：占用明细要顺着
        # task.parent 上溯取顶层任务名、要读负责人姓名、要从任务反向拿项目的
        # 全量任务集合。排程失败时诊断必须又快又全，不能在这里逐条打点。
        selectinload(Task.parent).selectinload(Task.parent),
        selectinload(Task.assignee),
        selectinload(Task.project).selectinload(Project.tasks).selectinload(Task.children),
        selectinload(Task.project).selectinload(Project.tasks).selectinload(Task.time_slots),
    )
    if excluded_task_ids:
        query = query.filter(~Task.id.in_(excluded_task_ids))
    return query.all()


def load_bridge_candidate_tasks(db, project_ids: set[int]):
    """加载可能"桥接"仪器的非仪器任务。

    非仪器任务夹在两个"同仪器 + 同负责人"的任务之间时，期间仪器不会被释放。
    这些任务不出现在仪器占用取数里，需要单独加载才能算出桥接占用。
    """
    if not project_ids:
        return []
    return db.query(Task).filter(
        Task.project_id.in_(project_ids),
        Task.requires_instrument.is_(False),
        Task.requires_human.is_(True),
        Task.assignee_id.isnot(None),
        Task.is_external_gate.is_(False),
        Task.status.notin_(["done", "completed"]),
    ).options(
        selectinload(Task.project),
        selectinload(Task.time_slots),
        # 依赖要链到前置任务本身，否则 build_dependencies 逐条发 SQL。
        selectinload(Task.predecessors).joinedload(TaskDependency.predecessor),
        # 桥接占用要顺着父链取顶层任务。
        selectinload(Task.parent).selectinload(Task.parent),
        selectinload(Task.capability_requirements),
    ).all()
