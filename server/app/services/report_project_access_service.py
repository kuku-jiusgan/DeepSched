from app.services.detection_task_service import list_detection_tasks
from app.services.project_access_service import list_visible_projects


def list_reportable_projects(db, user) -> list:
    """沿用正式项目和检测任务各自的可见范围。"""
    return list_visible_projects(db, user) + list_detection_tasks(db, user)
