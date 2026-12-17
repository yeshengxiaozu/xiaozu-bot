"""多结果/翻页交互命令共用的会话槽位与序号解析。

search / fullsearch / ratings 都需要同一套并发与超时保护：
- 代际号（generation）：on_command 不阻塞后续事件，慢查询返回时不能覆盖新会话；
- 超时任务自检：旧超时任务醒来时只能清理自己仍是当前登记任务的那一代；
- 统一丢弃：主动取消或选中后同时清掉代际号、会话对象和超时任务。
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable, Coroutine
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Generic, TypeVar

if TYPE_CHECKING:
    from nonebot.internal.adapter import Bot, Event

T = TypeVar("T")

# 序号最多几位数。仅靠 isdigit() 会放过 "²"（int() 抛 ValueError）、全角数字
# "１"（int() 接受但并非用户输入）和超长数字串（触发 CPython 位数限制）。
MAX_CHOICE_DIGITS = 6


def parse_choice(text: str) -> int | None:
    """解析用户输入的纯 ASCII 序号，不合法时返回 None。"""
    if not (text.isascii() and text.isdigit() and len(text) <= MAX_CHOICE_DIGITS):
        return None
    return int(text)


class SessionStore(Generic[T]):
    """按 key 隔离的交互会话容器，封装代际号竞争保护与超时清理。"""

    def __init__(self) -> None:
        self.sessions: dict[str, T] = {}
        self.timeouts: dict[str, asyncio.Task] = {}
        self._generations: dict[str, int] = {}
        self._seq = itertools.count(1)

    def begin(self, key: str) -> int:
        """为 key 申请下一代际号并登记为最新。"""
        generation = next(self._seq)
        self._generations[key] = generation
        return generation

    def is_latest(self, key: str, generation: int) -> bool:
        """generation 是否仍是当前 key 最新的一次请求。"""
        return self._generations.get(key) == generation

    def drop(self, key: str) -> None:
        """立即作废并清理该 key 下的会话与超时任务。"""
        # 先清代际号再清会话：仍在途中的旧请求回来后不会把已结束的会话重新挂上，
        # 同时避免 _generations 按 key 无限增长。
        self._generations.pop(key, None)
        self.sessions.pop(key, None)
        task = self.timeouts.pop(key, None)
        if task:
            task.cancel()

    async def expire(
        self,
        bot: Bot,
        event: Event,
        key: str,
        timeout: float,
        message: str,
    ) -> None:
        """等待 timeout 秒后清理会话，仅当当前任务仍是槽位持有者时生效。"""
        await asyncio.sleep(timeout)
        if self.timeouts.get(key) is not asyncio.current_task():
            return
        self.sessions.pop(key, None)
        self.timeouts.pop(key, None)
        self._generations.pop(key, None)
        # 超时消息延迟发出，期间 event 可能已失效，发送失败不应变成未捕获任务异常。
        with suppress(Exception):
            await bot.send(event, message)

    def arm_timeout(
        self,
        bot: Bot,
        event: Event,
        key: str,
        clear_fn: Callable[[Bot, Event, str], Coroutine[Any, Any, None]],
    ) -> asyncio.Task:
        """取消旧超时任务并为当前槽位挂上新超时任务。"""
        old = self.timeouts.pop(key, None)
        if old:
            old.cancel()
        # 先创建再登记：expire() 只有在自己是当前登记任务时才清理。
        task = asyncio.create_task(clear_fn(bot, event, key))
        self.timeouts[key] = task
        return task

    def publish(
        self,
        key: str,
        generation: int,
        value: T,
        bot: Bot,
        event: Event,
        arm_fn: Callable[[Bot, Event, str], Any],
    ) -> bool:
        """若 generation 仍为最新则写入会话并启动超时，返回是否发布成功。"""
        if not self.is_latest(key, generation):
            return False
        self.sessions[key] = value
        arm_fn(bot, event, key)
        return True
