"""预测并发请求复用一次只读计算，且不占正式排程写入锁。"""

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.services.pending_approval_request_service import shared_forecast
from app.services.schedule_run_lock_service import SCHEDULE_RUN, ScheduleBusyError, schedule_run_lock
from app.services.scheduler import SchedulerService


def test_preview_runs_while_formal_schedule_holds_lock():
    scheduler = SchedulerService(None)
    with patch.object(scheduler, '_generate', return_value={'status': 'ok'}) as compute:
        with schedule_run_lock(SCHEDULE_RUN), ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(scheduler.generate, preview_only=True).result(timeout=5)
    assert result == {'status': 'ok'}
    compute.assert_called_once_with(preview_only=True)


def test_formal_schedule_still_rejects_concurrent_writes():
    scheduler = SchedulerService(None)
    with patch.object(scheduler, '_generate') as compute:
        with schedule_run_lock(SCHEDULE_RUN), ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(ScheduleBusyError):
                pool.submit(scheduler.generate).result(timeout=5)
    compute.assert_not_called()


@pytest.mark.parametrize('fails', [False, True])
def test_concurrent_forecasts_share_result_or_error_then_recompute(fails):
    engine = object()
    first_db = SimpleNamespace(get_bind=lambda: engine)
    second_db = SimpleNamespace(get_bind=lambda: engine)
    entered, release, waiting = Event(), Event(), Event()
    original_result = Future.result
    expected = [{'project_code': 'SHARED'}]

    def result(self, *args, **kwargs):
        waiting.set()
        return original_result(self, *args, **kwargs)

    def calculate():
        entered.set()
        assert release.wait(timeout=5)
        if fails:
            raise ValueError('预测失败')
        return expected

    compute = Mock(side_effect=calculate)
    redundant = Mock(side_effect=AssertionError('不应重复计算'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(shared_forecast, first_db, compute)
        assert entered.wait(timeout=5)
        try:
            with patch.object(Future, 'result', result):
                second = pool.submit(shared_forecast, second_db, redundant)
                assert waiting.wait(timeout=5)
        finally:
            release.set()
        for request in (first, second):
            if fails:
                with pytest.raises(ValueError, match='预测失败'):
                    request.result(timeout=5)
            else:
                assert request.result(timeout=5) == expected
    compute.assert_called_once()
    redundant.assert_not_called()
    fresh = Mock(return_value=[])
    assert shared_forecast(first_db, fresh) == []
    fresh.assert_called_once()


def test_different_databases_do_not_share_predictions():
    entered, release = Event(), Event()
    def calculate():
        entered.set()
        assert release.wait(timeout=5)
        return [{'project_code': 'FIRST'}]
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(shared_forecast, SimpleNamespace(get_bind=lambda: 'first'), calculate)
        assert entered.wait(timeout=5)
        try:
            assert shared_forecast(SimpleNamespace(get_bind=lambda: 'second'), lambda: []) == []
        finally:
            release.set()
        assert first.result(timeout=5) == [{'project_code': 'FIRST'}]
