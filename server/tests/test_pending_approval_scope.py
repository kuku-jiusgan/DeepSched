"""同项目多分支的预测准入、依赖传播与独立失败。"""

from datetime import timedelta

import pytest

from app.models import Task, TaskDependency, TimeSlot
from app.services.approval_gate_errors import ApprovalGateInvalidError
from app.services.pending_approval_forecast_errors import PartialForecastError
from app.services.pending_approval_forecast_service import _forecast_tasks, pending_approval_segments
from app.services.pending_approval_preview_service import forecast_components
import test_pending_approval_forecast as forecast_fixtures


@pytest.fixture
def branches():
    fixture = forecast_fixtures.PendingApprovalBranchBoundTest()
    fixture.setUp()
    yield fixture
    fixture.tearDown()


def predecessor(branches, verify):
    gate = branches.db.get(Task, verify.predecessor_ids[0])
    return branches.db.get(Task, gate.predecessor_ids[0])


def remove_slots(branches, task):
    for slot in branches.db.query(TimeSlot).filter_by(task_id=task.id).all():
        branches.db.delete(slot)
    branches.db.flush()


def add_report(branches, verify):
    report = Task(project_id=verify.project_id, parent_id=verify.parent_id,
                  name="报告撰写", task_type="report", status="waiting_external",
                  requires_human=True, assignee_id=verify.assignee_id, est_duration_hours=1)
    branches.db.add(report)
    branches.db.flush()
    branches.db.add(TaskDependency(task_id=report.id, predecessor_id=verify.id))
    branches.db.flush()
    return report


def test_unplanned_branch_does_not_use_other_branch_schedule(branches):
    ready = branches._branch("已排程计划", 1, 0)
    unplanned = branches._branch("未排程计划", 1, 0)
    report = add_report(branches, unplanned)
    remove_slots(branches, predecessor(branches, unplanned))

    segments = pending_approval_segments(branches.db)

    assert {segment["task_id"] for segment in segments} == {ready.id}
    tasks, _ = _forecast_tasks(branches.db)
    assert {task.id for task in tasks}.isdisjoint({unplanned.id, report.id})


def test_snapshot_subset_keeps_eligible_forecast_predecessors(branches):
    verify = branches._branch("已排程计划", 1, 0)
    report = add_report(branches, verify)

    tasks, _ = _forecast_tasks(branches.db, {report.id})

    assert [task.id for task in tasks] == [report.id]
    remove_slots(branches, predecessor(branches, verify))
    assert _forecast_tasks(branches.db, {report.id})[0] == []


def test_unready_branch_propagates_through_another_gate(branches):
    upstream = branches._branch("未排程计划", 1, 0)
    downstream = branches._branch("依赖计划", 2, 0, branches.other_instrument)
    remove_slots(branches, predecessor(branches, upstream))
    gate = branches.db.get(Task, downstream.predecessor_ids[0])
    branches.db.add(TaskDependency(task_id=gate.id, predecessor_id=upstream.id))
    branches.db.flush()

    assert _forecast_tasks(branches.db)[0] == []


def test_forecast_predecessors_across_gates_stay_in_one_component(branches):
    upstream = branches._branch("上游计划", 1, 0)
    downstream = branches._branch("下游计划", 2, 0, branches.other_instrument)
    gate = branches.db.get(Task, downstream.predecessor_ids[0])
    branches.db.add(TaskDependency(task_id=gate.id, predecessor_id=upstream.id))
    branches.db.flush()

    tasks, dependencies = _forecast_tasks(branches.db)

    assert upstream.id in dependencies[downstream.id]
    assert len(list(forecast_components(branches.db, tasks, dependencies))) == 1
    segments = pending_approval_segments(branches.db)
    upstream_end = max(item['plan_end'] for item in segments if item['task_id'] == upstream.id)
    downstream_start = min(item['plan_start'] for item in segments if item['task_id'] == downstream.id)
    assert downstream_start >= upstream_end


def test_parent_dependency_checks_every_leaf_predecessor(branches):
    verify = branches._branch("依赖汇总任务", 1, 0)
    group = Task(project_id=verify.project_id, name="前置汇总", task_type="group")
    branches.db.add(group)
    branches.db.flush()
    leaf = Task(project_id=verify.project_id, parent_id=group.id, name="未排程叶子",
                task_type="work", status="pending", est_duration_hours=1)
    branches.db.add(leaf)
    branches.db.add(TaskDependency(task_id=verify.id, predecessor_id=group.id))
    branches.db.flush()

    assert _forecast_tasks(branches.db)[0] == []


def test_completed_predecessor_with_actual_end_is_eligible(branches):
    verify = branches._branch("已完成前置计划", 1, 0)
    task = predecessor(branches, verify)
    task.status = "completed"
    slot = branches.db.query(TimeSlot).filter_by(task_id=task.id).one()
    slot.status = "completed"
    slot.actual_start, slot.actual_end = slot.plan_start, slot.plan_end
    branches.db.flush()

    assert {item['task_id'] for item in pending_approval_segments(branches.db)} == {verify.id}


def test_superseded_schedule_does_not_make_branch_ready(branches):
    verify = branches._branch("未排程计划", 1, 0)
    task = predecessor(branches, verify)
    slot = branches.db.query(TimeSlot).filter_by(task_id=task.id).one()
    slot.lifecycle_status = "superseded"
    slot.status = "cancelled"
    branches.db.flush()

    assert _forecast_tasks(branches.db)[0] == []


def test_formal_schedule_makes_branch_eligible_again(branches):
    verify = branches._branch("新增计划", 1, 0)
    task = predecessor(branches, verify)
    remove_slots(branches, task)
    assert _forecast_tasks(branches.db)[0] == []
    branches.db.add(TimeSlot(task_id=task.id, instrument_id=branches.instrument.id,
                             plan_start=branches.monday + timedelta(hours=9),
                             plan_end=branches.monday + timedelta(hours=13),
                             lifecycle_status="active", status="scheduled", tier="confirmed"))
    branches.db.flush()

    assert [task.id for task in _forecast_tasks(branches.db)[0]] == [verify.id]


@pytest.mark.parametrize("with_slot", [True, False])
def test_completed_predecessor_without_actual_end_reports_context(branches, with_slot):
    verify = branches._branch("异常计划", 1, 0)
    task = predecessor(branches, verify)
    task.status = "completed"
    if not with_slot:
        remove_slots(branches, task)
    branches.db.flush()

    with pytest.raises(ApprovalGateInvalidError, match="MULTI / 异常计划 / 方法开发：已完成但缺少有效实际结束时间"):
        pending_approval_segments(branches.db)


def test_scheduled_predecessor_without_slots_is_an_error(branches):
    verify = branches._branch("异常计划", 1, 0)
    task = predecessor(branches, verify)
    task.status = "scheduled"
    remove_slots(branches, task)

    with pytest.raises(ApprovalGateInvalidError, match="异常计划 / 方法开发：缺少有效正式排程结束时间"):
        pending_approval_segments(branches.db)


def test_independent_group_survives_invalid_predecessor(branches):
    broken = branches._branch("异常计划", 1, 0)
    task = predecessor(branches, broken)
    task.status = "completed"
    ready = branches._branch("正常计划", 2, 0, branches.other_instrument)
    branches.db.flush()

    with pytest.raises(PartialForecastError, match="异常计划 / 方法开发") as failure:
        pending_approval_segments(branches.db)

    assert {segment["task_id"] for segment in failure.value.segments} == {ready.id}


def test_shared_resource_group_does_not_publish_only_some_tasks(branches):
    broken = branches._branch("异常计划", 1, 0)
    predecessor(branches, broken).status = "completed"
    branches._branch("同资源计划", 1, 0)
    branches.db.flush()

    with pytest.raises(ApprovalGateInvalidError) as failure:
        pending_approval_segments(branches.db)

    assert not isinstance(failure.value, PartialForecastError)
