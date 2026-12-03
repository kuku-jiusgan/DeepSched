from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from io import BytesIO
from math import ceil
from unicodedata import east_asian_width

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from app.domain.errors import DomainConflictError, DomainValidationError
from app.repositories.actual_hours_repository import load_operator_names
from app.schemas.monthly_person_hours_report_schemas import (
    MonthlyDailyHoursOut,
    MonthlyHoursEntryOut,
    MonthlyPersonHoursOut,
    MonthlyPersonHoursReportOut,
    MonthlyProjectHoursOut,
)
from app.services.project_actual_hours_service import task_actual_hours_details
from app.services.report_project_access_service import list_reportable_projects


logger = logging.getLogger(__name__)


def monthly_hours_window(month: str) -> tuple[datetime, datetime]:
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month):
        raise DomainValidationError("统计月份必须使用 YYYY-MM 格式")
    try:
        start = datetime.strptime(month, "%Y-%m")
        end = datetime(start.year + 1, 1, 1) if start.month == 12 else datetime(start.year, start.month + 1, 1)
    except ValueError as exc:
        raise DomainValidationError("统计月份超出有效日期范围") from exc
    return start, end


def build_monthly_person_hours_report(db, user, month: str) -> MonthlyPersonHoursReportOut:
    start, end = monthly_hours_window(month)
    generated_at = datetime.now()
    if start > generated_at:
        raise DomainValidationError("统计月份不能晚于本月")
    projects = list_reportable_projects(db, user)
    tasks = {
        task.id: task for project in projects for task in project.tasks
        if not task.children and not task.is_external_gate
    }
    details = task_actual_hours_details(
        db, tasks, window_start=start, window_end=min(end, generated_at), as_of=generated_at,
    )
    grouped = _group_project_hours(tasks, details)
    items = _person_items(db, grouped)
    report = MonthlyPersonHoursReportOut(
        month=month, start_date=start.date(), end_date=(end - timedelta(days=1)).date(),
        generated_at=generated_at, person_count=len(items),
        actual_hours=round(sum(item.actual_hours for item in items), 2), items=items,
    )
    logger.info("月度人员工时报表生成完成: month=%s people=%s", month, len(items))
    return report


def _project_item(project) -> MonthlyProjectHoursOut:
    if project.project_kind == "detection":
        return MonthlyProjectHoursOut(
            project_key="detection", project_id=None, project_kind="detection",
            project_code=None, project_name="检测任务", actual_hours=0,
        )
    return MonthlyProjectHoursOut(
        project_key=f"project:{project.id}", project_id=project.id, project_kind=project.project_kind,
        project_code=project.code, project_name=project.name, actual_hours=0,
    )


def _group_project_hours(tasks, details) -> dict[int | None, dict[str, MonthlyProjectHoursOut]]:
    grouped: dict[int | None, dict[str, MonthlyProjectHoursOut]] = {}
    days_by_project = {}
    for detail in details:
        task = tasks[detail.task_id]
        item = _project_item(task.project)
        person_projects = grouped.setdefault(detail.operator_id, {})
        existing = person_projects.setdefault(item.project_key, item)
        existing.actual_hours += detail.actual_hours
        days = days_by_project.setdefault((detail.operator_id, item.project_key), {})
        day = days.setdefault(detail.actual_start.date(), MonthlyDailyHoursOut(
            date=detail.actual_start.date(), actual_hours=0, entries=[],
        ))
        day.actual_hours += detail.actual_hours
        day.entries.append(MonthlyHoursEntryOut(
            task_id=task.id, task_name=task.name, actual_start=detail.actual_start,
            actual_end=detail.actual_end, actual_hours=detail.actual_hours,
        ))
    for (operator_id, project_key), days in days_by_project.items():
        project = grouped[operator_id][project_key]
        project.days = sorted(days.values(), key=lambda day: day.date)
        for day in project.days:
            day.actual_hours = round(day.actual_hours, 2)
            day.entries.sort(key=lambda entry: (entry.actual_start, entry.task_id, entry.actual_end or datetime.max))
            for entry in day.entries:
                entry.actual_hours = round(entry.actual_hours, 2)
    return grouped


def _person_items(db, grouped) -> list[MonthlyPersonHoursOut]:
    names = load_operator_names(db, {operator_id for operator_id in grouped if operator_id is not None})
    result = []
    for operator_id, projects in grouped.items():
        if operator_id is not None and operator_id not in names:
            raise DomainConflictError("执行记录对应的人员不存在，请联系系统管理员修复")
        project_items = sorted(projects.values(), key=lambda item: (item.project_kind == "detection", item.project_code or ""))
        for project in project_items:
            project.actual_hours = round(project.actual_hours, 2)
        result.append(MonthlyPersonHoursOut(
            operator_id=operator_id, operator_name=names[operator_id] if operator_id is not None else "未分配",
            actual_hours=round(sum(project.actual_hours for project in project_items), 2), projects=project_items,
        ))
    return sorted(result, key=lambda item: (item.operator_id is None, item.operator_name, item.operator_id or 0))


def export_monthly_person_hours_report(report: MonthlyPersonHoursReportOut) -> BytesIO:
    workbook = Workbook()
    summary = workbook.active
    summary.title = "人员汇总"
    summary.append(["统计月份", "人员", "实际工时(h)"])
    details = workbook.create_sheet("人员项目工时")
    details.append(["统计月份", "人员", "项目编号", "项目名称", "实际工时(h)"])
    for person in report.items:
        summary.append([report.month, person.operator_name, person.actual_hours])
        for project in person.projects:
            details.append([report.month, person.operator_name, project.project_code, project.project_name, project.actual_hours])
    summary.append([report.month, "合计", report.actual_hours])
    details.append([report.month, "合计", None, None, report.actual_hours])
    _format_sheet(summary, [16, 20, 20], hours_columns=(3,))
    _format_sheet(details, [16, 20, 20, 36, 20], hours_columns=(5,))
    _append_daily_hours_sheet(workbook, report)
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    logger.info("月度人员工时报表导出完成: month=%s", report.month)
    return output


def _append_daily_hours_sheet(workbook: Workbook, report: MonthlyPersonHoursReportOut) -> None:
    sheet = workbook.create_sheet("每日工时明细")
    sheet.append([
        "统计月份", "日期", "人员", "项目编号", "项目名称", "任务",
        "实际开始时间", "实际结束时间", "实际工时(h)", "当日合计(h)",
    ])
    for person in report.items:
        for project in person.projects:
            for day in project.days:
                for index, entry in enumerate(day.entries):
                    sheet.append([
                        report.month, day.date, person.operator_name, project.project_code,
                        project.project_name, entry.task_name, entry.actual_start, entry.actual_end,
                        entry.actual_hours, day.actual_hours if index == 0 else None,
                    ])
    sheet.append([report.month, None, "合计", None, None, None, None, None, report.actual_hours, None])
    _format_sheet(sheet, [16, 16, 20, 20, 36, 32, 24, 24, 20, 20], hours_columns=(9, 10))
    for row in sheet.iter_rows(min_row=2, max_row=sheet.max_row - 1):
        row[1].number_format = "yyyy-mm-dd"
        row[6].number_format = "yyyy-mm-dd hh:mm"
        row[7].number_format = "yyyy-mm-dd hh:mm"


def _format_sheet(sheet, widths: list[int], *, hours_columns: tuple[int, ...]) -> None:
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{sheet.cell(sheet.max_row - 1, sheet.max_column).coordinate}"
    inner = Side(style="thin", color="CBD5E1")
    outer = Side(style="thin", color="64748B")
    for row in sheet.iter_rows():
        line_count = max(_cell_line_count(cell.value, width) for cell, width in zip(row, widths))
        sheet.row_dimensions[row[0].row].height = max(26, line_count * 16 + 6)
        for cell in row:
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = Border(
                left=outer if cell.column == 1 else inner,
                right=outer if cell.column == sheet.max_column else inner,
                top=outer if cell.row in {1, sheet.max_row} else inner,
                bottom=outer if cell.row in {1, sheet.max_row} else inner,
            )
            cell.font = Font(name="Calibri", size=11, color="1E293B")
    sheet.row_dimensions[1].height = 32
    for cell, width in zip(sheet[1], widths):
        cell.font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="24486C")
        sheet.column_dimensions[cell.column_letter].width = width
    for row in sheet.iter_rows(min_row=2):
        for column in hours_columns:
            row[column - 1].number_format = "0.00"
    for cell in sheet[sheet.max_row]:
        cell.font = Font(name="Calibri", size=11, bold=True, color="1E293B")
        cell.fill = PatternFill("solid", fgColor="E2E8F0")


def _cell_line_count(value, column_width: int) -> int:
    count = 0
    for line in str(value if value is not None else "").split("\n"):
        text_width = sum(2 if east_asian_width(character) in {"W", "F"} else 1 for character in line)
        count += max(1, ceil(text_width / (column_width - 2)))
    return count
