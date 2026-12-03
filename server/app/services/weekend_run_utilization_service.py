from datetime import datetime

from app.domain.weekend_run import elapsed_run_range
from app.repositories.weekend_run_repository import utilization_weekend_runs


def elapsed_weekend_runs(db, window_start, window_end, *, now=None):
    current_time = now if now is not None else datetime.now()
    result = []
    for row in utilization_weekend_runs(db, window_start, min(window_end, current_time)):
        interval = elapsed_run_range(row.started_at, row.ended_at, window_start, window_end, current_time)
        if interval:
            result.append((row, interval))
    return result


def weekend_ranges_by_instrument(db, window_start, window_end):
    result = {}
    for row, interval in elapsed_weekend_runs(db, window_start, window_end):
        result.setdefault(row.instrument_id, []).append(interval)
    return result
