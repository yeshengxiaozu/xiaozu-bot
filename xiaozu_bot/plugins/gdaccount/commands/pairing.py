"""Deliver the second C2C reply only for the original unexpired request."""

import asyncio
import time
from dataclasses import dataclass
from weakref import WeakValueDictionary

from xiaozu_bot.utils.adapter_compat import send_with_keyboard

from ..services import remote


@dataclass(eq=False, repr=False)
class Pending:
    pairing: str
    expires: float
    reviewed: bool = False
    task: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None


POLL_SECONDS = 2
pending: dict[str, Pending] = {}
switch_tasks: dict[str, asyncio.Task] = {}


async def select_when_linked(key, item):
    try:
        while time.monotonic() < item.expires:
            await asyncio.sleep(POLL_SECONDS)
            result = await asyncio.to_thread(
                remote.run, key, remote.select_claimed, item.pairing
            )
            if isinstance(result, bool):
                return
            if result is not None:
                await asyncio.sleep(3)
    finally:
        if switch_tasks.get(key) is asyncio.current_task():
            del switch_tasks[key]


_locks = WeakValueDictionary()


def lock(key):
    return _locks.setdefault(key, asyncio.Lock())


def current(key, item):
    return (
        item is not None
        and pending.get(key) is item
        and time.monotonic() < item.expires
    )


def close(key, item):
    if item is None or pending.get(key) is not item:
        return
    del pending[key]
    if item.timer:
        item.timer.cancel()
    if item.task and item.task is not asyncio.current_task():
        item.task.cancel()


async def show(key, item, bot, event, prompt):
    if not current(key, item):
        return
    # Preserve the original QQ event so the adapter increments its reply sequence.
    await send_with_keyboard(bot, event, prompt)
    if current(key, item):
        item.reviewed = (
            await asyncio.to_thread(remote.run, key, remote.mark_reviewed, item.pairing)
            is True
        )


async def watch(key, item, bot, event):
    try:
        while current(key, item) and not item.reviewed:
            await asyncio.sleep(POLL_SECONDS)
            if not current(key, item) or item.reviewed:
                return
            try:
                prompt = await asyncio.to_thread(remote.preview, key, item.pairing)
            except remote.Missing:
                close(key, item)
                return
            if prompt:
                async with lock(key):
                    if current(key, item) and not item.reviewed:
                        await show(key, item, bot, event, prompt)
                return
    except Exception:
        # Delivery may have succeeded despite a timeout. Manual preview remains available.
        return
    finally:
        if item.task is asyncio.current_task():
            item.task = None


async def handle(key, bot, event, arg, expected=None):
    async with lock(key):
        item = pending.get(key)
        if expected is not None and (item is not expected or not current(key, item)):
            return None
        if not arg:
            previous = switch_tasks.pop(key, None)
            if previous:
                previous.cancel()
            close(key, item)
            result = await asyncio.to_thread(remote.run, key, remote.start_pair)
            if isinstance(result, str):
                return result
            message, pairing, expires = result
            await send_with_keyboard(bot, event, message)
            item = pending[key] = Pending(pairing, expires)
            item.timer = asyncio.get_running_loop().call_later(
                max(0, expires - time.monotonic()), close, key, item
            )
            item.task = asyncio.create_task(watch(key, item, bot, event))
            return None
        if not current(key, item):
            return "请先用 *gdlink 领取新码。"
        if arg == "查看":
            try:
                prompt = await asyncio.to_thread(remote.preview, key, item.pairing)
            except remote.Missing:
                close(key, item)
                return "配对已失效，请重新发 *gdlink。"
            except Exception:
                return remote.UNAVAILABLE
            if not prompt:
                return "请先在游戏内填码，稍后会收到确认提示。"
            await show(key, item, bot, event, prompt)
            return None
        if arg == "确认" and not item.reviewed:
            return "请先核对私聊提示里的用户名和平台。未收到可发 *gdlink 查看。"
        result = await asyncio.to_thread(
            remote.run, key, remote.decide_pair, item.pairing, arg
        )
        if isinstance(result, str):
            return result
        text, finished = result
        if finished:
            close(key, item)
            if arg == "确认":
                switch_tasks[key] = asyncio.create_task(select_when_linked(key, item))
                # Reply to the decision itself, not to the original code request.
                await send_with_keyboard(bot, event, text)
                return None
        return text
