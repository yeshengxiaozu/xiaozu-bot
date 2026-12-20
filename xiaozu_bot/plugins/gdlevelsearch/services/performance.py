"""Request-local timings with bounded, infrequent aggregate logging."""

import time
from collections import defaultdict, deque
from contextvars import ContextVar
from functools import wraps
from math import ceil

from nonebot import logger

_current: ContextVar[dict[str, float] | None] = ContextVar("gd_timings", default=None)
_window: deque[dict[str, float]] = deque(maxlen=512)
_started = time.monotonic()


async def measure(key, work):
    start = time.perf_counter()
    try:
        return await work
    finally:
        record(key, time.perf_counter() - start)


def record(key: str, seconds: float) -> None:
    sample = _current.get()
    if sample is not None:
        sample[key] = sample.get(key, 0.0) + seconds


def _collect(sample):
    global _started
    _window.append(sample)
    now = time.monotonic()
    if len(_window) < 20 or now - _started < 3600:
        return
    columns = defaultdict(list)
    for row in _window:
        for key, duration in row.items():
            columns[key].append(round(duration * 1000))
    fields = []
    for key, values in sorted(columns.items()):
        values.sort()
        n = len(values)
        fields.append(f"{key}={n}/{values[(n-1)//2]}/{values[ceil(.95*n)-1]}/{values[-1]}")
    logger.info("[gdsearch.perf] n/p50/p95/max(ms) " + " ".join(fields))
    _window.clear()
    _started = now


def tracked(handler):
    @wraps(handler)
    async def wrapper(*args, **kwargs):
        sample = {}
        token = _current.set(sample)
        start = time.perf_counter()
        try:
            return await handler(*args, **kwargs)
        finally:
            _current.reset(token)
            key = "image" if "send" in sample else "other"
            sample[key] = time.perf_counter() - start
            _collect(sample)

    return wrapper
