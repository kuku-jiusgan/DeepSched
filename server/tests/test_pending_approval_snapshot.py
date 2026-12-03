"""持久预测的读取、事务失效、租约恢复及过期发布保护。"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text, update
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import Project, Task, TaskDependency, TimeSlot, Instrument
from app.models.pending_approval_snapshot import PendingApprovalSnapshot as Snapshot
from app.models.pending_approval_snapshot import PendingApprovalChange as Change
from app.repositories.pending_approval_invalidation import INPUT_TABLES
from app.repositories.pending_approval_snapshot_repository import (
    claim_snapshot, initialize_snapshot_store, publish_snapshot, read_snapshot,
    release_snapshot, renew_snapshot_lease,
)
from app.services.approval_gate_errors import ApprovalGateInvalidError
from app.services.pending_approval_forecast_errors import PartialForecastError
from app.services.pending_approval_snapshot_service import get_pending_approval_snapshot
from app.services.pending_approval_snapshot_worker import (
    next_forecast_boundary, refresh_pending_approval_snapshot,
)


@pytest.fixture
def sessions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'forecast.db'}")
    Base.metadata.create_all(engine)
    initialize_snapshot_store(engine)
    factory = sessionmaker(bind=engine)
    yield factory
    engine.dispose()


def due(sessions):
    with sessions() as db:
        db.execute(update(Snapshot).values(dirty_at=datetime.now() - timedelta(seconds=5)))
        db.execute(update(Change).values(changed_at=datetime.now() - timedelta(seconds=5)))
        db.commit()


def seed_result(sessions, segments=None):
    with sessions() as db:
        version = read_snapshot(db)["input_version"]
        db.execute(update(Snapshot).values(
            segments=segments or [], published_version=version,
            generated_at=datetime.now(), valid_until=datetime.now() + timedelta(minutes=20),
        ))
        db.commit()


def test_reads_never_compute_or_write_and_empty_success_is_ready(sessions):
    seed_result(sessions)
    with patch('app.services.pending_approval_snapshot_worker.pending_approval_segments') as solver:
        with sessions() as db:
            before = read_snapshot(db)
            for _ in range(20):
                result = get_pending_approval_snapshot(db)
                assert result.status == 'ready'
                assert result.segments == []
            assert read_snapshot(db) == before
        solver.assert_not_called()


def test_business_rollback_also_rolls_back_forecast_version(sessions):
    with sessions() as db:
        version = read_snapshot(db)['input_version']
        db.add(Project(code='ROLLBACK', name='回滚项目'))
        db.flush()
        assert read_snapshot(db)['input_version'] > version
        db.rollback()
        assert read_snapshot(db)['input_version'] == version
        db.add(Project(code='COMMIT', name='提交项目'))
        db.commit()
        assert read_snapshot(db)['input_version'] > version


@pytest.mark.parametrize('table', sorted(INPUT_TABLES))
def test_raw_and_bulk_business_writes_invalidate(sessions, table):
    with sessions() as db:
        version = read_snapshot(db)['input_version']
        # 零行写入也保守失效，验证所有输入表，无须制造无关业务数据。
        db.execute(text(f'UPDATE "{table}" SET id=id WHERE 1=0'))
        db.commit()
        assert read_snapshot(db)['input_version'] == version + 1


def test_auth_and_snapshot_writes_do_not_invalidate(sessions):
    with sessions() as db:
        version = read_snapshot(db)['input_version']
        db.execute(text('DELETE FROM auth_session WHERE 1=0'))
        db.execute(update(Snapshot).values(error='错误'))
        db.commit()
        assert read_snapshot(db)['input_version'] == version


def test_debounce_lease_exclusion_and_crash_recovery(sessions):
    with sessions() as db:
        assert claim_snapshot(db, 'first', datetime.now()) is None
    due(sessions)
    with sessions() as db:
        now = datetime.now()
        assert claim_snapshot(db, 'first', now)
        assert claim_snapshot(db, 'second', now) is None
        assert renew_snapshot_lease(db, 'first', now)
        assert not renew_snapshot_lease(db, 'second', now)
        assert claim_snapshot(db, 'second', now + timedelta(seconds=100))
        assert not publish_snapshot(db, 'first', 1, [], now, now + timedelta(hours=1))


def test_changed_input_rejects_old_publication(sessions):
    due(sessions)
    with sessions() as db:
        state = claim_snapshot(db, 'first', datetime.now())
    with sessions() as db:
        db.add(Project(code='CHANGED', name='计算期间修改'))
        db.commit()
    with sessions() as db:
        assert not publish_snapshot(db, 'first', state['input_version'], [],
                                    datetime.now(), datetime.now() + timedelta(hours=1))
        state = read_snapshot(db)
        assert state['published_version'] is None
        assert state['run_token'] is None


def test_success_persists_across_sessions_and_does_not_recompute(sessions):
    due(sessions)
    with patch('app.services.pending_approval_snapshot_worker.pending_approval_segments', return_value=[]) as solve:
        assert refresh_pending_approval_snapshot(sessions)
        assert not refresh_pending_approval_snapshot(sessions)
        solve.assert_called_once()
    with sessions() as db:
        assert get_pending_approval_snapshot(db).status == 'ready'


def test_failure_is_explicit_preserves_result_and_retries_later(sessions):
    seed_result(sessions)
    with sessions() as db:
        db.execute(update(Snapshot).values(input_version=Snapshot.input_version + 1))
        db.commit()
    due(sessions)
    with patch('app.services.pending_approval_snapshot_worker.pending_approval_segments',
               side_effect=ApprovalGateInvalidError('待签批预测超时，尚未找到可行排程')):
        assert not refresh_pending_approval_snapshot(sessions)
    with sessions() as db:
        result = get_pending_approval_snapshot(db)
        assert result.status == 'error'
        assert result.generated_at is not None
        assert '超时' in result.error
        assert claim_snapshot(db, 'retry', datetime.now()) is None
        assert claim_snapshot(db, 'retry', datetime.now() + timedelta(seconds=61))


def test_error_for_old_input_does_not_poison_new_version(sessions):
    due(sessions)
    with sessions() as db:
        state = claim_snapshot(db, 'first', datetime.now())
        db.add(Project(code='NEW', name='新版本'))
        db.commit()
        release_snapshot(db, 'first', error='旧错误', version=state['input_version'])
        result = read_snapshot(db)
        assert result['error'] is None
        assert result['run_token'] is None
        assert result['retry_after'] is None


def test_expired_result_is_due_without_any_business_changes(sessions):
    seed_result(sessions)
    due(sessions)
    with sessions() as db:
        db.execute(update(Snapshot).values(valid_until=datetime.now() - timedelta(seconds=1)))
        db.commit()
        assert get_pending_approval_snapshot(db).status == 'pending'
        assert claim_snapshot(db, 'clock', datetime.now())


def test_clock_boundary_includes_midnight():
    assert next_forecast_boundary(datetime(2026, 10, 22, 23, 50)) == datetime(2026, 10, 23)
    assert next_forecast_boundary(datetime(2026, 10, 22, 12, 30)) == datetime(2026, 10, 22, 13)


def test_retry_is_not_misclassified_as_approval_submission():
    from app.api.access import _operation_permission

    assert _operation_permission('POST', '/api/v1/approval-gates/pending-forecast/refresh') is None
    assert _operation_permission('POST', '/api/v1/approval-gates/1/submit') == ('/tasks/workspace', 'submit')
    assert _operation_permission('POST', '/api/v1/approval-gates/1/approve') == ('/tasks/workspace', 'approve')


def test_formally_scheduled_or_approved_tasks_are_excluded_immediately(sessions):
    with sessions() as db:
        project = Project(code='PENDING', name='待签批项目')
        instrument = Instrument(code='INST', name='测试仪器')
        db.add_all([project, instrument])
        db.flush()
        develop = Task(project_id=project.id, name='方法开发', task_type='dev', est_duration_hours=1)
        gate = Task(project_id=project.id, name='方案签批', task_type='gate',
                    is_external_gate=True, gate_status='waiting_approval')
        verify = Task(project_id=project.id, name='方法验证', task_type='verify', est_duration_hours=1)
        db.add_all([develop, gate, verify])
        db.flush()
        db.add(TaskDependency(task_id=verify.id, predecessor_id=gate.id))
        now = datetime.now()
        db.add(TimeSlot(task_id=develop.id, instrument_id=instrument.id, schedule_run_id='existing',
                        plan_start=now, plan_end=now + timedelta(hours=1), lifecycle_status='active', tier='confirmed'))
        db.commit()
        segment = dict(instrument_id=instrument.id, project_id=project.id, project_code=project.code,
                       project_name=project.name, task_id=verify.id, task_name=verify.name,
                       hours=1, segment_index=0, plan_start=now.isoformat(),
                       plan_end=(now + timedelta(hours=1)).isoformat())
        seed_result(sessions, [segment])
        db.expire_all()
        gate.gate_status = 'approved'
        db.commit()
        assert get_pending_approval_snapshot(db).segments == []


@pytest.mark.parametrize('depth', [0, 1, 2])
@pytest.mark.parametrize('is_current', [True, False])
def test_saved_forecast_reads_top_level_name_without_recomputing(sessions, depth, is_current):
    with sessions() as db:
        project = Project(code='NAME', name='名称测试项目')
        instrument = Instrument(code='NAME-INST', name='测试仪器')
        db.add_all([project, instrument])
        db.flush()
        parent = None
        for index in range(depth):
            parent = Task(project_id=project.id, name='GCMS' if index == 0 else '验证阶段',
                          task_type='group', parent=parent)
            db.add(parent)
        develop = Task(project_id=project.id, name='方法开发', task_type='dev')
        gate = Task(project_id=project.id, name='方案签批', task_type='gate',
                    is_external_gate=True, gate_status='waiting_approval')
        verify = Task(project_id=project.id, name='方法验证', task_type='verify',
                      parent=parent, est_duration_hours=1)
        db.add_all([develop, gate, verify])
        db.flush()
        now = datetime.now()
        db.add_all([
            TaskDependency(task_id=verify.id, predecessor_id=gate.id),
            TimeSlot(task_id=develop.id, instrument_id=instrument.id,
                     plan_start=now, plan_end=now + timedelta(hours=1),
                     status='scheduled', lifecycle_status='active', tier='confirmed'),
        ])
        db.commit()
        segment = dict(instrument_id=instrument.id, project_id=project.id, project_code=project.code,
                       project_name=project.name, task_id=verify.id, task_name=verify.name,
                       hours=1, segment_index=0, plan_start=now.isoformat(),
                       plan_end=(now + timedelta(hours=1)).isoformat())
        seed_result(sessions, [segment])
        if not is_current:
            db.execute(update(Snapshot).values(valid_until=now - timedelta(seconds=1)))
            db.commit()
        db.expire_all()
        before = read_snapshot(db)
        with patch('app.services.pending_approval_snapshot_worker.pending_approval_segments') as solver:
            result = get_pending_approval_snapshot(db)
            solver.assert_not_called()

        assert len(result.segments) == 1
        assert result.segments[0].task_name == '方法验证'
        assert result.segments[0].top_level_task_name == ('GCMS' if depth else None)
        assert result.status == ('ready' if is_current else 'pending')
        assert read_snapshot(db) == before


def partial_segment(sessions):
    with sessions() as db:
        project = Project(code='PARTIAL', name='独立预测项目')
        instrument = Instrument(code='PARTIAL', name='独立仪器')
        gate = Task(project=project, name='签批', task_type='gate',
                    is_external_gate=True, gate_status='waiting_approval')
        task = Task(project=project, name='方法验证', task_type='verify',
                    requires_instrument=True, est_duration_hours=1)
        db.add_all([instrument, gate, task])
        db.flush()
        db.add(TaskDependency(task_id=task.id, predecessor_id=gate.id))
        db.commit()
        now = datetime.now()
        return dict(instrument_id=instrument.id, project_id=project.id, project_code=project.code,
                    project_name=project.name, task_id=task.id, task_name=task.name,
                    hours=1, segment_index=0, plan_start=now.isoformat(),
                    plan_end=(now + timedelta(hours=1)).isoformat())


def test_partial_publication_replaces_old_segments_and_remains_error(sessions):
    segment = partial_segment(sessions)
    seed_result(sessions, [dict(segment, task_id=-1)])
    due(sessions)
    error = '异常项目 / 标准计划 / 方案撰写：已完成但缺少有效实际结束时间'
    with patch('app.services.pending_approval_snapshot_worker.pending_approval_segments',
               side_effect=PartialForecastError(error, [segment])), \
         patch('app.services.pending_approval_snapshot_worker.next_forecast_boundary',
               return_value=datetime.now() + timedelta(minutes=20)):
        assert refresh_pending_approval_snapshot(sessions)
    with sessions() as db:
        state = read_snapshot(db)
        result = get_pending_approval_snapshot(db)
        assert result.status == 'error'
        assert result.error == error
        assert result.result_version == result.input_version
        assert [item.task_id for item in result.segments] == [segment['task_id']]
        assert claim_snapshot(db, 'early', datetime.now()) is None
        assert state['retry_after'] < state['valid_until']
        assert claim_snapshot(db, 'retry', datetime.now() + timedelta(seconds=61))
        assert get_pending_approval_snapshot(db).status == 'running'
        # 重试进程退出后，即使部分结果尚未过期，租约到期也必须可重新领取。
        assert claim_snapshot(db, 'recovered', datetime.now() + timedelta(seconds=152))
        now = datetime.now()
        assert publish_snapshot(db, 'recovered', state['input_version'], [segment],
                                now, now + timedelta(minutes=20))
        assert get_pending_approval_snapshot(db).status == 'ready'
        assert read_snapshot(db)['retry_after'] is None
        assert claim_snapshot(db, 'redundant', now + timedelta(seconds=153)) is None


def test_new_input_rejects_partial_publication(sessions):
    due(sessions)
    with sessions() as db:
        state = claim_snapshot(db, 'partial', datetime.now())
        db.add(Project(code='NEW-PARTIAL', name='计算期间修改'))
        db.commit()
        assert not publish_snapshot(db, 'partial', state['input_version'], [], datetime.now(),
                                    datetime.now() + timedelta(hours=1), error='旧分组错误')
        result = read_snapshot(db)
        assert result['published_version'] is None
        assert result['error'] is None
