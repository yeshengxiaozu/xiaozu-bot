"""Helpers for synchronous work used by asynchronous handlers."""

import asyncio
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


async def await_thread_completion(func: Callable[[], T]) -> T:
    """Keep caller-owned locks until a cancelled thread actually finishes."""
    task = asyncio.create_task(asyncio.to_thread(func))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            pass
        raise
