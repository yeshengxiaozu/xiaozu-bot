"""小插件（jrrp / joy / roulette / zhua / say / ai / guess）的行为测试。

这些插件的处理函数都是 nonebot 的 matcher handler，最后一句几乎都是
`await xxx.finish(...)`。`Matcher.finish` 是 classmethod，内部走
`current_bot` / `current_event` 两个 ContextVar 拿到 bot 和事件，
调完 `bot.send(...)` 再抛 `FinishedException`。

所以这里的做法是：**不打桩 finish/send，而是把 ContextVar 设成 FakeBot 和
真事件，直接 await handler 本体，然后捕获 FinishedException**。
这样连 OneBot 适配器里 `at_sender` 拼 @ 段、message_type 推断那一圈
都是真跑的，断言的是真正会发出去的 API 调用（都记在 FakeBot.calls 里）。

注意：handler 的形参默认值是 `CommandArg()` 这类依赖注入对象，直接调必须
显式把 `arg=Message(...)` 传进去，否则 `str(arg)` 拿到的是依赖对象本身。
`run_handler` 按签名挑参数就是干这个的。
"""

from __future__ import annotations

import asyncio
import os
import random
import re
import sys
import threading
import time
import types
import wave
from collections.abc import Callable
from datetime import datetime as real_datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import unquote

import httpx
import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.event import PokeNotifyEvent
from PIL import Image

from tests.conftest import (
    BOT_SELF_ID,
    DEFAULT_GROUP_ID,
    DEFAULT_USER_ID,
    SUPERUSER_ID,
    FakeBot,
)
from xiaozu_bot.plugins import ai, guess, joy, jrrp, roulette, say, zhua

# ==========================================================================
# 公共工具
# ==========================================================================

#: joy / say / ai 里硬编码的“不接娱乐功能”群（QQ group_openid）
BANNED_GROUP = "81E7771CC0429DD4FE726EC2B0234D0E"
#: 只差最后一位的另一个群，用来确认判定不是“有群就拦”
OTHER_GROUP = "81E7771CC0429DD4FE726EC2B0234D0F"
#: 主人的身份现在来自 `.env` 的 SUPERUSERS，测试里对应 conftest 的 SUPERUSER_ID
MASTER_ID = int(SUPERUSER_ID)


# 驱动 handler 的那几个工具（run_handler / sent_texts / only_text ...）现在住在
# tests/conftest.py 里。挪过去的原因：别的测试文件也要用，原来是
# `from tests.test_small_plugins import ...` 拿的，那样这个文件就删不掉了。
from tests.conftest import (
    only_text,
    run_coro,
    run_handler,
    sent_messages,
    sent_texts,
)


def emoji_likes(bot: FakeBot) -> list[tuple[Any, str]]:
    """所有 set_msg_emoji_like 调用，形如 [(message_id, emoji_id), ...]"""
    return [
        (data["message_id"], data["emoji_id"])
        for api, data in bot.calls
        if api == "set_msg_emoji_like"
    ]


def image_files(message: Message) -> list[str]:
    """消息里所有 image 段的 file 字段（file:// URI，非 ASCII 会被百分号转义，这里解回来）"""
    return [unquote(seg.data["file"]) for seg in message if seg.type == "image"]


def image_size(path: Path) -> tuple[int, int]:
    """读一张图的尺寸，顺手关掉文件句柄（不然 PIL 会留下 ResourceWarning）"""
    with Image.open(path) as image:
        return image.size


def picking_spy(pools: list[list[Any]], index: int = 0) -> Callable[[Any], Any]:
    """替掉 `random.choice`：把每次的候选表记进 pools，并固定挑第 index 个。

    有了它就能断言「回复里带上了被挑中的那一项」，而不用把候选表里的词抄进测试。
    候选表里的词属于文案，改词不该让用例红；「从几个里挑一个、挑中的报出来」才是行为。
    """

    def _choice(seq: Any) -> Any:
        pool = list(seq)
        pools.append(pool)
        return pool[index]

    return _choice


def scripted(values: list[Any]) -> Callable[..., Any]:
    """做一个按顺序吐值的假随机函数；吐完了就一直吐最后一个。"""
    remaining = list(values)

    def _call(*_: Any, **__: Any) -> Any:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return _call


# ==========================================================================
# jrrp
# ==========================================================================
class TestJrrp:
    """*jrrp：随机人品值 + 评语分档 + 当天只能算一次"""

    @pytest.fixture
    def store(self, patch_storage):
        """把 jrrp.r 换成临时文件上的 JsonRedis"""
        return patch_storage(jrrp)

    @pytest.fixture(autouse=True)
    def frozen_clock(self, monkeypatch):
        """把 jrrp 看到的时钟钉死在中午，不许读真实挂钟。

        源码第 50 行按 `(23-h)*3600 + (59-m)*60 + (59-s)` 算过期秒数，
        真跑在本地时间 23:59:59 那一秒算出来就是 ex=0；JsonRedis 把
        `now >= _exp` 当成已过期，于是 set 完立刻就读不回来了
        （见下面 test_result_at_the_last_second_of_the_day_is_lost）。
        不钉时钟的话，凡是断言「结果存下来了」的用例每天都有一秒钟是红的。

        需要别的时刻的用例（测过期秒数那两组）在自己函数体里再 setattr
        一次覆盖掉即可 —— monkeypatch 后设的生效，teardown 时逆序还原。

        jrrp 现在是 `from datetime import datetime`，模块里的 `datetime`
        就是那个**类**本身，所以桩只要提供 `.now()`。
        """
        moment = real_datetime(2026, 7, 27, 12, 0, 0)
        monkeypatch.setattr(
            jrrp,
            "datetime",
            types.SimpleNamespace(now=lambda: moment),
        )

    # ---- 摇出来的数要报回去 --------------------------------------------
    #: 七档评语的上下边界（源码是一串 `rp <= N` 的 elif），每个边界都摇一次，
    #: 好让整条 elif 链真跑到；配的是哪句评语不管。
    BUCKET_BOUNDS: ClassVar[list[int]] = [1, 2, 20, 21, 40, 41, 60, 61, 80, 81, 99, 100]

    @pytest.mark.parametrize("rp", BUCKET_BOUNDS)
    async def test_any_roll_answers_with_the_number(
        self, rp, store, fake_bot, make_group_event, monkeypatch
    ):
        """不管摇到几，都要正常收场并把摇到的数报出来。

        「摇到几就报几」是行为，「哪一档配哪句评语、评语怎么写」是措辞 ——
        评语一个字都不钉，改文案不该弄红任何一条用例。
        """
        monkeypatch.setattr(random, "randint", lambda a, b: rp)
        assert await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp")) is True
        assert str(rp) in only_text(fake_bot)

    async def test_rolls_in_1_to_100(
        self, store, fake_bot, make_group_event, monkeypatch
    ):
        """摇的范围是闭区间 [1, 100]"""
        seen: list[tuple[int, int]] = []

        def spy(a, b):
            seen.append((a, b))
            return 50

        monkeypatch.setattr(random, "randint", spy)
        await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp"))
        assert seen == [(1, 100)]

    # ---- 一天一次的缓存 ------------------------------------------------
    async def test_result_is_persisted(
        self, store, fake_bot, make_group_event, monkeypatch
    ):
        """摇完要把结果按 jrrp_<qq> 存起来"""
        monkeypatch.setattr(random, "randint", lambda a, b: 42)
        await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp"))
        assert store.get(f"jrrp_{DEFAULT_USER_ID}") == "42"

    async def test_second_call_returns_cached_value(
        self, store, fake_bot, make_group_event, monkeypatch
    ):
        """当天第二次问，直接把存下来的值念回去，而且不再摇新的"""
        store.set(f"jrrp_{DEFAULT_USER_ID}", "66")

        def boom(*_a, **_k):
            raise AssertionError("已经有缓存了就不该再摇")

        monkeypatch.setattr(random, "randint", boom)

        assert await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp")) is True
        assert "66" in only_text(fake_bot)

    async def test_cached_reply_ats_the_sender(self, store, fake_bot, make_group_event):
        """缓存分支带 at_sender=True，群里会 @ 提问的人"""
        store.set(f"jrrp_{DEFAULT_USER_ID}", "66")
        await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp"))
        assert MessageSegment.at(DEFAULT_USER_ID) in sent_messages(fake_bot)[0]

    async def test_fresh_reply_does_not_at_the_sender(
        self, store, fake_bot, make_group_event, monkeypatch
    ):
        """第一次摇的那条反而没有 at_sender —— 和缓存分支不一致，但确实是当前行为"""
        monkeypatch.setattr(random, "randint", lambda a, b: 42)
        await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp"))
        assert MessageSegment.at(DEFAULT_USER_ID) not in sent_messages(fake_bot)[0]

    async def test_cache_is_per_user(
        self, store, fake_bot, make_group_event, monkeypatch
    ):
        """缓存的键只带 QQ 号，不带群号，所以换个人就重新摇"""
        store.set(f"jrrp_{DEFAULT_USER_ID}", "66")
        monkeypatch.setattr(random, "randint", lambda a, b: 7)

        await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp", user_id=999))
        assert "7" in only_text(fake_bot)
        assert store.get("jrrp_999") == "7"

    async def test_true_sentinel_is_treated_as_no_cache(
        self, store, fake_bot, make_group_event, monkeypatch
    ):
        """历史遗留：存成字符串 "True" 的键会被当成没缓存，重新摇一次

        源码里那句 `!= "True"` 是给早年存布尔值的旧数据兜底的。
        """
        store.set(f"jrrp_{DEFAULT_USER_ID}", "True")
        monkeypatch.setattr(random, "randint", lambda a, b: 55)

        await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp"))
        assert "55" in only_text(fake_bot)
        assert store.get(f"jrrp_{DEFAULT_USER_ID}") == "55"

    # ---- 过期时间算的是“到今天 23:59:59 还有几秒” ----------------------
    @pytest.mark.parametrize(
        ("hour", "minute", "second", "expected_ex"),
        [
            # (23-h)*3600 + (59-m)*60 + (59-s)
            (0, 0, 0, 86399),  # 刚过零点：离 24:00:00 其实还有 86400 秒，这里少了 1 秒
            (10, 30, 15, 48584),
            (23, 59, 58, 1),
            # 一天的最后一秒：delta 正好是 0，ex=0 会让键立刻过期，所以兜到 1
            (23, 59, 59, 1),
        ],
    )
    async def test_expiry_seconds_until_midnight(
        self,
        hour,
        minute,
        second,
        expected_ex,
        store,
        fake_bot,
        make_group_event,
        monkeypatch,
    ):
        """过期秒数按注入的时钟算，不碰真实时间"""
        moment = real_datetime(2026, 7, 27, hour, minute, second)
        fake_module = types.SimpleNamespace(now=lambda: moment)
        monkeypatch.setattr(jrrp, "datetime", fake_module)
        monkeypatch.setattr(random, "randint", lambda a, b: 42)

        recorded: list[tuple[str, Any, int | None]] = []
        real_set = store.set

        def spy(key, value, ex=None):
            recorded.append((key, value, ex))
            real_set(key, value, ex=ex)

        monkeypatch.setattr(store, "set", spy)

        await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp"))
        assert recorded == [(f"jrrp_{DEFAULT_USER_ID}", "42", expected_ex)]

    async def test_result_at_the_last_second_of_the_day_survives(
        self, store, fake_bot, make_group_event, monkeypatch
    ):
        """23:59:59 摇出来的结果也存得住。

        以前 delta 正好算成 0，`ex=0` 让键立刻过期，"每天一次"在那一秒失效。
        """
        moment = real_datetime(2026, 7, 27, 23, 59, 59)
        monkeypatch.setattr(
            jrrp,
            "datetime",
            types.SimpleNamespace(now=lambda: moment),
        )
        monkeypatch.setattr(random, "randint", lambda a, b: 42)

        await run_handler(jrrp.jrrp, fake_bot, make_group_event("*jrrp"))
        assert store.get(f"jrrp_{DEFAULT_USER_ID}") == "42"


# ==========================================================================
# joy
# ==========================================================================
class TestJoyRules:
    """joy 里的 banned / notbanned 两个 Rule 判定函数

    被禁群是 QQ 的 32 位 group_openid，OneBot 事件塞不进这种 group_id，
    所以这里直接换掉模块里的 get_group_id。
    """

    def test_banned_only_matches_the_one_group(self, make_group_event, monkeypatch):
        monkeypatch.setattr(joy, "get_group_id", lambda event: BANNED_GROUP)
        assert joy.banned(make_group_event()) is True
        monkeypatch.setattr(joy, "get_group_id", lambda event: OTHER_GROUP)
        assert joy.banned(make_group_event()) is False

    def test_private_chat_is_never_banned(self, make_private_event):
        """banned 先判 isinstance(GroupMessageEvent)，私聊一律放行"""
        assert joy.banned(make_private_event()) is False
        assert joy.notbanned(make_private_event()) is True

    def test_notbanned_is_the_exact_negation(self, make_group_event, monkeypatch):
        for gid in (BANNED_GROUP, OTHER_GROUP):
            monkeypatch.setattr(joy, "get_group_id", lambda event, g=gid: g)
            event = make_group_event()
            assert joy.notbanned(event) is (not joy.banned(event))


class TestJoyUltra:
    """*ultra：把“不要再XX了”模板套到用户给的两个词上"""

    @pytest.fixture
    def bot(self, fake_bot):
        fake_bot.api_results["send_msg"] = {"message_id": 4242}
        return fake_bot

    async def test_overlong_argument_only_gets_an_emoji(self, bot, make_group_event):
        """参数超过 100 个字符就只贴个 424 表情，一个字都不回"""
        event = make_group_event("*ultra " + "x" * 101, message_id=7)
        assert await run_handler(joy.ultra, bot, event, arg="x" * 101) is True
        assert emoji_likes(bot) == [(7, "424")]
        assert sent_messages(bot) == []

    async def test_no_argument_sends_the_copypasta(self, bot, make_group_event):
        """不带参数走的是硬编码那份，发完给自己那条消息贴 128560

        那段小作文的内容不钉（改文案是常事），钉的是「回了一条」以及
        「贴表情贴的是自己刚发那条的 message_id，不是用户那条」。
        """
        assert await run_handler(joy.ultra, bot, make_group_event("*ultra")) is True
        assert only_text(bot)
        assert emoji_likes(bot) == [(4242, "128560")]

    async def test_single_argument_is_rejected(self, bot, make_group_event):
        """只给一个词凑不成模板，贴 424 走人"""
        event = make_group_event("*ultra 蔚蓝", message_id=9)
        assert await run_handler(joy.ultra, bot, event, arg="蔚蓝") is True
        assert emoji_likes(bot) == [(9, "424")]
        assert sent_messages(bot) == []

    async def test_two_arguments_fill_the_template(self, bot, make_group_event):
        """两个词都被套进模板（钉的是用户给的词进去了，模板本身怎么写不管）"""
        assert (
            await run_handler(joy.ultra, bot, make_group_event(), arg="甲游 乙国人")
            is True
        )
        text = only_text(bot)
        assert "甲游" in text
        assert "乙国人" in text
        assert emoji_likes(bot) == [(4242, "128560")]

    async def test_arguments_are_lowercased(self, bot, make_group_event):
        """源码里 `str(arg).lower().split()`，大写会被抹平"""
        await run_handler(joy.ultra, bot, make_group_event(), arg="ULTRA Canada")
        text = only_text(bot)
        assert "ultra" in text
        assert "canada" in text
        assert "ULTRA" not in text
        assert "Canada" not in text

    async def test_extra_arguments_are_ignored(self, bot, make_group_event):
        """第三个词及以后不进模板"""
        await run_handler(joy.ultra, bot, make_group_event(), arg="甲 乙 丙 丁")
        text = only_text(bot)
        assert "甲" in text
        assert "乙" in text
        assert "丙" not in text
        assert "丁" not in text


class TestJoyNsdd:
    """*nsdd：三选一的“你说的对，但是……”"""

    async def test_three_variants(self, fake_bot, make_group_event, monkeypatch):
        """1/2/3 三个分支各回各的一段，每段都给自己贴 424。

        原来是把三段长文的开头抄进 parametrize 逐字比 —— 改一个标点就红。
        这里钉的是「三个分支都能走到、而且回的不是同一段」，措辞随便改。
        """
        texts = []
        for roll in (1, 2, 3):
            fake_bot.calls.clear()
            fake_bot.api_results["send_msg"] = {"message_id": 11}
            monkeypatch.setattr(random, "randint", lambda a, b, roll=roll: roll)

            assert await run_handler(joy.nsdd, fake_bot, make_group_event()) is True
            texts.append(only_text(fake_bot))
            assert emoji_likes(fake_bot) == [(11, "424")]

        assert all(texts), "三个分支都得真回点东西"
        assert len(set(texts)) == 3, "三个分支的文案不该重样"

    async def test_roll_range_is_1_to_3(self, fake_bot, make_group_event, monkeypatch):
        seen: list[tuple[int, int]] = []
        fake_bot.api_results["send_msg"] = {"message_id": 11}
        monkeypatch.setattr(random, "randint", lambda a, b: (seen.append((a, b)), 1)[1])
        await run_handler(joy.nsdd, fake_bot, make_group_event())
        assert seen == [(1, 3)]


class TestJoyJwz:
    """*jwz：健忘症挑战模板"""

    @pytest.fixture
    def bot(self, fake_bot):
        fake_bot.api_results["send_msg"] = {"message_id": 55}
        return fake_bot

    async def test_overlong_argument(self, bot, make_group_event):
        event = make_group_event(message_id=3)
        assert await run_handler(joy.jwz, bot, event, arg="y" * 101) is True
        assert emoji_likes(bot) == [(3, "424")]
        assert sent_messages(bot) == []

    async def test_no_argument(self, bot, make_group_event):
        """没参数就提前收场：回一条、而且不会走到贴 10068 的正常分支"""
        assert await run_handler(joy.jwz, bot, make_group_event()) is True
        assert only_text(bot)
        assert emoji_likes(bot) == []

    async def test_single_argument_uses_random_duration(
        self, bot, make_group_event, monkeypatch
    ):
        """只给一个词时时长是随机摇的：报出来的是「摇到的数 + 挑中的单位」"""
        units: list[list[Any]] = []
        monkeypatch.setattr(random, "randint", lambda a, b: 3)
        monkeypatch.setattr(random, "choice", picking_spy(units))
        await run_handler(joy.jwz, bot, make_group_event(), arg="蔚蓝")
        text = only_text(bot)
        assert "蔚蓝" in text
        assert f"3{units[0][0]}" in text
        assert emoji_likes(bot) == [(55, "10068")]

    async def test_second_argument_overrides_the_duration(
        self, bot, make_group_event, monkeypatch
    ):
        """给了第二个参数就用它当时长，随机摇出来的那个不该出现"""
        units: list[list[Any]] = []
        monkeypatch.setattr(random, "randint", lambda a, b: 3)
        monkeypatch.setattr(random, "choice", picking_spy(units))
        await run_handler(joy.jwz, bot, make_group_event(), arg="蔚蓝 十万年")
        text = only_text(bot)
        assert "十万年" in text
        assert f"3{units[0][0]}" not in text


class TestJoyToday:
    """*today：三个参数拼一段祝福"""

    @pytest.mark.parametrize("arg", ["", "a", "a b", "a b c d"])
    async def test_wrong_argument_count(self, arg, fake_bot, make_group_event):
        """必须正好 3 个词：不够/多了都提前收场，不会走到贴 144 的正常分支"""
        assert (
            await run_handler(joy.today, fake_bot, make_group_event(), arg=arg) is True
        )
        assert only_text(fake_bot)
        assert emoji_likes(fake_bot) == []

    async def test_three_arguments(self, fake_bot, make_group_event):
        """三个词都被套进模板"""
        fake_bot.api_results["send_msg"] = {"message_id": 88}
        # 这个 handler 末尾没有 finish()，是自然 return 的
        assert (
            await run_handler(
                joy.today, fake_bot, make_group_event(), arg="蔚蓝 小卒 生日"
            )
            is False
        )
        text = only_text(fake_bot)
        assert all(word in text for word in ("蔚蓝", "小卒", "生日"))
        assert emoji_likes(fake_bot) == [(88, "144")]

    async def test_overlong_argument(self, fake_bot, make_group_event):
        event = make_group_event(message_id=5)
        assert await run_handler(joy.today, fake_bot, event, arg="z" * 101) is True
        assert emoji_likes(fake_bot) == [(5, "424")]


class TestJoyMisc:
    async def test_news_replies_with_the_changelog(self, fake_bot, make_group_event):
        """*news 用的是 @news.handle()（带括号），handler 确实注册上了

        公告内容每次发版都要改，所以只钉「有 handler、真回了一条非空的」——
        当初的 bug 是漏了括号导致 *news 把消息 block 掉却一个字都不回。
        """
        assert joy.news.handlers, "*news 没注册 handler"
        assert await run_handler(joy.news, fake_bot, make_group_event()) is True
        assert only_text(fake_bot).strip()

    async def test_test_command_echoes_the_api_return(self, fake_bot, make_group_event):
        """*1145141919810 先发一条，再把 send 的返回值原样发第二条"""
        fake_bot.api_results["send_msg"] = {"message_id": 12345}
        assert await run_handler(joy.test, fake_bot, make_group_event()) is True
        texts = sent_texts(fake_bot)
        assert len(texts) == 2
        assert texts[1] == str({"message_id": 12345})

    def _poke(self, user_id: int, self_id: int = int(BOT_SELF_ID)) -> PokeNotifyEvent:
        return PokeNotifyEvent(
            time=1700000000,
            self_id=self_id,
            post_type="notice",
            notice_type="notify",
            sub_type="poke",
            user_id=user_id,
            target_id=self_id,
            group_id=DEFAULT_GROUP_ID,
        )

    async def test_poke_replies_with_a_poke(self, fake_bot):
        assert await run_handler(joy.group_poke, fake_bot, self._poke(777)) is False
        assert fake_bot.calls == [
            ("group_poke", {"group_id": DEFAULT_GROUP_ID, "user_id": 777})
        ]

    async def test_poke_self_does_not_poke_back(self, fake_bot):
        """自己戳自己不该回戳。

        以前写的是 `event.user_id is not bot.self_id`：user_id 是 int、
        self_id 是 str，`is not` 比的是对象身份，两者永远不相等，于是这个
        守卫一直恒为真、从来没生效过。两边都转 str 才是真比较。
        """
        self_id = int(BOT_SELF_ID)
        assert await run_handler(joy.group_poke, fake_bot, self._poke(self_id)) is False
        assert fake_bot.called_apis == []
        assert fake_bot.calls == []


# ==========================================================================
# roulette（轮盘本体已下线，只剩墓碑 + *map + *random）
# ==========================================================================
class TestRouletteConst:
    """const.sjmap：草莓酱地图名表"""

    def test_table_is_a_usable_pool(self):
        """只钉「这张表能拿来随机抽」：非空、全是非空字符串、没有重名。

        原来这里钉的是 `len(sjmap) == 116`，加一个地图名就得回来改数字，
        而条数根本不是行为 —— 真正会出问题的是空串和重名。
        """
        assert roulette.const.sjmap, (
            "地图表不能是空的，不然 random.choice 直接 IndexError"
        )
        assert all(
            isinstance(name, str) and name.strip() for name in roulette.const.sjmap
        )
        assert len(set(roulette.const.sjmap)) == len(roulette.const.sjmap)


class TestRouletteCommands:
    async def test_roulette_is_a_tombstone(self, fake_bot, make_group_event):
        """墓碑文案跟着模块里的常量走，改文案不用回来改测试"""
        assert (
            await run_handler(roulette.roulette, fake_bot, make_group_event()) is True
        )
        assert only_text(fake_bot) == roulette.RETIRED_MSG

    async def test_map_picks_from_sjmap(self, fake_bot, make_group_event, monkeypatch):
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])
        assert await run_handler(roulette.get_map, fake_bot, make_group_event()) is True
        assert only_text(fake_bot).endswith(roulette.const.sjmap[0])

    async def test_map_with_seeded_random_stays_in_the_table(
        self, fake_bot, make_group_event, seeded_random
    ):
        """随便播一个种子，报出来的名字都得是表里有的"""
        seeded_random(0)
        await run_handler(roulette.get_map, fake_bot, make_group_event())
        text = only_text(fake_bot)
        assert any(text.endswith(name) for name in roulette.const.sjmap)

    async def test_random_without_arguments(self, fake_bot, make_group_event):
        """一个词都没给时要回一条走人，而不是拿空表去 random.choice 抛 IndexError"""
        assert (
            await run_handler(roulette.rand_one, fake_bot, make_group_event()) is True
        )
        assert only_text(fake_bot)

    async def test_random_picks_one_of_the_arguments(
        self, fake_bot, make_group_event, monkeypatch
    ):
        """报出来的是被挑中的那个词，没被挑中的不许出现"""
        monkeypatch.setattr(random, "choice", lambda seq: seq[1])
        await run_handler(
            roulette.rand_one, fake_bot, make_group_event(), arg="甲 乙 丙"
        )
        text = only_text(fake_bot)
        assert "乙" in text
        assert "甲" not in text
        assert "丙" not in text

    async def test_random_keeps_original_case(
        self, fake_bot, make_group_event, monkeypatch
    ):
        """和 joy 那几条不一样，*random 没有 .lower()"""
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])
        await run_handler(
            roulette.rand_one, fake_bot, make_group_event(), arg="ABC def"
        )
        text = only_text(fake_bot)
        assert "ABC" in text
        assert "abc" not in text

    async def test_random_with_one_argument(
        self, fake_bot, make_group_event, seeded_random
    ):
        seeded_random(0)
        await run_handler(
            roulette.rand_one, fake_bot, make_group_event(), arg="只有一个"
        )
        assert "只有一个" in only_text(fake_bot)


# ==========================================================================
# zhua
# ==========================================================================
class TestZhuaDescriptions:
    """图库描述表本身"""

    def test_every_key_looks_like_a_file_name(self):
        assert zhua.descriptions
        for file_name, description in zhua.descriptions.items():
            assert "." in file_name, file_name
            assert isinstance(description, str)

    def test_data_dir_is_relative_to_the_module(self):
        """图库路径必须相对本文件，不能相对 cwd"""
        assert Path(zhua.__file__).resolve().parent / "data" == zhua.DATA_DIR

    async def test_duplicate_stem_is_resolved_by_file_order(
        self, fake_bot, make_group_event, monkeypatch, tmp_path
    ):
        """同名不同扩展名时，*show 命中的是图库列表里的第一个。

        候选现在以磁盘为准（_available_files 是排序过的），所以同名的
        .gif 排在 .png 前面，命中的是 .gif —— 钉的是「取第一个匹配」这条
        规则本身，不是某个具体图片文件。
        """
        folder = tmp_path / "lib"
        folder.mkdir()
        for name in ("重名卒.gif", "重名卒.png"):
            (folder / name).write_bytes(b"fake image")
        monkeypatch.setattr(zhua, "DATA_DIR", folder)
        monkeypatch.setattr(
            zhua, "descriptions", {"重名卒.gif": "先排到的", "重名卒.png": "后排到的"}
        )

        await run_handler(zhua.show, fake_bot, make_group_event(), arg="重名卒")

        message = sent_messages(fake_bot)[0]
        assert image_files(message)[0].endswith("重名卒.gif")
        assert "先排到的" in message.extract_plain_text()

    async def test_image_without_description_is_still_callable(
        self, fake_bot, make_group_event, monkeypatch, tmp_path
    ):
        """*zhua 会抽到目录里没写描述的图，并显示它的名字。

        照着这个名字点播必须能拿到同一张图 —— 以前 *show 只遍历
        descriptions，于是「显示的名字是对的，点播却说名字错误」。
        """
        folder = tmp_path / "lib"
        folder.mkdir()
        (folder / "没描述卒.png").write_bytes(b"fake image")
        monkeypatch.setattr(zhua, "DATA_DIR", folder)
        monkeypatch.setattr(zhua, "descriptions", {})

        assert await run_handler(
            zhua.show, fake_bot, make_group_event(), arg="没描述卒"
        ) is True

        message = sent_messages(fake_bot)[0]
        assert image_files(message)[0].endswith("没描述卒.png")
        assert "没描述卒" in message.extract_plain_text()


class TestZhuaCommand:
    """*zhua：随机抽一张小卒图，10 分钟冷却"""

    @pytest.fixture
    def store(self, patch_storage):
        return patch_storage(zhua)

    @pytest.fixture
    def fake_library(self, monkeypatch, tmp_path):
        """A tiny image library, independent of the gitignored runtime data.

        zhua/data holds deployment-only images, so a clean checkout has no
        pictures at all. Command tests must not depend on what happens to be
        on the developer's disk.
        """
        folder = tmp_path / "zhua-lib"
        folder.mkdir()
        for name in ("按钮卒.gif", "捏捏卒.PNG"):
            (folder / name).write_bytes(b"fake image")
        monkeypatch.setattr(zhua, "DATA_DIR", folder)
        return folder

    def test_every_description_key_points_to_a_real_file(self):
        """descriptions 里不能有指向不存在文件的键。

        曾经 "禁止卡卒.jpg" 在磁盘上其实叫 "禁止卡卒.png"，*zhua 抽中它就会
        FileNotFoundError，用户什么都收不到。候选项现在以目录为准，这条断言
        保证手写字典本身也不会再骗人。
        """
        # The image library is not checked in; this guard can only run where
        # the deployment data actually exists (developer machine / server).
        if not zhua._available_files():
            pytest.skip("zhua image library is deployment-only runtime data")
        missing = [
            name for name in zhua.descriptions if not (zhua.DATA_DIR / name).exists()
        ]
        assert missing == []

    def test_candidates_come_from_the_folder_not_the_dict(self, fake_library):
        """候选项是目录里真实存在的图片，不是手写字典的键"""
        candidates = zhua._available_files()
        assert candidates, "图库目录里应该有图片"
        for name in candidates:
            assert (zhua.DATA_DIR / name).is_file()

    async def test_picks_an_image_and_sets_cooldown(
        self, store, fake_bot, make_group_event, monkeypatch, fake_library
    ):
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])
        assert await run_handler(zhua.zhua, fake_bot, make_group_event()) is True

        message = sent_messages(fake_bot)[0]
        first_name = zhua._available_files()[0]
        assert first_name.rsplit(".", 1)[0] in message.extract_plain_text()
        assert image_files(message)[0].endswith(first_name)
        assert store.get(f"zhua_cd_{DEFAULT_USER_ID}") == "waiting"

    async def test_cooldown_ttl_is_600(
        self, store, fake_bot, make_group_event, monkeypatch, fake_library
    ):
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])
        await run_handler(zhua.zhua, fake_bot, make_group_event())
        assert 0 < store.ttl(f"zhua_cd_{DEFAULT_USER_ID}") <= 600

    async def test_cooldown_message(self, store, fake_bot, make_group_event):
        """冷却里再抓就报还剩几秒；ttl 返回 -1 表示这个键没设过期时间"""
        store.set(f"zhua_cd_{DEFAULT_USER_ID}", "waiting")  # 没有 ex → ttl == -1
        assert await run_handler(zhua.zhua, fake_bot, make_group_event()) is True
        message = sent_messages(fake_bot)[0]
        assert "-1" in message.extract_plain_text()
        assert image_files(message) == [], "冷却里不该发图"

    async def test_cooldown_message_reports_remaining_seconds(
        self, store, fake_bot, make_group_event
    ):
        store.set(f"zhua_cd_{DEFAULT_USER_ID}", "waiting", ex=600)
        await run_handler(zhua.zhua, fake_bot, make_group_event())
        # 报的是「还剩几秒」这个数，句子怎么写不管
        numbers = re.findall(r"\d+", only_text(fake_bot))
        assert numbers, "冷却提示里得带上剩余秒数"
        assert 0 < int(numbers[0]) <= 600

    async def test_cooldown_is_per_user(
        self, store, fake_bot, make_group_event, monkeypatch, fake_library
    ):
        store.set(f"zhua_cd_{DEFAULT_USER_ID}", "waiting", ex=600)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])
        await run_handler(zhua.zhua, fake_bot, make_group_event(user_id=999))
        # 换个人就照常发图，而不是那条冷却提示
        assert image_files(sent_messages(fake_bot)[0])

    async def test_missing_image_library_says_so_instead_of_a_broken_image(
        self, store, fake_bot, make_group_event, monkeypatch, tmp_path
    ):
        """图库目录整个不存在时应该直说，而不是发一张指向空路径的裂图

        MessageSegment.image 只是把 Path 拼成 file:// URI，不检查文件在不在，
        所以以前缺图的表现是"发出去一张裂图"，用户看不出发生了什么。
        """
        monkeypatch.setattr(zhua, "DATA_DIR", tmp_path / "not-there")
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])

        assert await run_handler(zhua.zhua, fake_bot, make_group_event()) is True
        assert image_files(sent_messages(fake_bot)[0]) == []
        assert "not-there" not in only_text(fake_bot)


class TestZhuaShow:
    """*show <名字>：按名字点播一张图

    这一组以前直接拿真图库里的「草地卒 / UwU卒 / 捏捏卒」当样本，
    改个描述、换个扩展名、删张图都会把它们弄红 —— 可这些都不是 *show 的行为。
    现在换成一张自己造的小图库，把匹配逻辑要考虑的几种形状摆齐，
    钉的是匹配规则本身；真图库的形状由 TestZhuaDescriptions 管。
    """

    #: 普通名 / 名字里带大写 / 扩展名是大写
    FAKE_LIB: ClassVar[dict[str, str]] = {
        "草地卒.png": "最普通的小卒",
        "UwU卒.png": "名字里带大写",
        "捏捏卒.PNG": "扩展名是大写",
    }

    @pytest.fixture(autouse=True)
    def fake_library(self, monkeypatch, tmp_path):
        """描述和磁盘都要换掉。

        `*show` 的候选以磁盘上的 `_available_files()` 为准，描述只是可选文案
        （BOT-04）。只替换 descriptions 的话，干净检出里 `zhua/data` 没有图片，
        候选就是空的 —— 本机有真图库能过，CI 里直接 IndexError。
        """
        monkeypatch.setattr(zhua, "descriptions", self.FAKE_LIB)
        monkeypatch.setattr(zhua, "DATA_DIR", tmp_path)
        for name in self.FAKE_LIB:
            (tmp_path / name).touch()

    async def test_no_argument(self, fake_bot, make_group_event):
        """没给名字时回一条提示、不发图"""
        assert await run_handler(zhua.show, fake_bot, make_group_event()) is True
        assert only_text(fake_bot)
        assert image_files(sent_messages(fake_bot)[0]) == []

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("草地卒", "草地卒.png"),  # 原样
            ("UWU卒", "UwU卒.png"),  # 输入和表里的名字都 lower() 之后再比
            ("捏捏卒", "捏捏卒.PNG"),  # 去扩展名用的是 rsplit(".", 1)，大写扩展名也认
            ("草地卒 多余的词", "草地卒.png"),  # 只看第一个词
        ],
    )
    async def test_name_matching(self, query, expected, fake_bot, make_group_event):
        assert (
            await run_handler(zhua.show, fake_bot, make_group_event(), arg=query)
            is True
        )
        message = sent_messages(fake_bot)[0]
        assert image_files(message)[0].endswith(expected)
        assert self.FAKE_LIB[expected] in message.extract_plain_text()

    @pytest.mark.parametrize(
        "query",
        [
            "根本没有这个",
            "草地卒.png",  # 比的是去扩展名的 stem，所以带扩展名反而查不到
        ],
    )
    async def test_unmatched_name_is_rejected(self, query, fake_bot, make_group_event):
        """查不到就回一条、不发图（发出去一张裂图才是问题，回什么话不是）"""
        assert (
            await run_handler(zhua.show, fake_bot, make_group_event(), arg=query)
            is True
        )
        assert only_text(fake_bot)
        assert image_files(sent_messages(fake_bot)[0]) == []


class TestZhuaTest:
    """*zhua_test：超管用的图库文件名 dump"""

    async def test_lists_files_in_the_data_dir(
        self, fake_bot, make_group_event, monkeypatch, tmp_path
    ):
        folder = tmp_path / "lib"
        folder.mkdir()
        (folder / "a.png").write_bytes(b"x")
        (folder / "sub").mkdir()  # 子目录不该被列进去
        monkeypatch.setattr(zhua, "DATA_DIR", folder)

        assert await run_handler(zhua.zhua_test, fake_bot, make_group_event()) is True
        # 行为是「只列文件、不列子目录」，dump 的排版怎么写不管
        text = only_text(fake_bot)
        assert "a.png" in text
        assert "sub" not in text

    async def test_missing_folder_lists_nothing(
        self, fake_bot, make_group_event, monkeypatch, tmp_path
    ):
        """图库目录不存在时返回空列表，不再让 iterdir() 把命令打挂"""
        monkeypatch.setattr(zhua, "DATA_DIR", tmp_path / "nope")
        assert await run_handler(zhua.zhua_test, fake_bot, make_group_event()) is True
        assert only_text(fake_bot) == "[]"


# ==========================================================================
# say
# ==========================================================================
@pytest.fixture
def fake_mlx_audio(monkeypatch, tmp_path):
    """往 sys.modules 里塞一套假的 mlx_audio（真货只在 Apple Silicon 上装得了）。

    返回一个 dict，跑完可以看 load_model / generate_audio 分别被怎么调的。
    """
    log: dict[str, list] = {"load_model": [], "generate_audio": []}

    def load_model(name):
        log["load_model"].append(name)
        return f"<model {name}>"

    def generate_audio(*, model, text, instruct, file_prefix, path, join_audio):
        log["generate_audio"].append(
            {
                "model": model,
                "text": text,
                "instruct": instruct,
                "file_prefix": file_prefix,
                "path": path,
                "join_audio": join_audio,
            }
        )
        # The real library writes path/file_prefix.wav; use valid PCM for join tests.
        output = Path(path, file_prefix + ".wav")
        with wave.open(str(output), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\0\0" * len(text))

    root = types.ModuleType("mlx_audio")
    tts = types.ModuleType("mlx_audio.tts")
    utils = types.ModuleType("mlx_audio.tts.utils")
    generate = types.ModuleType("mlx_audio.tts.generate")
    utils.load_model = load_model
    generate.generate_audio = generate_audio
    tts.utils = utils
    tts.generate = generate
    root.tts = tts

    for name, module in [
        ("mlx_audio", root),
        ("mlx_audio.tts", tts),
        ("mlx_audio.tts.utils", utils),
        ("mlx_audio.tts.generate", generate),
    ]:
        monkeypatch.setitem(sys.modules, name, module)

    monkeypatch.setattr(say, "_MODEL", None)  # 别让上一个用例缓存的模型漏过来
    if say._idle_timer is not None:
        say._idle_timer.cancel()
        monkeypatch.setattr(say, "_idle_timer", None)
    monkeypatch.setattr(os, "getcwd", lambda: str(tmp_path))
    yield log
    if say._idle_timer is not None:
        say._idle_timer.cancel()
        say._idle_timer = None


@pytest.fixture
def no_mlx_audio(monkeypatch):
    """把 mlx_audio 在 sys.modules 里设成 None —— import 它会直接 ImportError。

    这样不管跑测试的机器上到底装没装 mlx_audio，行为都一样。
    """
    monkeypatch.setitem(sys.modules, "mlx_audio", None)
    monkeypatch.setitem(sys.modules, "mlx_audio.tts", None)
    monkeypatch.setitem(sys.modules, "mlx_audio.tts.utils", None)
    monkeypatch.setitem(sys.modules, "mlx_audio.tts.generate", None)
    monkeypatch.setattr(say, "_MODEL", None)


class TestSay:
    """*say：文字转语音"""

    async def test_banned_group_gets_only_an_emoji(
        self, fake_bot, make_group_event, monkeypatch
    ):
        monkeypatch.setattr(say, "get_group_id", lambda event: BANNED_GROUP)
        event = make_group_event(message_id=3)
        assert await run_handler(say.say, fake_bot, event, arg="喵") is True
        assert emoji_likes(fake_bot) == [(3, "424")]
        assert sent_messages(fake_bot) == []

    async def test_empty_text(self, fake_bot, make_group_event):
        """空文本回一条提示，不去跑 TTS"""
        assert await run_handler(say.say, fake_bot, make_group_event()) is True
        assert only_text(fake_bot)
        assert "send_group_msg" not in fake_bot.called_apis

    async def test_whitespace_only_text_counts_as_empty(
        self, fake_bot, make_group_event
    ):
        """`arg.extract_plain_text().strip()` 之后是空的就算空 —— 同样不跑 TTS"""
        await run_handler(say.say, fake_bot, make_group_event(), arg="    ")
        assert only_text(fake_bot)
        assert "send_group_msg" not in fake_bot.called_apis

    async def test_text_over_500_is_rejected(self, fake_bot, make_group_event):
        event = make_group_event(message_id=6)
        assert await run_handler(say.say, fake_bot, event, arg="a" * 501) is True
        assert emoji_likes(fake_bot) == [(6, "424")]
        assert only_text(fake_bot)
        assert "send_group_msg" not in fake_bot.called_apis

    async def test_text_of_exactly_500_is_allowed(
        self, fake_bot, make_group_event, monkeypatch
    ):
        """边界是 `> 500`，正好 500 要放行"""
        monkeypatch.setattr(say, "sync_generate_audio", lambda *a, **k: "/tmp/x.wav")
        monkeypatch.setattr(os, "remove", lambda path: None)
        await run_handler(say.say, fake_bot, make_group_event(), arg="a" * 500)
        assert "send_msg" in fake_bot.called_apis

    async def test_master_may_exceed_500(self, fake_bot, make_group_event, monkeypatch):
        monkeypatch.setattr(say, "sync_generate_audio", lambda *a, **k: "/tmp/x.wav")
        monkeypatch.setattr(os, "remove", lambda path: None)
        event = make_group_event(user_id=MASTER_ID)
        await run_handler(say.say, fake_bot, event, arg="a" * 501)
        assert "send_msg" in fake_bot.called_apis

    async def test_old_hardcoded_qq_number_is_not_privileged_anymore(
        self, fake_bot, make_group_event
    ):
        """3251605531 以前是写死的主人号，现在只看 SUPERUSERS，普通号照样拦。"""
        event = make_group_event(user_id=3251605531, message_id=9)
        await run_handler(say.say, fake_bot, event, arg="a" * 501)
        assert emoji_likes(fake_bot) == [(9, "424")]
        assert "send_group_msg" not in fake_bot.called_apis

    async def test_without_mlx_audio_it_reports_a_failure(
        self, fake_bot, make_group_event, no_mlx_audio
    ):
        """非 Apple Silicon 机器上 mlx_audio import 不了，退化成一条错误提示"""
        assert (
            await run_handler(say.say, fake_bot, make_group_event(), arg="喵") is True
        )
        assert only_text(fake_bot)
        assert "send_group_msg" not in fake_bot.called_apis

    async def test_generation_error_is_reported(
        self, fake_bot, make_group_event, monkeypatch
    ):
        """生成炸了的时候要说一声，不能闷声不响。

        但也不再把 {e} 原样发出来 —— 异常信息里带着本机的绝对路径。
        细节进日志，给用户的是一句能看懂的话。
        """

        def boom(*_a, **_k):
            raise RuntimeError("模型炸了")

        monkeypatch.setattr(say, "sync_generate_audio", boom)
        await run_handler(say.say, fake_bot, make_group_event(), arg="喵")
        text = only_text(fake_bot)
        assert text, "失败时不能什么都不发"
        assert "生成音频失败" in text

    async def test_group_success_sends_a_record_and_deletes_the_file(
        self, fake_bot, make_group_event, fake_mlx_audio, tmp_path
    ):
        assert (
            await run_handler(say.say, fake_bot, make_group_event(), arg="喵喵") is True
        )

        api, data = next(c for c in fake_bot.calls if c[0] == "send_msg")
        assert api == "send_msg"
        assert data["group_id"] == DEFAULT_GROUP_ID
        assert data["message"][0].type == "record"
        audio_path = Path(data["message"][0].data["file"])
        assert audio_path.parent == tmp_path
        assert audio_path.suffix == ".wav"
        assert not audio_path.exists(), "发完应该把临时 wav 删掉"

    def test_long_generation_returns_a_complete_joined_wav(
        self, fake_mlx_audio, tmp_path
    ):
        text = "a" * (say.TTS_CHUNK_LENGTH * 2 + 1)

        audio_path = Path(say.sync_generate_audio(text, None, str(tmp_path)))
        try:
            with wave.open(str(audio_path), "rb") as wav:
                assert wav.getnframes() == len(text)
            assert "".join(call["text"] for call in fake_mlx_audio["generate_audio"]) == text
        finally:
            audio_path.unlink(missing_ok=True)

    async def test_private_success_uses_send_msg(
        self, fake_bot, make_private_event, fake_mlx_audio
    ):
        await run_handler(say.say, fake_bot, make_private_event(), arg="喵喵")
        api, data = next(c for c in fake_bot.calls if c[0] == "send_msg")
        assert api == "send_msg"
        assert data["user_id"] == DEFAULT_USER_ID
        assert data["message"][0].type == "record"

    async def test_default_instruct_is_passed_through(
        self, fake_bot, make_group_event, fake_mlx_audio
    ):
        await run_handler(say.say, fake_bot, make_group_event(), arg="喵喵")
        call = fake_mlx_audio["generate_audio"][0]
        assert call["text"] == "喵喵"
        # 默认音色指令的具体措辞是调参用的，只钉「确实传了一条非空的」
        assert isinstance(call["instruct"], str) and call["instruct"].strip()
        assert call["join_audio"] is True

    async def test_model_is_loaded_once_and_cached(
        self, fake_bot, make_group_event, fake_mlx_audio
    ):
        """_MODEL 是模块级缓存，第二次调用不该再 load 一遍"""
        await run_handler(say.say, fake_bot, make_group_event(), arg="一")
        await run_handler(say.say, fake_bot, make_group_event(), arg="二")
        assert len(fake_mlx_audio["load_model"]) == 1  # 换模型不该让这条红
        assert len(fake_mlx_audio["generate_audio"]) == 2

    @staticmethod
    def _slow_audio(tmp_path: Path, started: threading.Event,
                    release: threading.Event, *, name: str = "slow.wav"):
        """仿 sync_generate_audio：等人放开之后再写一个真 WAV。"""
        path = tmp_path / name

        def slow(text: str, _instruct: Any, _output_dir: Any) -> str:
            started.set()
            assert release.wait(10), "测试没有及时放行推理线程"
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(b"\0\0" * max(1, len(text)))
            return str(path)

        return path, slow

    async def test_timeout_stops_waiting_but_keeps_the_slot(
        self, fake_bot, make_group_event, monkeypatch, tmp_path
    ):
        """超时只是不再等：名额要等推理真结束才放，迟到的音频要自己删掉。

        以前 wait_for 取消的是"等待"，to_thread 里的推理照跑，信号量却在
        超时当刻释放 —— 下一句会和旧推理并行，而那份 WAV 没人拿到路径，
        也就永远留在磁盘上。
        """
        started, release = threading.Event(), threading.Event()
        path, slow = self._slow_audio(tmp_path, started, release)
        monkeypatch.setattr(say, "sync_generate_audio", slow)
        monkeypatch.setattr(say, "TTS_TIMEOUT", 0.05)

        assert await run_handler(say.say, fake_bot, make_group_event(), arg="喵") is True
        assert "超时" in only_text(fake_bot)
        assert started.wait(2), "推理线程应该已经开始了"
        assert say._TTS_SEMAPHORE.locked(), "推理没结束就不该放出名额"
        assert not path.exists()

        release.set()
        for _ in range(500):
            if not say._TTS_SEMAPHORE.locked():
                break
            await asyncio.sleep(0.01)
        assert not say._TTS_SEMAPHORE.locked(), "推理结束后名额必须放开"
        assert not path.exists(), "没人接收的音频必须删掉"

    async def test_second_request_cannot_start_while_the_first_is_inferring(
        self, fake_bot, make_group_event, monkeypatch, tmp_path
    ):
        """并发闸门跟着推理线程走，而不是跟着等待的协程走。"""
        started, release = threading.Event(), threading.Event()
        _, slow = self._slow_audio(tmp_path, started, release)
        order: list[str] = []

        def tracking(text: str, instruct: Any, output_dir: Any) -> str:
            order.append(text)
            return slow(text, instruct, output_dir)

        monkeypatch.setattr(say, "sync_generate_audio", tracking)

        first = asyncio.create_task(
            run_handler(say.say, fake_bot, make_group_event(), arg="一")
        )
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        second = asyncio.create_task(
            run_handler(say.say, fake_bot, make_group_event(), arg="二")
        )
        await asyncio.sleep(0.05)

        assert order == ["一"], "第一段推理没结束时第二段不能开始"

        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=10)

        assert order == ["一", "二"]
        assert not say._TTS_SEMAPHORE.locked()

    async def test_idle_model_unloads_after_ttl_and_reloads_on_demand(
        self, fake_bot, make_group_event, fake_mlx_audio, monkeypatch
    ):
        cleared: list[str] = []
        fake_mx_core = types.ModuleType("mlx.core")
        fake_mx_core.clear_cache = lambda: cleared.append("clear")
        fake_mx = types.ModuleType("mlx")
        fake_mx.core = fake_mx_core
        monkeypatch.setitem(sys.modules, "mlx", fake_mx)
        monkeypatch.setitem(sys.modules, "mlx.core", fake_mx_core)
        monkeypatch.setattr(say, "MODEL_IDLE_TTL", 0.04)

        await run_handler(say.say, fake_bot, make_group_event(), arg="第一句")
        assert say._MODEL is not None
        assert len(fake_mlx_audio["load_model"]) == 1

        for _ in range(100):
            if say._MODEL is None and say._idle_unload_task is None:
                break
            await asyncio.sleep(0.01)
        assert say._MODEL is None
        assert say._idle_unload_task is None
        assert len(cleared) >= 2

        await run_handler(say.say, fake_bot, make_group_event(), arg="第二句")
        assert say._MODEL is not None
        assert len(fake_mlx_audio["load_model"]) == 2

    async def test_idle_unload_waits_for_timed_out_and_queued_inferences(
        self, fake_bot, make_group_event, fake_mlx_audio, monkeypatch, tmp_path
    ):
        started1, release1 = threading.Event(), threading.Event()
        _, slow1 = self._slow_audio(tmp_path, started1, release1, name="s1.wav")
        real_sync = say.sync_generate_audio
        calls = 0

        def staged_generate(text: str, instruct: Any, out_dir: Any) -> str:
            nonlocal calls
            calls += 1
            say.get_model()
            if calls == 1:
                return slow1(text, instruct, out_dir)
            return real_sync(text, instruct, out_dir)

        monkeypatch.setattr(say, "sync_generate_audio", staged_generate)
        monkeypatch.setattr(say, "TTS_TIMEOUT", 0.03)
        monkeypatch.setattr(say, "MODEL_IDLE_TTL", 0.05)

        assert await run_handler(say.say, fake_bot, make_group_event(), arg="超时句") is True
        assert started1.wait(2)

        monkeypatch.setattr(say, "TTS_TIMEOUT", 5.0)
        queued = asyncio.create_task(
            run_handler(say.say, fake_bot, make_group_event(), arg="排队句")
        )
        await asyncio.sleep(0.08)
        # Model must stay alive while the timed-out worker still owns the slot.
        assert say._MODEL is not None

        release1.set()
        assert await asyncio.wait_for(queued, timeout=5) is True
        assert len(fake_mlx_audio["load_model"]) == 1

        for _ in range(100):
            if say._MODEL is None and say._idle_unload_task is None:
                break
            await asyncio.sleep(0.01)
        assert say._MODEL is None
        assert say._idle_unload_task is None
        assert not say._TTS_SEMAPHORE.locked()

    async def test_early_idle_check_reschedules_for_remaining_ttl(
        self, monkeypatch
    ):
        now = 1000.0
        scheduled_delays: list[float] = []
        monkeypatch.setattr(say, "_clock", lambda: now)
        monkeypatch.setattr(say, "MODEL_IDLE_TTL", 1200.0)
        monkeypatch.setattr(say, "_MODEL", "<cached-model>")
        monkeypatch.setattr(say, "_last_used", 1000.0)

        real_schedule = say._schedule_idle_unload

        def spy_schedule(delay: float | None = None) -> None:
            scheduled_delays.append(-1.0 if delay is None else delay)
            real_schedule(delay)

        monkeypatch.setattr(say, "_schedule_idle_unload", spy_schedule)

        now = 2199.0
        await say._unload_if_idle()

        assert say._MODEL == "<cached-model>"
        assert scheduled_delays == [pytest.approx(1.0)]
        assert say._idle_timer is not None

        say._idle_timer.cancel()
        say._idle_timer = None
        now = 2201.0
        await say._unload_if_idle()
        assert say._MODEL is None


class TestTTSJob:
    """_TTSJob 的交接协议：谁放弃这一份结果，谁负责把音频删掉"""

    def test_abandon_removes_the_file_finish_already_handed_over(self, tmp_path):
        """超时那一刻刚好 finish 了：abandon 之前文件已经被"接受"。

        wait_for 超时和 abandon() 不是原子的，推理线程可能正好在两者之间
        finish()。以前 abandon() 只置一个标记，而 finish() 已经把路径存好、
        也不会再回头看标记 —— 那份 WAV 就永久留在磁盘上，越攒越多。
        """
        path = tmp_path / "late.wav"
        path.write_bytes(b"RIFF")
        job = say._TTSJob()

        job.finish(str(path), None)  # 推理线程先完成
        job.abandon()  # 超时分支紧接着放弃

        assert not path.exists(), "没人接收的音频必须删掉"
        assert job.path is None

    def test_finish_after_abandon_drops_the_file(self, tmp_path):
        """反过来：先放弃、推理线程后完成 —— 这条原来就有，钉住别退化"""
        path = tmp_path / "late.wav"
        path.write_bytes(b"RIFF")
        job = say._TTSJob()

        job.abandon()
        job.finish(str(path), None)

        assert not path.exists()
        assert job.path is None


class TestSayInstructed:
    """*say_i：带音色指令的 TTS，只有 SUPERUSER 能用"""

    async def test_unauthorized_user_gets_an_emoji_and_returns(
        self, fake_bot, make_group_event
    ):
        """注意这里是 return 而不是 finish，所以 run_handler 返回 False"""
        event = make_group_event(user_id=1, message_id=4)
        assert (
            await run_handler(say.say_instructed, fake_bot, event, arg="a b") is False
        )
        assert emoji_likes(fake_bot) == [(4, "424")]
        assert sent_messages(fake_bot) == []

    async def test_the_old_extra_whitelist_id_is_gone(
        self, fake_bot, make_group_event
    ):
        """2638056139 原来是第二个白名单号，现在已经删掉，只剩 SUPERUSER。"""
        event = make_group_event(user_id=2638056139, message_id=5)
        assert (
            await run_handler(say.say_instructed, fake_bot, event, arg="a b") is False
        )
        assert emoji_likes(fake_bot) == [(5, "424")]

    async def test_whitelisted_users(self, fake_bot, make_group_event, fake_mlx_audio):
        event = make_group_event(user_id=MASTER_ID)
        await run_handler(say.say_instructed, fake_bot, event, arg="指令 正文")
        assert fake_mlx_audio["generate_audio"][0]["instruct"] == "指令"
        assert fake_mlx_audio["generate_audio"][0]["text"] == "正文"

    async def test_no_argument_explains_usage(self, fake_bot, make_group_event):
        """没参数时回一条走人，不去跑 TTS"""
        event = make_group_event(user_id=MASTER_ID)
        assert await run_handler(say.say_instructed, fake_bot, event) is True
        assert only_text(fake_bot)
        assert "send_group_msg" not in fake_bot.called_apis

    async def test_single_word_is_treated_as_missing_text(
        self, fake_bot, make_group_event
    ):
        """split(maxsplit=1) 只切出一段的话正文就是空的，走的是同一条收场路径"""
        event = make_group_event(user_id=MASTER_ID)
        await run_handler(say.say_instructed, fake_bot, event, arg="只有指令")
        assert only_text(fake_bot)
        assert "send_group_msg" not in fake_bot.called_apis

    async def test_text_over_1000_is_rejected(self, fake_bot, make_group_event):
        event = make_group_event(user_id=MASTER_ID, message_id=8)
        await run_handler(say.say_instructed, fake_bot, event, arg="指令 " + "b" * 1001)
        assert emoji_likes(fake_bot) == [(8, "424")]
        assert only_text(fake_bot)
        assert "send_group_msg" not in fake_bot.called_apis

    async def test_text_of_exactly_1000_is_allowed(
        self, fake_bot, make_group_event, fake_mlx_audio
    ):
        event = make_group_event(user_id=MASTER_ID)
        await run_handler(say.say_instructed, fake_bot, event, arg="指令 " + "b" * 1000)
        calls = fake_mlx_audio["generate_audio"]
        assert "".join(call["text"] for call in calls) == "b" * 1000
        assert all(len(call["text"]) <= say.TTS_CHUNK_LENGTH for call in calls)

    async def test_rest_of_the_line_is_the_text(
        self, fake_bot, make_group_event, fake_mlx_audio
    ):
        """maxsplit=1，所以正文里的空格会被完整保留"""
        event = make_group_event(user_id=MASTER_ID)
        await run_handler(say.say_instructed, fake_bot, event, arg="温柔 你 好 呀")
        assert fake_mlx_audio["generate_audio"][0]["text"] == "你 好 呀"


# ==========================================================================
# ai
# ==========================================================================
API_ENDPOINT = "/v1/chat/completions"


def chat_response(content: str) -> dict[str, Any]:
    """LM Studio / OpenAI 风格的 chat completion 返回体"""
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


def request_payload(router) -> dict[str, Any]:
    """最后一次 httpx 请求的 json body"""
    import json as _json

    return _json.loads(router.requests[-1].content)


class TestAiPureHelpers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("hello", "hello"),
            ("  hello  ", "hello"),
            ("a\x00b", "a b"),  # C0 控制字符换成空格
            ("a\x1fb", "a b"),
            ("a\x7fb", "a b"),
            ("a\tb\nc", "a b c"),
            ("a    b", "a b"),  # 连续空白压成一个
            ("", ""),
            # 不是字符串的一律当空串处理，别让上下文里的脏数据把请求带崩
            (None, ""),
            (123, ""),
            ([], ""),
            ({}, ""),
        ],
    )
    def test_sanitize_text(self, raw, expected):
        assert ai.sanitize_text(raw) == expected

    def test_remove_emoji(self):
        assert ai.remove_emoji("你好😀世界") == "你好世界"
        assert ai.remove_emoji("😀😀") == ""
        assert ai.remove_emoji("纯文本") == "纯文本"

    def test_constants_match_what_the_tests_assume(self):
        """本文件里硬编码的群号得和插件里的一致，不然下面几十条用例全在测空气"""
        from xiaozu_bot.utils.config import PROHIBITED_GROUPS

        # 三个插件共用这一份列表（ai / joy / say），插件里不该再有各自的副本
        assert BANNED_GROUP in PROHIBITED_GROUPS
        assert not hasattr(ai, "PROHIBITED_GROUP")
        # 主人身份走 SUPERUSER，插件里不该再有写死的号
        assert not hasattr(ai, "MASTER_ID")
        # 改端口、改路径都行，指到外网就不行
        assert ai.API_URL.startswith("http://127.0.0.1")


@pytest.fixture
def ai_context():
    """ai 的上下文是模块级全局 dict，用例之间必须互相隔离"""
    ai.context_map.clear()
    # 会话锁也是模块级的。正常收尾时它们会自己消失，这里兜住断言失败的用例
    ai._session_locks.clear()
    try:
        yield ai.context_map
    finally:
        ai.context_map.clear()
        ai._session_locks.clear()


AI_GROUP_SESSION = f"ob11:group:{DEFAULT_GROUP_ID}"
AI_PRIVATE_SESSION = f"ob11:private:{DEFAULT_USER_ID}"


class TestAiGuards:
    """还没轮到发请求就被挡下来的几条路径"""

    async def test_banned_group(self, ai_context, fake_bot, make_group_event, monkeypatch):
        monkeypatch.setattr(ai, "get_group_id", lambda event: BANNED_GROUP)
        event = make_group_event(message_id=2)
        assert await run_handler(ai.ai_cmd, fake_bot, event, arg="你好") is True
        assert emoji_likes(fake_bot) == [(2, "424")]
        assert sent_messages(fake_bot) == []
        assert ai_context == {}

    async def test_empty_input(self, ai_context, fake_bot, make_group_event):
        """空输入回一条就走，不建会话、不发请求"""
        assert await run_handler(ai.ai_cmd, fake_bot, make_group_event()) is True
        assert only_text(fake_bot)
        assert ai_context == {}

    async def test_emoji_only_input_is_empty_after_cleaning(
        self, ai_context, fake_bot, make_group_event
    ):
        """先去 emoji 再 sanitize，纯 emoji 就变成空串了，走的是同一条路"""
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="😀😀")
        assert only_text(fake_bot)
        assert ai_context == {}

    async def test_master_can_clear_context(
        self, ai_context, fake_bot, make_group_event
    ):
        """主人说 clear 就把上下文清干净并回一条（清没清干净是行为，回什么话不是）"""
        ai_context[AI_GROUP_SESSION] = [{"role": "user", "content": "旧的"}]
        event = make_group_event(user_id=MASTER_ID)
        assert await run_handler(ai.ai_cmd, fake_bot, event, arg="clear") is True
        assert only_text(fake_bot)
        assert ai_context == {}

    async def test_chinese_clear_keyword(self, ai_context, fake_bot, make_group_event):
        ai_context[AI_GROUP_SESSION] = [{"role": "user", "content": "旧的"}]
        event = make_group_event(user_id=MASTER_ID)
        await run_handler(ai.ai_cmd, fake_bot, event, arg="清空")
        assert ai_context == {}

    async def test_non_master_clear_falls_through_to_the_model(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        """不是主人的话 "clear" 只是一句普通的话，会真的发给模型"""
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("好的"))
        )
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="clear")
        assert request_payload(stub_httpx)["messages"][-1] == {
            "role": "user",
            "content": "clear",
        }
        assert sent_texts(fake_bot) == ["好的"]


class TestAiRequest:
    """构造请求体的逻辑"""

    @pytest.fixture
    def ok(self, stub_httpx, make_httpx_response):
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("回答"))
        )
        return stub_httpx

    async def test_first_turn_payload(self, ai_context, fake_bot, make_group_event, ok):
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        payload = request_payload(ok)
        assert payload["model"] == "qwen3.5-2b"
        assert payload["temperature"] == 0.7
        assert payload["messages"] == [
            {"role": "system", "content": ai.SYSTEM_PROMPT},
            {"role": "user", "content": "你好"},
        ]

    async def test_authorization_header(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert ok.requests[-1].headers["authorization"] == "Bearer lm-studio"

    @pytest.mark.parametrize("keyword", ["复杂", "困难", "推理", "难题"])
    async def test_difficulty_keywords_switch_model(
        self, keyword, ai_context, fake_bot, make_group_event, ok
    ):
        await run_handler(
            ai.ai_cmd, fake_bot, make_group_event(), arg=f"这题很{keyword}"
        )
        assert request_payload(ok)["model"] == ai.THINKING_MODEL

    async def test_ordinary_question_uses_the_small_model(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="今天天气如何")
        assert request_payload(ok)["model"] == ai.MODEL
        assert request_payload(ok)["model"] != ai.THINKING_MODEL

    async def test_only_one_request_is_made(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        """委托逻辑被 `if False and ...` 关掉了，回复以 [委托 开头也不会二次请求"""
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("[委托: 帮我算]"))
        )
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert len(stub_httpx.requests) == 1
        assert sent_texts(fake_bot) == ["[委托: 帮我算]"]


class TestAiContext:
    """上下文的存、取、裁剪"""

    @pytest.fixture
    def ok(self, stub_httpx, make_httpx_response):
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("回答"))
        )
        return stub_httpx

    async def test_group_session_id(self, ai_context, fake_bot, make_group_event, ok):
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert list(ai_context) == [AI_GROUP_SESSION]

    async def test_private_session_id(
        self, ai_context, fake_bot, make_private_event, ok
    ):
        await run_handler(ai.ai_cmd, fake_bot, make_private_event(), arg="你好")
        assert list(ai_context) == [AI_PRIVATE_SESSION]

    async def test_group_context_is_shared_by_everyone_in_the_group(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        """群会话按群号分，不按人分 —— 同群不同人共用一段上下文"""
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(user_id=1), arg="你好")
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(user_id=2), arg="再问")
        assert len(ai_context[AI_GROUP_SESSION]) == 4

    async def test_turn_is_appended_after_a_successful_reply(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert ai_context[AI_GROUP_SESSION] == [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "回答"},
        ]

    async def test_history_stores_exactly_what_was_sent(
        self,
        ai_context,
        fake_bot,
        make_group_event,
        stub_httpx,
        make_httpx_response,
    ):
        """上下文只记录真正发出去的内容：发送前会去掉 emoji，存进去的也得是去完的那份。

        以前 history.append 用的是模型原文，下一轮会把群里从没出现过的 emoji 版
        回放给模型 —— 上下文与真实对话不一致，模型还会以为自己发过表情。
        """
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("你好😀世界"))
        )
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")

        assert sent_texts(fake_bot) == ["你好世界"]
        assert ai_context[AI_GROUP_SESSION][-1] == {
            "role": "assistant",
            "content": "你好世界",
        }

        # 下一轮真正回放的也是这一条，emoji 不该从上下文里复活。
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="再问一句")
        replayed = [m["content"] for m in request_payload(stub_httpx)["messages"]]
        assert "你好世界" in replayed
        assert all("😀" not in text for text in replayed)

    async def test_history_is_replayed_on_the_next_call(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="再问一句")
        assert request_payload(ok)["messages"] == [
            {"role": "system", "content": ai.SYSTEM_PROMPT},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "回答"},
            {"role": "user", "content": "再问一句"},
        ]

    async def test_history_is_trimmed_to_max_turns(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        """MAX_TURNS=5，一轮两条，所以最多留 10 条"""
        session = AI_GROUP_SESSION
        ai_context[session] = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"旧{i}"}
            for i in range(12)
        ]
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="新问题")

        # 请求里只带最近 10 条历史
        sent = request_payload(ok)["messages"]
        assert len(sent) == 12  # system + 10 条历史 + 当前提问
        assert sent[1]["content"] == "旧2"
        # 存下来的也裁到 10 条，最后两条是这一轮
        assert len(ai_context[session]) == ai.MAX_TURNS * 2
        assert ai_context[session][-2:] == [
            {"role": "user", "content": "新问题"},
            {"role": "assistant", "content": "回答"},
        ]

    async def test_history_below_the_limit_is_not_trimmed(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        session = AI_GROUP_SESSION
        ai_context[session] = [{"role": "user", "content": f"旧{i}"} for i in range(4)]
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="新问题")
        assert len(ai_context[session]) == 6

    async def test_dirty_history_entries_are_filtered_out(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        """content 不是字符串、或者只有空白的历史条目不发给模型"""
        session = AI_GROUP_SESSION
        ai_context[session] = [
            {"role": "user", "content": None},
            {"role": "assistant", "content": "   "},
            {"role": "user", "content": 123},
            {"role": "assistant", "content": "留下我"},
        ]
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="新问题")
        assert request_payload(ok)["messages"] == [
            {"role": "system", "content": ai.SYSTEM_PROMPT},
            {"role": "assistant", "content": "留下我"},
            {"role": "user", "content": "新问题"},
        ]
        # 脏数据只是不发出去，并没有从 context_map 里清掉
        assert len(ai_context[session]) == 6


    async def test_expired_context_is_dropped_before_the_request(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        """30 分钟没人说话就该失忆，哪怕期间没有别的请求触发回收。

        以前先把 _last_seen 刷新成"现在"再读历史，于是这一句被当成活跃会话，
        上一轮的内容又被发给了模型；回复之后的回收把它删掉，但已经晚了。
        """
        session = AI_GROUP_SESSION
        ai_context[session] = [
            {"role": "user", "content": "上一轮"},
            {"role": "assistant", "content": "旧回答"},
        ]
        ai._last_seen[session] = time.time() - ai.CONTEXT_IDLE_TTL - 60
        try:
            await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="新问题")

            assert request_payload(ok)["messages"] == [
                {"role": "system", "content": ai.SYSTEM_PROMPT},
                {"role": "user", "content": "新问题"},
            ]
        finally:
            ai._last_seen.clear()

    async def test_fresh_context_is_still_replayed(
        self, ai_context, fake_bot, make_group_event, ok
    ):
        """没过期的会话照旧带上下文，别把 TTL 当成"每轮都清空"。"""
        session = AI_GROUP_SESSION
        ai_context[session] = [{"role": "user", "content": "上一轮"}]
        ai._last_seen[session] = time.time() - 10
        try:
            await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="新问题")
        finally:
            ai._last_seen.clear()

        assert [m["content"] for m in request_payload(ok)["messages"]] == [
            ai.SYSTEM_PROMPT,
            "上一轮",
            "新问题",
        ]


class _GatedResponse:
    """并发用例的 httpx.Response 替身：ai 只用到 raise_for_status / json。"""

    def __init__(self, content: str) -> None:
        self.status_code = 200
        self._content = content

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": self._content}}]}


class TestAiConcurrency:
    """一轮 = 读历史 → 请求模型 → 写回，中间隔着最长 60 秒的 await"""

    async def test_two_turns_of_one_session_are_serialized(
        self, ai_context, fake_bot, make_group_event, monkeypatch
    ):
        """同会话两轮必须串行，后一轮要能看见前一轮。

        以前没有锁：两轮都读到同一份历史，后一轮的请求里没有前一轮的问答，
        写回时还会互相打架。群里两个人连着发 *ai 就能撞上（模型那边最长等
        60 秒，撞上的概率不低）。
        """
        payloads: list[list[dict[str, Any]]] = []
        first_started = asyncio.Event()
        release = asyncio.Event()

        async def fake_request(method, url, **kwargs):
            # 请求体是这条用例的全部内容；URL / 头部由别的用例钉
            payloads.append(kwargs["json"]["messages"])
            if len(payloads) == 1:
                first_started.set()
                await release.wait()
            return _GatedResponse("回答")

        monkeypatch.setattr(ai, "async_request", fake_request)

        first = asyncio.create_task(
            run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="第一问")
        )
        await asyncio.wait_for(first_started.wait(), 5)
        second = asyncio.create_task(
            run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="第二问")
        )
        await asyncio.sleep(0.05)
        assert len(payloads) == 1, "第一轮还没写回，第二轮就发请求了"

        release.set()
        assert list(await asyncio.wait_for(asyncio.gather(first, second), 10)) == [
            True,
            True,
        ]

        # 第二轮带上了第一轮的问答，说明它拿到的不是并发之前那份历史
        assert [m["content"] for m in payloads[1]] == [
            ai.SYSTEM_PROMPT,
            "第一问",
            "回答",
            "第二问",
        ]
        # 两轮都留在上下文里，role 严格交替、一条不少
        stored = ai_context[AI_GROUP_SESSION]
        assert [m["role"] for m in stored] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert [m["content"] for m in stored] == ["第一问", "回答", "第二问", "回答"]
        # 一个群一把锁，用完就删，不然进程越跑越多
        assert ai._session_locks == {}

    async def test_different_sessions_do_not_block_each_other(
        self,
        ai_context,
        fake_bot,
        make_group_event,
        make_private_event,
        monkeypatch,
    ):
        """锁必须按会话：一个群在等模型，别的群照常发请求"""
        payloads: list[str] = []
        group_started = asyncio.Event()
        release = asyncio.Event()

        async def fake_request(method, url, **kwargs):
            content = kwargs["json"]["messages"][-1]["content"]
            payloads.append(content)
            if content == "群里的问题":
                group_started.set()
                await release.wait()
            return _GatedResponse("回答")

        monkeypatch.setattr(ai, "async_request", fake_request)

        group_turn = asyncio.create_task(
            run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="群里的问题")
        )
        await asyncio.wait_for(group_started.wait(), 5)

        private_turn = asyncio.create_task(
            run_handler(ai.ai_cmd, fake_bot, make_private_event(), arg="私聊的问题")
        )
        assert await asyncio.wait_for(private_turn, 5) is True
        assert payloads == ["群里的问题", "私聊的问题"]

        release.set()
        assert await asyncio.wait_for(group_turn, 10) is True
        assert ai._session_locks == {}


class TestAiResponseParsing:
    async def test_message_content_format(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("  带空格  "))
        )
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert sent_texts(fake_bot) == ["带空格"]

    async def test_choice_text_fallback(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        stub_httpx.post(
            API_ENDPOINT,
            make_httpx_response(200, json={"choices": [{"text": "老格式"}]}),
        )
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert sent_texts(fake_bot) == ["老格式"]

    async def test_top_level_response_fallback(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json={"response": "顶层字段"})
        )
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert sent_texts(fake_bot) == ["顶层字段"]

    async def test_emoji_are_stripped_from_the_reply(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("好的😀"))
        )
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert sent_texts(fake_bot) == ["好的"]

    async def test_all_emoji_reply_becomes_empty(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        """全是 emoji 的回复被清空之后仍要回一条非空消息（空消息 OneBot 会拒），
        但这一轮不算回答过，不能写进上下文。

        以前是先 append 再判空：模型没说出口的那串 emoji 被记成了助手发言，
        下一轮又原样发回给模型。
        """
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("😀😀"))
        )
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert only_text(fake_bot)
        assert ai_context[AI_GROUP_SESSION] == []


class TestAiErrors:
    async def test_http_error_status_is_reported(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        stub_httpx.post(API_ENDPOINT, make_httpx_response(500, text="boom"))
        assert (
            await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
            is True
        )
        assert "请求失败" in only_text(fake_bot)
        assert ai_context == {AI_GROUP_SESSION: []}

    async def test_connection_error_is_reported(
        self, ai_context, fake_bot, make_group_event, stub_httpx
    ):
        stub_httpx.post(API_ENDPOINT, httpx.ConnectError("连不上"))
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert "请求失败" in only_text(fake_bot)

    async def test_non_json_body_is_reported_once(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        """非 JSON 响应只回一条能看懂的消息。

        以前这个 finish 写在 try 里：`Matcher.finish()` 是「先 send 再抛
        FinishedException」，而 FinishedException 是 Exception 的子类，于是被
        同一个 try 的 `except Exception` 兜住，又 finish 一次，把异常名当错误
        信息发出去 —— 用户连收两条，真正的原因还被覆盖了。
        """
        stub_httpx.post(API_ENDPOINT, make_httpx_response(200, text="<html>not json"))
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        texts = sent_texts(fake_bot)
        assert len(texts) == 1, "只该回一条，第二条说明 finish 又被 except 兜住了"
        assert "非JSON" in texts[0]
        assert "FinishedException" not in texts[0]

    async def test_unparseable_payload_is_reported_once(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        """同上：`无法解析 API 返回` 那条也不能被自己的 except 再追发一条"""
        stub_httpx.post(API_ENDPOINT, make_httpx_response(200, json={"choices": []}))
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        texts = sent_texts(fake_bot)
        assert len(texts) == 1
        assert "无法解析" in texts[0]
        assert "FinishedException" not in texts[0]

    async def test_context_map_does_not_grow_without_bound(self) -> None:
        """长期没人说话的会话要被回收。

        context_map 以前只增不减（只有管理员手动 clear 才会删），每个用过
        .ai 的群都会永久留一条记录。
        """
        ai.context_map.clear()
        ai._last_seen.clear()
        try:
            ai.context_map["old"] = []
            ai._last_seen["old"] = time.time() - ai.CONTEXT_IDLE_TTL - 1
            ai.context_map["fresh"] = []
            ai._last_seen["fresh"] = time.time()

            ai._evict_idle_sessions()

            assert "old" not in ai.context_map
            assert "old" not in ai._last_seen
            assert "fresh" in ai.context_map
        finally:
            ai.context_map.clear()
            ai._last_seen.clear()

    async def test_超出会话上限时只裁掉最旧的而不是全删(self) -> None:
        """回归：超上限分支以前把 cutoff 设成 time.time()。

        真实调用里 `_last_seen` 的时间戳必然早于回收时刻，于是 `seen < cutoff`
        对整个表都成立，一次回收会把所有会话（含刚说完话的这个群）清空，
        表现是每轮都失忆。这里用略早的时间戳复现真实时序，避免浮点相等掩盖问题。
        """
        ai.context_map.clear()
        ai._last_seen.clear()
        try:
            now = time.time()
            for i in range(ai.CONTEXT_MAX_SESSIONS + 20):
                ai.context_map[f"g{i}"] = []
                ai._last_seen[f"g{i}"] = now - 1.0 + i * 0.0001

            ai._evict_idle_sessions()

            assert len(ai.context_map) == ai.CONTEXT_MAX_SESSIONS
            # 最新的会话必须留着，被裁的是最久没说话的那批
            newest = f"g{ai.CONTEXT_MAX_SESSIONS + 19}"
            assert newest in ai.context_map
            assert "g0" not in ai.context_map
        finally:
            ai.context_map.clear()
            ai._last_seen.clear()

    async def test_failed_turn_is_not_written_to_the_context(
        self, ai_context, fake_bot, make_group_event, stub_httpx, make_httpx_response
    ):
        """请求失败时上下文只多了个空 list，不会记下这一轮"""
        stub_httpx.post(API_ENDPOINT, make_httpx_response(500))
        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")
        assert ai_context[AI_GROUP_SESSION] == []

class _LogCapture:
    """接管 ai 模块的 logger，记录每条日志的级别与参数。"""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, tuple]] = []

    def __getattr__(self, level: str) -> Callable[..., None]:
        def _log(message: Any = "", *args: Any, **_kwargs: Any) -> None:
            self.records.append((level, str(message), args))

        return _log

    @property
    def text(self) -> str:
        return "\n".join(
            f"{level} {message} {args}" for level, message, args in self.records
        )


class TestAiLogging:
    """DEBUG 日志里不能出现聊天原文：日志可能落盘或转发出去。"""

    async def test_debug_log_does_not_echo_the_messages(
        self,
        ai_context,
        fake_bot,
        make_group_event,
        stub_httpx,
        make_httpx_response,
        monkeypatch,
    ):
        capture = _LogCapture()
        monkeypatch.setattr(ai, "logger", capture)
        stub_httpx.post(
            API_ENDPOINT, make_httpx_response(200, json=chat_response("回答"))
        )
        ai.context_map[AI_GROUP_SESSION] = [
            {"role": "user", "content": "HISTORY-SECRET"}
        ]

        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="NEW-SECRET")

        assert capture.records, "至少要留一条调试日志"
        assert "HISTORY-SECRET" not in capture.text
        assert "NEW-SECRET" not in capture.text
        # 规模信息还在，排查问题时够用
        assert any(level == "debug" for level, _, _ in capture.records)

    async def test_error_response_body_is_not_dumped(
        self, ai_context, fake_bot, make_group_event, stub_httpx,
        make_httpx_response, monkeypatch,
    ):
        capture = _LogCapture()
        monkeypatch.setattr(ai, "logger", capture)
        stub_httpx.post(
            API_ENDPOINT,
            make_httpx_response(200, text="not json SECRET-BODY"),
        )

        await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg="你好")

        assert "SECRET-BODY" not in capture.text


# ==========================================================================
# guess —— 纯逻辑部分
# ==========================================================================
class TestGuessFormalize:
    """formalize：把用户输入和答案都归一化到能比较的形式"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Loopy Lagoon", "loopylagoon"),
            ("SEEING IS BELIEVING", "seeingisbelieving"),
            ("Java's Crypt", "javascrypt"),
            ("Rightside-Down Cavern", "rightsidedowncavern"),
            ("a.b,c-d'e!f", "abcdef"),
            ("你好，世界！", "你好世界"),
            ("等一下……", "等一下"),
            ("句号。", "句号"),
            ("a:b：c", "abc"),
            ("a+b_c", "abc"),
            ("多\n行", "多行"),
            ("", ""),
        ],
    )
    def test_strips_and_lowercases(self, raw, expected):
        assert guess.formalize(raw) == expected

    def test_characters_outside_the_table_survive(self):
        """删除表是写死的一串，表外的符号原样保留（挨个试一遍，不用一符号一个用例）"""
        for char in ["/", "?", "（", "）", "、", "*"]:
            assert guess.formalize(f"a{char}b") == f"a{char}b", char

    def test_is_idempotent(self):
        for raw in ["Loopy Lagoon", "Java's Crypt", "你好，世界！"]:
            once = guess.formalize(raw)
            assert guess.formalize(once) == once


class TestGuessTables:
    """import 期从 data.maps 生成的 accepted 表"""

    def test_bank_shape(self):
        """题库每条都得有那三个字段、答案不重样。

        原来还钉了 `len(maps) == 122` —— 加一张图就得回来改数字，
        而条数不是行为，重复答案和缺字段才是。
        """
        from xiaozu_bot.plugins.guess.data import maps

        assert maps, "题库表不能是空的"
        answers = [entry["answer"] for entry in maps]
        assert len(set(answers)) == len(answers), (
            "答案不能重样，重了 accepted 会互相覆盖"
        )

        for entry in maps:
            assert set(entry) == {"file_path", "answer", "alias"}
            assert entry["answer"] and entry["alias"]

    def test_accepted_holds_the_normalized_answer_and_every_alias(self):
        """每条答案的「全名 + 所有别名」归一化之后都要在 accepted 里。

        这一条同时盖掉了以前三个单独的用例：写全名算对、别名里的大写
        （VVVVVV）归一化之后才认得出来、同一个别名（崩坏）挂在两个答案下
        互不干扰 —— 而且是遍历整张表，以后再加这种别名不用补用例。
        """
        from xiaozu_bot.plugins.guess.data import maps

        for entry in maps:
            tokens = guess.accepted[entry["answer"]]
            assert guess.formalize(entry["answer"]) in tokens
            for alias in entry["alias"]:
                assert guess.formalize(alias) in tokens, (entry["answer"], alias)
                # 存的一定是归一化后的形式，原样的大写别名不该混进来
                if alias != guess.formalize(alias):
                    assert alias not in tokens


class TestGuessGetId:
    def test_session_id_is_group_prefixed_or_a_bare_user_id(
        self, make_group_event, make_private_event
    ):
        """群会话带 g 前缀，私聊就是光秃秃的 QQ 号 —— 两个分支一起看，免得只对一半"""
        assert guess.getid(make_group_event()) == "g" + str(DEFAULT_GROUP_ID)
        assert guess.getid(make_private_event()) == str(DEFAULT_USER_ID)


def make_rgb(pixels: list[tuple[int, int, int]], size: tuple[int, int]) -> Image.Image:
    image = Image.new("RGB", size)
    image.putdata(pixels)
    return image


class TestGuessVariance:
    """get_variance / isnonsense：判断裁出来的一块是不是纯色废图"""

    def test_solid_colour_has_zero_variance(self):
        image = Image.new("RGB", (8, 8), (17, 42, 200))
        assert guess.get_variance(image) == (0.0, 0.0, 0.0)

    def test_two_pixel_variance(self):
        """两个像素时方差是 (Δ/2)²"""
        image = make_rgb([(0, 0, 0), (20, 40, 60)], (2, 1))
        assert guess.get_variance(image) == (100.0, 400.0, 900.0)

    def test_channels_are_independent(self):
        image = make_rgb([(0, 5, 5), (20, 5, 5)], (2, 1))
        assert guess.get_variance(image) == (100.0, 0.0, 0.0)

    def test_threshold_is_strictly_less_than_300(self):
        """三个通道各 100，加起来正好 300，`< 300` 不成立 → 不算废图"""
        image = make_rgb([(0, 0, 0), (20, 20, 20)], (2, 1))
        assert sum(guess.get_variance(image)) == 300.0
        assert guess.isnonsense(image) is False

    def test_just_below_the_threshold_is_nonsense(self):
        image = make_rgb([(0, 0, 0), (20, 20, 18)], (2, 1))
        assert sum(guess.get_variance(image)) == 281.0
        assert guess.isnonsense(image) is True

    def test_solid_colour_is_nonsense(self):
        assert guess.isnonsense(Image.new("RGB", (4, 4), (200, 200, 200))) is True

    def test_grayscale_image_crashes(self):
        """L 模式只有一个波段，解不出 RGB 三个方差，直接 ValueError

        题库里只要混进一张灰度图，*guess_start 就会炸在这里。
        （以前是逐像素取 p[0] 抛 TypeError，换成 ImageStat 之后变成解包失败。）
        """
        with pytest.raises(ValueError, match="unpack"):
            guess.get_variance(Image.new("L", (4, 4), 128))

    def test_alpha_channel_is_ignored(self):
        """RGBA 只看前三个波段，alpha 再怎么变都不影响判定"""
        opaque = Image.new("RGBA", (2, 1))
        opaque.putdata([(0, 0, 0, 255), (20, 40, 60, 255)])
        transparent = Image.new("RGBA", (2, 1))
        transparent.putdata([(0, 0, 0, 0), (20, 40, 60, 255)])

        assert guess.get_variance(opaque) == (100.0, 400.0, 900.0)
        assert guess.get_variance(transparent) == (100.0, 400.0, 900.0)


class TestGuessListFiles:
    async def test_missing_folder_returns_empty(self, tmp_path):
        assert await guess._list_files(tmp_path / "nope") == []

    async def test_lists_only_files(self, tmp_path):
        (tmp_path / "a.png").write_bytes(b"x")
        (tmp_path / "b.png").write_bytes(b"x")
        (tmp_path / "sub").mkdir()
        assert sorted(await guess._list_files(tmp_path)) == ["a.png", "b.png"]

    async def test_empty_folder_returns_empty(self, tmp_path):
        return_value = await guess._list_files(tmp_path)
        assert return_value == []


def half_and_half(path: Path, size: int = 200) -> Path:
    """造一张左半黑右半白的图，任何跨越中线的裁剪都不会被判成废图"""
    image = Image.new("RGB", (size, size), (0, 0, 0))
    image.paste(Image.new("RGB", (size // 2, size), (255, 255, 255)), (size // 2, 0))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return path


def two_tone(
    path: Path,
    left: tuple[int, int, int],
    right: tuple[int, int, int],
    size: int = 200,
) -> Path:
    """左半 / 右半各一种颜色，用来分辨两道题各自的裁剪图"""
    image = Image.new("RGB", (size, size), left)
    image.paste(Image.new("RGB", (size // 2, size), right), (size // 2, 0))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return path


async def open_private_guess(
    guess_env: Any, fake_bot: FakeBot, event: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, str, Path, bytes]:
    """在私聊里出好第一道题，并备好第二道题。

    返回 (存储, 会话 id, 裁剪图路径, 这张图的内容)。调用方触发第二次出题时
    内部的 _pick_random_shot 会返回新题，所以两次的答案和图都不一样。
    """
    store, data_dir, pictures_dir = guess_env
    picks = [
        (
            {"file_path": "Old", "answer": "旧题 Old", "alias": []},
            two_tone(data_dir / "Old" / "shot.png", (0, 0, 0), (255, 255, 255)),
        ),
        (
            {"file_path": "New", "answer": "新题 New", "alias": []},
            two_tone(data_dir / "New" / "shot.png", (255, 0, 0), (0, 255, 0)),
        ),
    ]

    async def pick(_matcher):
        return picks.pop(0)

    monkeypatch.setattr(guess, "_pick_random_shot", pick)
    monkeypatch.setattr(random, "randint", lambda a, b: 0)

    session = guess.getid(event)
    store.set(f"{guess.COOLDOWN_PREFIX}{session}", "OLD", ex=30)
    assert await run_handler(guess.guess_start_ultra, fake_bot, event) is True

    picture = pictures_dir / f"{session}.png"
    return store, session, picture, picture.read_bytes()


class TestGuessCropAndSave:
    """_crop_and_save：随机裁一块，躲开纯色区域"""

    def test_returns_the_box_and_writes_the_file(self, tmp_path, monkeypatch):
        source = half_and_half(tmp_path / "src.png")
        out = tmp_path / "out" / "crop.png"
        monkeypatch.setattr(random, "randint", lambda a, b: 68)

        box = guess._crop_and_save(source, 64, 64, out)
        assert box == (68, 68, 132, 132)
        assert out.exists()
        assert image_size(out) == (64, 64)

    def test_informative_crop_stops_after_one_try(self, tmp_path, monkeypatch):
        source = half_and_half(tmp_path / "src.png")
        calls: list[tuple[int, int]] = []
        monkeypatch.setattr(
            random, "randint", lambda a, b: (calls.append((a, b)), 68)[1]
        )

        guess._crop_and_save(source, 64, 64, tmp_path / "out.png")
        assert calls == [(0, 136), (0, 136)]  # 一轮两次（left / top）就够了

    def test_solid_image_exhausts_the_retries(self, tmp_path, monkeypatch):
        """整张纯色时每次裁出来都是废图，重试满 MAX_CROP_RETRIES 次后用最后一次的结果"""
        source = tmp_path / "solid.png"
        Image.new("RGB", (200, 200), (7, 7, 7)).save(source)
        calls: list[int] = []
        monkeypatch.setattr(random, "randint", lambda a, b: (calls.append(1), 0)[1])

        box = guess._crop_and_save(source, 64, 64, tmp_path / "out.png")
        assert len(calls) == guess.MAX_CROP_RETRIES * 2 == 40
        assert box == (0, 0, 64, 64)

    def test_crop_larger_than_the_image(self, tmp_path, monkeypatch):
        """裁剪框比原图还大时 `max(0, w - cw)` 兜住了 randint 的空区间"""
        source = tmp_path / "small.png"
        Image.new("RGB", (32, 32), (200, 0, 0)).save(source)
        ranges: list[tuple[int, int]] = []
        monkeypatch.setattr(
            random, "randint", lambda a, b: (ranges.append((a, b)), 0)[1]
        )

        out = tmp_path / "out.png"
        box = guess._crop_and_save(source, 64, 64, out)
        assert ranges == [(0, 0), (0, 0)]
        assert box == (0, 0, 64, 64)
        assert image_size(out) == (64, 64)  # 不足的部分 PIL 补黑边

    def test_creates_missing_output_directory(self, tmp_path, monkeypatch):
        source = half_and_half(tmp_path / "src.png")
        monkeypatch.setattr(random, "randint", lambda a, b: 68)
        out = tmp_path / "deep" / "nested" / "crop.png"
        guess._crop_and_save(source, 64, 64, out)
        assert out.exists()


class TestGuessPictureBackups:
    """出题中途的 .prev 备份：进程崩在复制与删除之间会留下孤儿文件"""

    def test_stale_backups_are_removed_but_questions_survive(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(guess, "PICTURES_DIR", tmp_path)
        orphan = tmp_path / "g1.png.prev"
        orphan.write_bytes(b"backup")
        orphan_answer = tmp_path / "g1_answer.jpg"
        orphan_answer.write_bytes(b"answer")
        orphan_crop = tmp_path / ".g1.123.abc.crop.png"
        orphan_crop.write_bytes(b"staged")
        question = tmp_path / "g1.png"
        question.write_bytes(b"question")

        assert guess._cleanup_stale_backups() == 3
        assert not orphan.exists()
        assert not orphan_answer.exists()
        assert not orphan_crop.exists()
        assert question.exists(), "清理只该动临时文件，不能把题图删了"

    def test_draw_answer_box_converts_rgba_to_jpeg(self, tmp_path):
        src = tmp_path / "rgba.png"
        Image.new("RGBA", (120, 80), (10, 20, 30, 128)).save(src)
        out = tmp_path / "ans.jpg"

        guess._draw_answer_box(src, "10 10 50 50", out)

        with Image.open(out) as im:
            assert im.format == "JPEG"
            assert im.size == (120, 80)

    def test_missing_directory_is_not_an_error(self, tmp_path, monkeypatch):
        """目录还没建（干净检出）时清理是空操作，不能把 import 打挂"""
        monkeypatch.setattr(guess, "PICTURES_DIR", tmp_path / "nope")
        assert guess._cleanup_stale_backups() == 0

    def test_snapshot_picture_keeps_original_in_place_and_cleanup_restores_missing_crop(
        self, tmp_path, patch_storage, monkeypatch
    ):
        store = patch_storage(guess)
        monkeypatch.setattr(guess, "PICTURES_DIR", tmp_path)

        active = tmp_path / "10002.png"
        active.write_bytes(b"active-crop")
        backup = guess._snapshot_picture(active)
        assert backup is not None
        assert active.exists() and active.read_bytes() == b"active-crop"
        assert backup.exists() and backup.read_bytes() == b"active-crop"

        # Simulate an interrupted replacement where only .prev survived for an active round.
        active.unlink()
        store.hset(guess.ANSWER_KEY, "10002", "旧题 Old")

        assert guess._cleanup_stale_backups() == 0
        assert active.exists() and active.read_bytes() == b"active-crop"
        assert not backup.exists()


# ==========================================================================
# guess —— 指令
# ==========================================================================
@pytest.fixture
def guess_env(patch_storage, monkeypatch, tmp_path):
    """给 guess 装一个完全跑在 tmp_path 上的题库 + 输出目录。

    返回 (存储, 题库根目录, 图片输出目录)。题库里放一张能过去噪判定的图，
    maps 只留一条，随机选到哪张都一样。
    """
    store = patch_storage(guess)
    data_dir = tmp_path / "bank"
    pictures_dir = tmp_path / "pictures"
    monkeypatch.setattr(guess, "DATA_DIR", data_dir)
    monkeypatch.setattr(guess, "PICTURES_DIR", pictures_dir)
    monkeypatch.setattr(
        guess,
        "maps",
        [{"file_path": "Fake/Level", "answer": "假图 Fake Level", "alias": ["假图"]}],
    )
    half_and_half(data_dir / "Fake" / "Level" / "shot.png")
    # 会话锁和出题占位都是模块级的：断言失败留下的残留不能漏给下一条用例。
    guess._session_locks.clear()
    guess._starting.clear()
    try:
        yield store, data_dir, pictures_dir
    finally:
        guess._session_locks.clear()
        guess._starting.clear()


class TestGuessCanStart:
    async def test_cooldown_does_not_block_starting_a_new_one(
        self, guess_env, fake_bot, make_group_event
    ):
        """45 秒键现在只用来挡「刚出题就认输」，不再挡出新题

        COOLDOWN_PREFIX 之所以还活着，是因为 handle_guess_giveup 那条分支在用它。
        哪天有人把这个判断加回 can_start，这条会最先红。
        """
        store, _, _ = guess_env
        session = "g" + str(DEFAULT_GROUP_ID)
        store.set(f"{guess.COOLDOWN_PREFIX}{session}", "x", ex=45)
        event = make_group_event(message_id=13)

        finished = await run_coro(
            fake_bot,
            event,
            lambda: guess.can_start(guess.guess_start, event),
        )
        assert finished is False
        assert fake_bot.calls == []

    async def test_open_question_in_a_group_blocks_a_new_one(
        self, guess_env, fake_bot, make_group_event
    ):
        store, _, _ = guess_env
        store.hset(guess.ANSWER_KEY, "g" + str(DEFAULT_GROUP_ID), "假图 Fake Level")
        event = make_group_event()

        finished = await run_coro(
            fake_bot, event, lambda: guess.can_start(guess.guess_start, event)
        )
        assert finished is True
        # 行为是「挡住 + 回一条」，提示怎么写不管
        assert only_text(fake_bot)
        # 挡住了就不该把旧题的答案冲掉
        assert (
            store.hget(guess.ANSWER_KEY, "g" + str(DEFAULT_GROUP_ID))
            == "假图 Fake Level"
        )

    async def test_nothing_answer_does_not_block(
        self, guess_env, fake_bot, make_group_event
    ):
        store, _, _ = guess_env
        store.hset(guess.ANSWER_KEY, "g" + str(DEFAULT_GROUP_ID), guess.NOTHING_ANSWER)
        event = make_group_event()

        finished = await run_coro(
            fake_bot, event, lambda: guess.can_start(guess.guess_start, event)
        )
        assert finished is False
        assert fake_bot.calls == []

    async def test_private_chat_is_never_blocked_by_an_open_question(
        self, guess_env, fake_bot, make_private_event
    ):
        """判断里带了 isinstance(event, GroupMessageEvent)，私聊可以套娃开新题

        （旧题的答案会被新题直接覆盖掉，看着不像有意为之。）
        """
        store, _, _ = guess_env
        store.hset(guess.ANSWER_KEY, str(DEFAULT_USER_ID), "假图 Fake Level")
        event = make_private_event()

        finished = await run_coro(
            fake_bot, event, lambda: guess.can_start(guess.guess_start, event)
        )
        assert finished is False


class TestGuessStart:
    @pytest.mark.parametrize(
        ("matcher_name", "crop"),
        [("guess_start", 256), ("guess_start_hard", 128), ("guess_start_ultra", 64)],
    )
    async def test_three_difficulties_use_different_crop_sizes(
        self, matcher_name, crop, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        _, _, pictures_dir = guess_env
        monkeypatch.setattr(random, "randint", lambda a, b: 0)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])

        matcher = getattr(guess, matcher_name)
        assert await run_handler(matcher, fake_bot, make_group_event()) is True

        out = pictures_dir / f"g{DEFAULT_GROUP_ID}.png"
        assert image_size(out) == (crop, crop)

    async def test_stores_answer_position_and_original(
        self, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        store, data_dir, _ = guess_env
        monkeypatch.setattr(random, "randint", lambda a, b: 10)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])
        session = "g" + str(DEFAULT_GROUP_ID)

        await run_handler(guess.guess_start_ultra, fake_bot, make_group_event())

        assert store.hget(guess.ANSWER_KEY, session) == "假图 Fake Level"
        assert store.hget(guess.ANSWER_POSITION_KEY, session) == "10 10 74 74"
        assert store.hget(guess.ANSWER_ORI_KEY, session) == str(
            data_dir / "Fake" / "Level" / "shot.png"
        )

    async def test_sets_a_45_second_cooldown(
        self, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        """出题会写一个 45 秒键，现在只有 handle_guess_giveup 会去读它"""
        store, _, _ = guess_env
        monkeypatch.setattr(random, "randint", lambda a, b: 0)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])
        session = "g" + str(DEFAULT_GROUP_ID)

        await run_handler(guess.guess_start_ultra, fake_bot, make_group_event())
        assert 0 < store.ttl(f"{guess.COOLDOWN_PREFIX}{session}") <= 45

    async def test_two_starts_in_a_row_are_allowed(
        self, guess_env, fake_bot, make_private_event, monkeypatch
    ):
        """同一个会话可以连着出两道题 —— 限频已经交给官方 API 那一层

        以前第二题会被 45 秒冷却挡回去一个 424。
        """
        store, _, _ = guess_env
        monkeypatch.setattr(random, "randint", lambda a, b: 0)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])
        session = str(DEFAULT_USER_ID)

        assert (
            await run_handler(guess.guess_start, fake_bot, make_private_event()) is True
        )
        assert (
            await run_handler(guess.guess_start, fake_bot, make_private_event()) is True
        )

        # 冷却键还在写（给认输用），但不再拦出新题
        assert store.ttl(f"{guess.COOLDOWN_PREFIX}{session}") > 0
        assert len(sent_texts(fake_bot)) == 2

    async def test_sends_the_crop_with_a_prompt(
        self, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        """出题那条消息要带上裁好的图、@ 出题人，而且不能把答案漏出去"""
        _, _, pictures_dir = guess_env
        monkeypatch.setattr(random, "randint", lambda a, b: 0)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])

        await run_handler(guess.guess_start_ultra, fake_bot, make_group_event())
        message = sent_messages(fake_bot)[0]
        assert message.extract_plain_text().strip()
        assert "假图 Fake Level" not in message.extract_plain_text()
        assert image_files(message)[0].endswith(f"g{DEFAULT_GROUP_ID}.png")
        assert MessageSegment.at(DEFAULT_USER_ID) in message

    async def test_private_session_uses_the_bare_user_id(
        self, guess_env, fake_bot, make_private_event, monkeypatch
    ):
        store, _, pictures_dir = guess_env
        monkeypatch.setattr(random, "randint", lambda a, b: 0)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])

        await run_handler(guess.guess_start_ultra, fake_bot, make_private_event())
        assert (pictures_dir / f"{DEFAULT_USER_ID}.png").exists()
        assert store.hget(guess.ANSWER_KEY, str(DEFAULT_USER_ID)) == "假图 Fake Level"

    async def test_two_concurrent_starts_in_one_group_are_serialized(
        self, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        """同群两人同时出题：检查与写答案必须成对，不能交叉。

        出题中间有好几个 await，谁都能在对方写答案前通过 can_start，
        后写的那次会覆盖先出的那道题 —— 群里两张题图只有一个答案。
        """
        order: list[str] = []
        finished_texts: list[str | None] = []

        from nonebot.exception import FinishedException

        async def fake_can_start(matcher, event):
            order.append("check")
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        async def fake_start(bot, size, matcher, event):
            order.append("start")
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        async def fake_finish(text=None, **kwargs):
            finished_texts.append(text)
            raise FinishedException

        monkeypatch.setattr(guess, "can_start", fake_can_start)
        monkeypatch.setattr(guess, "guessstart", fake_start)
        monkeypatch.setattr(guess.guess_start, "finish", fake_finish)

        handler = guess.guess_start.handlers[0].call
        event = make_group_event()

        await asyncio.gather(
            handler(fake_bot, event), handler(fake_bot, event), return_exceptions=True
        )

        # 第二个请求在 can_start 之前就被挡掉，不会再出一张图
        assert order == ["check", "start"]
        assert guess.OPEN_QUESTION_MESSAGE in finished_texts
        # 占位必须释放，否则这个群以后都出不了题
        assert guess.getid(event) not in guess._starting

    @staticmethod
    def _empty_bank(monkeypatch, entries: int = 40) -> list:
        """把 maps 换成 entries 条全都指向空目录的记录，返回被看过的目录列表。

        目录压根不存在和目录存在但空着，在 `_list_files` 里都是返回 []，
        这里直接用不存在的路径覆盖两种情况里更常见的那种。
        """
        monkeypatch.setattr(
            guess,
            "maps",
            [
                {"file_path": f"Empty/{i}", "answer": f"空 {i}", "alias": []}
                for i in range(entries)
            ],
        )
        looked_at: list = []
        real_list_files = guess._list_files

        async def counting_list_files(folder_path):
            looked_at.append(folder_path)
            return await real_list_files(folder_path)

        monkeypatch.setattr(guess, "_list_files", counting_list_files)
        return looked_at

    async def test_empty_question_bank_finishes_instead_of_spinning(
        self, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        """题库一张图都没有时要立刻收场，而且只把 maps 扫一遍。

        以前这里是 `while not file_names` 的死循环 —— 循环体里 await 的是
        to_thread，不抛异常也不超时，干净 clone 上一发 *guess_start
        就把整个事件循环卡死。
        """
        looked_at = self._empty_bank(monkeypatch)

        finished = await run_handler(guess.guess_start, fake_bot, make_group_event())

        # 「收场了」才是这个回归要钉的性质，收场时说了什么无所谓
        assert finished is True
        assert len(sent_texts(fake_bot)) == 1
        # 无放回：40 条每条恰好看一次，不多不少
        assert len(looked_at) == len(guess.maps) == 40
        assert len(set(looked_at)) == 40

    async def test_empty_question_bank_directory_that_exists_but_is_empty(
        self, guess_env, fake_bot, make_group_event
    ):
        """目录在、但里面被清空了，走的也是同一条收场路径"""
        _, data_dir, _ = guess_env
        for path in (data_dir / "Fake" / "Level").iterdir():
            path.unlink()

        finished = await run_handler(guess.guess_start, fake_bot, make_group_event())

        assert finished is True
        assert len(sent_texts(fake_bot)) == 1

    async def test_guess_test_also_finishes_on_empty_bank(
        self, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        """*guess_test 是第二个调用点，当初漏改的就是它。

        顺带钉住「把 Matcher 这个类本身传给 _pick_random_shot 也能 finish」
        ——handle_guess_test 传的是 guess_test 类而不是实例，靠的是
        `Matcher.finish` 本来就是 classmethod。
        """
        looked_at = self._empty_bank(monkeypatch)

        finished = await run_handler(guess.guess_test, fake_bot, make_group_event())

        assert finished is True
        assert len(sent_texts(fake_bot)) == 1
        assert len(looked_at) == 40

    async def test_sparse_bank_never_falsely_reports_empty(
        self, guess_env, monkeypatch
    ):
        """只填了一小部分的题库必须每次都能挑出题来。

        这就是无放回扫描的意义：中间那版是**有放回**地固定抽 50 次，
        40 条里只有 1 条有图的话，(39/40)**50 ≈ 28% 的概率会把「没抽中」
        误报成「题库是空的」。题库是一张一张截出来的，「只填了一部分」
        恰恰是它平时的状态，所以这个误判会真的发到群里。
        """
        _, data_dir, _ = guess_env
        monkeypatch.setattr(
            guess,
            "maps",
            [
                {"file_path": f"Empty/{i}", "answer": f"空 {i}", "alias": []}
                for i in range(39)
            ]
            + [
                {
                    "file_path": "Fake/Level",
                    "answer": "假图 Fake Level",
                    "alias": ["假图"],
                }
            ],
        )

        for _ in range(20):
            map_info, image_path = await guess._pick_random_shot(guess.guess_start)
            assert map_info["answer"] == "假图 Fake Level"
            assert image_path == data_dir / "Fake" / "Level" / "shot.png"


    async def test_send_failure_restores_the_previous_question(
        self, guess_env, fake_bot, make_private_event, monkeypatch
    ):
        """图没发出去就不能留下这道题：答案、冷却都要回到开题之前。

        以前先把答案和 45 秒冷却写进存储再发图。发图一失败（适配器断线、
        风控拦截），群里没人看到题，可这个群在冷却里、答案也是新的 ——
        下一个赢家按的是没见过的答案。私聊允许换题，所以旧答案要恢复。
        """
        store, _, _ = guess_env
        monkeypatch.setattr(random, "randint", lambda a, b: 0)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])

        # 私聊允许直接换题，所以这里存在"上一题还在"的情况
        event = make_private_event()
        session_id = guess.getid(event)
        cooldown_key = f"{guess.COOLDOWN_PREFIX}{session_id}"
        store.set(cooldown_key, "OLD", ex=30)
        store.hset(guess.ANSWER_KEY, session_id, "旧答案")
        store.hset(guess.ANSWER_POSITION_KEY, session_id, "1 2 3 4")
        store.hset(guess.ANSWER_ORI_KEY, session_id, "old.png")

        async def broken_send(*args, **kwargs):
            raise RuntimeError("适配器挂了")

        monkeypatch.setattr(guess, "send_image", broken_send)

        with pytest.raises(RuntimeError):
            await run_handler(guess.guess_start_ultra, fake_bot, event)

        assert store.hget(guess.ANSWER_KEY, session_id) == "旧答案"
        assert store.hget(guess.ANSWER_POSITION_KEY, session_id) == "1 2 3 4"
        assert store.get(cooldown_key) == "OLD"
        assert store.ttl(cooldown_key) > 0

    async def test_send_failure_without_a_previous_question_clears_the_keys(
        self, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        """本来没有题：失败后不能留下一个空壳答案，也不能留下一张没人见过的图。"""
        store, _, pictures_dir = guess_env
        monkeypatch.setattr(random, "randint", lambda a, b: 0)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])

        event = make_group_event()
        session_id = guess.getid(event)
        cooldown_key = f"{guess.COOLDOWN_PREFIX}{session_id}"

        async def broken_send(*args, **kwargs):
            raise RuntimeError("适配器挂了")

        monkeypatch.setattr(guess, "send_image", broken_send)

        with pytest.raises(RuntimeError):
            await run_handler(guess.guess_start_ultra, fake_bot, event)

        assert store.hget(guess.ANSWER_KEY, session_id) is None
        assert store.exists(cooldown_key) is False
        assert not (pictures_dir / f"{session_id}.png").exists()

    async def test_send_failure_keeps_the_picture_in_sync_with_the_answer(
        self, guess_env, fake_bot, make_private_event, monkeypatch
    ):
        """图没发出去时，磁盘上的裁剪图必须跟着答案一起回滚。

        旧实现只恢复三个 hash 字段和冷却，PICTURES_DIR 里留下的却是新题的
        裁剪图：私聊换题失败之后，"旧答案 + 新图"就被配在了一起 ——
        再发一次题图或认输框答案时，玩家看到的是另一道题。
        """
        event = make_private_event()
        store, session, picture, old_bytes = await open_private_guess(
            guess_env, fake_bot, event, monkeypatch
        )
        assert store.hget(guess.ANSWER_KEY, session) == "旧题 Old"
        position = store.hget(guess.ANSWER_POSITION_KEY, session)
        original = store.hget(guess.ANSWER_ORI_KEY, session)
        assert list(picture.parent.glob("*.prev")) == [], "发成功之后不该留备份"

        async def broken_send(*_args, **_kwargs):
            raise RuntimeError("适配器挂了")

        monkeypatch.setattr(guess, "send_image", broken_send)
        with pytest.raises(RuntimeError):
            await run_handler(guess.guess_start_ultra, fake_bot, event)

        assert store.hget(guess.ANSWER_KEY, session) == "旧题 Old"
        assert store.hget(guess.ANSWER_POSITION_KEY, session) == position
        assert store.hget(guess.ANSWER_ORI_KEY, session) == original
        assert picture.read_bytes() == old_bytes, "图必须和恢复后的答案还是同一题"
        assert list(picture.parent.glob("*.prev")) == []

    async def test_crop_failure_keeps_the_previous_picture(
        self, guess_env, fake_bot, make_private_event, monkeypatch
    ):
        """裁图自己炸了也不能把上一题的图弄丢（新图是直接从旧图上覆写的）"""
        event = make_private_event()
        store, session, picture, old_bytes = await open_private_guess(
            guess_env, fake_bot, event, monkeypatch
        )

        def boom(*_args, **_kwargs):
            raise OSError("图坏了")

        monkeypatch.setattr(guess, "_crop_and_save", boom)
        with pytest.raises(OSError):
            await run_handler(guess.guess_start_ultra, fake_bot, event)

        assert store.hget(guess.ANSWER_KEY, session) == "旧题 Old"
        assert picture.read_bytes() == old_bytes
        assert list(picture.parent.glob("*.prev")) == []

    async def test_backup_failure_aborts_replacement_and_preserves_old_picture(
        self, guess_env, fake_bot, make_private_event, monkeypatch
    ):
        event = make_private_event()
        store, session, picture, old_bytes = await open_private_guess(
            guess_env, fake_bot, event, monkeypatch
        )

        def broken_snapshot(_path: Path) -> Path | None:
            raise OSError("backup failed")

        monkeypatch.setattr(guess, "_snapshot_picture", broken_snapshot)
        with pytest.raises(OSError):
            await run_handler(guess.guess_start_ultra, fake_bot, event)

        assert store.hget(guess.ANSWER_KEY, session) == "旧题 Old"
        assert picture.exists()
        assert picture.read_bytes() == old_bytes


class TestGuessAnswer:
    """*guess <答案>"""

    @pytest.fixture
    def started(self, guess_env, tmp_path, monkeypatch):
        """伪造一道已经出好的题：答案、原图路径、裁剪坐标都写进存储。

        accepted 是 import 期从真题库生成的，假答案得手动加一条进去，
        加法和 __init__.py 里那段推导式保持一致（答案全名也算对）。
        """
        store, _, pictures_dir = guess_env
        session = "g" + str(DEFAULT_GROUP_ID)
        answer = "假图 Fake Level"
        original = half_and_half(tmp_path / "original.png")
        pictures_dir.mkdir(parents=True, exist_ok=True)
        (pictures_dir / f"{session}.png").write_bytes(b"question crop")
        store.hset(guess.ANSWER_KEY, session, answer)
        store.hset(guess.ANSWER_ORI_KEY, session, str(original))
        store.hset(guess.ANSWER_POSITION_KEY, session, "10 10 74 74")
        monkeypatch.setitem(
            guess.accepted, answer, {guess.formalize(answer), guess.formalize("假图")}
        )
        return store, session, pictures_dir

    async def test_no_open_question(self, guess_env, fake_bot, make_group_event):
        store, _, _ = guess_env
        event = make_group_event(message_id=21)
        assert await run_handler(guess.guess, fake_bot, event, arg="假图") is True
        assert emoji_likes(fake_bot) == [(21, "10068")]
        assert store.get(guess.TOTAL_TRIES_KEY) is None

    async def test_finished_question_is_not_guessable(
        self, guess_env, fake_bot, make_group_event
    ):
        store, _, _ = guess_env
        store.hset(guess.ANSWER_KEY, "g" + str(DEFAULT_GROUP_ID), guess.NOTHING_ANSWER)
        event = make_group_event(message_id=22)
        await run_handler(guess.guess, fake_bot, event, arg="假图")
        assert emoji_likes(fake_bot) == [(22, "10068")]

    async def test_wrong_guess_counts_a_try_and_marks_the_message(
        self, started, fake_bot, make_group_event, monkeypatch
    ):
        store, session, _ = started
        monkeypatch.setattr(random, "randint", lambda a, b: 5)  # 不触发“给你看题”
        event = make_group_event(message_id=23)

        assert await run_handler(guess.guess, fake_bot, event, arg="别的图") is True
        assert emoji_likes(fake_bot) == [(23, "424")]
        assert store.get(guess.TOTAL_TRIES_KEY) == 1
        assert store.get(guess.TOTAL_RIGHT_KEY) is None
        assert store.hget(guess.ANSWER_KEY, session) == "假图 Fake Level"

    async def test_wrong_guess_sometimes_resends_the_crop(
        self, started, fake_bot, make_group_event, monkeypatch
    ):
        """十分之一的概率把题目图再贴一遍"""
        _, _, pictures_dir = started
        monkeypatch.setattr(random, "randint", lambda a, b: 1)
        await run_handler(guess.guess, fake_bot, make_group_event(), arg="别的图")
        message = sent_messages(fake_bot)[0]
        # 重发的是题图，答案还不能露
        assert image_files(message)[0].endswith(f"g{DEFAULT_GROUP_ID}.png")
        assert "假图 Fake Level" not in message.extract_plain_text()

    async def test_correct_full_answer(self, started, fake_bot, make_group_event):
        """猜对的标志是「把答案念出来」+ 三处状态变更，贺词怎么写不管"""
        store, session, pictures_dir = started
        assert (
            await run_handler(
                guess.guess, fake_bot, make_group_event(), arg="假图 Fake Level"
            )
            is True
        )
        message = sent_messages(fake_bot)[0]
        assert "假图 Fake Level" in message.extract_plain_text()
        assert image_files(message)[0].endswith(f"{session}_answer.jpg")
        # 结束时字段是真的被删掉，题图与临时答案图一并清理，不留大文件残留
        assert store.hget(guess.ANSWER_KEY, session) is None
        assert store.get(guess.TOTAL_TRIES_KEY) == 1
        assert store.get(guess.TOTAL_RIGHT_KEY) == 1
        assert not (pictures_dir / f"{session}_answer.jpg").exists()
        assert not (pictures_dir / f"{session}.png").exists()

    async def test_alias_is_accepted(self, started, fake_bot, make_group_event):
        store, session, _ = started
        await run_handler(guess.guess, fake_bot, make_group_event(), arg="假图")
        assert "假图 Fake Level" in sent_texts(fake_bot)[0]
        # 结束时字段是真的被删掉，不再留一条值为 NOTHING 的僵尸记录
        assert store.hget(guess.ANSWER_KEY, session) is None

    async def test_answer_is_normalized_before_comparing(
        self, started, fake_bot, make_group_event
    ):
        """大小写、空格、标点都会被 formalize 抹掉"""
        store, session, _ = started
        await run_handler(
            guess.guess, fake_bot, make_group_event(), arg="  假图 FAKE-LEVEL!  "
        )
        # 结束时字段是真的被删掉，不再留一条值为 NOTHING 的僵尸记录
        assert store.hget(guess.ANSWER_KEY, session) is None

    async def test_uppercase_alias_from_the_real_bank_is_accepted(
        self, guess_env, fake_bot, make_group_event, tmp_path
    ):
        """真题库里 VVVVVV 这个别名是大写的，归一化之后才认得出来"""
        store, _, _ = guess_env
        answer = "潜在的一切 Potential for Anything"
        session = "g" + str(DEFAULT_GROUP_ID)
        original = half_and_half(tmp_path / "pfa.png")
        store.hset(guess.ANSWER_KEY, session, answer)
        store.hset(guess.ANSWER_ORI_KEY, session, str(original))
        store.hset(guess.ANSWER_POSITION_KEY, session, "0 0 10 10")

        await run_handler(guess.guess, fake_bot, make_group_event(), arg="VVVVVV")
        assert answer in sent_texts(fake_bot)[0]
        # 结束时字段是真的被删掉，不再留一条值为 NOTHING 的僵尸记录
        assert store.hget(guess.ANSWER_KEY, session) is None

    async def test_guessing_is_allowed_during_the_cooldown(
        self, started, fake_bot, make_group_event
    ):
        """45 秒 cd 只挡出新题，不挡回答"""
        store, session, _ = started
        store.set(f"{guess.COOLDOWN_PREFIX}{session}", "x", ex=45)
        await run_handler(guess.guess, fake_bot, make_group_event(), arg="假图")
        assert "假图 Fake Level" in sent_texts(fake_bot)[0]
        # 结束时字段是真的被删掉，不再留一条值为 NOTHING 的僵尸记录
        assert store.hget(guess.ANSWER_KEY, session) is None


class TestGuessGiveUp:
    @pytest.fixture
    def started(self, guess_env, tmp_path):
        store, _, pictures_dir = guess_env
        session = "g" + str(DEFAULT_GROUP_ID)
        original = half_and_half(tmp_path / "original.png")
        pictures_dir.mkdir(parents=True, exist_ok=True)
        (pictures_dir / f"{session}.png").write_bytes(b"question crop")
        store.hset(guess.ANSWER_KEY, session, "假图 Fake Level")
        store.hset(guess.ANSWER_ORI_KEY, session, str(original))
        store.hset(guess.ANSWER_POSITION_KEY, session, "10 10 74 74")
        return store, session, pictures_dir

    async def test_reveals_the_answer(self, started, fake_bot, make_group_event):
        store, session, pictures_dir = started
        assert (
            await run_handler(guess.guess_giveup, fake_bot, make_group_event()) is True
        )
        message = sent_messages(fake_bot)[0]
        assert "假图 Fake Level" in message.extract_plain_text()
        assert image_files(message)[0].endswith(f"{session}_answer.jpg")
        assert not (pictures_dir / f"{session}_answer.jpg").exists()
        assert not (pictures_dir / f"{session}.png").exists()
        # 结束时字段是真的被删掉，不再留一条值为 NOTHING 的僵尸记录
        assert store.hget(guess.ANSWER_KEY, session) is None

    async def test_giveup_does_not_count_as_a_try(
        self, started, fake_bot, make_group_event
    ):
        store, _, _ = started
        await run_handler(guess.guess_giveup, fake_bot, make_group_event())
        assert store.get(guess.TOTAL_TRIES_KEY) is None

    async def test_no_open_question(self, guess_env, fake_bot, make_group_event):
        event = make_group_event(message_id=31)
        assert await run_handler(guess.guess_giveup, fake_bot, event) is True
        assert emoji_likes(fake_bot) == [(31, "10068")]

    async def test_cooldown_blocks_giving_up(self, started, fake_bot, make_group_event):
        """出题后 45 秒内连认输都不让 —— cd 是共用同一个键判的"""
        store, session, _ = started
        store.set(f"{guess.COOLDOWN_PREFIX}{session}", "x", ex=45)
        event = make_group_event(message_id=32)

        assert await run_handler(guess.guess_giveup, fake_bot, event) is True
        assert emoji_likes(fake_bot) == [(32, "424")]
        assert store.hget(guess.ANSWER_KEY, session) == "假图 Fake Level"


class TestGuessConcurrency:
    """出题与认输/答题共用同一份答案和 {session}.png，必须按会话串行"""

    async def test_giveup_and_start_do_not_interleave(
        self, guess_env, fake_bot, make_group_event, monkeypatch, tmp_path
    ):
        """认输还卡在发图时，同一会话的出题必须等着。

        出题会把 PICTURES_DIR/<session>.png 换成新题的裁图，而认输是先读答案、
        再把框好的原图写到同一个路径。两条并发时认输可能把新题的图当成旧题的
        答案图发出去；反过来答题也会用旧答案配新图。锁失效时这条用例会在
        下面「认输还没收尾」处红。
        """
        store, data_dir, pictures_dir = guess_env
        session = "g" + str(DEFAULT_GROUP_ID)

        # 一道正在进行的旧题：题图、全尺寸原图、三个字段都在。
        old_original = half_and_half(tmp_path / "old-original.png")
        pictures_dir.mkdir(parents=True, exist_ok=True)
        (pictures_dir / f"{session}.png").write_bytes(b"old question picture")
        store.hset(guess.ANSWER_KEY, session, "旧题 Old")
        store.hset(guess.ANSWER_ORI_KEY, session, str(old_original))
        store.hset(guess.ANSWER_POSITION_KEY, session, "10 10 74 74")

        # 下一道题：裁出来是 64x64 纯红，旧题原图是 200x200，两者一眼能分。
        new_source = two_tone(data_dir / "New" / "shot.png", (255, 0, 0), (0, 255, 0))

        async def pick(_matcher):
            return {"file_path": "New", "answer": "新题 New", "alias": []}, new_source

        monkeypatch.setattr(guess, "_pick_random_shot", pick)
        monkeypatch.setattr(random, "randint", lambda a, b: 0)

        giveup_sending = asyncio.Event()
        release_giveup = asyncio.Event()
        sent: list[tuple[str, tuple[int, int], bytes, str]] = []

        async def fake_send(_bot, _event, path, **kwargs):
            # 认输带 before=，出题带 after=，按这个区分两次发送。
            kind = "giveup" if "before" in kwargs else "start"
            if kind == "giveup":
                giveup_sending.set()
                await release_giveup.wait()
            with Image.open(path) as image:
                image.load()
                sent.append(
                    (
                        kind,
                        image.size,
                        image.tobytes(),
                        str(kwargs.get("before") or kwargs.get("after") or ""),
                    )
                )

        monkeypatch.setattr(guess, "send_image", fake_send)

        giveup = asyncio.create_task(
            run_handler(guess.guess_giveup, fake_bot, make_group_event())
        )
        await asyncio.wait_for(giveup_sending.wait(), 5)

        start = asyncio.create_task(
            run_handler(guess.guess_start_ultra, fake_bot, make_group_event())
        )
        # 认输还在锁里的时候，出题不该跑完。没有按会话锁时它会在这一秒内
        # 把同一个 session.png 换成新裁图。
        _done, pending = await asyncio.wait({start}, timeout=1)
        blocked = start in pending
        release_giveup.set()
        results = await asyncio.wait_for(asyncio.gather(giveup, start), 10)

        assert blocked, "认输还没收尾，出题就已经跑完了"
        assert results == [True, True]
        assert [item[0] for item in sent] == ["giveup", "start"]
        giveup_size, giveup_bytes, giveup_caption = sent[0][1:]
        start_size, start_bytes = sent[1][1:3]
        assert giveup_size == (200, 200), "认输发的应该是旧题原图"
        assert start_size == (64, 64), "出题发的应该是新题裁图"
        assert giveup_bytes != start_bytes
        assert "旧题 Old" in giveup_caption

        # 最后收敛到新题：答案、题图、备份目录三者一致。
        assert store.hget(guess.ANSWER_KEY, session) == "新题 New"
        assert image_size(pictures_dir / f"{session}.png") == (64, 64)
        assert list(pictures_dir.glob("*.prev")) == []
        assert guess._session_locks == {}


class TestGuessMisc:
    async def test_count_with_no_data_prints_zero(
        self, guess_env, fake_bot, make_group_event
    ):
        """从来没人猜过的时候得显示 0。

        之前是 `r.get()` 拿回 None 直接拼进句子，于是输出
        「全服总共进行了None次猜测」。
        """
        assert (
            await run_handler(guess.guess_count, fake_bot, make_group_event()) is True
        )
        text = only_text(fake_bot)
        assert "None" not in text
        assert "0" in text

    async def test_count_reports_the_stored_numbers(
        self, guess_env, fake_bot, make_group_event
    ):
        store, _, _ = guess_env
        store.set(guess.TOTAL_TRIES_KEY, 17)
        store.set(guess.TOTAL_RIGHT_KEY, 5)
        await run_handler(guess.guess_count, fake_bot, make_group_event())
        # 报的是这两个数，句子怎么组织不管
        assert re.findall(r"\d+", only_text(fake_bot)) == ["17", "5"]

    async def test_remove_cooldown(self, guess_env, fake_bot, make_group_event):
        store, _, _ = guess_env
        session = "g" + str(DEFAULT_GROUP_ID)
        store.set(f"{guess.COOLDOWN_PREFIX}{session}", "x", ex=45)

        assert (
            await run_handler(guess.guess_removecooldown, fake_bot, make_group_event())
            is True
        )
        assert only_text(fake_bot)
        # 实现是把 cd 改成 1 秒而不是删掉，ttl 会立刻落到 0（判定用的是 > 0）
        assert store.ttl(f"{guess.COOLDOWN_PREFIX}{session}") <= 0

    async def test_cheat_sends_a_private_message(
        self, guess_env, fake_bot, make_group_event
    ):
        store, _, _ = guess_env
        session = "g" + str(DEFAULT_GROUP_ID)
        store.hset(guess.ANSWER_KEY, session, "假图 Fake Level")

        assert (
            await run_handler(guess.guess_cheat, fake_bot, make_group_event()) is True
        )
        api, data = fake_bot.calls[0]
        assert api == "send_private_msg"
        assert data["user_id"] == str(DEFAULT_USER_ID)
        # 行为是「答案私聊给了提问的人、没发到群里」，这条私聊怎么措辞不管
        assert "假图 Fake Level" in str(data["message"])

    # 生产代码里 Image.open() 从来不 close，gc 的时候会冒 ResourceWarning，
    # 这里只是把噪音压住，别的用例照常暴露
    @pytest.mark.filterwarnings("ignore::ResourceWarning")
    async def test_guess_test_handles_images_smaller_than_the_crop(
        self, guess_env, fake_bot, make_group_event, monkeypatch
    ):
        """*guess_test clamps crop origin with max(0, ...) for small images."""
        _, data_dir, _ = guess_env
        small = data_dir / "Fake" / "Level" / "shot.png"
        Image.new("RGB", (100, 100), (10, 20, 30)).save(small)
        monkeypatch.setattr(random, "choice", lambda seq: seq[0])

        assert await run_handler(guess.guess_test, fake_bot, make_group_event()) is True
        assert len(sent_messages(fake_bot)) == 5
