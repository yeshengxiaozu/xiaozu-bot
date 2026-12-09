"""Helpers for running blocking work from async handlers."""

import asyncio
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


async def await_thread_completion(func: Callable[[], T]) -> T:
    """Run ``func`` in a thread and return its result.

    Unlike a bare ``asyncio.to_thread``, a cancelled caller waits for the
    thread before the cancellation propagates. Callers that hold a lock across
    this call (pagination, session state) would otherwise release it while the
    worker is still mutating the same object, which is how two "next page"
    presses end up on different pages.
    """
    task = asyncio.create_task(asyncio.to_thread(func))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        # The worker's own error is not what the caller asked about: the caller
        # was cancelled, so CancelledError is re-raised below.
        except Exception:  # noqa: S110
            pass
        raise
