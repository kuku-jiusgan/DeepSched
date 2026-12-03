"""合并同一数据库同时到达的预测请求，不缓存已完成的预测。"""

from concurrent.futures import Future
from threading import Lock
from typing import Callable


_lock = Lock()
_inflight: dict[object, Future] = {}


def shared_forecast(db, compute: Callable[[], list[dict]]) -> list[dict]:
    # 等待者只读取普通结果，不跨线程使用计算者的数据库会话。
    key = db.get_bind()
    with _lock:
        future = _inflight.get(key)
        leader = future is None
        if leader:
            future = Future()
            _inflight[key] = future
    if not leader:
        return future.result()
    try:
        result = compute()
        future.set_result(result)
        return result
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _lock:
            del _inflight[key]
