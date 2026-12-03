"""预测空闲利用、签批边界和只读保证。"""

from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import event

import test_pending_approval_forecast as fixtures
from app.models import Instrument, Task, TimeSlot
from app.services.pending_approval_forecast_service import pending_approval_segments
from app.services.pending_approval_preview_service import forecast_components
from app.services.approval_gate_errors import ApprovalGateInvalidError


class TestPendingApprovalCapacity(fixtures.PendingApprovalForecastTest):
    def _task(self, project, name):
        return self.db.query(Task).filter_by(project_id=project.id, name=name).one()

    def _forecast(self):
        with patch('app.services.pending_approval_forecast_service.datetime') as clock:
            clock.now.return_value = self.monday.replace(hour=8, minute=0)
            return pending_approval_segments(self.db)

    def _future_reservation(self, instrument_id=None, assignee_id=2):
        project = self._build('FUTURE', with_slot=True, assignee_id=assignee_id)
        self._task(project, '方案签批').gate_status = 'approved'
        self._task(project, '方法验证').status = 'completed'
        slot = self.db.query(TimeSlot).filter_by(task_id=self._task(project, '方法开发').id).one()
        slot.plan_start += timedelta(days=7)
        slot.plan_end += timedelta(days=7)
        if instrument_id is not None:
            slot.instrument_id = instrument_id
        self.db.flush()
        return slot

    def test_forecast_starts_after_future_formal_reservation(self):
        self._build('GAP', with_slot=True)
        reservation = self._future_reservation()
        segments = self._forecast()
        self.assertTrue(segments)
        self.assertGreaterEqual(min(s['plan_start'] for s in segments), reservation.plan_end)

    def test_completed_slot_releases_actual_capacity(self):
        project = self._build('ACTUAL', with_slot=True)
        task = self._task(project, '方法开发')
        task.status = 'completed'
        slot = self.db.query(TimeSlot).filter_by(task_id=task.id).one()
        slot.status = 'completed'
        slot.actual_start = self.monday.replace(hour=8, minute=30)
        slot.actual_end = self.monday.replace(hour=10)
        slot.plan_end += timedelta(days=4)
        self.db.flush()
        segments = self._forecast()
        self.assertGreaterEqual(segments[0]['plan_start'], slot.actual_end)
        self.assertLess(segments[0]['plan_start'], slot.plan_end)

    def test_completed_zero_minute_slot_does_not_break_forecast(self):
        project = self._build('ZERO-MINUTE', with_slot=True)
        task = self._task(project, '方法开发')
        task.status = 'completed'
        slot = self.db.query(TimeSlot).filter_by(task_id=task.id).one()
        slot.status = 'completed'
        slot.actual_start = slot.actual_end = self.monday.replace(hour=8, minute=30)
        self.db.flush()

        self.assertTrue(self._forecast())

    def test_negative_actual_time_reports_specific_forecast_error(self):
        project = self._build('INVALID-TIME', with_slot=True)
        task = self._task(project, '方法开发')
        task.status = 'completed'
        slot = self.db.query(TimeSlot).filter_by(task_id=task.id).one()
        slot.status = 'completed'
        slot.actual_start = self.monday.replace(hour=9)
        slot.actual_end = self.monday.replace(hour=8, minute=30)
        self.db.flush()

        with self.assertRaisesRegex(ApprovalGateInvalidError, '资源占用结束时间早于开始时间'):
            self._forecast()

    def test_expected_approval_is_a_lower_bound(self):
        project = self._build('EXPECTED', with_slot=True)
        bound = self.monday.replace(hour=15) + timedelta(days=2)
        self._task(project, '方案签批').expected_approval_at = bound
        self.db.flush()
        self.assertGreaterEqual(self._forecast()[0]['plan_start'], bound)

    def test_human_occupancy_on_another_instrument_is_respected(self):
        self._build('HUMAN', with_slot=True)
        instrument = Instrument(code='OTHER', name='其他仪器', availability_status='available', status='idle')
        self.db.add(instrument)
        self.db.flush()
        busy = self._future_reservation(instrument.id, assignee_id=1)
        busy.plan_start = self.monday.replace(hour=12, minute=30)
        busy.plan_end = self.monday.replace(hour=20)
        self.db.flush()
        segments = self._forecast()
        self.assertGreaterEqual(segments[0]['plan_start'], busy.plan_end)

    def test_preview_performs_no_database_writes(self):
        self._build('READONLY', with_slot=True, with_report=True)
        self.db.commit()
        before = [(task.id, task.status) for task in self.db.query(Task).all()]
        count = self.db.query(TimeSlot).count()
        writes = []
        def record(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().split()[0].upper() in {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}:
                writes.append(statement)
        engine = self.db.get_bind()
        event.listen(engine, 'before_cursor_execute', record)
        try:
            self.assertTrue(self._forecast())
        finally:
            event.remove(engine, 'before_cursor_execute', record)
        self.assertEqual([], writes)
        self.assertEqual(count, self.db.query(TimeSlot).count())
        self.assertEqual(before, [(task.id, task.status) for task in self.db.query(Task).all()])
        self.assertFalse(self.db.new)
        self.assertFalse(self.db.dirty)

    def test_automatic_instrument_selection_shares_resource_component(self):
        first = self._build('EXPLICIT', with_slot=True)
        second = self._build('AUTOMATIC', with_slot=True, develop_hour=12)
        explicit = self._task(first, '方法验证')
        automatic = self._task(second, '方法验证')
        automatic.instrument_ids = None
        automatic.assignee_id = 2
        self.db.flush()
        components = list(forecast_components(self.db, [explicit, automatic], {}))
        self.assertEqual(1, len(components))

    def test_timeout_is_reported_without_heuristic_result(self):
        self._build('TIMEOUT', with_slot=True)
        with patch('app.services.scheduler.SchedulerService.generate', return_value={
            'status': 'error', 'solver_status': 'UNKNOWN', 'message': '未找到可行排程',
        }):
            with self.assertRaisesRegex(ApprovalGateInvalidError, '预测超时'):
                self._forecast()
