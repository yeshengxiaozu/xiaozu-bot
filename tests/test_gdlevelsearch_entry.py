"""gdlevelsearch/__init__.py —— 插件的命令入口层。

这个文件之前一条测试都没有（428 条语句覆盖 24%，剩下的全是死角），
但里面并不是「没法测的 IO」：`search_by_name` / `_add_search_result` 是
对三个模块级数据源的纯聚合逻辑，把 `Gddl` / `Nlw` / `Platapi` 换掉就能跑；
命令 handler 也和别的插件一样能用 `run_handler` 直接调。

约定：
- 所有会出图的分支只把 `create_level_card` 换成「返回一张 1x1 图及其出图数据」，
  `send_result` 本体（BytesIO 存盘 + MessageSegment.image + bot.send）照真跑，
  断言的是真会发出去的那条消息里有没有 image 段。
- 模块级的 `search_cache` / `timeout_tasks` 等几个字典是进程全局的，
  每个用例前后都清干净（见 clean_sessions），否则用例之间会串。
"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.qq import Bot as QQBot
from nonebot.adapters.qq import GroupMessageCreateEvent
from nonebot.adapters.qq.exception import ActionFailed as QQActionFailed
from nonebot.drivers import Response
from PIL import Image

from tests.conftest import DEFAULT_USER_ID, FakeBot, only_text, run_handler, sent_texts
from xiaozu_bot.plugins import gdlevelsearch
from xiaozu_bot.plugins.gdlevelsearch.api.gdapi import (
    GDAPIBlocked,
    GDAPIUnavailable,
    GDLevel,
    GDSongInfo,
    GDUser,
)
from xiaozu_bot.plugins.gdlevelsearch.api.gddlapi import GDDLSearchEntry
from xiaozu_bot.plugins.gdlevelsearch.api.nlwapi import Level as NlwLevel
from xiaozu_bot.plugins.gdlevelsearch.api.platapi import PlatInfo
from xiaozu_bot.plugins.gdlevelsearch.api.ratedplusapi import RatedplusLevel
from xiaozu_bot.plugins.gdlevelsearch.api.recent_demons import RecentDemon
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    aredlrank as cmd_aredlrank,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    dailydemon as cmd_dailydemon,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    fullsearch as cmd_fullsearch,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    gdicon as cmd_gdicon,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    gdsong as cmd_gdsong,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    gduser as cmd_gduser,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    help as cmd_help,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    plat_random as cmd_plat_random,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    random as cmd_random,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    ratings as cmd_ratings,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import (
    search as cmd_search,
)
from xiaozu_bot.plugins.gdlevelsearch.render import icons
from xiaozu_bot.plugins.gdlevelsearch.render.viewmodel import LevelRenderData
from xiaozu_bot.plugins.gdlevelsearch.services import search as svc_search
from xiaozu_bot.plugins.gdlevelsearch.services.search import (
    SearchResult,
    SearchResults,
)
from xiaozu_bot.utils.adapter_compat import get_context_id, get_user_context_id

# ==========================================================================
# 造数据
# ==========================================================================


def gddl_level(
    level_id: int,
    name: str,
    *,
    rating: float | None = None,
    difficulty: str = "Extreme",
    rarity: int = 0,
    publisher: str | None = "OniLink",
) -> GDDLSearchEntry:
    """搜索接口返回的精简 GDDL 条目。"""
    return GDDLSearchEntry(
        {
            "id": level_id,
            "rating": rating,
            "enjoyment": None,
            "name": name,
            "difficulty": difficulty,
            "rarity": rarity,
            "publisherName": publisher,
            "songName": "Stereo Madness",
        }
    )


def nlw_level(
    level_id: Any, name: str, *, creator: str | None = "Someone",
    tier: str | None = "5", source: str = "NLW",
) -> NlwLevel:
    level = NlwLevel(
        {
            "name": name,
            "creator": creator,
            "length": None,
            "checkpoints": None,
            "id": level_id,
            "description": None,
            "video": None,
        }
    )
    level.tier = tier
    level.source = source
    return level


def plat_info(level_id: str, name: str, **over: Any) -> PlatInfo:
    row = {"id": level_id, "name": name, "creator": "PlatGuy", "tier": "9 - CRUEL"}
    row.update(over)
    return PlatInfo.from_dict(row)


def ratedplus_level(
    level_id: int,
    name: str,
    *,
    creator: str | None = "OniLink",
    position: int | None = 3,
    rated: bool = True,
) -> RatedplusLevel:
    """一条 pointercrate 榜单条目（带榜单名次，没有 tier）。"""
    return RatedplusLevel(
        {
            "id": level_id,
            "position": position,
            "name": name,
            "creator": creator,
            "requirement": None,
            "video": None,
            "rated": rated,
        }
    )


def gd_level(**attrs: Any) -> GDLevel:
    level = GDLevel()
    for key, value in attrs.items():
        setattr(level, key, value)
    return level


class FakeGddl:
    """替掉模块级的 Gddl 门面。只实现 search_by_name / gdrandom 真会调的两个方法。"""

    def __init__(self, levels: list[GDDLSearchEntry] | None = None) -> None:
        self.levels = levels
        self.names: list[str] = []
        # 每次调用记成 (tier低, tier高, enj低, enj高, difficulty)
        self.random_calls: list[tuple] = []
        self.random_result: Any = None

    def getlevelsbyname(self, name: str) -> list[GDDLSearchEntry] | None:
        self.names.append(name)
        return self.levels

    def getrandomlevelbytier(self, *args: Any, **kwargs: Any) -> Any:
        self.random_calls.append((*args, kwargs.get("difficulty")))
        return self.random_result


class FakeNlw:
    def __init__(self, levels: list[NlwLevel] | None = None) -> None:
        self.levels = levels or []
        self.names: list[str] = []

    def getlevelbyname(self, name: str) -> list[NlwLevel]:
        self.names.append(name)
        return self.levels


class FakePlatapi:
    def __init__(self, info: PlatInfo | None = None) -> None:
        self.info = info
        self.names: list[str] = []

    def getlevelbyname(self, name: str) -> PlatInfo | None:
        self.names.append(name)
        return self.info


class FakeRatedplus:
    """替掉 pointercrate 榜单门面（api/ratedplusapi.py 的 Ratedplus）。"""

    def __init__(self, levels: list[RatedplusLevel] | None = None) -> None:
        self.levels = levels or []
        self.names: list[str] = []

    def getlevelbyname(self, name: str) -> list[RatedplusLevel]:
        self.names.append(name)
        return self.levels


class FakeRecentDemons:
    """Fake facade for ``api/recent_demons.py::RecentDemons``."""

    def __init__(self, entries: list[tuple[int, RecentDemon]] | None = None) -> None:
        self.entries = entries or []
        self.names: list[str] = []

    def getlevelbyname(self, name: str) -> list[tuple[int, RecentDemon]]:
        self.names.append(name)
        return self.entries


class FakeGdServer:
    """替掉 gdapi.search_levels_by_name：GD 服务器本体那一路的模糊搜索结果。"""

    def __init__(self, levels: list[GDLevel] | None = None) -> None:
        self.levels = levels or []
        self.names: list[str] = []

    def __call__(self, name: str) -> list[GDLevel]:
        self.names.append(name)
        return self.levels


class RecordingLogger:
    """收 logger.info/warning/exception 的文本，用来断言日志里那几处拼串"""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _rec(self, level: str) -> Any:
        def _call(msg: Any, *a: Any, **k: Any) -> None:
            self.lines.append((level, str(msg)))

        return _call

    def __getattr__(self, name: str) -> Any:
        return self._rec(name)

    @property
    def infos(self) -> list[str]:
        return [m for lvl, m in self.lines if lvl == "info"]


# ==========================================================================
# fixture
# ==========================================================================
@pytest.fixture(autouse=True)
def clean_sessions() -> Any:
    """模块级会话字典是进程全局的，用例之间必须互不影响"""
    dicts = [
        cmd_search.search_cache,
        cmd_search.timeout_tasks,
        cmd_fullsearch.fullsearch_sessions,
        cmd_fullsearch.fullsearch_timeouts,
        cmd_ratings.ratings_sessions,
        cmd_ratings.ratings_timeouts,
    ]
    for d in dicts:
        d.clear()
    yield
    for task_map in (
        cmd_search.timeout_tasks,
        cmd_fullsearch.fullsearch_timeouts,
        cmd_ratings.ratings_timeouts,
    ):
        for task in list(task_map.values()):
            task.cancel()
    for d in dicts:
        d.clear()


@pytest.fixture(autouse=True)
def no_timeout_tasks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """把三个「N 秒后清缓存」的协程换成立刻返回。

    真的 create_task 一个 sleep(30) 出来，用例结束时事件循环一关就会刷
    "Task was destroyed but it is pending"，而且白等。
    handler 是按模块全局名去找它们的，所以补模块属性就够。
    """
    armed: list[str] = []

    async def _noop_search(bot: Any, event: Any, session_key: str) -> None:
        armed.append(f"search:{session_key}")

    async def _noop_full(bot: Any, event: Any, session_id: str) -> None:
        armed.append(f"full:{session_id}")

    async def _noop_ratings(bot: Any, event: Any, session_id: str) -> None:
        armed.append(f"ratings:{session_id}")

    monkeypatch.setattr(cmd_search, "clear_search_cache", _noop_search)
    monkeypatch.setattr(cmd_fullsearch, "clear_fullsearch", _noop_full)
    monkeypatch.setattr(cmd_ratings, "clear_ratings", _noop_ratings)
    return armed


@pytest.fixture
def stub_image(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """出图那一步换成返回一张 1x1 图，send_result 本体照真跑"""
    drawn: list[int] = []

    async def _fake(level_id: int, *a: Any, **k: Any) -> tuple[Image.Image, LevelRenderData]:
        drawn.append(level_id)
        return Image.new("RGB", (1, 1), (7, 8, 9)), LevelRenderData()

    monkeypatch.setattr(svc_search, "create_level_card", _fake)
    return drawn


def image_segments(bot: FakeBot) -> list[Any]:
    """FakeBot 发出去的所有 image 段"""
    out = []
    for api, data in bot.calls:
        if api != "send_msg":
            continue
        out.extend([seg for seg in data["message"] if seg.type == "image"])
    return out


# ==========================================================================
# _add_search_result
# ==========================================================================
class TestAddSearchResult:
    def test_new_id_inserts_every_field(self) -> None:
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "Name", "Cr", "t9", "Extreme Demon")

        assert list(results) == [7]
        item = results[7]
        assert (item.id, item.name, item.creator, item.tier, item.difficulty) == (
            7, "Name", "Cr", "t9", "Extreme Demon",
        )

    def test_second_hit_fills_in_a_missing_creator(self) -> None:
        """同一个 id 第二次进来，只补第一次缺的字段"""
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "Name", None, "t9")
        svc_search._add_search_result(results, 7, "Other", "Cr", None)

        assert results[7].creator == "Cr"
        assert results[7].tier == "t9"

    def test_second_hit_fills_in_a_missing_tier(self) -> None:
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "Name", "Cr", None)
        svc_search._add_search_result(results, 7, "Name", None, "t12")

        assert results[7].tier == "t12"

    def test_first_creator_and_name_win(self) -> None:
        """已经有值就不覆盖，名字更是压根不看第二次的"""
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "First", "A", "t1")
        svc_search._add_search_result(results, 7, "Second", "B", "t2")

        assert results[7].name == "First"
        assert results[7].creator == "A"
        assert results[7].tier == "t1"

    def test_second_hit_fills_in_a_missing_difficulty(self) -> None:
        """合并分支要和 creator / tier 一样把空着的 difficulty 补上

        不补的话，先命中不带 difficulty 的源、后命中带的源的关卡会一直是 None，
        *gdsearch 的列表里就得回头再打一次 gdapi。
        """
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "Name", None, None, None)
        svc_search._add_search_result(results, 7, "Name", None, None, "Extreme Demon")

        assert results[7].difficulty == "Extreme Demon"

    def test_first_difficulty_wins(self) -> None:
        """已经有值就不许后来的源覆盖，和 creator / tier 一个规矩"""
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "Name", None, None, "Extreme Demon")
        svc_search._add_search_result(results, 7, "Name", None, None, "Easy Demon")

        assert results[7].difficulty == "Extreme Demon"

    def test_second_hit_without_difficulty_does_not_blank_it(self) -> None:
        """补的条件是 `and difficulty`，后来的 None 不该把已有值抹掉"""
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "Name", None, None, "Extreme Demon")
        svc_search._add_search_result(results, 7, "Name", "Cr", None, None)

        assert results[7].difficulty == "Extreme Demon"
        assert results[7].creator == "Cr"

    def test_empty_string_difficulty_counts_as_missing(self) -> None:
        """判的是 `not item.difficulty`，空串和 None 一样会被后来的值补上"""
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "Name", None, None, "")
        svc_search._add_search_result(results, 7, "Name", None, None, "Hard Demon")

        assert results[7].difficulty == "Hard Demon"

    def test_empty_string_creator_counts_as_missing(self) -> None:
        """判的是 `not item.creator`，空串会被后来的值补上"""
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 7, "Name", "", None)
        svc_search._add_search_result(results, 7, "Name", "Real", None)

        assert results[7].creator == "Real"

    def test_none_id_is_ignored(self) -> None:
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, None, "Name")  # type: ignore[arg-type]
        assert results == {}

    def test_non_positive_id_is_ignored(self) -> None:
        """守卫写的是 `is None` 而不是 falsy，所以 id=0 会被收进来

        NLW 那一路是 `int(level.id or 0)`，没有 id 的行会全部挤进 0 这个槽。
        """
        results: dict[int, SearchResult] = {}
        svc_search._add_search_result(results, 0, "NoId")
        assert results == {}


# ==========================================================================
# search_by_name
# ==========================================================================
def _recent_demon(
    level_id: int,
    name: str,
    *,
    mode: str = "classic",
    difficulty: str = "Easy",
    creator_name: str = "matty2003",
) -> tuple[int, RecentDemon]:
    return (
        level_id,
        RecentDemon(
            name=name,
            mode=mode,
            stars=10,
            face=11,
            difficulty=difficulty,
            first_seen_at="2026-12-31T12:15:00Z",
            last_verified_at="2026-12-31T12:15:00Z",
            creator_name=creator_name,
        ),
    )


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Patch all search source facades and return them for assertions."""

    def _install(
        gddl: list[GDDLSearchEntry] | None = None,
        nlw: list[NlwLevel] | None = None,
        plat: PlatInfo | None = None,
        ratedplus: list[RatedplusLevel] | None = None,
        recent_demons: list[tuple[int, RecentDemon]] | None = None,
        gd: list[GDLevel] | None = None,
    ) -> SimpleNamespace:
        fake_gddl = FakeGddl(gddl)
        monkeypatch.setattr(gdlevelsearch.gddl_store, "get_by_name", lambda _: [])
        fake_nlw = FakeNlw(nlw)
        fake_plat = FakePlatapi(plat)
        fake_rated = FakeRatedplus(ratedplus)
        fake_recent = FakeRecentDemons(recent_demons)
        fake_gd = FakeGdServer(gd)
        monkeypatch.setattr(svc_search, "Gddl", fake_gddl)
        monkeypatch.setattr(svc_search, "Nlw", fake_nlw)
        monkeypatch.setattr(svc_search, "Platapi", fake_plat)
        monkeypatch.setattr(svc_search, "Ratedplus", fake_rated)
        monkeypatch.setattr(svc_search, "RecentDemons", fake_recent)
        monkeypatch.setattr(svc_search, "search_levels_by_name", fake_gd)
        # The production default is off; the aggregator cases below cover the
        # enabled branch, and the tests that assert the off behavior flip it
        # back explicitly.
        monkeypatch.setattr(svc_search, "GDAPI_NAME_SEARCH_ENABLED", True)
        return SimpleNamespace(
            gddl=fake_gddl,
            nlw=fake_nlw,
            plat=fake_plat,
            ratedplus=fake_rated,
            recent_demons=fake_recent,
            gd=fake_gd,
        )

    return _install


class TestSearchByName:
    def test_gd_name_search_switch_is_shipped_off(self) -> None:
        """线上默认不打 gdapi；要打开这个开关就得同时改掉这条断言"""
        assert svc_search.GDAPI_NAME_SEARCH_ENABLED is False

    @pytest.mark.parametrize("raw", ["1", "true", "TRUE", " True ", "yes", "on"])
    def test_read_bool_env_truthy_values(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv("GDAPI_NAME_SEARCH_ENABLED", raw)
        assert svc_search._read_bool_env("GDAPI_NAME_SEARCH_ENABLED") is True

    @pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "off", "", "   "])
    def test_read_bool_env_falsy_values(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv("GDAPI_NAME_SEARCH_ENABLED", raw)
        assert (
            svc_search._read_bool_env("GDAPI_NAME_SEARCH_ENABLED", default=True)
            is False
        )

    def test_read_bool_env_unset_and_invalid_fall_back_to_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GDAPI_NAME_SEARCH_ENABLED", raising=False)
        assert svc_search._read_bool_env("GDAPI_NAME_SEARCH_ENABLED") is False
        assert (
            svc_search._read_bool_env("GDAPI_NAME_SEARCH_ENABLED", default=True)
            is True
        )

        monkeypatch.setenv("GDAPI_NAME_SEARCH_ENABLED", "maybe")
        assert svc_search._read_bool_env("GDAPI_NAME_SEARCH_ENABLED") is False
        assert (
            svc_search._read_bool_env("GDAPI_NAME_SEARCH_ENABLED", default=True)
            is True
        )

    def test_nothing_anywhere_gives_an_empty_list(self, sources: Any) -> None:
        sources(gddl=[])
        assert svc_search.search_by_name("Nope") == []

    def test_gddl_failure_does_not_hide_local_source_matches(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sources(
            nlw=[nlw_level("42", "Fallback", creator="Cached")]
        )

        def _broken(_name: str) -> Any:
            raise RuntimeError("temporary GDDL outage")

        monkeypatch.setattr(svc_search.Gddl, "getlevelsbyname", _broken)

        got = svc_search.search_by_name("Fallback")

        assert [(item.id, item.name, item.creator) for item in got] == [
            (42, "Fallback", "Cached")
        ]

    def test_nlw_failure_does_not_hide_gddl_matches(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sources(gddl=[gddl_level(7, "Stable")])

        def _broken(_name: str) -> Any:
            raise RuntimeError("temporary NLW outage")

        monkeypatch.setattr(svc_search.Nlw, "getlevelbyname", _broken)

        got = svc_search.search_by_name("Stable")

        assert [(item.id, item.name) for item in got] == [(7, "Stable")]

    def test_plat_failure_does_not_hide_nlw_matches(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sources(
            nlw=[nlw_level("8", "Stable Plat Fallback")]
        )

        def _broken(_name: str) -> Any:
            raise RuntimeError("temporary Plat outage")

        monkeypatch.setattr(svc_search.Platapi, "getlevelbyname", _broken)

        got = svc_search.search_by_name("Stable Plat Fallback")

        assert [(item.id, item.name) for item in got] == [
            (8, "Stable Plat Fallback")
        ]

    def test_gddl_outage_does_not_hijack_the_not_found_answer(
        self, sources: Any
    ) -> None:
        """GDDL 挂了但别的源答上来了 —— 该回「没找到」，不是「GDDL 无法访问」。

        以前只要 gddl 是 None 就返回 None，命令层于是把每一次空结果都报成
        GDDL 故障：打错字、搜了个不存在的关卡，看到的都是「GDDL 暂时无法访问」。
        """
        sources(gddl=None, nlw=[], ratedplus=[], plat=None)
        assert svc_search.search_by_name("Nope") == []

    def test_only_a_total_outage_is_reported_as_unavailable(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """五个源全都没答上来时才标记 sources_available=False"""

        def _broken(_name: str) -> Any:
            raise RuntimeError("outage")

        installed = sources()
        monkeypatch.setattr(installed.gddl, "getlevelsbyname", _broken)
        monkeypatch.setattr(installed.nlw, "getlevelbyname", _broken)
        monkeypatch.setattr(installed.plat, "getlevelbyname", _broken)
        monkeypatch.setattr(installed.ratedplus, "getlevelbyname", _broken)
        monkeypatch.setattr(installed.recent_demons, "getlevelbyname", _broken)
        monkeypatch.setattr(svc_search, "search_levels_by_name", _broken)

        got = svc_search.search_by_name("Nope")

        assert got == []
        assert got.sources_available is False

    def test_an_answered_search_is_available_even_when_empty(
        self, sources: Any
    ) -> None:
        """有源答上来、只是没匹配到 —— 这不算故障。"""
        sources(gddl=[])

        got = svc_search.search_by_name("Nope")

        assert got == []
        assert got.sources_available is True

    def test_gddl_exact_match_only(self, sources: Any) -> None:
        """GDDL 是模糊搜索，这里只留名字完全对得上的（去空格 + 忽略大小写）"""
        sources(
            gddl=[
                gddl_level(1, "Bloodbath"),
                gddl_level(2, "Bloodbath II"),
                gddl_level(3, "  bLoOdBaTh  "),
            ]
        )
        got = svc_search.search_by_name("  BLOODBATH ")
        assert sorted(r.id for r in got) == [1, 3]

    def test_gddl_name_keeps_the_original_spelling(self, sources: Any) -> None:
        """比对用小写，存下来的还是接口给的原名"""
        sources(gddl=[gddl_level(1, "BloodBath")])
        assert svc_search.search_by_name("bloodbath")[0].name == "BloodBath"

    def test_rating_becomes_the_tier_string_rounded_to_two_places(
        self, sources: Any
    ) -> None:
        sources(gddl=[gddl_level(1, "X", rating=19.456)])
        assert svc_search.search_by_name("X")[0].tier == "19.46"

    def test_rating_none_leaves_tier_none(self, sources: Any) -> None:
        sources(gddl=[gddl_level(1, "X", rating=None)])
        assert svc_search.search_by_name("X")[0].tier is None

    def test_rating_zero_also_leaves_tier_none(self, sources: Any) -> None:
        """⚠️ 判的是 `if level.Rating`，0 是 falsy，tier 变 None 而不是 "0"

        tier 的合法范围是 1-39，所以实际上碰不到；但改成 0 有意义的字段时会踩。
        """
        sources(gddl=[gddl_level(1, "X", rating=0)])
        assert svc_search.search_by_name("X")[0].tier is None

    def test_classic_difficulty_gets_a_demon_suffix(self, sources: Any) -> None:
        sources(gddl=[gddl_level(1, "X", difficulty="Insane")])
        assert svc_search.search_by_name("X")[0].difficulty == "Insane Demon"

    def test_search_entry_does_not_infer_platformer_length(
        self, sources: Any
    ) -> None:
        """搜索 DTO 没有 Length，因此 is_pemon() 固定返回 False。"""
        sources(gddl=[gddl_level(1, "X", difficulty="Extreme")])
        assert svc_search.search_by_name("X")[0].difficulty == "Extreme Demon"

    def test_non_search_entries_are_skipped(self, sources: Any) -> None:
        sources(gddl=[object(), None])  # type: ignore[list-item]
        assert svc_search.search_by_name("X") == []

    def test_nlw_results_are_included(self, sources: Any) -> None:
        sources(nlw=[nlw_level("42", "Sonic Wave", creator="Cyclic")])
        got = svc_search.search_by_name("Sonic Wave")
        assert len(got) == 1
        assert (got[0].id, got[0].name, got[0].creator) == (42, "Sonic Wave", "Cyclic")

    def test_nlw_tier_is_deliberately_not_recorded(self, sources: Any) -> None:
        """NLW 那一路给 _add_search_result 传的 tier 是写死的 None"""
        sources(nlw=[nlw_level("42", "Sonic Wave", tier="Extreme")])
        assert svc_search.search_by_name("Sonic Wave")[0].tier is None

    def test_nlw_missing_id_is_ignored(self, sources: Any) -> None:
        """`int(level.id or 0)` —— 没 id 的行全部落进 id=0，互相顶掉"""
        sources(
            gddl=[],
            nlw=[
                nlw_level(None, "A", creator="First"),
                nlw_level(None, "B", creator="Second"),
            ]
        )
        got = svc_search.search_by_name("whatever")
        assert got == []

    def test_official_plat_id_is_kept(self, sources: Any) -> None:
        """The Secret Hollow 使用实际内部 id 5004：它仍然要能出现在结果里."""
        sources(plat=plat_info("5004", "The Secret Hollow (All Coins)"))
        got = svc_search.search_by_name("The Secret Hollow (All Coins)")
        assert [(item.id, item.name) for item in got] == [
            (5004, "The Secret Hollow (All Coins)")
        ]

    def test_tombstone_plat_id_is_dropped(self, sources: Any) -> None:
        """id 为 0 是「这关不存在」的墓碑，不能进搜索结果."""
        sources(plat=plat_info("0", "Ghost"))
        assert svc_search.search_by_name("Ghost") == []

    def test_plat_result_is_included_with_its_tier(self, sources: Any) -> None:
        sources(plat=plat_info("999", "Platty"))
        got = svc_search.search_by_name("Platty")
        assert (got[0].id, got[0].name, got[0].creator, got[0].tier) == (
            999, "Platty", "PlatGuy", "9 - CRUEL",
        )

    def test_ratedplus_result_is_included(self, sources: Any) -> None:
        """pointercrate 榜单只给 id / 名字 / 作者，没有 tier"""
        sources(ratedplus=[ratedplus_level(500, "Tidal Wave")])
        got = svc_search.search_by_name("Tidal Wave")
        assert [(item.id, item.name, item.creator, item.tier) for item in got] == [
            (500, "Tidal Wave", "OniLink", None)
        ]

    def test_ratedplus_fills_a_creator_the_indexes_missed(
        self, sources: Any
    ) -> None:
        sources(
            gddl=[gddl_level(500, "Tidal Wave", rating=35.0, publisher=None)],
            ratedplus=[ratedplus_level(500, "Tidal Wave", creator="OniLink")],
        )
        got = svc_search.search_by_name("Tidal Wave")

        assert len(got) == 1
        assert got[0].creator == "OniLink"
        assert got[0].tier == "35.0"

    def test_ratedplus_keeps_every_same_named_entry(self, sources: Any) -> None:
        """同名不同关（一个已 rated、一个还没有）要【同时】出现在结果里。

        真事：pointercrate 同时挂着 #4 的 Thinking Space II 和 #39 的同名新关，
        后者 `rated: false`。少掉哪个都等于让用户选不到那一关。
        """
        sources(
            ratedplus=[
                ratedplus_level(
                    119544028, "Thinking Space II", creator="Nisha", position=4
                ),
                ratedplus_level(
                    132854166,
                    "Thinking Space II",
                    creator="SomeoneNew",
                    position=39,
                    rated=False,
                ),
            ]
        )
        got = svc_search.search_by_name("Thinking Space II")

        assert [(item.id, item.name, item.creator) for item in got] == [
            (119544028, "Thinking Space II", "Nisha"),
            (132854166, "Thinking Space II", "SomeoneNew"),
        ]
        # 两条都还没有 tier / difficulty：候选列表里靠 ID 和作者区分
        assert [item.tier for item in got] == [None, None]
        assert [item.difficulty for item in got] == [None, None]

    def test_recent_demons_classic_and_plat_results(self, sources: Any) -> None:
        sources(
            recent_demons=[
                _recent_demon(154515655, "Retail Rush", mode="classic", difficulty="Easy", creator_name="matty2003"),
                _recent_demon(154515656, "Retail Rush", mode="plat", difficulty="Medium", creator_name=""),
                _recent_demon(0, "Retail Rush", mode="classic", difficulty="Easy", creator_name="Ghost"),
            ]
        )
        got = svc_search.search_by_name("retail rush")
        assert [(r.id, r.name, r.creator, r.tier, r.difficulty) for r in got] == [
            (154515655, "Retail Rush", "matty2003", None, "Easy Demon"),
            (154515656, "Retail Rush", None, None, "Medium Pemon"),
        ]

    def test_recent_demons_fills_gaps_without_overwriting_higher_priority_sources(
        self, sources: Any
    ) -> None:
        sources(
            gddl=[gddl_level(154515655, "Retail Rush", rating=3.2, difficulty="Easy", publisher=None)],
            nlw=[nlw_level("100", "NoDiff", creator="Someone")],
            recent_demons=[
                _recent_demon(154515655, "Retail Rush", mode="classic", difficulty="Medium", creator_name="matty2003"),
                _recent_demon(100, "NoDiff", mode="classic", difficulty="Extreme", creator_name="Other"),
            ],
        )
        got = {r.id: r for r in svc_search.search_by_name("Retail Rush")}
        assert got[154515655].creator == "matty2003"
        assert got[154515655].tier == "3.2"
        assert got[154515655].difficulty == "Easy Demon"
        assert got[100].creator == "Someone"
        assert got[100].difficulty == "Extreme Demon"

    def test_recent_demons_failure_does_not_hide_other_matches(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sources(nlw=[nlw_level("42", "Fallback", creator="Cached")])

        def _broken(_name: str) -> Any:
            raise RuntimeError("recent demons outage")

        monkeypatch.setattr(svc_search.RecentDemons, "getlevelbyname", _broken)
        got = svc_search.search_by_name("Fallback")
        assert [(item.id, item.name) for item in got] == [(42, "Fallback")]

    def test_recent_demons_facade_reload_and_exact_lookup(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from xiaozu_bot.plugins.gdlevelsearch.api import recent_demons as rd_api

        payload = {
            "meta": {"fetched_at": "2026-12-31T12:15:00Z"},
            "levels": [
                {
                    "id": 154515655,
                    "name": "Retail Rush",
                    "creator_name": "matty2003",
                    "creator_id": 4956672,
                    "account_id": 225954,
                    "mode": "classic",
                    "stars": 10,
                    "face": 11,
                    "difficulty": "Easy",
                    "first_seen_at": "2026-12-31T12:15:00Z",
                    "last_verified_at": "2026-12-31T12:15:00Z",
                }
            ],
        }
        (tmp_path / rd_api.FILE).write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(rd_api, "DATA_DIR", tmp_path)
        orig_by_id, orig_by_name, orig_meta = rd_api.by_id, rd_api.by_name, rd_api.meta
        try:
            rd_api.reload()
            hits = rd_api.RecentDemons.getlevelbyname("  retail rush  ")
            assert len(hits) == 1
            assert hits[0][0] == 154515655
            assert hits[0][1].name == "Retail Rush"
            assert rd_api.RecentDemons.getlevelbyname("Retail") == []
            assert rd_api.RecentDemons.getlevelbyname("   ") == []
        finally:
            rd_api.by_id = orig_by_id
            rd_api.by_name = orig_by_name
            rd_api.meta = orig_meta

    def test_gd_server_keeps_only_exact_demon_names(self, sources: Any) -> None:
        """GD 服务器是模糊搜索：非 demon 和名字对不上的都丢掉"""
        sources(
            gd=[
                gd_level(
                    level_id=1,
                    level_name="Bloodbath",
                    is_demon=1,
                    stars=10,
                    demon_difficulty=6,
                ),
                gd_level(level_id=2, level_name="Bloodbath II", is_demon=1, stars=10),
                gd_level(level_id=3, level_name="Bloodbath", is_demon=0, stars=8),
            ]
        )
        got = svc_search.search_by_name("bloodbath")

        assert [item.id for item in got] == [1]
        assert got[0].difficulty == "Extreme Demon"
        assert got[0].tier is None

    def test_gd_server_only_match_carries_its_own_difficulty(
        self, sources: Any
    ) -> None:
        sources(
            gd=[
                gd_level(
                    level_id=77,
                    level_name="Fresh Level",
                    is_demon=1,
                    stars=10,
                    demon_difficulty=4,
                    creator_name="Mapper",
                )
            ]
        )
        got = svc_search.search_by_name("fresh level")

        assert [
            (item.id, item.name, item.creator, item.difficulty) for item in got
        ] == [(77, "Fresh Level", "Mapper", "Medium Demon")]

    def test_gd_server_failure_does_not_hide_index_matches(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sources(nlw=[nlw_level("42", "Fallback", creator="Cached")])

        def _broken(_name: str) -> Any:
            raise RuntimeError("boomlings down")

        monkeypatch.setattr(svc_search, "search_levels_by_name", _broken)

        got = svc_search.search_by_name("Fallback")

        assert [(item.id, item.name) for item in got] == [(42, "Fallback")]

    def test_gd_server_is_skipped_when_the_switch_is_off(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """开关关着时名称搜索完全不打 gdapi，索引源照常出结果"""
        installed = sources(
            nlw=[nlw_level("42", "Switch Off", creator="Cached")],
            gd=[gd_level(level_id=99, level_name="Switch Off", is_demon=1, stars=10)],
        )
        monkeypatch.setattr(svc_search, "GDAPI_NAME_SEARCH_ENABLED", False)

        got = svc_search.search_by_name("Switch Off")

        assert [(item.id, item.name) for item in got] == [(42, "Switch Off")]
        assert installed.gd.names == []

    def test_same_level_from_three_sources_is_merged_once(self, sources: Any) -> None:
        """去重的键是 id：GDDL 给难度和 tier，NLW 补作者，plat 不再覆盖"""
        sources(
            gddl=[
                gddl_level(500, "Tidal Wave", rating=35.0, difficulty="Extreme")
            ],
            nlw=[nlw_level("500", "Tidal Wave", creator="OniLink")],
            plat=plat_info("500", "Tidal Wave", creator="SomeoneElse", tier="1 - BEGINNER"),
        )
        got = svc_search.search_by_name("Tidal Wave")

        assert len(got) == 1
        assert got[0].id == 500
        assert got[0].creator == "OniLink"       # NLW 先到，补上了空着的 creator
        assert got[0].tier == "35.0"             # GDDL 的 Rating 先占住了 tier
        assert got[0].difficulty == "Extreme Demon"

    def test_every_source_gets_the_raw_name(self, sources: Any) -> None:
        """All sources receive the raw input rather than the normalized key."""
        installed = sources()
        svc_search.search_by_name("  MiXeD  ")
        assert installed.gddl.names == ["  MiXeD  "]
        assert installed.nlw.names == ["  MiXeD  "]
        assert installed.plat.names == ["  MiXeD  "]
        assert installed.ratedplus.names == ["  MiXeD  "]
        assert installed.recent_demons.names == ["  MiXeD  "]
        assert installed.gd.names == ["  MiXeD  "]

    def test_result_order_follows_insertion(self, sources: Any) -> None:
        """返回的是 dict.values()，Python 3.7+ 保证是插入序。

        榜单索引在前，GD 服务器本体兜底排最后：它是唯一没有名次来源的。
        """
        sources(
            gddl=[gddl_level(1, "N")],
            nlw=[nlw_level("2", "N")],
            plat=plat_info("3", "N"),
            ratedplus=[ratedplus_level(4, "N")],
            recent_demons=[_recent_demon(5, "N")],
            gd=[gd_level(level_id=6, level_name="N", is_demon=1, stars=10)],
        )
        assert [r.id for r in svc_search.search_by_name("N")] == [1, 2, 3, 4, 5, 6]

    def test_nlw_log_line_says_unknown_tier_when_there_is_no_tier(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        r"""tier 缺失时日志要落到 "Unknown Tier"，不能印字面量 "None"

        原来写的是

            logger.info(f"Find a result in {level.source}: " +
                        str(level.tier) or "Unknown" + " Tier")

        `+` 比 `or` 紧，实际是 `(f"..." + str(tier)) or ("Unknown" + " Tier")`，
        左边永远非空，or 那一支根本走不到。
        """
        rec = RecordingLogger()
        monkeypatch.setattr(svc_search, "logger", rec)
        sources(nlw=[nlw_level("42", "X", tier=None, source="IDS")])

        svc_search.search_by_name("X")

        assert "Find a result in IDS: Unknown Tier" in rec.infos
        assert not any("None" in line for line in rec.infos)

    def test_nlw_log_line_keeps_the_tier_when_there_is_one(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """有 tier 就照印，后缀 " Tier" 这下也真的跟上了"""
        rec = RecordingLogger()
        monkeypatch.setattr(svc_search, "logger", rec)
        sources(nlw=[nlw_level("42", "X", tier="7", source="NLW")])

        svc_search.search_by_name("X")

        assert "Find a result in NLW: 7 Tier" in rec.infos

    def test_nlw_log_line_treats_an_empty_tier_as_unknown(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """空串也算没有 tier —— `or` 判的是 falsy"""
        rec = RecordingLogger()
        monkeypatch.setattr(svc_search, "logger", rec)
        sources(nlw=[nlw_level("42", "X", tier="", source="LW")])

        svc_search.search_by_name("X")

        assert "Find a result in LW: Unknown Tier" in rec.infos

    def test_slow_source_times_out_without_hiding_other_matches(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """单个数据源卡住时，其余来源仍按 deadline 内返回结果。"""
        release = threading.Event()

        def _slow(_name: str) -> Any:
            release.wait(10)
            return []

        installed = sources(nlw=[nlw_level("42", "Fast", creator="Cached")])
        monkeypatch.setattr(installed.gddl, "getlevelsbyname", _slow)
        monkeypatch.setattr(svc_search, "SOURCE_LOOKUP_TIMEOUT", 0.2)

        try:
            got = svc_search.search_by_name("Fast")
        finally:
            release.set()

        assert [(item.id, item.name, item.creator) for item in got] == [
            (42, "Fast", "Cached")
        ]

    def test_sources_are_queried_in_parallel(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GDDL 阻塞时 NLW 仍能开始执行，证明三个查询不是串行的。"""
        started = threading.Event()
        gate = threading.Event()

        def _gddl_waiting(_name: str) -> Any:
            started.set()
            gate.wait(5)
            return []

        def _nlw_releases(_name: str) -> Any:
            started.wait(5)
            gate.set()
            return [nlw_level("42", "Parallel", creator="Cached")]

        installed = sources()
        monkeypatch.setattr(installed.gddl, "getlevelsbyname", _gddl_waiting)
        monkeypatch.setattr(installed.nlw, "getlevelbyname", _nlw_releases)
        monkeypatch.setattr(svc_search, "SOURCE_LOOKUP_TIMEOUT", 5)

        got = svc_search.search_by_name("Parallel")

        assert [(item.id, item.name, item.creator) for item in got] == [
            (42, "Parallel", "Cached")
        ]

    def test_network_and_index_sources_use_separate_pools(self) -> None:
        """网络源和内存索引源必须分池。

        共用一个池时「一个源一个 worker」只在没有并发时成立：几次慢搜索就能把
        所有 worker 占满，之后连纯内存的 NLW 都要排队，于是所有源一起错过
        deadline、被判定成全部不可用 —— 表现为无论搜什么都报 GDDL 无响应。
        """
        assert svc_search._INDEX_EXECUTOR is not svc_search._NETWORK_EXECUTOR

    def test_saturated_network_pool_still_lets_indexes_answer(
        self, sources: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """把网络池占满，内存索引源仍要能在 deadline 内给出结果"""
        gate = threading.Event()
        blockers = [
            svc_search._NETWORK_EXECUTOR.submit(gate.wait, 30)
            for _ in range(svc_search.SEARCH_NETWORK_WORKERS)
        ]

        def _blocked(_name: str) -> Any:
            gate.wait(30)
            return []

        installed = sources(nlw=[nlw_level("42", "StillHere", creator="Cached")])
        monkeypatch.setattr(installed.gddl, "getlevelsbyname", _blocked)
        monkeypatch.setattr(svc_search, "SOURCE_LOOKUP_TIMEOUT", 2)

        try:
            got = svc_search.search_by_name("StillHere")
        finally:
            gate.set()
            for blocker in blockers:
                blocker.cancel()

        assert [(item.id, item.name) for item in got] == [(42, "StillHere")]

    def test_cancelled_future_is_reported_as_no_result(self) -> None:
        """CancelledError 继承 BaseException，`except Exception` 抓不到它。

        被 cancel 的 future 之后仍会被 `future.done()` 命中并调 result()，
        这里漏掉它就会一路抛到 handler，用户看到未处理异常而不是「该源没结果」。
        """
        future: Future = Future()
        assert future.cancel() is True
        assert svc_search._collect_result(future, "nlw", "X") is None


# ==========================================================================
# reload_all
# ==========================================================================
class TestReloadAll:
    def test_reloads_all_sources_in_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        for name, module in (
            ("demon_totals", gdlevelsearch.demon_totals),
            ("nlw", gdlevelsearch.nlwapi),
            ("plat", gdlevelsearch.platapi),
            ("aredl", gdlevelsearch.aredlapi),
            ("ratedplus", gdlevelsearch.ratedplusapi),
            ("unrated", gdlevelsearch.unratedlevels),
            ("nong", gdlevelsearch.draw),
        ):
            monkeypatch.setattr(
                module, "reload", (lambda n: lambda **kw: order.append(n))(name)
            )

        gdlevelsearch.reload_all()
        assert order == ["demon_totals", "nlw", "plat", "aredl", "ratedplus", "unrated", "nong"]

    def test_offline_flag_reaches_aredl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """offline=True 时 aredl 必须拿到 allow_network=False，否则管理命令会悄悄联网。"""
        for module in (
            gdlevelsearch.gddl_store,
            gdlevelsearch.nlwapi,
            gdlevelsearch.platapi,
            gdlevelsearch.listsapi,
            gdlevelsearch.ratedplusapi,
            gdlevelsearch.unratedlevels,
            gdlevelsearch.draw,
        ):
            monkeypatch.setattr(module, "reload", lambda **kw: None)

        seen: dict[str, object] = {}
        monkeypatch.setattr(
            gdlevelsearch.aredlapi,
            "reload",
            lambda **kw: seen.update(kw),
        )

        gdlevelsearch.reload_all(offline=True)

        assert seen == {"allow_network": False}

    def test_one_broken_source_does_not_stop_the_others(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """单个源挂了要吞掉继续 —— 内存里留着旧数据也比整张表清空强"""
        order: list[str] = []

        def boom() -> None:
            order.append("nlw-boom")
            raise RuntimeError("缓存文件坏了")

        monkeypatch.setattr(gdlevelsearch.nlwapi, "reload", boom)
        monkeypatch.setattr(
            gdlevelsearch.platapi, "reload", lambda: order.append("plat")
        )
        monkeypatch.setattr(
            gdlevelsearch.aredlapi, "reload", lambda **kw: order.append("aredl")
        )

        gdlevelsearch.reload_all()  # 不该往外抛
        assert order == ["nlw-boom", "plat", "aredl"]

    def test_all_three_broken_still_returns(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for module in (
            gdlevelsearch.nlwapi, gdlevelsearch.platapi, gdlevelsearch.aredlapi,
        ):
            monkeypatch.setattr(
                module,
                "reload",
                lambda **kw: (_ for _ in ()).throw(OSError("no file")),
            )
        assert gdlevelsearch.reload_all() is None


# ==========================================================================
# get_difficulty / getlevelinfo
# ==========================================================================
class TestGetDifficulty:
    def test_switch_off_returns_none_without_calling_gdapi(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(svc_search, "GDAPI_NAME_SEARCH_ENABLED", False)
        monkeypatch.setattr(
            svc_search, "get_level_by_id", lambda _id: pytest.fail("不该打 gdapi")
        )
        assert svc_search.get_difficulty(128) is None

    def test_returns_the_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(svc_search, "GDAPI_NAME_SEARCH_ENABLED", True)
        level = gd_level(stars=10, demon_difficulty=3)
        monkeypatch.setattr(svc_search, "get_level_by_id", lambda _id: level)
        assert svc_search.get_difficulty(128) == level.difficulty_label()

    def test_none_level_gives_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(svc_search, "GDAPI_NAME_SEARCH_ENABLED", True)
        monkeypatch.setattr(svc_search, "get_level_by_id", lambda _id: None)
        assert svc_search.get_difficulty(128) is None

    def test_exception_gives_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(svc_search, "GDAPI_NAME_SEARCH_ENABLED", True)

        def boom(_id: int) -> Any:
            raise RuntimeError("GD 服务器又挂了")

        monkeypatch.setattr(svc_search, "get_level_by_id", boom)
        assert svc_search.get_difficulty(128) is None


class TestGetLevelInfo:
    def test_passes_the_level_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        level = gd_level(name="X")
        monkeypatch.setattr(svc_search, "get_level_by_id", lambda _id: level)
        assert svc_search.getlevelinfo(1) is level

    def test_none_stays_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(svc_search, "get_level_by_id", lambda _id: None)
        assert svc_search.getlevelinfo(1) is None

    def test_exception_is_not_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """和 get_difficulty 不一样，这里没有 try，异常直接往上抛"""

        def boom(_id: int) -> Any:
            raise RuntimeError("boom")

        monkeypatch.setattr(svc_search, "get_level_by_id", boom)
        with pytest.raises(RuntimeError):
            svc_search.getlevelinfo(1)


# ==========================================================================
# 会话字典与几个 Rule
# ==========================================================================
class TestSessionBookkeeping:
    def test_has_cache_is_scoped_to_chat_and_user(self, make_group_event: Any) -> None:
        """缓存按「群 + 人」隔离。

        只按 user_id：A 群搜完跑到 B 群发个数字会选中 A 群的结果。
        只按群：群里任何人发个数字都能替你选中（曾经就是这么坏的）。
        """
        event = make_group_event("随便")
        assert cmd_search.has_cache(event) is False
        cmd_search.search_cache[get_user_context_id(event)] = []
        assert cmd_search.has_cache(event) is True

    def test_has_cache_ignores_another_user_in_the_same_group(
        self, make_group_event: Any
    ) -> None:
        """同一个群里别人的待选结果不该被抢走"""
        owner = make_group_event("随便")
        other = make_group_event("1", user_id=DEFAULT_USER_ID + 1)
        cmd_search.search_cache[get_user_context_id(owner)] = []
        assert cmd_search.has_cache(other) is False

    def test_has_cache_ignores_another_group(self, make_group_event: Any) -> None:
        """同一个人在另一个群里也不该命中"""
        owner = make_group_event("随便")
        elsewhere = make_group_event("1", group_id=999)
        cmd_search.search_cache[get_user_context_id(owner)] = []
        assert cmd_search.has_cache(elsewhere) is False

    def test_has_cache_ignores_a_bare_user_id_or_chat_id(
        self, make_group_event: Any
    ) -> None:
        """防止将来又退回按 user_id / 群号存：两种旧 key 都不该命中"""
        event = make_group_event("随便")
        cmd_search.search_cache[str(DEFAULT_USER_ID)] = []
        cmd_search.search_cache[get_context_id(event)] = []
        assert cmd_search.has_cache(event) is False

    def test_has_fullsearch_and_has_ratings_look_at_session_id(
        self, make_group_event: Any
    ) -> None:
        event = make_group_event("随便")
        session_id = event.get_session_id()
        assert cmd_fullsearch.has_fullsearch(event) is False
        assert cmd_ratings.has_ratings(event) is False

        cmd_fullsearch.fullsearch_sessions[session_id] = object()  # type: ignore[assignment]
        cmd_ratings.ratings_sessions[session_id] = object()  # type: ignore[assignment]
        assert cmd_fullsearch.has_fullsearch(event) is True
        assert cmd_ratings.has_ratings(event) is True

    async def test_drop_fullsearch_cancels_the_timeout_task(self) -> None:
        async def forever() -> None:
            await asyncio.sleep(3600)

        task = asyncio.create_task(forever())
        cmd_fullsearch.fullsearch_sessions["s"] = object()  # type: ignore[assignment]
        cmd_fullsearch.fullsearch_timeouts["s"] = task

        cmd_fullsearch._drop_fullsearch("s")
        await asyncio.sleep(0)

        assert "s" not in cmd_fullsearch.fullsearch_sessions
        assert "s" not in cmd_fullsearch.fullsearch_timeouts
        assert task.cancelled()

    def test_drop_on_an_unknown_session_is_a_no_op(self) -> None:
        cmd_fullsearch._drop_fullsearch("没这个会话")
        cmd_ratings._drop_ratings("没这个会话")

    async def test_clear_all_sessions_wipes_all_three(
        self, make_group_event: Any
    ) -> None:
        """三个选择器同时只能活一个，开新的之前把旧的全清掉"""
        event = make_group_event("随便")
        session_id = event.get_session_id()
        session_key = get_user_context_id(event)

        async def forever() -> None:
            await asyncio.sleep(3600)

        tasks = [asyncio.create_task(forever()) for _ in range(3)]
        cmd_fullsearch.fullsearch_sessions[session_id] = object()  # type: ignore[assignment]
        cmd_fullsearch.fullsearch_timeouts[session_id] = tasks[0]
        cmd_ratings.ratings_sessions[session_id] = object()  # type: ignore[assignment]
        cmd_ratings.ratings_timeouts[session_id] = tasks[1]
        cmd_search.search_cache[session_key] = []
        cmd_search.timeout_tasks[session_key] = tasks[2]

        svc_search._clear_all_sessions(event)
        await asyncio.sleep(0)

        assert cmd_fullsearch.fullsearch_sessions == {}
        assert cmd_ratings.ratings_sessions == {}
        assert cmd_search.search_cache == {}
        assert all(t.cancelled() for t in tasks)


# ==========================================================================
# send_result
# ==========================================================================
class TestSendResult:
    async def test_sends_a_png_image_segment(
        self, fake_bot: FakeBot, make_group_event: Any, stub_image: list[int]
    ) -> None:
        event = make_group_event("随便")
        level = gd_level(name="X")

        await svc_search.send_result(fake_bot, event, level.level_id)

        assert stub_image == [level.level_id]
        segs = image_segments(fake_bot)
        assert len(segs) == 1
        assert segs[0].data["file"].startswith("base64://")

    async def test_forwards_an_already_fetched_level_to_the_renderer(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """调用方手里已有官方记录时，出图不该再打一次 boomlings。

        `*gdsearch <id>` 先查一次拿记录，如果出图再查一次，一条命令就是两个
        最慢请求；上游抖动时用户会等两倍时间，两次结果还可能不是同一关。
        """
        event = make_group_event("随便")
        level = gd_level(name="X")
        seen: list[tuple[int, GDLevel | None, int | None]] = []

        async def _fake(
            level_id: int, gdlevel: GDLevel | None = None, *, personal: int | None = None
        ) -> tuple[Image.Image, LevelRenderData]:
            seen.append((level_id, gdlevel, personal))
            return Image.new("RGB", (1, 1), (7, 8, 9)), LevelRenderData()

        monkeypatch.setattr(svc_search, "create_level_card", _fake)

        await svc_search.send_result(fake_bot, event, level.level_id, level, personal=30)

        assert seen == [(level.level_id, level, 30)]

    @pytest.mark.parametrize(
        ("thumbnail", "codes", "should_retry"),
        [
            (b"thumbnail", (40034006, None), True),
            (b"thumbnail", (40034006, 40034006), True),
            (b"thumbnail", (40034007,), False),
            (b"thumbnail", (None,), False),
            (None, (40034006,), False),
        ],
    )
    async def test_qq_retries_only_content_rejection_with_thumbnail(
        self,
        monkeypatch: pytest.MonkeyPatch,
        thumbnail: bytes | None,
        codes: tuple[int | None, ...],
        should_retry: bool,
    ) -> None:
        bot = Mock(spec=QQBot)
        event = GroupMessageCreateEvent.model_construct(
            id="group-message-1", group_openid="group-openid-1"
        )
        data = LevelRenderData(thumb_bytes=thumbnail, personal=30)
        image = Image.new("RGB", (1, 1))
        build = AsyncMock(return_value=(image, data))
        rendered: list[LevelRenderData] = []

        def draw_placeholder(placeholder: LevelRenderData) -> Image.Image:
            rendered.append(placeholder)
            return image

        send = AsyncMock(side_effect=[
            QQActionFailed(Response(400, content=json.dumps({"code": code})))
            if code is not None else None
            for code in codes
        ])
        bot.send = send
        monkeypatch.setattr(svc_search, "create_level_card", build)
        monkeypatch.setattr(svc_search, "create_level_image", draw_placeholder)

        if codes[-1] is None:
            await svc_search.send_result(bot, event, 81148582, personal=30)
        else:
            with pytest.raises(QQActionFailed) as failure:
                await svc_search.send_result(bot, event, 81148582, personal=30)
            assert failure.value.code == codes[-1]

        build.assert_awaited_once_with(81148582, None, personal=30)
        assert send.await_count == 1 + should_retry
        assert all(call.args[1][0].type == "file_image" for call in send.await_args_list)
        assert rendered == ([replace(data, thumb_bytes=None)] if should_retry else [])
        assert data.thumb_bytes == thumbnail


# ==========================================================================
# *gdsearch
# ==========================================================================
class TestHandleGdsearch:
    async def test_empty_argument_asks_for_one(
        self, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        ok = await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg=""
        )
        assert ok is True
        # 行为是「只回一句话，不去搜也不出图」——提示词怎么写不算行为
        assert len(sent_texts(fake_bot)) == 1
        assert image_segments(fake_bot) == []

    @pytest.mark.parametrize("text", ["12a45", "abcde", "²"])
    async def test_non_numeric_input_only_searches_by_name(
        self, text: str, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """不是纯数字就只走名字；"²" 这种 isdigit() 为真但 int() 解析不了的
        Unicode 数字也必须留在名字这一侧。"""
        seen: list[str] = []
        monkeypatch.setattr(
            cmd_search, "getlevelinfo", lambda _i: pytest.fail("非纯数字不该查 ID")
        )
        monkeypatch.setattr(
            cmd_search, "search_by_name", lambda n: seen.append(n) or SearchResults()
        )
        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg=text
        )
        assert seen == [text]

    @pytest.mark.parametrize("text", ["1", "128", "1234", "12345"])
    async def test_pure_digits_query_id_and_name_together(
        self, text: str, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[int],
    ) -> None:
        """纯数字不再按位数分流：位数是多少都同时查 ID 和名字。

        4 位数字既可能是早期关卡的 ID，也可能是某关的名字，靠长度猜必错一边。
        """
        id_calls: list[int] = []
        name_calls: list[str] = []
        monkeypatch.setattr(
            cmd_search, "getlevelinfo",
            lambda i: (id_calls.append(i), gd_level(name="By ID"))[1],
        )
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda n: name_calls.append(n) or SearchResults(),
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg=text
        )

        assert id_calls == [int(text)]
        assert name_calls == [text]
        assert stub_image == [int(text)]
        assert len(image_segments(fake_bot)) == 1

    async def test_id_and_name_hits_are_both_shown(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[int],
    ) -> None:
        """ID 命中出图，名字那边另有命中就再给一份可选的列表，不加说明文字。"""
        monkeypatch.setattr(
            cmd_search, "getlevelinfo", lambda _i: gd_level(name="By ID")
        )
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults([
                SearchResult(777, "Numeric Name", "Cr"),
                SearchResult(888, "Other Name", "Cr"),
            ]),
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="12345"
        )

        # 先出 ID 对应的那张图，名字那两条进选择器
        assert stub_image == [12345]
        assert len(image_segments(fake_bot)) == 1
        texts = sent_texts(fake_bot)
        assert len(texts) == 2
        assert "777" in texts[1] and "888" in texts[1]
        # 列表只有自己的表头，不再解释「另外按名称匹配到…」
        assert "另外" not in texts[1]

    async def test_id_match_plus_a_single_name_hit_renders_both(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[int],
    ) -> None:
        """名字那边只有一条就直接出图，不停在选择器上。"""
        monkeypatch.setattr(
            cmd_search, "getlevelinfo", lambda _i: gd_level(name="By ID")
        )
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults([SearchResult(777, "Numeric Name", "Cr")]),
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="12345"
        )

        assert stub_image == [12345, 777]
        assert cmd_search.search_cache == {}

    async def test_name_hit_with_the_same_id_is_not_listed_twice(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[int],
    ) -> None:
        """名字搜索把同一个关卡也带回来时，列表里不该出现重复的 ID。"""
        monkeypatch.setattr(
            cmd_search, "getlevelinfo", lambda _i: gd_level(name="By ID")
        )
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults([SearchResult(12345, "12345")]),
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="12345"
        )

        assert stub_image == [12345]
        assert len(sent_texts(fake_bot)) == 1
        assert cmd_search.search_cache == {}

    async def test_unknown_id_still_lists_name_hits(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """ID 查不到但名字查到了：照样把名字的结果给出去。"""
        monkeypatch.setattr(cmd_search, "getlevelinfo", lambda _i: None)
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults([
                SearchResult(11, "A", difficulty="d"),
                SearchResult(22, "B", difficulty="d"),
            ]),
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="12345"
        )

        texts = sent_texts(fake_bot)
        assert len(texts) == 1
        assert "12345" in texts[0]
        assert "11" in texts[0] and "22" in texts[0]
        # 不再额外播报「没有 ID 为 X 的关卡」，直接给名称结果
        assert "没有" not in texts[0]
        assert image_segments(fake_bot) == []

    async def test_unknown_id_says_so(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(cmd_search, "getlevelinfo", lambda _i: None)
        monkeypatch.setattr(cmd_search, "search_by_name", lambda _n: SearchResults())
        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="12345"
        )
        # 行为是「两边都查不到就回一句话，不出图」
        assert len(sent_texts(fake_bot)) == 1
        assert image_segments(fake_bot) == []

    async def test_gdapi_network_failure_gets_a_retryable_message(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[int],
    ) -> None:
        def _unavailable(_id: int) -> Any:
            raise GDAPIUnavailable("offline")

        monkeypatch.setattr(cmd_search, "getlevelinfo", _unavailable)
        monkeypatch.setattr(cmd_search, "search_by_name", lambda _n: SearchResults())
        await run_handler(
            cmd_search.gdsearch,
            fake_bot,
            make_group_event("*gdsearch"),
            arg="12345",
        )

        # 服务不可用时该提示而不是渲染一张 "No info" 废图
        assert cmd_search.GD_API_UNAVAILABLE_MESSAGE in sent_texts(fake_bot)
        assert stub_image == []
        assert image_segments(fake_bot) == []

    async def test_gdapi_network_failure_still_shows_name_hits(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[int],
    ) -> None:
        """ID 那半张查不了，名字那半张有结果就照常给，不要整条报错。"""

        def _unavailable(_id: int) -> Any:
            raise GDAPIUnavailable("offline")

        monkeypatch.setattr(cmd_search, "getlevelinfo", _unavailable)
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults([SearchResult(9, "Only")]),
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="12345"
        )

        assert stub_image == [9]
        assert cmd_search.GD_API_UNAVAILABLE_MESSAGE not in sent_texts(fake_bot)

    async def test_no_name_match_says_so(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cmd_search, "search_by_name", lambda _n: SearchResults())
        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="Nope"
        )
        # 行为是「一个都没搜到就回一句话，不出图」
        assert len(sent_texts(fake_bot)) == 1
        assert image_segments(fake_bot) == []

    async def test_name_lookup_failure_says_service_is_unavailable(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults(sources_available=False),
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="Nope"
        )

        assert cmd_search.SOURCES_UNAVAILABLE_MESSAGE in sent_texts(fake_bot)
        assert image_segments(fake_bot) == []

    async def test_single_match_is_sent_straight_away(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[GDLevel],
    ) -> None:
        """只有一个结果就不再让人选一次，也不建缓存"""
        monkeypatch.setattr(
            cmd_search, "search_by_name", lambda _n: SearchResults([SearchResult(9, "Only")])
        )
        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="Only"
        )
        assert len(image_segments(fake_bot)) == 1
        assert stub_image == [9]
        assert cmd_search.search_cache == {}

    async def test_multiple_matches_are_listed_in_one_message(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """三条结果一条消息发完，每条查到的东西都得在里面；列表怎么排版不算行为"""
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults([
                SearchResult(111, "Full", "Cr", "35.0", "Extreme Demon"),
                SearchResult(222, "NoCreator", None, "12.5", "Insane Demon"),
                SearchResult(333, "NoTier", "Cr2", None, "Hard Demon"),
            ]),
        )
        monkeypatch.setattr(
            cmd_search, "get_difficulty", lambda _i: pytest.fail("有 difficulty 就不该再打 gdapi")
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="X"
        )

        texts = sent_texts(fake_bot)
        assert len(texts) == 1
        for token in (
            "111", "Full", "Cr", "35.0", "Extreme Demon",
            "222", "NoCreator", "12.5", "Insane Demon",
            "333", "NoTier", "Cr2", "Hard Demon",
        ):
            assert token in texts[0], token

    async def test_missing_difficulty_shows_na_and_tier_prefix_only_for_numbers(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """没有难度写 N/A（= 还没评级）；tier 只有数值才加 "t" 前缀。

        GDDL 的 tier 是数值（35.0），Plat 的 tier 是档名（"10 - INSANE"）。
        以前统一拼 "t{...}"，于是 Plat 命中显示成 "t10 - INSANE"；而两边都
        没有难度时会直接印出 "(None)"。
        """
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults([
                SearchResult(111, "GddlHit", tier="35.0", difficulty="Extreme Demon"),
                SearchResult(222, "PlatHit", tier="10 - INSANE"),
                SearchResult(333, "Bare"),
            ]),
        )
        monkeypatch.setattr(cmd_search, "get_difficulty", lambda _i: None)

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="X"
        )

        text = sent_texts(fake_bot)[0]
        assert "t35.0" in text
        assert "t10 - INSANE" not in text
        assert "10 - INSANE" in text
        # 两条没有难度的结果各写一个 N/A，且不能再出现 (None)
        assert text.count("(N/A)") == 2
        assert "(None)" not in text

    async def test_missing_difficulty_falls_back_to_gdapi(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """difficulty 是 None 的条目才会挨个去打 gdapi 补"""
        asked: list[int] = []
        monkeypatch.setattr(
            cmd_search, "search_by_name",
            lambda _n: SearchResults([
                SearchResult(1, "A"), SearchResult(2, "B", difficulty="已知"),
            ]),
        )
        monkeypatch.setattr(
            cmd_search, "get_difficulty",
            lambda i: (asked.append(i), "现查的")[1],
        )

        await run_handler(
            cmd_search.gdsearch, fake_bot, make_group_event("*gdsearch"), arg="X"
        )

        # 只有缺 difficulty 的那条去补，补回来的值也确实进了那条消息
        assert asked == [1]
        assert "现查的" in sent_texts(fake_bot)[0]
        assert "已知" in sent_texts(fake_bot)[0]

    async def test_multiple_matches_arm_the_cache_and_timeout(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, no_timeout_tasks: list[str],
    ) -> None:
        results = SearchResults([
            SearchResult(1, "A", difficulty="d"), SearchResult(2, "B", difficulty="d"),
        ])
        monkeypatch.setattr(cmd_search, "search_by_name", lambda _n: results)

        event = make_group_event("*gdsearch")
        await run_handler(
            cmd_search.gdsearch, fake_bot, event, arg="X"
        )
        await asyncio.sleep(0)

        session_key = get_user_context_id(event)
        assert cmd_search.search_cache[session_key] is results
        assert session_key in cmd_search.timeout_tasks
        assert no_timeout_tasks == [f"search:{session_key}"]


# ==========================================================================
# gdsearch 的序号选择器
# ==========================================================================
class TestHandleChoice:
    @staticmethod
    def _prime(
        event: Any, results: list[SearchResult] | None = None
    ) -> list[SearchResult]:
        results = results or [
            SearchResult(11, "First"), SearchResult(22, "Second"),
        ]
        cmd_search.search_cache[get_user_context_id(event)] = results
        return results

    async def test_no_cache_means_silence(
        self, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        ok = await run_handler(
            cmd_search.gdsearchselect, fake_bot, make_group_event("1")
        )
        assert ok is True
        assert fake_bot.calls == []

    @pytest.mark.parametrize("word", ["结束", "取消", "我要结束了"])
    async def test_stop_words_cancel(
        self, word: str, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        """判的是 `in`，所以整句里带「结束」两个字就算"""
        event = make_group_event(word)
        self._prime(event)
        await run_handler(cmd_search.gdsearchselect, fake_bot, event)

        # 行为是「回一句确认 + 把这个会话的候选缓存清掉」，清缓存才是关键那半
        assert len(sent_texts(fake_bot)) == 1
        assert cmd_search.search_cache == {}

    async def test_non_numeric_input_is_ignored_silently(
        self, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        """不是序号就当没看见，别把群聊别的消息吞了"""
        event = make_group_event("今天天气不错")
        self._prime(event)
        await run_handler(cmd_search.gdsearchselect, fake_bot, event)
        assert fake_bot.calls == []
        assert get_user_context_id(event) in cmd_search.search_cache  # 缓存还在

    @pytest.mark.parametrize("choice", ["0", "3", "99"])
    async def test_out_of_range_index_complains(
        self, choice: str, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        event = make_group_event(choice)
        self._prime(event)
        await run_handler(cmd_search.gdsearchselect, fake_bot, event)
        # 行为是「提示一句 + 缓存留着让人重选」，别的什么都不发
        assert len(sent_texts(fake_bot)) == 1
        assert image_segments(fake_bot) == []
        assert get_user_context_id(event) in cmd_search.search_cache  # 没清掉，可以再选

    async def test_another_member_of_the_group_cannot_pick_the_result(
        self, fake_bot: FakeBot, make_group_event: Any, stub_image: list[int]
    ) -> None:
        """同一个群里别人发序号不能替你选中（曾经按群号存的时候会）"""
        owner = make_group_event("*gdsearch X")
        self._prime(owner)
        intruder = make_group_event("1", user_id=DEFAULT_USER_ID + 1)

        await run_handler(cmd_search.gdsearchselect, fake_bot, intruder)

        assert stub_image == []
        assert fake_bot.calls == []
        assert get_user_context_id(owner) in cmd_search.search_cache

    async def test_valid_index_sends_the_level_and_clears_the_cache(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[GDLevel],
    ) -> None:
        event = make_group_event("2")
        self._prime(event)
        await run_handler(cmd_search.gdsearchselect, fake_bot, event)

        assert stub_image == [22]
        assert len(image_segments(fake_bot)) == 1
        assert cmd_search.search_cache == {}

    async def test_level_lookup_failure_still_renders_from_fallback_sources(
        self, fake_bot: FakeBot, make_group_event: Any, stub_image: list[int],
    ) -> None:
        event = make_group_event("1")
        self._prime(event)
        await run_handler(cmd_search.gdsearchselect, fake_bot, event)
        # 行为是「报错时得把选中那条的 id 说出来」，不然没法查
        assert stub_image == [11]
        assert len(image_segments(fake_bot)) == 1


# ==========================================================================
# *gduser
# ==========================================================================
def make_gduser(**over: Any) -> GDUser:
    user = GDUser()
    user.user_name = "Player"
    user.stars = 1000
    user.moons = 50
    user.demons_count = 30
    user.creator_points = 0
    user.classic_levels = None
    user.platformer_levels = None
    user.demons_breakdown = None
    for key, value in over.items():
        setattr(user, key, value)
    return user


class TestHandleGduser:
    async def test_empty_name_does_not_hit_gdapi(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """空参数只回一句话就完事，不去打 gdapi —— 提示词怎么写不算行为"""
        monkeypatch.setattr(
            cmd_gduser, "get_user_by_name",
            lambda _n: pytest.fail("没给名字就不该去查用户"),
        )
        await run_handler(
            cmd_gduser.gduser, fake_bot, make_group_event("*gduser"), arg=""
        )
        assert len(sent_texts(fake_bot)) == 1

    async def test_unknown_user(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """查不到就只回一句，不再往下发资料"""
        monkeypatch.setattr(cmd_gduser, "get_user_by_name", lambda _n: None)
        await run_handler(
            cmd_gduser.gduser, fake_bot, make_group_event("*gduser"), arg="Nobody"
        )
        assert len(sent_texts(fake_bot)) == 1

    async def test_blocked_user_reports_1005_not_not_found(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """1005 is an IP block, not an unknown user; say so instead of lying."""
        def _blocked(_name: str) -> None:
            raise GDAPIBlocked("1005")

        monkeypatch.setattr(cmd_gduser, "get_user_by_name", _blocked)
        await run_handler(
            cmd_gduser.gduser, fake_bot, make_group_event("*gduser"), arg="Player"
        )

        texts = sent_texts(fake_bot)
        assert len(texts) == 1
        assert "1005" in texts[0]
        assert "没有找到" not in texts[0]

    async def test_minimal_user_gets_the_basic_numbers(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """三段可选信息都为空时也能发出去，用户名和三个计数都在里面"""
        monkeypatch.setattr(cmd_gduser, "get_user_by_name", lambda _n: make_gduser())
        await run_handler(
            cmd_gduser.gduser, fake_bot, make_group_event("*gduser"), arg="Player"
        )
        texts = sent_texts(fake_bot)
        assert len(texts) == 1
        for token in ("Player", "1000", "50", "30"):
            assert token in texts[0], token

    async def test_creator_points_are_included_when_non_zero(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """creator_points 非 0 时那个数字要出现在资料里（0 是不印的，但那是排版）"""
        monkeypatch.setattr(
            cmd_gduser, "get_user_by_name", lambda _n: make_gduser(creator_points=7)
        )
        await run_handler(
            cmd_gduser.gduser, fake_bot, make_group_event("*gduser"), arg="Player"
        )
        assert "7" in sent_texts(fake_bot)[0]

    async def test_truncated_breakdowns_are_ignored(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """截断的统计列表不能让命令因下标越界而失败。"""
        user = make_gduser(
            classic_levels=[1],
            platformer_levels=[2],
            demons_breakdown=[3],
        )
        monkeypatch.setattr(cmd_gduser, "get_user_by_name", lambda _n: user)

        await run_handler(
            cmd_gduser.gduser, fake_bot, make_group_event("*gduser"), arg="Player"
        )

        assert len(sent_texts(fake_bot)) == 1
        assert "Player" in sent_texts(fake_bot)[0]

    async def test_full_breakdown_keeps_every_number(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """三段可选信息都在时，12 个 demon 计数一个都不能漏（怎么排版不算行为）"""
        user = make_gduser(
            classic_levels=[1, 2, 3, 4, 5, 6, 7, 8],
            platformer_levels=[9, 10, 11, 12, 13, 14],
            demons_breakdown=list(range(20, 32)),
        )
        monkeypatch.setattr(cmd_gduser, "get_user_by_name", lambda _n: user)

        await run_handler(
            cmd_gduser.gduser, fake_bot, make_group_event("*gduser"), arg="Player"
        )

        texts = sent_texts(fake_bot)
        assert len(texts) == 1
        for value in range(20, 32):
            assert str(value) in texts[0], value


# ==========================================================================
# *gdsong
# ==========================================================================
GD_SONGINFO_URL = "http://www.boomlings.com/database/getGJSongInfo.php"
GD_SONGUSAGE_URL = "http://www.boomlings.com/database/getGJSongUsage.php"

# getGJSongInfo 的真实响应形状：字段之间用 ~|~ 分隔
SONG_467339 = (
    "1~|~467339~|~2~|~At the Speed of Light~|~3~|~50531~|~4~|~Dimrain47"
    "~|~5~|~9.56~|~10~|~https%3A%2F%2Faudio.ngfiles.com%2F467339.mp3"
)


def make_song(**over: Any) -> GDSongInfo:
    """一个 GDSongInfo，把 *gdsong 一定会读的字段填上。"""
    song = GDSongInfo()
    song.id = 467339
    song.name = "At the Speed of Light"
    song.artist_name = "Dimrain47"
    song.size = 9.56
    for key, value in over.items():
        setattr(song, key, value)
    return song


def song_usage(cells: dict[tuple[int, int], int]) -> list[list[int]]:
    """造 usage_detail 那张 5x7 矩阵：{(稀有度下标, 难度下标): 次数}。"""
    grid = [[0] * 7 for _ in range(5)]
    for (rarity, difficulty), value in cells.items():
        grid[rarity][difficulty] = value
    return grid


class TestParseSongId:
    """parse_song_id(): 用户输入 -> int；不是数字就 None"""

    def test_plain_id(self) -> None:
        assert cmd_gdsong.parse_song_id("467339") == 467339

    def test_surrounding_spaces_are_fine(self) -> None:
        """handler 先 strip 再解析，这里也认两边带空格的写法。"""
        assert cmd_gdsong.parse_song_id(" 467339 ") == 467339

    def test_negative_id_is_kept(self) -> None:
        """官方歌曲在 GD 里是用负数 id 引用的，不能按 isdigit 一刀切掉。"""
        assert cmd_gdsong.parse_song_id("-1") == -1

    @pytest.mark.parametrize("text", ["", "abc", "467339a", "4.5", "1 2"])
    def test_junk_is_none(self, text: str) -> None:
        """这些输入以前会让 handler 里的 int() 抛 ValueError，把整条命令带崩。"""
        assert cmd_gdsong.parse_song_id(text) is None


class TestHandleGdsong:
    async def test_no_arguments_does_not_hit_gdapi(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """空参数只回一句提示，不去打 gdapi —— 提示词怎么写不算行为"""
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info",
            lambda _i: pytest.fail("没给 id 就不该去查歌曲"),
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg=""
        )

        assert len(sent_texts(fake_bot)) == 1

    @pytest.mark.parametrize("arg", ["abc", "467339a", "4.5"])
    async def test_non_numeric_id_does_not_hit_gdapi(
        self, arg: str, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """非数字 id 以前是 int() 抛 ValueError，现在只回一句提示、不打网络"""
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info",
            lambda _i: pytest.fail("非数字 id 不该去查歌曲"),
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg=arg
        )

        assert len(sent_texts(fake_bot)) == 1

    async def test_unknown_song_replies_instead_of_crashing(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GD 对不存在的 id 回 "-1"，这里必须回一句「没找到」。

        替身给的是真的 `GDSongInfo.from_server_response("-1")`，不复刻它的形状：
        以前那是个一个属性都没有的对象，`song.name` 直接 AttributeError。
        """
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info",
            lambda _i: GDSongInfo.from_server_response("-1"),
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"),
            arg="999999999",
        )

        assert len(sent_texts(fake_bot)) == 1

    async def test_gdapi_failure_kills_neither_the_reply_nor_the_song(
        self, fake_bot: FakeBot, make_group_event: Any, stub_requests: Any
    ) -> None:
        """不换 get_song_info 替身、走真的 gdapi + 打桩 HTTP。

        usage 接口回 "-1"（这首歌没有 usage 数据）时，歌曲信息照样要发出去：
        「usage 解析失败」不能变成「查不到歌」。换替身是盖不住这条的。
        """
        stub_requests.post(GD_SONGINFO_URL, text=SONG_467339)
        stub_requests.post(GD_SONGUSAGE_URL, text="-1")

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg="467339"
        )

        text = only_text(fake_bot)
        assert "At the Speed of Light" in text
        for token in ("Dimrain47", "467339"):
            assert token in text, token

    async def test_none_result_replies_once(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """get_song_info 也可能是 None（非文本响应那条防御分支）"""
        monkeypatch.setattr(cmd_gdsong, "get_song_info", lambda _i: None)

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg="1"
        )

        assert len(sent_texts(fake_bot)) == 1

    async def test_gdapi_receives_the_parsed_int(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """查的是 int id，不是用户原样输入的字符串"""
        seen: list[Any] = []

        def fake_get_song_info(song_id: Any) -> GDSongInfo:
            seen.append(song_id)
            return make_song()

        monkeypatch.setattr(cmd_gdsong, "get_song_info", fake_get_song_info)

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg=" 467339 "
        )

        assert seen == [467339]

    async def test_song_without_usage_still_sends_the_song(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """usage_detail 为空时歌名 / 作者 / id 照样得发出去，不能提前 return"""
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info", lambda _i: make_song(usage_detail=None)
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg="467339"
        )

        text = only_text(fake_bot)
        for token in ("At the Speed of Light", "Dimrain47", "467339"):
            assert token in text, token

    async def test_song_counts_are_shown(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """关卡数 / 评分数 / 下载数三个数字都要出现"""
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info",
            lambda _i: make_song(level_count=1234, rated_count=56, downloads=789),
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg="467339"
        )

        text = only_text(fake_bot)
        for token in ("1234", "56", "789"):
            assert token in text, token

    @pytest.mark.parametrize(
        ("level_count", "shown", "hidden"),
        [(200000, "200000", "200K+"), (200001, "200K+", "200001")],
    )
    async def test_level_count_is_capped_at_200k(
        self, level_count: int, shown: str, hidden: str,
        fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """20 万是截断的分界线：正好 200000 还是原数字，200001 起换成 200K+"""
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info", lambda _i: make_song(level_count=level_count)
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg="467339"
        )

        text = only_text(fake_bot)
        assert shown in text
        assert hidden not in text

    async def test_zero_level_count_omits_the_counts(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """level_count 是 0（falsy）时那一整段数字都不印：只剩歌名行 + usage 行"""
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info",
            lambda _i: make_song(level_count=0, rated_count=0, downloads=0),
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg="467339"
        )

        assert len(only_text(fake_bot).splitlines()) == 2

    async def test_each_non_empty_usage_row_takes_one_line(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """usage_detail 里非空的稀有度各占一行，难度名和次数都在"""
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info",
            lambda _i: make_song(
                level_count=1,
                usage_detail=song_usage({(0, 0): 11, (4, 6): 99}),
            ),
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg="467339"
        )

        text = only_text(fake_bot)
        # 11 在 (star-rate, Auto)，99 在 (Mythic, Demon)
        assert "11" in text and "Auto" in text
        assert "99" in text and "Demon" in text
        # 歌名行 + 计数行 + "Usage detail:" + 2 个非空行
        assert len(text.splitlines()) == 3 + 2

    async def test_all_zero_usage_rows_are_skipped(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """整行都是 0 的稀有度不印，但全零矩阵本身是 truthy，表头还是会出来"""
        monkeypatch.setattr(
            cmd_gdsong, "get_song_info",
            lambda _i: make_song(level_count=1, usage_detail=song_usage({})),
        )

        await run_handler(
            cmd_gdsong.gdsong, fake_bot, make_group_event("*gdsong"), arg="467339"
        )

        # 歌名行 + 计数行 + 表头，一行数据都没有
        assert len(only_text(fake_bot).splitlines()) == 3


# ==========================================================================
# *gdrandom 的参数校验
# ==========================================================================
class TestRandomParseArgs:
    """*gd随机推关 的参数解析：位置参数和 -d 混在一起"""

    def test_plain_tier(self) -> None:
        query = cmd_random.parse_args("20")
        assert (query.tier_low, query.tier_high) == (20, -1)
        assert query.difficulty is None

    def test_all_positional_bounds(self) -> None:
        query = cmd_random.parse_args("15 20 7 9")
        assert (query.tier_low, query.tier_high) == (15, 20)
        assert (query.enjoyment_min, query.enjoyment_max) == (7.0, 9.0)

    def test_swapped_bounds_are_put_back_in_order(self) -> None:
        query = cmd_random.parse_args("20 15 9 7")
        assert (query.tier_low, query.tier_high) == (15, 20)
        assert (query.enjoyment_min, query.enjoyment_max) == (7.0, 9.0)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("15 -d 5", "Extreme"),
            ("15 -d easy", "Easy"),
            ("15 -d MEDIUM", "Medium"),
            ("-d hard 15", "Hard"),
            ("15 20 7 -d insane", "Insane"),
            ("15 -d med", "Medium"),
        ],
    )
    def test_difficulty_forms(self, text: str, expected: str) -> None:
        """数字 1-5 和英文名都认、不分大小写、放哪儿都行"""
        query = cmd_random.parse_args(text)
        assert query.difficulty == expected
        assert query.tier_low == 15

    def test_difficulty_does_not_eat_positional_bounds(self) -> None:
        """-d 夹在中间时，它后面的数字还是 tier / enjoyment"""
        query = cmd_random.parse_args("15 20 -d extreme 7")
        assert (query.tier_low, query.tier_high) == (15, 20)
        assert query.enjoyment_min == 7.0
        assert query.difficulty == "Extreme"

    def test_repeated_difficulty_raises(self) -> None:
        """-d 只能写一次：重复了直接报错"""
        with pytest.raises(cmd_random.ArgError):
            cmd_random.parse_args("15 -d easy -d extreme")

    @pytest.mark.parametrize("text", ["", "   ", "-d extreme"])
    def test_missing_tier_raises(self, text: str) -> None:
        """只有 -d 没有 tier 也是错的：tier 下限必填"""
        with pytest.raises(cmd_random.ArgError):
            cmd_random.parse_args(text)

    def test_missing_difficulty_value_raises(self) -> None:
        with pytest.raises(cmd_random.ArgError):
            cmd_random.parse_args("15 -d")

    def test_unknown_difficulty_raises_and_echoes_the_word(self) -> None:
        with pytest.raises(cmd_random.ArgError) as exc:
            cmd_random.parse_args("15 -d legendary")
        assert "legendary" in str(exc.value)

    @pytest.mark.parametrize("text", ["0", "40", "x", "15 20 11"])
    def test_bad_numbers_raise(self, text: str) -> None:
        with pytest.raises(cmd_random.ArgError):
            cmd_random.parse_args(text)


class TestHandleGdrandom:
    async def test_no_arguments_replies_without_searching(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """一个参数都不给就回一句用法，不去 GDDL 抽关 —— 用法怎么写不算行为"""
        fake = FakeGddl()
        monkeypatch.setattr(cmd_random, "Gddl", fake)

        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"), arg=""
        )
        assert len(sent_texts(fake_bot)) == 1
        assert fake.random_calls == []

    @pytest.mark.parametrize(
        "arg",
        [
            "abc",          # tier 不是数字
            "0",            # tier 下越界
            "40",           # tier 上越界
            "5 x",          # tier 高位不是数字
            "5 10 11",      # enjoyment 上越界
            "5 10 3 -1",    # enjoyment 下越界
        ],
    )
    async def test_bad_arguments_are_rejected(
        self, arg: str, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """参数不合法就回一句话打住，一次都不去 GDDL 抽关"""
        fake = FakeGddl()
        monkeypatch.setattr(cmd_random, "Gddl", fake)

        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"), arg=arg
        )
        assert len(sent_texts(fake_bot)) == 1
        assert fake.random_calls == []
        assert image_segments(fake_bot) == []

    async def test_swapped_bounds_are_put_back_in_order(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """写反了也认：tier 高低、enjoyment 高低都会自动交换"""
        fake = FakeGddl()
        monkeypatch.setattr(cmd_random, "Gddl", fake)

        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"),
            arg="20 15 8 3",
        )
        assert fake.random_calls == [(15, 20, 3.0, 8.0, None)]

    async def test_omitted_upper_bound_becomes_minus_one(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl()
        monkeypatch.setattr(cmd_random, "Gddl", fake)

        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"), arg="15"
        )
        assert fake.random_calls == [(15, -1, None, None, None)]

    async def test_difficulty_is_passed_as_the_gddl_enum(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """-d 的数字写法也要换算成搜索接口的枚举值再传下去"""
        fake = FakeGddl()
        monkeypatch.setattr(cmd_random, "Gddl", fake)

        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"),
            arg="15 20 -d 3",
        )
        assert fake.random_calls == [(15, 20, None, None, "Hard")]

    @pytest.mark.parametrize("arg", ["15 -d", "15 -d nope", "-d easy"])
    async def test_bad_difficulty_replies_without_searching(
        self, arg: str, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = FakeGddl()
        monkeypatch.setattr(cmd_random, "Gddl", fake)

        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"), arg=arg
        )
        assert len(sent_texts(fake_bot)) == 1
        assert fake.random_calls == []

    async def test_difficulty_reaches_the_wire(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_requests: Any, make_response: Any,
    ) -> None:
        """不换 Gddl 替身，确认 difficulty 关键字真能进真函数、真出现在请求参数里。

        FakeGddl 收 `**kwargs` 是宽松的，关键字名字写错只有走真函数才会炸。
        """
        sent: list[int] = []

        async def fake_send_result(_bot: Any, _event: Any, level_id: int) -> None:
            sent.append(level_id)

        monkeypatch.setattr(cmd_random, "send_result", fake_send_result)
        stub_requests.get(
            "https://gdladder.com/api/levels",
            make_response(
                json_data={
                    "total": 1,
                    "data": [{
                        "id": "internal-uuid",
                        "levelId": 1000,
                        "rating": 20.5,
                        "enjoyment": 7.5,
                        "name": "Random Pick",
                        "difficulty": "Extreme",
                        "rarity": 0,
                        "publisherName": "RobTop",
                        "songName": "Stereo Madness",
                    }],
                }
            ),
        )

        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"),
            arg="15 20 -d extreme",
        )

        assert stub_requests.calls[-1]["params"]["difficulty"] == "extreme"
        assert sent == [1000]

    async def test_no_match_replies_without_an_image(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cmd_random, "Gddl", FakeGddl())
        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"), arg="15"
        )
        # 行为是「随机挑不出来就回一句话，不出图」
        assert len(sent_texts(fake_bot)) == 1
        assert image_segments(fake_bot) == []

    async def test_hit_sends_the_image(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[GDLevel],
    ) -> None:
        fake = FakeGddl()
        fake.random_result = gddl_level(4321, "Random Pick")
        monkeypatch.setattr(cmd_random, "Gddl", fake)

        await run_handler(
            cmd_random.gdrandom, fake_bot, make_group_event("*gd随机推关"), arg="15"
        )
        assert len(image_segments(fake_bot)) == 1


# ==========================================================================
# *plat随机推关 的参数校验与渲染
# ===========================================================================
class TestHandlePlatRandom:
    @pytest.mark.parametrize("arg", ["0", "14", "abc", "1 2"])
    async def test_bad_arguments_are_rejected(
        self,
        arg: str,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls: list[Any] = []
        monkeypatch.setattr(
            cmd_plat_random.Platapi,
            "getrandomlevelbytier",
            lambda tier=None: calls.append(tier),
        )

        await run_handler(
            cmd_plat_random.platrandom,
            fake_bot,
            make_group_event("*plat随机推关"),
            arg=arg,
        )

        assert len(sent_texts(fake_bot)) == 1
        assert calls == []
        assert image_segments(fake_bot) == []

    async def test_no_argument_uses_all_tiers(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
        stub_image: list[int],
    ) -> None:
        calls: list[Any] = []
        level = plat_info("9876", "Random Plat")

        def pick(tier: int | None = None) -> PlatInfo:
            calls.append(tier)
            return level

        monkeypatch.setattr(cmd_plat_random.Platapi, "getrandomlevelbytier", pick)

        await run_handler(
            cmd_plat_random.platrandom,
            fake_bot,
            make_group_event("*plat随机推关"),
            arg="",
        )

        assert calls == [None]
        assert stub_image == [9876]
        assert len(image_segments(fake_bot)) == 1

    async def test_tier_argument_is_forwarded_and_rendered(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
        stub_image: list[int],
    ) -> None:
        calls: list[Any] = []
        level = plat_info("8765", "Tier Nine", tier="9 - CRUEL")

        def pick(tier: int | None = None) -> PlatInfo:
            calls.append(tier)
            return level

        monkeypatch.setattr(cmd_plat_random.Platapi, "getrandomlevelbytier", pick)

        await run_handler(
            cmd_plat_random.platrandom,
            fake_bot,
            make_group_event("*plat随机推关"),
            arg="9",
        )

        assert calls == [9]
        assert stub_image == [8765]
        assert len(image_segments(fake_bot)) == 1

    async def test_no_matching_tier_sends_text_only(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            cmd_plat_random.Platapi,
            "getrandomlevelbytier",
            lambda _tier=None: None,
        )

        await run_handler(
            cmd_plat_random.platrandom,
            fake_bot,
            make_group_event("*plat随机推关"),
            arg="13",
        )

        assert len(sent_texts(fake_bot)) == 1
        assert "tier 13" in sent_texts(fake_bot)[0]
        assert image_segments(fake_bot) == []


# *gdicon 的参数解析
# ==========================================================================
class TestHandleGdiconArgs:
    async def test_no_arguments_lists_the_gamemodes_from_the_table(
        self, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        """用法怎么写不算行为，但可选 gamemode 那截必须是从 icons.FORMS 现拼的，
        不能在提示里写死一份 —— 加了新 gamemode 而提示没跟上，用户就不知道能用。
        """
        await run_handler(
            cmd_gdicon.gdicon, fake_bot, make_group_event("*gdicon"), arg=""
        )
        texts = sent_texts(fake_bot)
        assert len(texts) == 1
        assert icons.form_names() in texts[0]

    async def test_gamemode_after_the_name_is_taken_as_a_gamemode(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        monkeypatch.setattr(
            cmd_gdicon, "get_user_by_name", lambda n: seen.append(n) or None
        )
        await run_handler(
            cmd_gdicon.gdicon, fake_bot, make_group_event("*gdicon"), arg="RobTop ship"
        )
        # 行为是「gamemode 那个词没被算进用户名」——查用户时用的名字就是证据
        assert seen == ["RobTop"]
        assert len(sent_texts(fake_bot)) == 1

    async def test_a_gamemode_word_in_first_position_is_part_of_the_name(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`and words` 这个条件：第一个词就算叫 wave 也当用户名，有人 ID 就叫这个"""
        seen: list[str] = []
        monkeypatch.setattr(
            cmd_gdicon, "get_user_by_name", lambda n: seen.append(n) or None
        )
        await run_handler(
            cmd_gdicon.gdicon, fake_bot, make_group_event("*gdicon"), arg="wave"
        )
        assert seen == ["wave"]

    async def test_unknown_trailing_word_stays_part_of_the_name(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        monkeypatch.setattr(
            cmd_gdicon, "get_user_by_name", lambda n: seen.append(n) or None
        )
        await run_handler(
            cmd_gdicon.gdicon, fake_bot, make_group_event("*gdicon"),
            arg="Some Player Name",
        )
        assert seen == ["Some Player Name"]

    async def test_dash_a_is_stripped_out_of_the_name(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        monkeypatch.setattr(
            cmd_gdicon, "get_user_by_name", lambda n: seen.append(n) or None
        )
        await run_handler(
            cmd_gdicon.gdicon, fake_bot, make_group_event("*gdicon"), arg="-a RobTop"
        )
        assert seen == ["RobTop"]

    async def test_only_flags_leaves_no_name(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """-a 剥完什么都不剩就回一句话，不去打 gdapi"""
        monkeypatch.setattr(
            cmd_gdicon, "get_user_by_name",
            lambda _n: pytest.fail("只有 flag、没有名字时不该去查用户"),
        )
        await run_handler(
            cmd_gdicon.gdicon, fake_bot, make_group_event("*gdicon"), arg="-a"
        )
        assert len(sent_texts(fake_bot)) == 1

    async def test_single_icon_is_sent_as_an_image(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """名字后面写了 ship 就按 ship 去取图，出来的是图片段而不是一堆文字。

        「取的是哪个 gamemode」直接看传给 icons.fetch_one 的 Form，
        比去说明文字里找 "Ship" 两个字靠谱（文案随时会改）。
        """
        user = GDUser()
        user.user_name = "RobTop"
        monkeypatch.setattr(cmd_gdicon, "get_user_by_name", lambda _n: user)
        asked: list[Any] = []

        async def fake_fetch_one(u: GDUser, form: Any) -> Image.Image:
            asked.append(form)
            return Image.new("RGBA", (2, 2))

        monkeypatch.setattr(icons, "fetch_one", fake_fetch_one)

        await run_handler(
            cmd_gdicon.gdicon, fake_bot, make_group_event("*gdicon"), arg="RobTop ship"
        )

        assert asked == [icons.FORM_BY_KEY["ship"]]
        assert len(sent_texts(fake_bot)) == 1
        assert len(image_segments(fake_bot)) == 1

    async def test_icon_service_failure_sends_no_image(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """没给 gamemode 时默认 cube；取不到图就只回一句话，不发空图"""
        user = GDUser()
        user.user_name = "RobTop"
        monkeypatch.setattr(cmd_gdicon, "get_user_by_name", lambda _n: user)
        asked: list[Any] = []

        async def fake_fetch_one(u: GDUser, form: Any) -> None:
            asked.append(form)

        monkeypatch.setattr(icons, "fetch_one", fake_fetch_one)

        await run_handler(
            cmd_gdicon.gdicon, fake_bot, make_group_event("*gdicon"), arg="RobTop"
        )
        assert asked == [icons.resolve_form(icons.DEFAULT_FORM)]
        assert len(sent_texts(fake_bot)) == 1
        assert image_segments(fake_bot) == []


# ==========================================================================
# *dailydemon
# ==========================================================================
class TestHandleDailyDemon:
    async def test_error_from_the_picker_is_relayed(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 这条**故意**保留全等：字面量是本用例自己塞给挑选器的，不是生产文案。
        # 要锁的行为就是「挑选器给什么错误话术就原样转发什么」，一个字都不能加工。
        # 用个明显假的串，免得以后有人以为这是插件里的提示语而去"顺手统一措辞"。
        error = "【挑选器自己的错误话术】"
        monkeypatch.setattr(
            cmd_dailydemon, "get_daily_demon", lambda: (None, error)
        )
        await run_handler(
            cmd_dailydemon.dailydemon, fake_bot, make_group_event("*dailydemon")
        )
        assert sent_texts(fake_bot) == [error]
        assert image_segments(fake_bot) == []

    async def test_picker_returns_an_id_to_the_renderer(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
        stub_image: list[int],
    ) -> None:
        monkeypatch.setattr(
            cmd_dailydemon, "get_daily_demon",
            lambda: (777, ""),
        )

        await run_handler(
            cmd_dailydemon.dailydemon, fake_bot, make_group_event("*dailydemon")
        )
        # 详细信息拿不到时也得把关卡名和 id 说出来（用例名说的就是这件事），
        # 具体怎么组句不算行为
        assert stub_image == [777]
        assert len(image_segments(fake_bot)) == 1

    async def test_happy_path_sends_the_image_without_a_caption(
        self, fake_bot: FakeBot, make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch, stub_image: list[int],
    ) -> None:
        monkeypatch.setattr(
            cmd_dailydemon, "get_daily_demon",
            lambda: (777, ""),
        )

        await run_handler(
            cmd_dailydemon.dailydemon, fake_bot, make_group_event("*dailydemon")
        )

        # 成功路径不带说明文字
        assert stub_image == [777]
        assert sent_texts(fake_bot) == [""]
        assert len(image_segments(fake_bot)) == 1


# ==========================================================================
# *aredlrank
# ==========================================================================
class TestHandleAredlRank:
    @pytest.mark.parametrize(
        "arg", ["", "abc", "0", "-1", "11", "1 2 3", "1 abc", "abc 2", "0 5", "1 11"]
    )
    async def test_bad_arguments_are_rejected(
        self,
        arg: str,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reject non-numeric, out-of-range, and malformed two-argument input."""
        asked: list[int] = []
        monkeypatch.setattr(cmd_aredlrank.Aredl, "getmaxposition", lambda: 10)
        monkeypatch.setattr(
            cmd_aredlrank.Aredl, "getlevelbyposition", asked.append
        )

        await run_handler(
            cmd_aredlrank.aredlrank,
            fake_bot,
            make_group_event("*aredlrank"),
            arg=arg,
        )

        assert len(sent_texts(fake_bot)) == 1
        assert asked == []
        assert image_segments(fake_bot) == []

    async def test_out_of_range_message_carries_the_current_bound(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cmd_aredlrank.Aredl, "getmaxposition", lambda: 12)
        await run_handler(
            cmd_aredlrank.aredlrank,
            fake_bot,
            make_group_event("*aredlrank"),
            arg="13",
        )
        assert "12" in sent_texts(fake_bot)[0]

    async def test_rank_is_forwarded_and_rendered(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
        stub_image: list[int],
    ) -> None:
        asked: list[int] = []
        drawn: list[tuple[int, int]] = []
        monkeypatch.setattr(cmd_aredlrank.Aredl, "getmaxposition", lambda: 10)

        def unexpected_draw(lower: int, upper: int) -> int:
            drawn.append((lower, upper))
            return -1

        def lookup(position: int) -> SimpleNamespace:
            asked.append(position)
            return SimpleNamespace(level_id=4242)

        monkeypatch.setattr(cmd_aredlrank.Aredl, "getlevelbyposition", lookup)
        monkeypatch.setattr(cmd_aredlrank.random, "randint", unexpected_draw)

        await run_handler(
            cmd_aredlrank.aredlrank,
            fake_bot,
            make_group_event("*aredlrank"),
            arg="3",
        )

        assert asked == [3]
        assert drawn == []
        assert stub_image == [4242]
        assert len(image_segments(fake_bot)) == 1

    @pytest.mark.parametrize(
        ("arg", "bounds", "drawn_rank"),
        [("2 8", (2, 8), 6), ("8 2", (2, 8), 6), ("5 5", (5, 5), 5)],
    )
    async def test_two_arguments_draw_rank_within_bounds(
        self,
        arg: str,
        bounds: tuple[int, int],
        drawn_rank: int,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
        stub_image: list[int],
    ) -> None:
        """Two arguments define inclusive bounds in either order."""
        drawn: list[tuple[int, int]] = []
        asked: list[int] = []

        def draw(lower: int, upper: int) -> int:
            drawn.append((lower, upper))
            return drawn_rank

        def lookup(position: int) -> SimpleNamespace:
            asked.append(position)
            return SimpleNamespace(level_id=4242)

        monkeypatch.setattr(cmd_aredlrank.Aredl, "getmaxposition", lambda: 10)
        monkeypatch.setattr(cmd_aredlrank.Aredl, "getlevelbyposition", lookup)
        monkeypatch.setattr(cmd_aredlrank.random, "randint", draw)

        await run_handler(
            cmd_aredlrank.aredlrank,
            fake_bot,
            make_group_event("*aredlrank"),
            arg=arg,
        )

        assert drawn == [bounds]
        assert asked == [drawn_rank]
        assert stub_image == [4242]
        assert len(image_segments(fake_bot)) == 1

    async def test_missing_rank_logs_an_error_and_reports_to_the_user(
        self,
        fake_bot: FakeBot,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """排名在范围内但索引里没有：日志要报错，用户要收到提示，不出图。"""
        logged: list[str] = []
        monkeypatch.setattr(cmd_aredlrank.Aredl, "getmaxposition", lambda: 10)
        monkeypatch.setattr(cmd_aredlrank.Aredl, "getlevelbyposition", lambda _p: None)
        # nonebot 的 logger 是 loguru，caplog 抓不到，直接换掉 error
        monkeypatch.setattr(
            cmd_aredlrank.logger, "error", lambda msg, *a, **k: logged.append(msg)
        )

        await run_handler(
            cmd_aredlrank.aredlrank,
            fake_bot,
            make_group_event("*aredlrank"),
            arg="5",
        )

        assert len(logged) == 1
        assert "[aredlrank]" in logged[0]
        assert len(sent_texts(fake_bot)) == 1
        assert "5" in sent_texts(fake_bot)[0]
        assert image_segments(fake_bot) == []

    async def test_empty_dataset_sends_text_only(
        self, fake_bot: FakeBot, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """数据还没载入时最大排名是 0，别回一句「排名要在 1-0 之间」。"""
        monkeypatch.setattr(cmd_aredlrank.Aredl, "getmaxposition", lambda: 0)
        await run_handler(
            cmd_aredlrank.aredlrank,
            fake_bot,
            make_group_event("*aredlrank"),
            arg="1",
        )
        assert len(sent_texts(fake_bot)) == 1
        assert image_segments(fake_bot) == []


# ==========================================================================
# *gdsearchhelp
# ==========================================================================
class TestHandleGdsearchHelp:
    async def test_mentions_every_command_it_documents(
        self, fake_bot: FakeBot, make_group_event: Any
    ) -> None:
        await run_handler(
            cmd_help.gdsearchhelp, fake_bot, make_group_event("*gdsearchhelp")
        )
        text = sent_texts(fake_bot)[0]
        for cmd in ("*gdsearch", "*gdfullsearch", "*gdratings", "*references"):
            assert cmd in text
