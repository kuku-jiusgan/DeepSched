from app.domain.errors import DomainConflictError
from app.models import Task


def top_level_task_name(task: Task) -> str | None:
    """项目作为一级，返回任务所属的二级任务名称；独立任务没有上级。"""
    current = task
    visited: set[int] = set()
    while current.parent is not None:
        if current.id in visited:
            raise DomainConflictError("任务层级存在循环，无法确定二级任务名称")
        visited.add(current.id)
        current = current.parent
    return current.name if current is not task else None
