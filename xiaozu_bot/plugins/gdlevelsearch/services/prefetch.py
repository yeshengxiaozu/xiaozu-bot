"""Speculative official lookup for a single local name candidate."""

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from threading import BoundedSemaphore

from ..api.gdapi import OFFICIAL_LEVELS, GDLevel, get_level_by_id
from .performance import measure

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="gd-preview")
_slots = BoundedSemaphore(2)
current: ContextVar[tuple[int, Future] | None] = ContextVar("gd_preview", default=None)


def start(level_id: int | None):
    if (
        level_id is None
        or level_id <= 0
        or level_id in OFFICIAL_LEVELS
        or not _slots.acquire(blocking=False)
    ):
        return None
    try:
        future = _pool.submit(get_level_by_id, level_id)
    except RuntimeError:
        _slots.release()
        return None
    # Cancellation of the waiter does not release a running worker's slot.
    future.add_done_callback(lambda _: _slots.release())
    return level_id, future


async def official(level_id: int) -> GDLevel | None:
    pending = current.get()
    if pending and pending[0] == level_id:
        try:
            level = await measure("prefetch_wait", asyncio.wrap_future(pending[1]))
        except Exception:
            level = None
        if level is not None and level.level_id == level_id:
            return level
    return None
