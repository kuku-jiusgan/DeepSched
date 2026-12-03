import unittest
from datetime import datetime
from types import SimpleNamespace

from app.api.schedules import _slot_execution_status
from app.domain.slot_actual_window import slot_actual_window


def task(status: str, segments=(), time_slots=()):
    return SimpleNamespace(
        status=status,
        execution_segments=list(segments),
        time_slots=list(time_slots),
    )


def slot(status: str, actual_start=None, actual_end=None):
    return SimpleNamespace(
        status=status,
        actual_start=actual_start,
        actual_end=actual_end,
        is_night_run=False,
    )


class SlotExecutionStatusTest(unittest.TestCase):
    """时间槽的显示状态跟着任务当前状态走，历史段不按各自结果单独显示。

    任务被按天切成多段时，已经跑完的段并不显示"已完成"，而是跟着任务显示运行中；
    被暂停打断的段同理。口径统一在任务上，不要只把其中一类历史段单独冻住。
    """

    def test_every_segment_of_a_running_task_shows_running(self):
        finished = slot("completed", actual_start=datetime(2026, 8, 31, 9, 0),
                        actual_end=datetime(2026, 8, 31, 20, 0))
        interrupted = slot("paused", actual_start=datetime(2026, 9, 1, 8, 30),
                           actual_end=datetime(2026, 9, 1, 10, 3))

        self.assertEqual("running", _slot_execution_status(finished, task("running")))
        self.assertEqual("running", _slot_execution_status(interrupted, task("running")))

    def test_segments_follow_a_paused_task(self):
        finished = slot("completed", actual_start=datetime(2026, 9, 1, 10, 30),
                        actual_end=datetime(2026, 9, 1, 20, 0))

        self.assertEqual("paused", _slot_execution_status(finished, task("paused")))

    def test_running_and_scheduled_slots_keep_their_own_state(self):
        running = slot("running", actual_start=datetime(2026, 9, 1, 8, 30))
        self.assertEqual("running", _slot_execution_status(running, task("paused")))
        self.assertEqual("scheduled", _slot_execution_status(slot("scheduled"), task("paused")))

    def test_paused_slot_keeps_pause_state_when_replan_reset_task_to_pending(self):
        paused = slot("paused", actual_start=datetime(2026, 9, 1, 8, 30),
                      actual_end=datetime(2026, 9, 1, 10, 0))
        self.assertEqual("paused", _slot_execution_status(paused, task("pending")))

    def test_running_task_open_segment_starts_due_continuation_at_plan_start(self):
        open_segment = SimpleNamespace(
            slot_id=34306,
            started_at=datetime(2026, 10, 21, 15, 33, 16),
            ended_at=None,
        )
        continuation = SimpleNamespace(
            id=34307,
            status="scheduled",
            lifecycle_status="active",
            plan_start=datetime(2026, 10, 22, 8, 30),
            plan_end=datetime(2026, 10, 22, 20, 0),
            actual_start=None,
            actual_end=None,
        )

        actual_start, actual_end = slot_actual_window(
            task("running", [open_segment]),
            continuation,
            datetime(2026, 10, 22, 9, 0),
        )

        self.assertEqual(datetime(2026, 10, 22, 8, 30), actual_start)
        self.assertIsNone(actual_end)

    def test_last_past_running_continuation_stays_open(self):
        open_segment = SimpleNamespace(
            slot_id=34306,
            started_at=datetime(2026, 10, 21, 15, 33, 16),
            ended_at=None,
        )
        continuation = SimpleNamespace(
            id=34307,
            status="scheduled",
            lifecycle_status="active",
            plan_start=datetime(2026, 10, 22, 8, 30),
            plan_end=datetime(2026, 10, 22, 20, 0),
            actual_start=None,
            actual_end=None,
        )

        actual_start, actual_end = slot_actual_window(
            task("running", [open_segment]),
            continuation,
            datetime(2026, 10, 23, 8, 30),
        )

        self.assertEqual(datetime(2026, 10, 22, 8, 30), actual_start)
        self.assertIsNone(actual_end)

    def test_past_running_continuation_ends_when_a_later_active_slot_exists(self):
        open_segment = SimpleNamespace(
            slot_id=34306,
            started_at=datetime(2026, 10, 21, 15, 33, 16),
            ended_at=None,
        )
        continuation = SimpleNamespace(
            id=34307,
            status="scheduled",
            lifecycle_status="active",
            plan_start=datetime(2026, 10, 22, 8, 30),
            plan_end=datetime(2026, 10, 22, 15, 0),
            actual_start=None,
            actual_end=None,
        )
        later = SimpleNamespace(
            id=34308,
            lifecycle_status="active",
            plan_start=datetime(2026, 10, 23, 8, 30),
            plan_end=datetime(2026, 10, 23, 12, 0),
        )

        actual_start, actual_end = slot_actual_window(
            task("running", [open_segment], [continuation, later]),
            continuation,
            datetime(2026, 10, 23, 8, 30),
        )

        self.assertEqual(datetime(2026, 10, 22, 8, 30), actual_start)
        self.assertEqual(datetime(2026, 10, 22, 15, 0), actual_end)

    def test_future_continuation_or_paused_task_stays_without_inferred_actual(self):
        open_segment = SimpleNamespace(
            slot_id=34306,
            started_at=datetime(2026, 10, 21, 15, 33, 16),
            ended_at=None,
        )
        continuation = SimpleNamespace(
            id=34307,
            status="scheduled",
            lifecycle_status="active",
            plan_start=datetime(2026, 10, 22, 8, 30),
            plan_end=datetime(2026, 10, 22, 20, 0),
            actual_start=None,
            actual_end=None,
        )

        future_window = slot_actual_window(
            task("running", [open_segment]),
            continuation,
            datetime(2026, 10, 22, 8, 0),
        )
        paused_window = slot_actual_window(
            task("paused", [open_segment]),
            continuation,
            datetime(2026, 10, 22, 9, 0),
        )

        self.assertEqual((None, None), future_window)
        self.assertEqual((None, None), paused_window)


if __name__ == "__main__":
    unittest.main()
