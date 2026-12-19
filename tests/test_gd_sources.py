"""gdlevelsearch 里几个数据源模块的单元测试。

覆盖：gddlapi（GDDL 网站接口 + 分页）、nlwapi（NLW/IDS/LW/HDS 本地缓存）、
platapi（plat_combined.json）、dailydemon（每日一关的挑选/落地逻辑）、
icons（gamemode 图标的参数拼装与拼图几何）。

三条硬约束：
1. 不联网 —— 所有 HTTP 都走 conftest 的 stub_requests / stub_httpx；
2. 不碰仓库工作区 —— 所有数据文件都写在 tmp_path 里，模块级的全局状态
   （nlwapi 的四张表、platapi 的六个全局、dailydemon 的 r）用 fixture 换掉并还原；
3. 不依赖真实时钟 —— dailydemon 的日期一律显式传入。

出图部分只断言尺寸/模式/没抛异常，不去比像素。
"""

from __future__ import annotations

import json
import threading
import time
import zipfile

# datetime 只在这里用来造固定日期，绝不取 now()
from datetime import date

# dailydemon 必须用 import_module 拿：gdlevelsearch/__init__.py:655 有一句
# `dailydemon = on_command("dailydemon")`，把同名子模块在包命名空间里盖掉了，
# `from ... import dailydemon` 拿到的是那个 Matcher，不是模块。
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageChops

from tests.test_gdapi import aredl_dict_payload
from tests.test_gdlevelsearch_entry import RecordingLogger
from xiaozu_bot.plugins.gdlevelsearch import (
    aredlapi,
    gddl_store,
    gddlapi,
    iconrender,
    icons,
    nlwapi,
    paths,
    platapi,
    ratedplusapi,
)
from xiaozu_bot.plugins.gdlevelsearch.api import unratedlevels
from xiaozu_bot.plugins.gdlevelsearch.api.gdapi import GDUser
from xiaozu_bot.plugins.gdlevelsearch.api.gddlapi import (
    GDDL_LIMIT_MAX,
    GDDL_LIMIT_MIN,
    GDDL_PLAT_LENGTH,
    GDDL_SUBMISSION_LIMIT,
    Gddl,
    GDDLLevel,
    GDDLSearchEntry,
    LevelMeta,
    SongInfo,
    Submission,
    SubmissionPage,
)
from xiaozu_bot.plugins.gdlevelsearch.api.nlwapi import (
    HDSlevel,
    IDSlevel,
    Level,
    LWlevel,
    Nlw,
    NLWlevel,
)
from xiaozu_bot.plugins.gdlevelsearch.api.platapi import Platapi, PlatData, PlatInfo
from xiaozu_bot.plugins.gdlevelsearch.api.ratedplusapi import Ratedplus, RatedplusLevel

dailydemon = import_module("xiaozu_bot.plugins.gdlevelsearch.commands.dailydemon")

# ==========================================================================
# 造数据的小工具
# ==========================================================================

GDDL_LEVEL_URL = "https://gdladder.com/api/levels/"
GDDL_SEARCH_URL = "https://gdladder.com/api/levels"


def make_song_payload(**over: Any) -> dict[str, Any]:
    """SongDTO"""
    payload = {
        "ID": -1,
        "Name": "Stereo Madness",
        "Author": "ForeverBound",
        "Size": 1.5,
    }
    payload.update(over)
    return payload


def make_meta_payload(**over: Any) -> dict[str, Any]:
    """LevelMetaDTO。Length 默认 4（Long），要测 plat 就传 6。"""
    payload = {
        "ID": 1000,
        "Name": "Test Level",
        "Description": "a description",
        "SongID": -1,
        "Length": 4,
        "IsTwoPlayer": False,
        "Difficulty": "Extreme",
        "Rarity": 0,
        "PublisherID": 7,
        "UploadedAt": None,
        "Song": make_song_payload(),
    }
    payload.update(over)
    return payload


def make_level_payload(**over: Any) -> dict[str, Any]:
    """LevelDTO，14 个字段一个不少（GDDLLevel 全是 jsondict[...] 硬取）。"""
    meta_over = over.pop("meta", {})
    payload = {
        "ID": 1000,
        "Rating": 20.5,
        "Enjoyment": 7.5,
        "Deviation": 1.25,
        "RatingCount": 12,
        "EnjoymentCount": 10,
        "SubmissionCount": 15,
        "TwoPlayerRating": None,
        "TwoPlayerEnjoyment": None,
        "TwoPlayerDeviation": None,
        "DefaultRating": None,
        "Showcase": "dQw4w9WgXcQ",
        "Meta": make_meta_payload(**meta_over),
    }
    payload.update(over)
    return payload


def make_search_payload(**over: Any) -> dict[str, Any]:
    """The compact, lowercase DTO returned by the levels search endpoint."""
    payload = {
        "id": 1000,
        "rating": 20.5,
        "enjoyment": 7.5,
        "name": "Test Level",
        "difficulty": "Extreme",
        "rarity": 0,
        "publisherName": "Test Publisher",
        "songName": "Stereo Madness",
    }
    payload.update(over)
    return payload


def make_submission_payload(**over: Any) -> dict[str, Any]:
    """SubmissionDTO。上游改字段名时只改这一处，用例不用一条条跟着改。"""
    payload = {
        "ID": 7,
        "Rating": 21,
        "Enjoyment": 8.5,
        "RefreshRate": 240,
        "Device": "PC",
        "Proof": "https://youtu.be/p",
        "IsSolo": False,
        "Progress": 100,
        "Attempts": 1234,
        "DateAdded": "2026-01-02T03:04:05Z",
        "UserID": 42,
        "User": {"Name": "someone"},
        "SecondaryUser": {"Name": "partner"},
    }
    payload.update(over)
    return payload


# SubmissionDTO 的键 -> Submission 实例上的属性名。
# User / SecondaryUser 是嵌套结构（只取里面的 Name），不在这张表里。
SUBMISSION_FIELDS: dict[str, str] = {
    "ID": "id",
    "Rating": "rating",
    "Enjoyment": "enjoyment",
    "RefreshRate": "refresh_rate",
    "Device": "device",
    "Proof": "proof",
    "IsSolo": "is_solo",
    "Progress": "progress",
    "Attempts": "attempts",
    "DateAdded": "date_added",
    "UserID": "user_id",
}


def make_submission_page_payload(
    ids: tuple[int, ...] = (1, 2, 3), **over: Any
) -> dict[str, Any]:
    """/api/level/{id}/submissions 的一页，ids 决定这一页里有哪几条提交。"""
    payload = {
        "total": len(ids),
        "limit": GDDL_SUBMISSION_LIMIT,
        "page": 0,
        "data": [make_submission_payload(ID=i) for i in ids],
    }
    payload.update(over)
    return payload


def make_nlw_row(
    level_id: int = 1, name: str = "Alpha", **over: Any
) -> dict[str, Any]:
    """一行表格数据，四个源（NLW/IDS/LW/HDS）共用同一份字段。"""
    row = {
        "name": name,
        "creator": "SomeCreator",
        "length": "1:23",
        "checkpoints": None,
        "id": level_id,
        "description": "some description",
        "video": "https://youtu.be/xxxx",
        "tier": "1",
        "skillset": "wave",
        "enjoyment": 5.0,
    }
    row.update(over)
    return row


def make_plat_row(
    level_id: str = "111", name: str = "Plat A", **over: Any
) -> dict[str, Any]:
    row = {
        "name": name,
        "id": level_id,
        "tier": "9 - CRUEL",
        "tpl": "100",
        "pemonlist": "41",
        "creator": "No ob",
        "tags": ["Deathless", "Precision"],
        "enjoyment": 8.5,
        "video": "https://youtu.be/xxxx",
        "weight": "100",
        "section": "TPL",
        "derived_from": None,
        "derived_levels": [],
    }
    row.update(over)
    return row


@pytest.fixture
def gddl_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use an isolated in-memory GDDL snapshot for fallback tests."""
    monkeypatch.setattr(gddl_store, "levels", [])
    monkeypatch.setattr(gddl_store, "by_id", {})
    monkeypatch.setattr(gddl_store, "_by_name", {})
    monkeypatch.setattr(gddl_store, "fetched_at", None)
    gddl_store._rebuild_indexes(
        [
            {
                "id": 123,
                "rating": 20.5,
                "enjoyment": 7.5,
                "name": "Cached Level",
                "difficulty": "Extreme",
                "rarity": 0,
                "publisherName": "RobTop",
                "songName": "Stereo Madness",
            },
            {
                "id": 456,
                "rating": 30,
                "enjoyment": 9,
                "name": "Another Level",
                "difficulty": "Extreme",
                "rarity": 0,
                "publisherName": "RobTop",
                "songName": "Stereo Madness",
            },
        ],
        "test",
    )


@pytest.fixture
def empty_gddl_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """提供一个完全空的 GDDL 本地快照，避免 local fallback 污染纯 HTTP 测试。"""
    monkeypatch.setattr(gddl_store, "levels", [])
    monkeypatch.setattr(gddl_store, "by_id", {})
    monkeypatch.setattr(gddl_store, "_by_name", {})
    monkeypatch.setattr(gddl_store, "fetched_at", None)


# ==========================================================================
# gddlapi —— 常量
# ==========================================================================
class TestGddlConstants:
    def test_constants_match_the_web_api(self) -> None:
        """这几个常量就是接口契约，改一个都要有人来改测试。

        网页上一页 10 条；limit 只认 1-30（超了直接 400）；
        Length 枚举里 6 = platformer；三张白名单是照着接口文档抄的。
        """
        assert GDDL_SUBMISSION_LIMIT == 10
        assert (GDDL_LIMIT_MIN, GDDL_LIMIT_MAX) == (1, 30)
        assert GDDL_PLAT_LENGTH == 6
        assert {
            "attempts",
            "dateAdded",
            "enjoyment",
            "rating",
            "progress",
            "refreshRate",
            "username",
        } == gddlapi.SUBMISSION_SORTS
        assert {"asc", "desc"} == gddlapi.SORT_DIRECTIONS
        assert {"all", "victors", "incomplete"} == gddlapi.PROGRESS_FILTERS


# ==========================================================================
# gddlapi —— 数据类
# ==========================================================================
class TestGddlModels:
    def test_song_info_only_keeps_three_fields(self) -> None:
        """SongDTO 有 Size，但 SongInfo 不收，to_dict 里不该冒出来"""
        song = SongInfo(make_song_payload(Size=99.0))
        assert (song.ID, song.Name, song.Author) == (
            -1,
            "Stereo Madness",
            "ForeverBound",
        )
        assert set(song.to_dict()) == {"ID", "Name", "Author"}

    def test_song_info_str(self) -> None:
        song = SongInfo(make_song_payload(ID=5, Name="N", Author="A"))
        assert str(song) == "ID: 5\nName: N\nAuthor: A"

    def test_song_info_requires_all_three_keys(self) -> None:
        """三个键全是硬取，缺任何一个都是 KeyError"""
        for missing in ("ID", "Name", "Author"):
            payload = make_song_payload()
            del payload[missing]
            with pytest.raises(KeyError, match=missing):
                SongInfo(payload)

    def test_level_meta_is_pemon_boundary(self) -> None:
        """只有 Length == 6 才算 plat，5（XL）和 7（不存在的值）都不算"""
        for length, expected in [
            (1, False),
            (4, False),
            (5, False),
            (GDDL_PLAT_LENGTH, True),
            (7, False),
        ]:
            meta = LevelMeta(make_meta_payload(Length=length))
            assert meta.is_pemon() is expected, length

    def test_level_meta_drops_publisher_and_uploaded_at(self) -> None:
        """__init__ 压根没读 PublisherID / UploadedAt，实例上就不该有 PublisherID。

        UploadedAt 因为类上有默认值 None 还能取到，PublisherID 只有类型注解，
        取它会 AttributeError —— 这是源码现状，不是笔误。
        """
        meta = LevelMeta(make_meta_payload())
        assert set(meta.to_dict()) == {
            "ID",
            "Name",
            "Description",
            "SongID",
            "Length",
            "IsTwoPlayer",
            "Difficulty",
            "Rarity",
            "seconds",
            "Song",
        }
        assert meta.UploadedAt is None
        assert meta.seconds is None
        assert not hasattr(meta, "PublisherID")

    def test_level_meta_preserves_rarity(self) -> None:
        meta = LevelMeta(make_meta_payload(Rarity=4))
        assert meta.Rarity == 4
        assert isinstance(meta.Rarity, int)

    def test_gddl_level_every_key_lands_on_the_attribute_of_the_same_name(self) -> None:
        """LevelDTO 的键名和属性名一一对应；number|null 的字段要原样保留 null 而不是变 0。

        照着 make_level_payload 的键走，DTO 加字段时这里自动跟着校验。
        """
        for payload in (
            make_level_payload(),
            make_level_payload(Rating=None, Enjoyment=None, Deviation=None),
        ):
            level = GDDLLevel(payload)
            for key, value in payload.items():
                if key == "Meta":
                    continue
                assert getattr(level, key) == value, key
            assert level.Meta.Song.Name == payload["Meta"]["Song"]["Name"]
            assert level.Tags == []

    def test_gddl_level_tags_default_and_passthrough(self) -> None:
        tags = [{"Name": "Timings", "Count": 3}]
        assert GDDLLevel(make_level_payload(), tags).Tags == tags
        assert GDDLLevel(make_level_payload(), []).Tags == []

    def test_gddl_level_is_pemon_delegates_to_meta(self) -> None:
        assert GDDLLevel(make_level_payload(meta={"Length": 6})).is_pemon() is True
        assert GDDLLevel(make_level_payload(meta={"Length": 5})).is_pemon() is False

    def test_gddl_level_name_reads_through_to_meta(self) -> None:
        """详情 DTO 的关卡名藏在 Meta.Name 里，`Name` 属性把它提到和搜索 DTO 同级。

        `ratings.resolve_level` 对详情 DTO（按 id 查）和搜索 DTO（按名字查）
        都读 `level.Name`，所以两边必须同名同义 —— 详情这边以前没有这个属性。
        """
        level = GDDLLevel(make_level_payload(meta={"Name": "Detail Level"}))
        assert level.Name == level.Meta.Name == "Detail Level"
        assert GDDLSearchEntry(make_search_payload(name="Compact")).Name == "Compact"

        # Meta 被清掉时回 None 而不是 AttributeError，这就是属性里那个条件分支
        level.Meta = None
        assert level.Name is None

    def test_gddl_level_missing_key_raises(self) -> None:
        """所有字段都是硬取，少任何一个都是 KeyError（调用方得自己接住）"""
        for missing in make_level_payload():
            payload = make_level_payload()
            del payload[missing]
            with pytest.raises(KeyError):
                GDDLLevel(payload)

    def test_search_entry_uses_the_compact_search_dto(self) -> None:
        entry = GDDLSearchEntry(make_search_payload(id=42, name="Compact"))
        assert entry.ID == 42
        assert entry.Name == "Compact"
        assert entry.Rating == 20.5
        assert entry.Enjoyment == 7.5
        assert entry.Difficulty == "Extreme"
        assert entry.Rarity == 0
        assert entry.PublisherName == "Test Publisher"
        assert entry.SongName == "Stereo Madness"
        assert entry.is_pemon() is False

    def test_search_entry_requires_lowercase_api_keys(self) -> None:
        payload = make_search_payload()
        del payload["name"]
        with pytest.raises(KeyError, match="name"):
            GDDLSearchEntry(payload)


class TestSubmission:
    def test_every_key_maps_to_its_attribute(self) -> None:
        """SubmissionDTO 的键按 SUBMISSION_FIELDS 落到属性上，嵌套的 User 只取 Name。

        IsSolo 在样例里是 False：`.get(key, True)` 的坑就在这，
        显式的 False 必须留住，不能被默认值顶掉。
        """
        payload = make_submission_payload()
        sub = Submission(payload)
        for key, attr in SUBMISSION_FIELDS.items():
            assert getattr(sub, attr) == payload[key], key
        assert sub.is_solo is False
        assert sub.user_name == payload["User"]["Name"]
        assert sub.second_user_name == payload["SecondaryUser"]["Name"]

    def test_empty_payload_is_all_none_except_is_solo(self) -> None:
        """Submission 全用 .get，空 dict 也能构造出来，is_solo 默认 True"""
        sub = Submission({})
        for attr in SUBMISSION_FIELDS.values():
            if attr == "is_solo":
                continue
            assert getattr(sub, attr) is None, attr
        assert sub.user_name is None
        assert sub.second_user_name is None
        assert sub.is_solo is True

    def test_null_user_objects_do_not_explode(self) -> None:
        """User / SecondaryUser 是 null 的时候要退化成空 dict，不能 AttributeError"""
        sub = Submission(make_submission_payload(User=None, SecondaryUser=None))
        assert sub.user_name is None
        assert sub.second_user_name is None

    def test_to_dict_is_a_copy(self) -> None:
        sub = Submission(make_submission_payload(ID=1))
        dumped = sub.to_dict()
        dumped["id"] = 999
        assert sub.id == 1


class TestSubmissionPage:
    def test_defaults_on_empty_payload(self) -> None:
        page = SubmissionPage({})
        assert page.total == 0
        assert page.limit == GDDL_SUBMISSION_LIMIT
        assert page.page == 0
        assert page.submissions == []
        assert page.total_pages == 1

    def test_parses_submissions(self) -> None:
        page = SubmissionPage(make_submission_page_payload())
        assert [s.id for s in page.submissions] == [1, 2, 3]
        assert all(isinstance(s, Submission) for s in page.submissions)

    def test_total_pages_boundaries(self) -> None:
        """向上取整，且至少 1 页。整除的边界两侧都要对。"""
        for total, limit, expected in [
            (0, 10, 1),
            (1, 10, 1),
            (9, 10, 1),
            (10, 10, 1),
            (11, 10, 2),
            (20, 10, 2),
            (21, 10, 3),
            (5, 1, 5),
            (30, 30, 1),
            (31, 30, 2),
        ]:
            page = SubmissionPage({"total": total, "limit": limit})
            assert page.total_pages == expected, (total, limit)

    def test_total_pages_guards_against_bad_limit(self) -> None:
        """limit <= 0 直接返回 1，不能除零也不能出负数页"""
        for limit in (0, -1, -30):
            assert SubmissionPage({"total": 100, "limit": limit}).total_pages == 1, limit

    def test_page_number_is_taken_as_is(self) -> None:
        """page 是接口回什么就是什么（0 起），这里不做任何换算"""
        assert SubmissionPage(make_submission_page_payload(page=3)).page == 3


# ==========================================================================
# gddlapi —— HTTP
# ==========================================================================
class TestGddlGetSubmissions:
    def test_happy_path(self, stub_requests: Any, make_response: Any) -> None:
        stub_requests.get(
            "https://gdladder.com/api/levels/1000/submissions",
            make_response(json_data=make_submission_page_payload(ids=(1, 2))),
        )
        page = Gddl.getsubmissions(1000)
        assert page is not None
        assert page.total == 2
        assert [s.id for s in page.submissions] == [1, 2]
        call = stub_requests.calls[-1]
        assert call["url"] == "https://gdladder.com/api/levels/1000/submissions"
        assert call["params"] == {"page": 0, "limit": GDDL_SUBMISSION_LIMIT}
        assert call["timeout"] == 15
        # 没有配置 key 时不带这个头（GDDL 会 401，搜索退回本地快照）。
        assert "Authorization" not in call["headers"]

    def test_configured_key_is_sent_as_bearer(
        self, stub_requests: Any, make_response: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_requests.get("/submissions", make_response(json_data={}))
        monkeypatch.setattr(gddlapi, "apikey", "test-key")

        Gddl.getsubmissions(1000)

        assert stub_requests.calls[-1]["headers"]["Authorization"] == "Bearer test-key"

    @pytest.mark.parametrize(
        ("page_in", "expected"),
        [(-100, 0), (-1, 0), (0, 0), (1, 1), (7, 7)],
    )
    def test_page_is_clamped_to_non_negative(
        self, stub_requests: Any, make_response: Any, page_in: int, expected: int
    ) -> None:
        stub_requests.get("/submissions", make_response(json_data={}))
        Gddl.getsubmissions(1, page=page_in)
        assert stub_requests.calls[-1]["params"]["page"] == expected

    @pytest.mark.parametrize(
        ("limit_in", "expected"),
        [(-5, 1), (0, 1), (1, 1), (2, 2), (29, 29), (30, 30), (31, 30), (999, 30)],
    )
    def test_limit_is_clamped_to_1_30(
        self, stub_requests: Any, make_response: Any, limit_in: int, expected: int
    ) -> None:
        """两端都要卡住：0 和 31 分别被顶成 1 和 30，1/30 本身不动"""
        stub_requests.get("/submissions", make_response(json_data={}))
        Gddl.getsubmissions(1, limit=limit_in)
        assert stub_requests.calls[-1]["params"]["limit"] == expected

    @pytest.mark.parametrize("sort", sorted(gddlapi.SUBMISSION_SORTS))
    def test_known_sorts_are_forwarded(
        self, stub_requests: Any, make_response: Any, sort: str
    ) -> None:
        stub_requests.get("/submissions", make_response(json_data={}))
        Gddl.getsubmissions(1, sort=sort)
        assert stub_requests.calls[-1]["params"]["sort"] == sort

    @pytest.mark.parametrize("sort", ["DateAdded", "dateadded", "id", ""])
    def test_unknown_sort_is_dropped(
        self, stub_requests: Any, make_response: Any, sort: str
    ) -> None:
        """大小写不对也算不认识（接口是大小写敏感的），空串则连判断都不进"""
        stub_requests.get("/submissions", make_response(json_data={}))
        Gddl.getsubmissions(1, sort=sort)
        assert "sort" not in stub_requests.calls[-1]["params"]

    @pytest.mark.parametrize(
        ("direction", "expected"),
        [("asc", "asc"), ("desc", "desc"), ("ASC", "asc"), ("DeSc", "desc")],
    )
    def test_sort_direction_is_lowercased(
        self, stub_requests: Any, make_response: Any, direction: str, expected: str
    ) -> None:
        """传 ASC 接口会 400，这里要先转小写再发"""
        stub_requests.get("/submissions", make_response(json_data={}))
        Gddl.getsubmissions(1, sort_direction=direction)
        assert stub_requests.calls[-1]["params"]["sortDirection"] == expected

    @pytest.mark.parametrize("direction", ["ascending", "up", "1"])
    def test_bad_sort_direction_is_dropped(
        self, stub_requests: Any, make_response: Any, direction: str
    ) -> None:
        stub_requests.get("/submissions", make_response(json_data={}))
        Gddl.getsubmissions(1, sort_direction=direction)
        assert "sortDirection" not in stub_requests.calls[-1]["params"]

    @pytest.mark.parametrize("pf", sorted(gddlapi.PROGRESS_FILTERS))
    def test_known_progress_filters_forwarded(
        self, stub_requests: Any, make_response: Any, pf: str
    ) -> None:
        stub_requests.get("/submissions", make_response(json_data={}))
        Gddl.getsubmissions(1, progress_filter=pf)
        assert stub_requests.calls[-1]["params"]["progressFilter"] == pf

    @pytest.mark.parametrize("pf", ["ALL", "winners", "none"])
    def test_unknown_progress_filter_dropped(
        self, stub_requests: Any, make_response: Any, pf: str
    ) -> None:
        stub_requests.get("/submissions", make_response(json_data={}))
        Gddl.getsubmissions(1, progress_filter=pf)
        assert "progressFilter" not in stub_requests.calls[-1]["params"]

    @pytest.mark.parametrize("status", [400, 401, 404, 429, 500])
    def test_non_200_returns_none(
        self, stub_requests: Any, make_response: Any, status: int
    ) -> None:
        """非 200 返回 None，和「有一页但是空的」区分开"""
        stub_requests.get("/submissions", make_response(status, json_data={}))
        assert Gddl.getsubmissions(1) is None

    def test_request_exception_returns_none(self, stub_requests: Any) -> None:
        import requests as _requests

        stub_requests.get("/submissions", _requests.Timeout("timed out"))
        assert Gddl.getsubmissions(1) is None

    def test_empty_result_is_a_page_not_none(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        """0 条提交要返回一个空的 SubmissionPage，而不是 None"""
        stub_requests.get(
            "/submissions",
            make_response(json_data=make_submission_page_payload(ids=())),
        )
        page = Gddl.getsubmissions(1)
        assert isinstance(page, SubmissionPage)
        assert page.submissions == []
        assert page.total_pages == 1


class TestGddlTags:
    def test_tags_are_flattened(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        """接口回的是嵌套的 GetLevelTagsResponseDTO，这里压成 Name/Count 两个键"""
        stub_requests.get(
            "/tags",
            make_response(
                json_data=[
                    {"TagID": 1, "ReactCount": 9},
                    {"TagID": 2, "ReactCount": 0},
                ]
            ),
        )
        assert Gddl.getleveltags(500) == [
            {"Name": "Cube", "Count": 9},
            {"Name": "Ship", "Count": 0},
        ]

    def test_tags_empty_list(self, stub_requests: Any, make_response: Any) -> None:
        stub_requests.get("/tags", make_response(json_data=[]))
        assert Gddl.getleveltags(500) == []

    @pytest.mark.parametrize("status", [404, 500])
    def test_tags_non_200_returns_empty_list(
        self, stub_requests: Any, make_response: Any, status: int
    ) -> None:
        """失败返回空列表而不是 None —— 调用方直接 for 循环，不做判空"""
        stub_requests.get("/tags", make_response(status, json_data=[]))
        assert Gddl.getleveltags(500) == []

    def test_tags_exception_returns_empty_list(self, stub_requests: Any) -> None:
        import requests as _requests

        stub_requests.get("/tags", _requests.Timeout("t"))
        assert Gddl.getleveltags(500) == []

    def test_unknown_tag_id_is_skipped(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        """GDDL 加了新 tag 而本地 TAG_NAMES 还没跟上时，只丢那一个。

        以前是 TAG_NAMES[int(...)] 直接取，KeyError 会把整关的 GDDL 数据
        （tier、enjoyment、Meta）一起判死。
        """
        stub_requests.get(
            "/tags",
            make_response(
                json_data=[
                    {"TagID": 1, "ReactCount": 9},
                    {"TagID": 99, "ReactCount": 40},
                ]
            ),
        )
        assert Gddl.getleveltags(500) == [{"Name": "Cube", "Count": 9}]

    @pytest.mark.parametrize(
        "rows",
        [
            [{"ReactCount": 3}],
            [{"TagID": "x", "ReactCount": 3}],
            ["junk", None],
            {"not": "a list"},
        ],
    )
    def test_malformed_tag_rows_do_not_raise(
        self, stub_requests: Any, make_response: Any, rows: Any
    ) -> None:
        stub_requests.get("/tags", make_response(json_data=rows))
        assert Gddl.getleveltags(500) == []

    def test_tags_uses_gddl_timeout(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get("/tags", make_response(json_data=[]))
        Gddl.getleveltags(500)
        assert stub_requests.calls[-1]["timeout"] == gddlapi.GDDL_TIMEOUT


class TestGddlLevelLookup:
    def test_getlevelsbyname(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(
                json_data={
                    "data": [
                        make_search_payload(id=1),
                        make_search_payload(id=2),
                    ]
                }
            ),
        )
        levels = Gddl.getlevelsbyname("Test Level")
        assert [lv.ID for lv in levels] == [1, 2]
        assert all(isinstance(level, GDDLSearchEntry) for level in levels)
        assert [lv.Name for lv in levels] == ["Test Level", "Test Level"]
        assert stub_requests.calls[-1]["params"] == {"name": "Test Level"}

    def test_getlevelsbyname_non_200(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(404, json_data={}),
        )
        assert Gddl.getlevelsbyname("__definitely_not_cached__") is None

    def test_getlevelsbyname_exception(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
    ) -> None:
        import requests as _requests

        stub_requests.get(
            GDDL_SEARCH_URL,
            _requests.ConnectionError("boom"),
        )
        assert Gddl.getlevelsbyname("__definitely_not_cached__") is None

    def test_getlevelbyid_with_tags_does_two_round_trips(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        # /tags 必须先登记：路由是子串匹配，
        # ".../123" 也能匹配 ".../123/tags"
        stub_requests.get(
            "/api/levels/123/tags",
            make_response(
                json_data=[
                    {"TagID": 1, "ReactCount": 4},
                ]
            ),
        )
        stub_requests.get(
            "/api/levels/123",
            make_response(json_data=make_level_payload(ID=123)),
        )
        level = Gddl.getlevelbyid(123)
        assert level is not None
        assert level.ID == 123
        assert level.Tags == [{"Name": "Cube", "Count": 4}]
        assert len(stub_requests.calls) == 2

    def test_getlevelbyid_without_tags_is_one_round_trip(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        """with_tags=False 时不该顺带去拉 tags，Tags 留空"""
        stub_requests.get(
            "/api/levels/123",
            make_response(json_data=make_level_payload(ID=123)),
        )
        level = Gddl.getlevelbyid(123, with_tags=False)
        assert level is not None
        assert level.Tags == []
        assert len(stub_requests.calls) == 1

    def test_tag_failure_does_not_discard_the_level(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        """tags 接口挂了，等级数据照收，只是没有 tag。

        tier / enjoyment 和 tags 是两个请求，前者拿到的数据不该被后者拖下水。
        """
        stub_requests.get("/api/levels/123/tags", make_response(500, json_data=[]))
        stub_requests.get(
            "/api/levels/123",
            make_response(json_data=make_level_payload(ID=123)),
        )
        level = Gddl.getlevelbyid(123)
        assert level is not None
        assert level.ID == 123
        assert level.Rating == 20.5
        assert level.Tags == []

    def test_getlevelbyid_non_200(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        unknown_id = 999999999
        stub_requests.get(
            f"/api/levels/{unknown_id}",
            make_response(404, json_data={}),
        )
        assert Gddl.getlevelbyid(unknown_id) is None

    def test_getlevelbyid_exception(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
    ) -> None:
        import requests as _requests

        unknown_id = 999999999
        stub_requests.get(
            f"/api/levels/{unknown_id}",
            _requests.Timeout("t"),
        )
        assert Gddl.getlevelbyid(unknown_id) is None

    def test_getlevelbyid_fallback_without_snapshot_returns_none(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "/api/levels/123",
            make_response(500, json_data={}),
        )
        assert Gddl.getlevelbyid(123, fallback=True) is None

    def test_getlevelbyid_fallback_uses_degraded_snapshot_entry(
        self,
        gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "/api/levels/123",
            make_response(500, json_data={}),
        )
        level = Gddl.getlevelbyid(123, with_tags=False, fallback=True)

        assert isinstance(level, GDDLSearchEntry)
        assert level.ID == 123
        assert level.Name == "Cached Level"

    def test_getlevelbyid_malformed_snapshot_fallback_returns_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        monkeypatch.setattr(gddl_store, "by_id", {123: {"bad": "data"}})
        stub_requests.get(
            "/api/levels/123",
            make_response(500, json_data={}),
        )
        assert Gddl.getlevelbyid(123, fallback=True) is None

    def test_getlevelbyid_retries_once_on_server_error(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        responses = [
            make_response(500, json_data={}),
            make_response(json_data=make_level_payload(ID=123)),
        ]

        def next_response(**__: Any):
            return responses.pop(0)

        stub_requests.get("/api/levels/123", next_response)
        level = Gddl.getlevelbyid(123, with_tags=False)

        assert level is not None
        assert level.ID == 123
        assert len(stub_requests.calls) == 2

    def test_getlevelbyid_returns_none_after_two_server_errors(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "/api/levels/123",
            make_response(500, json_data={}),
        )
        assert Gddl.getlevelbyid(123, with_tags=False) is None
        assert len(stub_requests.calls) == 2

    @pytest.mark.parametrize(
        "payload",
        [{"detail": "Not Found"}, {"error": "rate limited"}],
    )
    def test_a_200_error_object_is_logged_with_the_body(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
        monkeypatch: pytest.MonkeyPatch,
        payload: dict[str, Any],
    ) -> None:
        """200 但主体是个错误对象：仍按异常形状记录，并带上响应体。

        以前只记 `str(KeyError)` —— 日志里就三个字符 `'ID'`，看不出是限流
        还是空档。现在能直接看到 content-type 和截断后的响应体。
        """
        messages: list[str] = []

        class _Recorder:
            def __getattr__(self, _name: str) -> Any:
                return lambda msg, *a, **k: messages.append(str(msg))

        monkeypatch.setattr(gddlapi, "logger", _Recorder())
        stub_requests.get("/api/levels/123/tags", make_response(json_data=[]))
        stub_requests.get("/api/levels/123", make_response(json_data=payload))

        assert Gddl.getlevelbyid(123) is None
        logged = "\n".join(messages)
        assert "不是 LevelDTO" in logged
        assert "error=KeyError('ID')" in logged
        assert "body=" in logged

    @pytest.mark.parametrize(
        "response_kwargs",
        [
            {"json_data": {}},
            {"json_data": []},
            {"text": ""},
            {"text": '"Level not found"'},
        ],
        ids=["empty-object", "empty-list", "empty-body", "json-string"],
    )
    def test_a_missing_level_is_logged_at_info(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
        monkeypatch: pytest.MonkeyPatch,
        response_kwargs: dict[str, Any],
    ) -> None:
        """GDDL 没有这个 ID 时回 200 空主体：这是"未收录"，不是错误。

        线上那条 `Error fetching level by ID: 'ID'` 大部分就是这一类。
        """
        levels: list[tuple[str, str]] = []

        class _Recorder:
            def __getattr__(self, name: str) -> Any:
                return lambda msg, *a, **k: levels.append((name, str(msg)))

        monkeypatch.setattr(gddlapi, "logger", _Recorder())
        stub_requests.get("/api/levels/123", make_response(**response_kwargs))

        assert Gddl.getlevelbyid(123, with_tags=False) is None
        logged = "\n".join(f"{level}:{msg}" for level, msg in levels)
        assert "info:" in logged
        assert "未收录" in logged
        assert not any(level in {"warning", "error"} for level, _ in levels)

    def test_a_404_is_logged_at_info_not_warning(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """未收录的关卡每次出图都会走到 404，属于正常路径。"""
        levels: list[tuple[str, str]] = []

        class _Recorder:
            def __getattr__(self, name: str) -> Any:
                return lambda msg, *a, **k: levels.append((name, str(msg)))

        monkeypatch.setattr(gddlapi, "logger", _Recorder())
        stub_requests.get("/api/levels/123", make_response(404, json_data={}))

        assert Gddl.getlevelbyid(123, with_tags=False) is None
        assert [level for level, _ in levels if level in {"warning", "error"}] == []
        assert any("未收录" in msg for _, msg in levels)

    def test_an_empty_payload_still_uses_the_snapshot_fallback(
        self,
        gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        """负载不可用时 fallback 照旧生效，别因为日志改了就把兜底丢了。"""
        stub_requests.get("/api/levels/123", make_response(json_data={}))

        level = Gddl.getlevelbyid(123, with_tags=False, fallback=True)

        assert isinstance(level, GDDLSearchEntry)
        assert level.ID == 123

    def test_an_unparsable_body_is_reported_with_its_head(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """边缘节点塞回 HTML 时，日志里要能看出这是网页而不是 JSON。"""
        messages: list[str] = []

        class _Recorder:
            def __getattr__(self, name: str) -> Any:
                return lambda msg, *a, **k: messages.append(str(msg))

        monkeypatch.setattr(gddlapi, "logger", _Recorder())
        stub_requests.get(
            "/api/levels/123",
            make_response(200, text="<html><body>Just a moment...</body></html>"),
        )

        assert Gddl.getlevelbyid(123, with_tags=False) is None
        logged = "\n".join(messages)
        assert "不是合法 JSON" in logged
        assert "Just a moment" in logged


class TestGddlLocalFallback:

    def test_name_lookup_uses_snapshot_after_remote_failure(
        self,
        gddl_snapshot: None,
        stub_requests: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import requests as _requests

        stub_requests.get(
            GDDL_SEARCH_URL,
            _requests.ConnectionError("offline"),
        )
        monkeypatch.setattr(
            gddl_store,
            "get_by_name",
            lambda _name: [make_search_payload(id=123, name="Cached Level")],
        )
        levels = Gddl.getlevelsbyname("cached level")
        assert [level.ID for level in levels] == [123]
        assert levels[0].Name == "Cached Level"


class TestGddlSearch:
    def test_searchlevels_params(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(json_data={"total": 0, "data": []}),
        )
        Gddl.searchlevels(
            page=2,
            limit=5,
            sort="ID",
            minRating=3,
            maxRating=None,
        )
        params = stub_requests.calls[-1]["params"]
        assert params == {
            "page": 2,
            "limit": 5,
            "sort": "ID",
            "mode": "solo",
            "minRating": 3,
        }

    def test_searchlevels_clamps_negative_page_only(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        """page 卡了下限，limit 却一点没卡（和 getsubmissions 不一样）"""
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(json_data={}),
        )
        Gddl.searchlevels(page=-3, limit=99)
        params = stub_requests.calls[-1]["params"]
        assert params["page"] == 0
        assert params["limit"] == 99

    def test_searchlevels_non_200(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(500, json_data={}),
        )
        assert Gddl.searchlevels(minRating=999) is None

    def test_searchlevels_exception(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
    ) -> None:
        import requests as _requests

        stub_requests.get(
            GDDL_SEARCH_URL,
            _requests.Timeout("t"),
        )
        assert Gddl.searchlevels(minRating=999) is None

    def test_getlevelbyindex_uses_index_as_page(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        """靠 sort=ID + limit=1 + page=index 定位第 index 关，dailydemon 就指着这个稳"""
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(
                json_data={
                    "total": 500,
                    "data": [make_search_payload(id=777)],
                }
            ),
        )
        level = Gddl.getlevelbyindex(42, minRating=1)
        assert level is not None
        assert level.ID == 777
        params = stub_requests.calls[-1]["params"]
        assert params == {
            "page": 42,
            "limit": 1,
            "sort": "ID",
            "mode": "solo",
            "minRating": 1,
        }

    def test_getlevelbyindex_none_payload(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(500, json_data={}),
        )
        assert Gddl.getlevelbyindex(999999) is None

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"data": []},
            {"total": 3, "data": []},
        ],
    )
    def test_getlevelbyindex_empty_levels(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
        payload: dict[str, Any],
    ) -> None:
        """超出范围的 index 会拿到空 levels，要返回 None 而不是 IndexError"""
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(json_data=payload),
        )
        assert Gddl.getlevelbyindex(9999) is None

    @pytest.mark.parametrize(
        ("low", "high", "expected_min", "expected_max"),
        [
            (20, -1, 19.5, 20.5),
            (20, 25, 19.5, 25.5),
            (1, -1, 1.0, 1.5),
            (2, -1, 1.5, 2.5),
            (39, -1, 38.5, 39.0),
            (38, -1, 37.5, 38.5),
            (1, 39, 1.0, 39.0),
        ],
    )
    def test_random_by_tier_expands_range(
        self,
        stub_requests: Any,
        make_response: Any,
        low: int,
        high: int,
        expected_min: float,
        expected_max: float,
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(
                json_data={
                    "total": 1,
                    "data": [make_search_payload(id=9)],
                }
            ),
        )
        Gddl.getrandomlevelbytier(low, high)
        params = stub_requests.calls[-1]["params"]
        assert params["minRating"] == expected_min
        assert params["maxRating"] == expected_max
        assert params["sort"] == "random"
        assert params["page"] == 0
        assert params["limit"] == 1

    def test_random_by_tier_enjoyment_filters(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(
                json_data={
                    "total": 1,
                    "data": [make_search_payload()],
                }
            ),
        )
        Gddl.getrandomlevelbytier(
            10,
            enjoyment_min=7.0,
            enjoyment_max=9.5,
        )
        params = stub_requests.calls[-1]["params"]
        assert params["minEnjoyment"] == 7.0
        assert params["maxEnjoyment"] == 9.5

    def test_random_by_tier_omits_unset_enjoyment(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(
                json_data={
                    "total": 1,
                    "data": [make_search_payload()],
                }
            ),
        )
        Gddl.getrandomlevelbytier(10)
        params = stub_requests.calls[-1]["params"]
        assert "minEnjoyment" not in params
        assert "maxEnjoyment" not in params

    def test_random_by_tier_empty_result(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(json_data={"total": 0, "data": []}),
        )
        assert Gddl.getrandomlevelbytier(20) is None

    def test_random_by_tier_request_failed(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(500, json_data={}),
        )
        assert Gddl.getrandomlevelbytier(39, high=39) is None

    def test_random_by_tier_difficulty_reaches_the_request(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        """-d 换算出来的枚举值要原样作为 difficulty 查询参数发出去"""
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(json_data={"total": 1, "data": [make_search_payload()]}),
        )
        Gddl.getrandomlevelbytier(10, difficulty="Extreme")
        assert stub_requests.calls[-1]["params"]["difficulty"] == "Extreme"

    def test_random_by_tier_omits_unset_difficulty(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(json_data={"total": 1, "data": [make_search_payload()]}),
        )
        Gddl.getrandomlevelbytier(10)
        assert "difficulty" not in stub_requests.calls[-1]["params"]

    def test_random_local_fallback_filters_difficulty(
        self,
        monkeypatch: pytest.MonkeyPatch,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        """远端挂了就走本地快照，难度条件在本地也得生效。

        这条同时守着本地分支返回的 payload 形状：以前快照用 "levels" 键、
        调用方读 "data"，本地兜底永远拿不到东西。
        """
        monkeypatch.setattr(gddl_store, "levels", [])
        monkeypatch.setattr(gddl_store, "by_id", {})
        monkeypatch.setattr(gddl_store, "_by_name", {})
        monkeypatch.setattr(gddl_store, "fetched_at", None)
        gddl_store._rebuild_indexes(
            [
                make_search_payload(id=1, name="easy one", difficulty="Easy"),
                make_search_payload(id=2, name="extreme one", difficulty="Extreme"),
            ],
            "test",
        )
        stub_requests.get(GDDL_SEARCH_URL, make_response(500, json_data={}))

        level = Gddl.getrandomlevelbytier(20, difficulty="Extreme")

        assert level is not None
        assert level.ID == 2


# ==========================================================================
# GDDL API v4 (4.0.0): camelCase, UUID id + levelId, mode / two_player split,
# string enums for length / difficulty / rarity.
# ==========================================================================
def make_v4_song_payload(**over: Any) -> dict[str, Any]:
    payload = {
        "id": -1,
        "name": "Stereo Madness",
        "author": "ForeverBound",
        "size": "0MB",
    }
    payload.update(over)
    return payload


def make_v4_meta_payload(**over: Any) -> dict[str, Any]:
    payload = {
        "id": 1000,
        "name": "Test Level",
        "description": "a description",
        "songId": -1,
        "length": "long",
        "isTwoPlayer": False,
        "difficulty": "extreme",
        "rarity": "feature",
        "publisherId": 7,
        "showcase": "dQw4w9WgXcQ",
        "flags": 0,
        "seconds": 123.0,
        "objects": 1000,
        "uploadedAt": None,
        "addedAt": "2025-11-29T20:38:00.000Z",
        "Song": make_v4_song_payload(),
        "Publisher": {"name": "Test Publisher"},
    }
    payload.update(over)
    return payload


def make_v4_level_payload(**over: Any) -> dict[str, Any]:
    meta_over = over.pop("meta", {})
    payload = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "levelId": 1000,
        "mode": "solo",
        "rating": 20.5,
        "enjoyment": 7.5,
        "deviation": 1.25,
        "ratingCount": 12,
        "enjoymentCount": 10,
        "submissionCount": 15,
        "defaultRating": None,
        "popularity": 10.0,
        "Meta": make_v4_meta_payload(**meta_over),
    }
    payload.update(over)
    return payload


def make_v4_search_payload(**over: Any) -> dict[str, Any]:
    payload = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "levelId": 1000,
        "mode": "solo",
        "rating": 20.5,
        "enjoyment": 7.5,
        "showcase": "dQw4w9WgXcQ",
        "name": "Test Level",
        "difficulty": "extreme",
        "rarity": "feature",
        "publisherName": "Test Publisher",
        "songName": "Stereo Madness",
        "isInPack": False,
        "isComplete": False,
    }
    payload.update(over)
    return payload


def make_v4_submission_payload(**over: Any) -> dict[str, Any]:
    payload = {
        "id": 7,
        "rating": 21,
        "enjoyment": 8,
        "device": "pc",
        "isSolo": True,
        "progress": 100,
        "attempts": 1234,
        "refreshRate": 240,
        "weight": 1.0,
        "userId": 42,
        "addedAt": "2026-01-02T03:04:05Z",
        "proof": "https://youtu.be/p",
        "User": {"id": 42, "name": "someone", "avatar": "a", "roles": []},
        "SecondUser": {"id": None, "name": "partner", "avatar": None, "roles": []},
    }
    payload.update(over)
    return payload


class TestGddlV4Payloads:
    def test_v4_song_info(self) -> None:
        song = SongInfo(make_v4_song_payload())
        assert (song.ID, song.Name, song.Author) == (
            -1,
            "Stereo Madness",
            "ForeverBound",
        )
        assert set(song.to_dict()) == {"ID", "Name", "Author"}

    def test_v4_meta_normalizes_enums_to_v3_shape(self) -> None:
        meta = LevelMeta(
            make_v4_meta_payload(
                length="platformer", difficulty="insane", rarity="epic"
            )
        )
        assert meta.ID == 1000
        assert meta.Name == "Test Level"
        assert meta.SongID == -1
        assert meta.Length == 6
        assert meta.is_pemon() is True
        assert meta.IsTwoPlayer is False
        assert meta.Difficulty == "Insane"
        assert meta.Rarity == 2
        assert meta.Song.Name == "Stereo Madness"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("tiny", 1),
            ("short", 2),
            ("medium", 3),
            ("long", 4),
            ("xl", 5),
            ("platformer", 6),
        ],
    )
    def test_v4_length_strings(self, value: str, expected: int) -> None:
        assert LevelMeta(make_v4_meta_payload(length=value)).Length == expected

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("star", 0),
            ("feature", 1),
            ("epic", 2),
            ("legendary", 3),
            ("mythic", 4),
        ],
    )
    def test_v4_rarity_strings(self, value: str, expected: int) -> None:
        assert LevelMeta(make_v4_meta_payload(rarity=value)).Rarity == expected

    def test_v4_level_reads_level_id_and_moves_showcase(self) -> None:
        payload = make_v4_level_payload(levelId=4321)
        level = GDDLLevel(payload)
        # `id` is a UUID in v4; the in-game id lives in levelId.
        assert level.ID == 4321
        assert level.Rating == 20.5
        assert level.Enjoyment == 7.5
        assert level.RatingCount == 12
        assert level.Showcase == "dQw4w9WgXcQ"
        assert level.Mode == "solo"
        # v4 dropped the two-player stats from the solo payload.
        assert level.TwoPlayerRating is None
        assert level.TwoPlayerEnjoyment is None
        assert level.Meta.Difficulty == "Extreme"
        assert level.Meta.Rarity == 1
        assert level.Name == "Test Level"

    def test_v4_level_missing_key_raises(self) -> None:
        for missing in ("levelId", "rating", "Meta"):
            payload = make_v4_level_payload()
            del payload[missing]
            with pytest.raises(KeyError):
                GDDLLevel(payload)

    def test_v4_search_entry_uses_level_id_not_uuid(self) -> None:
        entry = GDDLSearchEntry(
            make_v4_search_payload(
                levelId=9876, difficulty="extreme", rarity="legendary"
            )
        )
        assert entry.ID == 9876
        assert entry.Difficulty == "Extreme"
        assert entry.Rarity == 3
        assert entry.Mode == "solo"
        assert entry.Name == "Test Level"

    def test_v4_submission_keys(self) -> None:
        sub = Submission(make_v4_submission_payload())
        assert sub.id == 7
        assert sub.rating == 21
        assert sub.enjoyment == 8
        assert sub.refresh_rate == 240
        assert sub.device == "pc"
        assert sub.proof == "https://youtu.be/p"
        assert sub.is_solo is True
        assert sub.progress == 100
        assert sub.attempts == 1234
        assert sub.date_added == "2026-01-02T03:04:05Z"
        assert sub.user_id == 42
        assert sub.user_name == "someone"
        assert sub.second_user_name == "partner"

    def test_v3_second_user_key_variants(self) -> None:
        """Live v3 names the nested field SecondUser; old fixtures used SecondaryUser."""
        live = Submission(make_submission_payload(SecondUser={"Name": "live"}))
        assert live.second_user_name == "live"
        legacy = Submission(make_submission_payload())
        assert legacy.second_user_name == "partner"


class TestGddlV4Http:
    def test_v4_tags_use_tag_id_key(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            "/tags",
            make_response(
                json_data=[{"tagId": 1, "ReactCount": 5, "HasVoted": False}]
            ),
        )
        assert Gddl.getleveltags(500) == [{"Name": "Cube", "Count": 5}]

    def test_v4_name_search_drops_two_player_rows(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            GDDL_SEARCH_URL,
            make_response(
                json_data={
                    "data": [
                        make_v4_search_payload(levelId=1, mode="solo"),
                        make_v4_search_payload(
                            levelId=1,
                            mode="two_player",
                            id="123e4567-e89b-12d3-a456-426614174999",
                        ),
                    ]
                }
            ),
        )
        levels = Gddl.getlevelsbyname("Test Level")
        assert [level.ID for level in levels] == [1]

    def test_v4_two_player_stats_fetched_with_suffix(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "/api/levels/123_2p",
            make_response(
                json_data=make_v4_level_payload(
                    levelId=123,
                    mode="two_player",
                    rating=6.0,
                    enjoyment=8.5,
                    deviation=0.5,
                    meta={"isTwoPlayer": True},
                )
            ),
        )
        stub_requests.get(
            "/api/levels/123",
            make_response(
                json_data=make_v4_level_payload(
                    levelId=123, meta={"isTwoPlayer": True}
                )
            ),
        )
        level = Gddl.getlevelbyid(123, with_tags=False)

        assert level is not None
        assert isinstance(level, GDDLLevel)
        assert level.ID == 123
        assert level.Rating == 20.5
        assert level.TwoPlayerRating == 6.0
        assert level.TwoPlayerEnjoyment == 8.5
        assert level.TwoPlayerDeviation == 0.5
        assert stub_requests.urls[-1].endswith("/api/levels/123_2p")

    def test_v4_solo_level_needs_no_second_request(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        stub_requests.get(
            "/api/levels/123",
            make_response(json_data=make_v4_level_payload(levelId=123)),
        )
        level = Gddl.getlevelbyid(123, with_tags=False)
        assert level is not None
        assert level.TwoPlayerRating is None
        assert len(stub_requests.calls) == 1

    def test_difficulty_case_is_retried_after_400(
        self,
        empty_gddl_snapshot: None,
        stub_requests: Any,
        make_response: Any,
    ) -> None:
        """v3 wants "Extreme", v4 wants "extreme"; one 400 retry bridges both."""

        def decide(**call: Any) -> Any:
            if call["params"].get("difficulty") == "Extreme":
                return make_response(400, json_data={"statusCode": 400})
            return make_response(
                json_data={"total": 1, "data": [make_v4_search_payload()]}
            )

        stub_requests.get(GDDL_SEARCH_URL, decide)
        level = Gddl.getrandomlevelbytier(10, difficulty="Extreme")

        assert level is not None
        assert level.ID == 1000
        assert [call["params"].get("difficulty") for call in stub_requests.calls] == [
            "Extreme",
            "extreme",
        ]


# ==========================================================================
# nlwapi
# ==========================================================================
@pytest.fixture
def nlw_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """把 nlwapi 的数据目录指到 tmp_path，收尾时把四张表的内容原样还回去。

    四个 list / dict 是被 _SOURCES 和 _rebuild_dicts 直接引用的对象，
    reload() 是原地 clear + append，所以只能原地还原，不能整个换掉。
    """
    lists = (
        nlwapi.nlwlevels,
        nlwapi.idslevels,
        nlwapi.lwlevels,
        nlwapi.hdslevels,
    )
    dicts = (
        nlwapi.nlwlevel_dict,
        nlwapi.idslevel_dict,
        nlwapi.lwlevel_dict,
        nlwapi.hdslevel_dict,
    )
    list_backup = [list(x) for x in lists]
    dict_backup = [dict(x) for x in dicts]
    monkeypatch.setattr(nlwapi, "WORK_FOLDER", tmp_path)

    def _write(filename: str, payload: Any) -> Path:
        path = tmp_path / filename
        path.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        return path

    try:
        yield _write
    finally:
        for lst, backup in zip(lists, list_backup):
            lst[:] = backup
        for dct, backup in zip(dicts, dict_backup):
            dct.clear()
            dct.update(backup)


NLW_SOURCES: list[tuple[type, str]] = [
    (NLWlevel, "NLW"),
    (IDSlevel, "IDS"),
    (LWlevel, "LW"),
    (HDSlevel, "HDS"),
]

NLW_REQUIRED_KEYS = ("name", "creator", "video")


class TestNlwModels:
    def test_base_level_required_vs_optional_keys(self) -> None:
        """name / creator / video 是硬取的，其余走 .get"""
        row = make_nlw_row()
        level = Level({key: row[key] for key in NLW_REQUIRED_KEYS})
        assert (level.name, level.creator, level.video) == (
            row["name"],
            row["creator"],
            row["video"],
        )
        assert level.length is None
        assert level.checkpoints is None
        assert level.id is None
        assert level.description is None

    def test_base_level_missing_required_key_raises(self) -> None:
        for missing in NLW_REQUIRED_KEYS:
            row = make_nlw_row()
            del row[missing]
            with pytest.raises(KeyError):
                Level(row)

    def test_subclasses_tag_their_source(self) -> None:
        for cls, source in NLW_SOURCES:
            level = cls(make_nlw_row(tier="Fuck", skillset="wave"))
            assert level.source == source
            assert level.tier == "Fuck"
            assert level.skillset == "wave"

    def test_nlw_and_lw_carry_enjoyment(self) -> None:
        assert NLWlevel(make_nlw_row(enjoyment=62.0)).enjoyment == 62.0
        assert LWlevel(make_nlw_row(enjoyment=None)).enjoyment is None

    def test_ids_hds_do_not_read_enjoyment(self) -> None:
        """IDS/HDS 表没有 enjoyment 这一列，缺了也要能构造。"""
        for cls in (IDSlevel, HDSlevel):
            row = make_nlw_row()
            del row["enjoyment"]
            level = cls(row)
            assert not hasattr(level, "enjoyment"), cls
            assert level.tier == "1"

    def test_nlw_lw_require_enjoyment(self) -> None:
        for cls in (NLWlevel, LWlevel):
            row = make_nlw_row()
            del row["enjoyment"]
            with pytest.raises(KeyError):
                cls(row)


class TestNlwLoading:
    def test_loads_all_four_sources(self, nlw_workspace: Any) -> None:
        nlw_workspace("nlw_levels.json", {"levels": [make_nlw_row(1, "N1")]})
        nlw_workspace("ids_levels.json", {"levels": [make_nlw_row(2, "I1")]})
        nlw_workspace("lw_levels.json", {"levels": [make_nlw_row(3, "L1")]})
        nlw_workspace("hds_levels.json", {"levels": [make_nlw_row(4, "H1")]})
        nlwapi.reload()
        assert [lv.name for lv in nlwapi.nlwlevels] == ["N1"]
        assert [lv.name for lv in nlwapi.idslevels] == ["I1"]
        assert [lv.name for lv in nlwapi.lwlevels] == ["L1"]
        assert [lv.name for lv in nlwapi.hdslevels] == ["H1"]
        assert set(nlwapi.nlwlevel_dict) == {1}
        assert set(nlwapi.hdslevel_dict) == {4}

    def test_missing_files_are_skipped_not_fatal(self, nlw_workspace: Any) -> None:
        nlw_workspace("nlw_levels.json", {"levels": [make_nlw_row(1)]})
        nlwapi.reload()
        assert len(nlwapi.nlwlevels) == 1
        assert nlwapi.idslevels == []
        assert nlwapi.lwlevels == []
        assert nlwapi.hdslevels == []

    def test_broken_json_is_skipped(
        self, nlw_workspace: Any, tmp_path: Path
    ) -> None:
        (tmp_path / "nlw_levels.json").write_text(
            "{ this is not json",
            encoding="utf-8",
        )
        nlw_workspace("ids_levels.json", {"levels": [make_nlw_row(2)]})
        nlwapi.reload()
        assert nlwapi.nlwlevels == []
        assert len(nlwapi.idslevels) == 1

    def test_bad_row_is_skipped_but_others_survive(
        self, nlw_workspace: Any
    ) -> None:
        bad = make_nlw_row(2, "Bad")
        del bad["video"]
        nlw_workspace(
            "nlw_levels.json",
            {
                "levels": [
                    make_nlw_row(1, "Good1"),
                    bad,
                    make_nlw_row(3, "Good3"),
                ]
            },
        )
        nlwapi.reload()
        assert [lv.name for lv in nlwapi.nlwlevels] == ["Good1", "Good3"]

    def test_missing_levels_key(self, nlw_workspace: Any) -> None:
        nlw_workspace("nlw_levels.json", {"timestamp": 0})
        nlwapi.reload()
        assert nlwapi.nlwlevels == []

    def test_reload_is_idempotent(self, nlw_workspace: Any) -> None:
        """reload 是往 list 里 append 的，没先 clear 的话每次都会翻倍"""
        nlw_workspace(
            "nlw_levels.json",
            {"levels": [make_nlw_row(1), make_nlw_row(2)]},
        )
        nlwapi.reload()
        nlwapi.reload()
        nlwapi.reload()
        assert len(nlwapi.nlwlevels) == 2
        assert len(nlwapi.nlwlevel_dict) == 2

    def test_reload_never_exposes_an_empty_table(
        self, nlw_workspace: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """读者在 reload 期间不应看到空表。

        以前是「先 clear 再读文件」，读文件那几十毫秒里搜索会返回空结果。
        现在新表在锁外建好、锁内一次性替换，读者全程能看到完整数据。
        """
        nlw_workspace(
            "nlw_levels.json",
            {"levels": [make_nlw_row(1, "OnlyOne")], "timestamp": int(time.time())},
        )
        nlwapi.reload()
        assert Nlw.getlevelbyname("OnlyOne")

        real_load = json.load

        def slow_load(*args: Any, **kwargs: Any) -> Any:
            payload = real_load(*args, **kwargs)
            time.sleep(0.02)  # widen the window the old clear-then-append had
            return payload

        monkeypatch.setattr(nlwapi.json, "load", slow_load)
        empty_reads: list[str] = []

        def reader() -> None:
            for _ in range(60):
                if not Nlw.getlevelbyname("OnlyOne"):
                    empty_reads.append("empty")
                time.sleep(0.001)

        thread = threading.Thread(target=reader)
        thread.start()
        nlwapi.reload()
        thread.join()

        assert empty_reads == []

    def test_dict_is_keyed_by_raw_id_type(self, nlw_workspace: Any) -> None:
        """json 里 id 是数字，查询表的键就是 int。"""
        nlw_workspace(
            "nlw_levels.json",
            {"levels": [make_nlw_row(56916170)]},
        )
        nlwapi.reload()
        assert Nlw.nlw_query_level(56916170) is not None
        assert Nlw.nlw_query_level("56916170") is None

    def test_stale_timestamp_does_not_break_loading(
        self, nlw_workspace: Any
    ) -> None:
        """时间戳过期只是打个 warning，数据照样要进表"""
        nlw_workspace(
            "nlw_levels.json",
            {"timestamp": 1, "levels": [make_nlw_row(1)]},
        )
        nlwapi.reload()
        assert len(nlwapi.nlwlevels) == 1


class TestNlwQueries:
    @pytest.fixture(autouse=True)
    def _empty_tables(self, nlw_workspace: Any) -> None:
        """每个用例都从四张空表开始，自己往里塞"""
        nlwapi.reload()

    @staticmethod
    def _put(
        bucket: list,
        dct: dict,
        cls: type,
        row: dict[str, Any],
    ) -> Any:
        level = cls(row)
        bucket.append(level)
        dct[level.id] = level
        # getlevelbyname reads the name index, so refresh it like reload() does.
        nlwapi._rebuild_dicts()
        return level

    def test_query_by_id_per_source(self) -> None:
        n = self._put(
            nlwapi.nlwlevels,
            nlwapi.nlwlevel_dict,
            NLWlevel,
            make_nlw_row(1),
        )
        i = self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(2),
        )
        lw = self._put(
            nlwapi.lwlevels,
            nlwapi.lwlevel_dict,
            LWlevel,
            make_nlw_row(3),
        )
        h = self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(4),
        )
        assert Nlw.nlw_query_level(1) is n
        assert Nlw.ids_query_level(2) is i
        assert Nlw.lw_query_level(3) is lw
        assert Nlw.hds_query_level(4) is h
        assert Nlw.nlw_query_level(999) is None

    def test_getlevelbyid_prefers_nlw_over_everything(self) -> None:
        n = self._put(
            nlwapi.nlwlevels,
            nlwapi.nlwlevel_dict,
            NLWlevel,
            make_nlw_row(1),
        )
        self._put(
            nlwapi.lwlevels,
            nlwapi.lwlevel_dict,
            LWlevel,
            make_nlw_row(1),
        )
        self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(1),
        )
        self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(1),
        )
        assert Nlw.getlevelbyid(1) is n

    def test_getlevelbyid_lw_beats_ids_and_hds(self) -> None:
        lw = self._put(
            nlwapi.lwlevels,
            nlwapi.lwlevel_dict,
            LWlevel,
            make_nlw_row(1),
        )
        self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(1),
        )
        self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(1),
        )
        assert Nlw.getlevelbyid(1) is lw

    def test_getlevelbyid_only_ids(self) -> None:
        i = self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(1),
        )
        assert Nlw.getlevelbyid(1) is i

    def test_getlevelbyid_only_hds(self) -> None:
        h = self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(1),
        )
        assert Nlw.getlevelbyid(1) is h

    def test_getlevelbyid_nothing(self) -> None:
        assert Nlw.getlevelbyid(1) is None

    def test_ids_not_legacy_wins(self) -> None:
        i = self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(1, tier="Fuck"),
        )
        self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(1, tier="Fuck"),
        )
        assert Nlw.getlevelbyid(1) is i

    def test_ids_legacy_falls_back_to_hds_with_description(self) -> None:
        self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(1, tier="Legacy"),
        )
        h = self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(1, tier="Fuck", description="有描述"),
        )
        assert Nlw.getlevelbyid(1) is h

    def test_both_legacy_falls_back_to_ids(self) -> None:
        i = self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(1, tier="Legacy"),
        )
        self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(1, tier="Legacy", description="有描述"),
        )
        assert Nlw.getlevelbyid(1) is i

    @pytest.mark.parametrize("description", [None, ""])
    def test_ids_legacy_but_hds_has_no_description_falls_back_to_ids(
        self, description: str | None
    ) -> None:
        i = self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(1, tier="Legacy"),
        )
        self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(1, tier="Fuck", description=description),
        )
        assert Nlw.getlevelbyid(1) is i

    def test_getlevelbyname_searches_all_tables_in_order(self) -> None:
        n = self._put(
            nlwapi.nlwlevels,
            nlwapi.nlwlevel_dict,
            NLWlevel,
            make_nlw_row(1, "Same Name"),
        )
        i = self._put(
            nlwapi.idslevels,
            nlwapi.idslevel_dict,
            IDSlevel,
            make_nlw_row(2, "Same Name"),
        )
        lw = self._put(
            nlwapi.lwlevels,
            nlwapi.lwlevel_dict,
            LWlevel,
            make_nlw_row(3, "Same Name"),
        )
        h = self._put(
            nlwapi.hdslevels,
            nlwapi.hdslevel_dict,
            HDSlevel,
            make_nlw_row(4, "Same Name"),
        )
        assert Nlw.getlevelbyname("Same Name") == [n, i, lw, h]

    @pytest.mark.parametrize(
        "query",
        ["bloodbath", "BLOODBATH", "  BloodBath  "],
    )
    def test_getlevelbyname_is_case_and_space_insensitive(
        self, query: str
    ) -> None:
        lv = self._put(
            nlwapi.nlwlevels,
            nlwapi.nlwlevel_dict,
            NLWlevel,
            make_nlw_row(1, "  Bloodbath "),
        )
        assert Nlw.getlevelbyname(query) == [lv]

    def test_getlevelbyname_no_match(self) -> None:
        self._put(
            nlwapi.nlwlevels,
            nlwapi.nlwlevel_dict,
            NLWlevel,
            make_nlw_row(1, "A"),
        )
        assert Nlw.getlevelbyname("B") == []

    def test_getlevelbyname_skips_tombstone_ids(self) -> None:
        """id 为 0 的行是「这关不存在」，不能出现在搜索结果里."""
        self._put(
            nlwapi.nlwlevels,
            nlwapi.nlwlevel_dict,
            NLWlevel,
            make_nlw_row(0, "Ghost"),
        )
        assert Nlw.getlevelbyname("Ghost") == []

    def test_getlevelbyid_rejects_non_positive_ids(self) -> None:
        self._put(
            nlwapi.nlwlevels,
            nlwapi.nlwlevel_dict,
            NLWlevel,
            make_nlw_row(0, "Ghost"),
        )
        assert Nlw.getlevelbyid(0) is None
        assert Nlw.getlevelbyid(-4) is None

    def test_getlevelbyname_skips_nameless_entries(self) -> None:
        lv = self._put(
            nlwapi.nlwlevels,
            nlwapi.nlwlevel_dict,
            NLWlevel,
            make_nlw_row(1, "A"),
        )
        nlwapi.nlwlevels.append(None)
        nlwapi.nlwlevels.append(NLWlevel(make_nlw_row(2, "")))
        assert Nlw.getlevelbyname("a") == [lv]


# ==========================================================================
# platapi
# ==========================================================================
@pytest.fixture
def plat_globals(monkeypatch: pytest.MonkeyPatch) -> None:
    """给 platapi 的六个模块级全局上个保险。"""
    for name in (
        "platdata",
        "platdata_entries",
        "platdata_main_entries",
        "platdata_derived_entries",
        "platdata_by_id",
        "platdata_by_name",
    ):
        monkeypatch.setattr(platapi, name, getattr(platapi, name))


@pytest.fixture
def write_plat(tmp_path: Path) -> Any:
    """把 plat 数据写进 tmp_path，返回文件路径"""

    def _write(
        rows: list[dict[str, Any]],
        name: str = "plat.json",
    ) -> Path:
        path = tmp_path / name
        path.write_text(
            json.dumps(
                {"timestamp": 0, "levels": rows},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return path

    return _write


class TestPlatInfoFromDict:
    def test_clean_row_round_trips_unchanged(self) -> None:
        dumped = PlatInfo.from_dict(make_plat_row()).to_dict()
        assert dumped == make_plat_row()
        assert "is_main" not in dumped
        assert PlatInfo.from_dict(make_plat_row()).is_main is True

    def test_values_are_stringified_and_stripped(self) -> None:
        info = PlatInfo.from_dict(
            make_plat_row(level_id="222", name="  Spaced  ", weight=100)
        )
        assert info.id == "222"
        assert info.name == "Spaced"
        assert info.weight == "100"

    def test_none_stays_none(self) -> None:
        info = PlatInfo.from_dict(
            make_plat_row(
                tier=None,
                creator=None,
                video=None,
                section=None,
            )
        )
        assert info.tier is None
        assert info.creator is None
        assert info.video is None
        assert info.section is None

    def test_enjoyment_coercion(self) -> None:
        for raw, expected in [
            (8.5, 8.5),
            ("7", 7.0),
            ("7.25", 7.25),
            (0, 0.0),
            (None, None),
            ("", None),
            ("n/a", None),
            ([], None),
        ]:
            assert (
                PlatInfo.from_dict(
                    make_plat_row(enjoyment=raw)
                ).enjoyment
                == expected
            ), raw

    def test_tags_normalization(self) -> None:
        for raw, expected in [
            (["A", "B"], ["A", "B"]),
            ([" A ", "B "], ["A", "B"]),
            (["---"], []),
            (["---", "A"], ["---", "A"]),
            ([], []),
            (["A", None, "B"], ["A", "B"]),
            ("notalist", []),
            (None, []),
        ]:
            assert (
                PlatInfo.from_dict(make_plat_row(tags=raw)).tags == expected
            ), raw

    def test_derived_levels_normalization(self) -> None:
        for raw, expected in [
            (["X"], ["X"]),
            ([" X "], ["X"]),
            ([None], []),
            ("nope", []),
            (None, []),
        ]:
            info = PlatInfo.from_dict(
                make_plat_row(derived_levels=raw)
            )
            assert info.derived_levels == expected, raw

    def test_dash_placeholder_becomes_none(self) -> None:
        for field in ("tpl", "pemonlist"):
            info = PlatInfo.from_dict(
                make_plat_row(**{field: "-"})
            )
            assert getattr(info, field) is None, field

    def test_dash_placeholder_does_not_mutate_the_input_dict(self) -> None:
        row = make_plat_row(tpl="-", pemonlist="-")
        PlatInfo.from_dict(row)
        assert row["tpl"] == "-"
        assert row["pemonlist"] == "-"

    def test_derived_entry_is_not_main(self) -> None:
        info = PlatInfo.from_dict(
            make_plat_row(derived_from="Plat A")
        )
        assert info.is_main is False
        assert info.derived_from == "Plat A"

    def test_empty_string_derived_from_counts_as_derived(self) -> None:
        info = PlatInfo.from_dict(
            make_plat_row(derived_from="")
        )
        assert info.derived_from == ""
        assert info.is_main is False

    def test_missing_id_and_name_become_empty_string(self) -> None:
        info = PlatInfo.from_dict({})
        assert info.id == ""
        assert info.name == ""
        assert info.is_main is True


class TestPlatData:
    def test_random_by_tier_uses_numeric_prefix_and_main_entries(
        self,
        plat_globals: None,
        write_plat: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = write_plat(
            [
                make_plat_row("1", "Tier One", tier="1 - EASY"),
                make_plat_row("2", "Tier Ten", tier="10 - INSANE"),
                make_plat_row(
                    "3", "Derived", tier="1 - EASY", derived_from="Tier One"
                ),
                make_plat_row("---", "Placeholder", tier="1 - EASY"),
            ]
        )
        platapi.fetch(cache_file=str(path))
        seen: list[list[str]] = []

        def pick(candidates: list[PlatInfo]) -> PlatInfo:
            seen.append([entry.id for entry in candidates])
            return candidates[0]

        monkeypatch.setattr(platapi.random, "choice", pick)

        result = Platapi.getrandomlevelbytier(1)

        assert result.id == "1"
        assert seen == [["1"]]

    def test_random_by_tier_returns_none_without_matching_entries(
        self,
        plat_globals: None,
        write_plat: Any,
    ) -> None:
        path = write_plat([make_plat_row("1", "Tier One", tier="1 - EASY")])
        platapi.fetch(cache_file=str(path))

        assert Platapi.getrandomlevelbytier(13) is None

    def test_derived_entries_go_into_by_name_but_not_by_id(
        self, write_plat: Any
    ) -> None:
        path = write_plat(
            [
                make_plat_row("1", "Main"),
                make_plat_row("2", "Derived", derived_from="Main"),
            ]
        )
        data = PlatData(cache_file=str(path))
        assert [e.id for e in data.entries] == ["1", "2"]
        assert [e.id for e in data.main_entries] == ["1"]
        assert [e.id for e in data.derived_entries] == ["2"]
        assert set(data.by_id) == {"1"}
        assert data.getlevelbyid("2") is None
        assert data.getlevelbyname("derived").id == "2"

    def test_duplicate_id_or_name_first_wins(
        self, write_plat: Any
    ) -> None:
        path = write_plat(
            [
                make_plat_row("1", "First"),
                make_plat_row("1", "Second"),
                make_plat_row("2", "Dup"),
                make_plat_row("3", "Dup"),
            ]
        )
        data = PlatData(cache_file=str(path))
        assert data.getlevelbyid("1").name == "First"
        assert data.getlevelbyname("dup").id == "2"

    def test_name_registered_under_lowercase_key(
        self, write_plat: Any
    ) -> None:
        path = write_plat([make_plat_row("1", "MiXeD")])
        data = PlatData(cache_file=str(path))
        assert set(data.by_name) == {"mixed"}

    def test_lowercase_collision_keeps_first_entry(
        self, write_plat: Any
    ) -> None:
        path = write_plat(
            [
                make_plat_row("1", "ABC"),
                make_plat_row("2", "abc"),
            ]
        )
        data = PlatData(cache_file=str(path))
        assert data.getlevelbyname("abc").id == "1"
        assert set(data.by_name) == {"abc"}

    def test_bad_rows_are_dropped(self, write_plat: Any) -> None:
        path = write_plat(
            [
                make_plat_row("1", "Kept"),
                make_plat_row("", "NoId"),
                "junk",
                42,
                None,
            ]
        )
        data = PlatData(cache_file=str(path))
        assert [e.name for e in data.entries] == ["Kept"]

    def test_unusable_cache_file_gives_empty_data(
        self, tmp_path: Path
    ) -> None:
        broken = tmp_path / "broken.json"
        broken.write_text("{oops", encoding="utf-8")
        nolevels = tmp_path / "nolevels.json"
        nolevels.write_text(
            json.dumps({"timestamp": 0}),
            encoding="utf-8",
        )
        for path in (
            tmp_path / "does_not_exist.json",
            broken,
            nolevels,
        ):
            data = PlatData(cache_file=str(path))
            assert data.entries == [], path
            assert data.by_id == {}, path
            assert data.getlevelbyid("1") is None, path

    def test_lookups_strip_stringify_and_lowercase(
        self, write_plat: Any
    ) -> None:
        path = write_plat(
            [make_plat_row("12345", "Some Level")]
        )
        data = PlatData(cache_file=str(path))
        assert data.getlevelbyid("  12345  ") is not None
        assert data.getlevelbyid(12345) is not None
        assert data.getlevelbyname("  SOME LEVEL ") is not None
        assert data.getlevelbyname("some level") is not None
        assert data.getlevelbyname("other") is None


class TestPlatapiFacade:
    def test_fetch_refreshes_every_global(
        self,
        plat_globals: None,
        write_plat: Any,
    ) -> None:
        path = write_plat(
            [
                make_plat_row(
                    "1",
                    "Main",
                    derived_levels=["Main II"],
                ),
                make_plat_row(
                    "2",
                    "Main II",
                    derived_from="Main",
                ),
            ]
        )
        entries = platapi.fetch(cache_file=str(path))
        assert [e.id for e in entries] == ["1", "2"]
        assert platapi.platdata_entries is entries
        assert platapi.platdata_entries is platapi.platdata.entries
        assert platapi.platdata_main_entries is platapi.platdata.main_entries
        assert (
            platapi.platdata_derived_entries
            is platapi.platdata.derived_entries
        )
        assert platapi.platdata_by_id is platapi.platdata.by_id
        assert platapi.platdata_by_name is platapi.platdata.by_name

    def test_facade_lookups(
        self,
        plat_globals: None,
        write_plat: Any,
    ) -> None:
        path = write_plat(
            [make_plat_row("999", "Facade Level")]
        )
        platapi.fetch(cache_file=str(path))
        assert (
            Platapi.getlevelbyid("999").name
            == "Facade Level"
        )
        assert (
            Platapi.getlevelbyid(999).name
            == "Facade Level"
        )
        assert (
            Platapi.getlevelbyname("facade level").id
            == "999"
        )
        assert Platapi.getlevelbyname("nope") is None

    @pytest.mark.parametrize("falsy", [None, "", 0])
    def test_getlevelbyid_short_circuits_on_falsy(
        self,
        plat_globals: None,
        write_plat: Any,
        falsy: Any,
    ) -> None:
        path = write_plat(
            [make_plat_row("0", "Zero Level")]
        )
        platapi.fetch(cache_file=str(path))
        assert Platapi.getlevelbyid(falsy) is None
        # "0" is the tombstone id: it parses as a number but means "this level
        # does not exist", so the id parser rejects it. It used to slip through
        # because the guard was a plain truthiness check (0 is falsy, "0" is
        # not), and platbatch now drops such rows before publishing anyway.
        assert Platapi.getlevelbyid("0") is None

    def test_getderivedlevels(
        self,
        plat_globals: None,
        write_plat: Any,
    ) -> None:
        path = write_plat(
            [
                make_plat_row(
                    "1",
                    "Main",
                    derived_levels=["Main II", "Main III"],
                ),
                make_plat_row(
                    "2",
                    "Main II",
                    derived_from="Main",
                ),
                make_plat_row(
                    "3",
                    "Main III",
                    derived_from="Main",
                ),
            ]
        )
        platapi.fetch(cache_file=str(path))
        main = Platapi.getlevelbyid("1")
        derived = Platapi.getderivedlevels(main)
        assert [d.id for d in derived] == ["2", "3"]

    def test_getderivedlevels_empty(
        self,
        plat_globals: None,
        write_plat: Any,
    ) -> None:
        path = write_plat(
            [make_plat_row("1", "Main")]
        )
        platapi.fetch(cache_file=str(path))
        assert (
            Platapi.getderivedlevels(
                Platapi.getlevelbyid("1")
            )
            == []
        )

    def test_getderivedlevels_skips_unknown_name(
        self,
        plat_globals: None,
        write_plat: Any,
    ) -> None:
        path = write_plat(
            [
                make_plat_row(
                    "1",
                    "Main",
                    derived_levels=["Does Not Exist"],
                )
            ]
        )
        platapi.fetch(cache_file=str(path))
        assert Platapi.getderivedlevels(Platapi.getlevelbyid("1")) == []

    def test_getderivedlevels_matches_lowercased_name(
        self,
        plat_globals: None,
        write_plat: Any,
    ) -> None:
        path = write_plat(
            [
                make_plat_row(
                    "1",
                    "Main",
                    derived_levels=["main ii"],
                ),
                make_plat_row(
                    "2",
                    "Main II",
                    derived_from="Main",
                ),
            ]
        )
        platapi.fetch(cache_file=str(path))
        assert [
            d.id
            for d in Platapi.getderivedlevels(
                Platapi.getlevelbyid("1")
            )
        ] == ["2"]

    def test_default_cache_path_is_the_plugin_data_dir(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            PlatData,
            "_fetch",
            lambda self: [],
        )
        data = PlatData()
        assert Path(data.cache_file) == (
            paths.DATA_DIR / "plat_combined.json"
        )

    def test_reload_refetches_from_the_default_path(
        self,
        plat_globals: None,
        write_plat: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = write_plat(
            [make_plat_row("777", "Reloaded Level")]
        )
        seen: list[str | None] = []
        real_init = PlatData.__init__

        def spy_init(
            self: PlatData,
            cache_file: str | None = None,
        ) -> None:
            seen.append(cache_file)
            real_init(self, cache_file=str(path))

        monkeypatch.setattr(
            PlatData,
            "__init__",
            spy_init,
        )
        platapi.reload()

        assert seen == [None]
        assert [
            e.id for e in platapi.platdata_entries
        ] == ["777"]
        assert (
            platapi.platdata_entries
            is platapi.platdata.entries
        )
        assert (
            platapi.platdata_main_entries
            is platapi.platdata.main_entries
        )
        assert (
            platapi.platdata_derived_entries
            is platapi.platdata.derived_entries
        )
        assert (
            platapi.platdata_by_id
            is platapi.platdata.by_id
        )
        assert (
            platapi.platdata_by_name
            is platapi.platdata.by_name
        )


# ==========================================================================
# ratedplusapi —— pointercrate 榜单快照 + 按名字精确查
# ==========================================================================
def make_ratedplus_row(
    level_id: Any = 10565740,
    name: str = "Bloodbath",
    **over: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": level_id,
        "position": 1,
        "rated_position": 1,
        "name": name,
        "creator": "Riot",
        "verifier": "Riot",
        "requirement": 53,
        "video": "https://youtu.be/x",
        "rated": True,
    }
    row.update(over)
    return row


@pytest.fixture
def ratedplus_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """把 ratedplusapi 的快照指到 tmp_path，收尾时把内存索引原样还回去。

    levels / by_name / by_id 是被 `Ratedplus` 直接引用的模块级对象，reload() 是
    原地 clear + 重建，所以只能原地还原。
    """
    levels_backup = list(ratedplusapi.levels)
    names_backup = {key: list(value) for key, value in ratedplusapi.by_name.items()}
    ids_backup = dict(ratedplusapi.by_id)
    monkeypatch.setattr(ratedplusapi, "DATA_PATH", tmp_path / "ratedplus.json")

    def _write(payload: Any) -> Path:
        path = ratedplusapi.DATA_PATH
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    try:
        yield _write
    finally:
        ratedplusapi.levels[:] = levels_backup
        ratedplusapi.by_name.clear()
        ratedplusapi.by_name.update(names_backup)
        ratedplusapi.by_id.clear()
        ratedplusapi.by_id.update(ids_backup)


class TestRatedplusLoading:
    def test_reload_按名字建索引(self, ratedplus_workspace: Any) -> None:
        ratedplus_workspace(
            {
                "timestamp": 0,
                "levels": [
                    make_ratedplus_row(),
                    make_ratedplus_row(2, "Sonic Wave", position=2, creator=None),
                ],
            }
        )

        ratedplusapi.reload()

        assert [level.id for level in ratedplusapi.levels] == [10565740, 2]
        got = Ratedplus.getlevelbyname("  sonic WAVE ")
        assert [level.id for level in got] == [2]
        assert got[0].creator is None

    def test_同名多条会全部返回(self, ratedplus_workspace: Any) -> None:
        ratedplus_workspace(
            {
                "levels": [
                    make_ratedplus_row(1, "Legacy"),
                    make_ratedplus_row(2, "Legacy", position=2),
                ]
            }
        )
        ratedplusapi.reload()

        assert [level.id for level in Ratedplus.getlevelbyname("legacy")] == [1, 2]

    def test_未_rated_的同名词条也要进索引(
        self, ratedplus_workspace: Any
    ) -> None:
        """重名关：一个已 rated，一个还在等 placement，两条都得能搜到。

        真事：pointercrate 上同时挂着 #4 的 Thinking Space II（已 rated）和
        #39 的同名新关（rated: false）。
        """
        ratedplus_workspace(
            {
                "levels": [
                    make_ratedplus_row(119544028, "Thinking Space II"),
                    make_ratedplus_row(
                        132854166,
                        "Thinking Space II",
                        position=39,
                        rated_position=None,
                        rated=False,
                    ),
                ]
            }
        )

        ratedplusapi.reload()

        got = Ratedplus.getlevelbyname("thinking space ii")
        assert [level.id for level in got] == [119544028, 132854166]
        assert [level.rated for level in got] == [True, False]
        assert [level.position for level in got] == [1, 39]

    def test_查不到和空名字都返回空列表(
        self, ratedplus_workspace: Any
    ) -> None:
        ratedplus_workspace({"levels": [make_ratedplus_row()]})
        ratedplusapi.reload()

        assert Ratedplus.getlevelbyname("Nope") == []
        assert Ratedplus.getlevelbyname("   ") == []

    def test_返回的是副本_外部改不动索引(
        self, ratedplus_workspace: Any
    ) -> None:
        ratedplus_workspace({"levels": [make_ratedplus_row()]})
        ratedplusapi.reload()

        Ratedplus.getlevelbyname("Bloodbath").clear()

        assert len(Ratedplus.getlevelbyname("Bloodbath")) == 1

    def test_格式不对的行跳过其余照常(
        self, ratedplus_workspace: Any
    ) -> None:
        ratedplus_workspace(
            {
                "levels": [
                    make_ratedplus_row(),
                    {"name": "NoId"},
                    {"id": "not-a-number", "name": "BadId"},
                    "junk",
                    make_ratedplus_row(3, "Other", position=3),
                ]
            }
        )

        ratedplusapi.reload()

        assert [level.id for level in ratedplusapi.levels] == [10565740, 3]

    def test_文件不存在时保留旧索引(
        self, ratedplus_workspace: Any
    ) -> None:
        path = ratedplus_workspace({"levels": [make_ratedplus_row()]})
        ratedplusapi.reload()
        path.unlink()

        ratedplusapi.reload()

        assert [level.id for level in ratedplusapi.levels] == [10565740]

    def test_文件损坏时保留旧索引(
        self, ratedplus_workspace: Any
    ) -> None:
        path = ratedplus_workspace({"levels": [make_ratedplus_row()]})
        ratedplusapi.reload()
        path.write_text("{ 不是 json", encoding="utf-8")

        ratedplusapi.reload()

        assert [level.id for level in ratedplusapi.levels] == [10565740]

    def test_顶层不是对象时保留旧索引(
        self, ratedplus_workspace: Any
    ) -> None:
        path = ratedplus_workspace({"levels": [make_ratedplus_row()]})
        ratedplusapi.reload()
        path.write_text(json.dumps([make_ratedplus_row()]), encoding="utf-8")

        ratedplusapi.reload()

        assert [level.id for level in ratedplusapi.levels] == [10565740]

    def test_没有_levels_键时索引清空(self, ratedplus_workspace: Any) -> None:
        ratedplus_workspace({"levels": [make_ratedplus_row()]})
        ratedplusapi.reload()
        ratedplus_workspace({"timestamp": 0})

        ratedplusapi.reload()

        assert ratedplusapi.levels == []
        assert ratedplusapi.by_name == {}
        assert ratedplusapi.by_id == {}


class TestRatedplusPosition:
    """按游戏内 level id 查名次（出图那行 "Rated+ #N" 用的就是它）"""

    def test_按_id_查名次(self, ratedplus_workspace: Any) -> None:
        ratedplus_workspace(
            {
                "levels": [
                    make_ratedplus_row(10565740, "Bloodbath"),
                    make_ratedplus_row(132854166, "Thinking Space II", position=39),
                ]
            }
        )
        ratedplusapi.reload()

        assert Ratedplus.get_position(10565740) == 1
        assert Ratedplus.get_position(132854166) == 39
        assert Ratedplus.get_position("132854166") == 39

    def test_查不到的_id_返回_None(self, ratedplus_workspace: Any) -> None:
        ratedplus_workspace({"levels": [make_ratedplus_row()]})
        ratedplusapi.reload()

        assert Ratedplus.get_position(999) is None
        assert Ratedplus.get_position(None) is None
        assert Ratedplus.get_position("abc") is None

    def test_reload_清掉不再出现的_id(
        self, ratedplus_workspace: Any
    ) -> None:
        """旧快照里的 id 不能一直留着，否则出图会印上一个早就没了的名次"""
        ratedplus_workspace(
            {
                "levels": [
                    make_ratedplus_row(1, "Alpha"),
                    make_ratedplus_row(2, "Beta", position=2),
                ]
            }
        )
        ratedplusapi.reload()
        assert Ratedplus.get_position(2) == 2

        ratedplus_workspace({"levels": [make_ratedplus_row(1, "Alpha")]})
        ratedplusapi.reload()

        assert Ratedplus.get_position(2) is None
        assert Ratedplus.get_position(1) == 1


class TestRatedplusLevel:
    def test_缺省字段落成_None_名字裁空白(self) -> None:
        level = RatedplusLevel({"id": 7, "name": "  Alpha  "})
        assert (level.id, level.name, level.creator) == (7, "Alpha", None)
        assert (level.position, level.requirement, level.video) == (None, None, None)

    def test_rated_缺省视为已_rated(self) -> None:
        assert RatedplusLevel({"id": 1, "name": "A"}).rated is True
        assert RatedplusLevel({"id": 1, "name": "A", "rated": True}).rated is True
        assert RatedplusLevel({"id": 1, "name": "A", "rated": False}).rated is False

    def test_id_必须是数字(self) -> None:
        with pytest.raises(ValueError):
            RatedplusLevel({"id": "abc", "name": "Alpha"})


# ==========================================================================
# dailydemon
# ==========================================================================
FIXED_DAY = date(2026, 7, 26)


class FakeGddl:
    """替掉 dailydemon 里的 Gddl，全部离线。"""

    def __init__(
        self,
        search_payload: dict[str, Any] | None = None,
        by_index: Any = None,
        by_id: Any = None,
    ) -> None:
        self.search_payload = search_payload
        self._by_index = by_index
        self._by_id = by_id
        self.search_calls: list[dict[str, Any]] = []
        self.index_calls: list[int] = []
        self.id_calls: list[Any] = []

    def searchlevels(
        self,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        self.search_calls.append(kwargs)
        return self.search_payload

    def getlevelbyindex(
        self,
        index: int,
        **filters: Any,
    ) -> Any:
        self.index_calls.append(index)
        if callable(self._by_index):
            return self._by_index(index)
        return self._by_index

    def getlevelbyid(
        self,
        level_id: Any,
        *a: Any,
        **k: Any,
    ) -> Any:
        self.id_calls.append(level_id)
        if callable(self._by_id):
            return self._by_id(level_id)
        return self._by_id


def make_gddl_level(
    level_id: int,
    name: str = "Daily",
) -> GDDLSearchEntry:
    return GDDLSearchEntry(make_search_payload(id=level_id, name=name))


class TestDailyDemonPure:
    @pytest.mark.parametrize(
        ("day", "expected"),
        [
            (date(2026, 7, 26), 20260726),
            (date(2000, 1, 1), 20000101),
            (date(1999, 12, 31), 19991231),
            (date(2026, 1, 9), 20260109),
        ],
    )
    def test_today_seed(
        self,
        day: date,
        expected: int,
    ) -> None:
        assert dailydemon.today_seed(day) == expected

    def test_key_format(self) -> None:
        assert (
            dailydemon._key(FIXED_DAY)
            == "dailydemon_2026-07-26"
        )
        assert (
            dailydemon._key(date(2026, 1, 2))
            == "dailydemon_2026-01-02"
        )

    def test_today_passthrough(self) -> None:
        assert dailydemon._today(FIXED_DAY) is FIXED_DAY

    def test_filters_are_the_documented_conditions(self) -> None:
        assert dailydemon.FILTERS == {
            "minRating": 1,
            "maxRating": 9,
            "minEnjoyment": 7,
            "minSubmissionCount": 10,
        }

    def test_keep_seconds_is_two_days(self) -> None:
        assert dailydemon.KEEP_SECONDS == 2 * 24 * 3600


class TestDailyDemonStorage:
    def test_get_recent_empty(
        self,
        patch_storage: Any,
    ) -> None:
        patch_storage(dailydemon)
        assert dailydemon.get_recent() == []

    @pytest.mark.parametrize(
        "stored",
        ["notalist", 5, {"a": 1}, None],
    )
    def test_get_recent_rejects_non_list(
        self,
        patch_storage: Any,
        stored: Any,
    ) -> None:
        patch_storage(
            dailydemon,
            initial={dailydemon.RECENT_KEY: stored},
        )
        assert dailydemon.get_recent() == []

    def test_get_recent_filters_and_casts(
        self,
        patch_storage: Any,
    ) -> None:
        patch_storage(
            dailydemon,
            initial={
                dailydemon.RECENT_KEY: [
                    1,
                    "2",
                    "-3",
                    "3.5",
                    "abc",
                    "",
                    None,
                ]
            },
        )
        assert dailydemon.get_recent() == [
            1,
            2,
            -3,
        ]

    def test_remember_appends(
        self,
        patch_storage: Any,
    ) -> None:
        r = patch_storage(dailydemon)
        dailydemon.remember(10)
        dailydemon.remember(20)
        assert r.get(dailydemon.RECENT_KEY) == [10, 20]

    def test_remember_moves_existing_to_the_end(
        self,
        patch_storage: Any,
    ) -> None:
        r = patch_storage(
            dailydemon,
            initial={
                dailydemon.RECENT_KEY: [1, 2, 3]
            },
        )
        dailydemon.remember(2)
        assert r.get(dailydemon.RECENT_KEY) == [
            1,
            3,
            2,
        ]

    def test_remember_keeps_only_the_last_batch(
        self,
        patch_storage: Any,
    ) -> None:
        r = patch_storage(
            dailydemon,
            initial={
                dailydemon.RECENT_KEY: list(
                    range(dailydemon.RECENT_KEEP)
                )
            },
        )
        dailydemon.remember(1000)
        kept = r.get(dailydemon.RECENT_KEY)
        assert len(kept) == dailydemon.RECENT_KEEP
        assert kept[-1] == 1000
        assert kept[0] == 1

    def test_get_cached_id_missing(
        self,
        patch_storage: Any,
    ) -> None:
        patch_storage(dailydemon)
        assert dailydemon.get_cached_id(FIXED_DAY) is None

    def test_get_cached_id_parses_string(
        self,
        patch_storage: Any,
    ) -> None:
        patch_storage(
            dailydemon,
            initial={
                "dailydemon_2026-07-26": "12345"
            },
        )
        assert dailydemon.get_cached_id(FIXED_DAY) == 12345

    @pytest.mark.parametrize(
        "garbage",
        ["abc", "12.5", [1], {}],
    )
    def test_get_cached_id_garbage_is_treated_as_missing(
        self,
        patch_storage: Any,
        garbage: Any,
    ) -> None:
        patch_storage(
            dailydemon,
            initial={
                "dailydemon_2026-07-26": garbage
            },
        )
        assert dailydemon.get_cached_id(FIXED_DAY) is None

    def test_get_cached_id_is_per_day(
        self,
        patch_storage: Any,
    ) -> None:
        patch_storage(
            dailydemon,
            initial={
                "dailydemon_2026-07-26": "1"
            },
        )
        assert (
            dailydemon.get_cached_id(
                date(2026, 7, 27)
            )
            is None
        )


class TestDailyDemonFlow:
    def test_cached_day_short_circuits(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        patch_storage(
            dailydemon,
            initial={
                "dailydemon_2026-07-26": "555"
            },
        )
        fake = FakeGddl()
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            fake,
        )

        got, err = dailydemon.get_daily_demon(FIXED_DAY)
        assert got == 555
        assert err == ""
        assert fake.id_calls == []
        assert fake.search_calls == []

    def test_cached_day_does_not_requery_the_level(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r = patch_storage(
            dailydemon,
            initial={
                "dailydemon_2026-07-26": "555"
            },
        )
        fake = FakeGddl(search_payload={"total": 100})
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            fake,
        )

        got, err = dailydemon.get_daily_demon(FIXED_DAY)
        assert got == 555
        assert err == ""
        assert r.get("dailydemon_2026-07-26") == "555"
        assert fake.search_calls == []
        assert fake.index_calls == []

    def test_search_failure(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        patch_storage(dailydemon)
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            FakeGddl(search_payload=None),
        )
        got, err = dailydemon.get_daily_demon(FIXED_DAY)
        assert got is None
        assert err

    @pytest.mark.parametrize(
        "payload",
        [{}, {"total": 0}],
    )
    def test_zero_total(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
        payload: dict[str, Any],
    ) -> None:
        patch_storage(dailydemon)
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            FakeGddl(search_payload=payload),
        )
        got, err = dailydemon.get_daily_demon(FIXED_DAY)
        assert got is None
        assert err

    def test_search_uses_the_fixed_filters(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        patch_storage(dailydemon)
        fake = FakeGddl(
            search_payload={"total": 10},
            by_index=make_gddl_level(1),
        )
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            fake,
        )
        dailydemon.get_daily_demon(FIXED_DAY)
        assert fake.search_calls[0] == {
            "page": 0,
            "limit": 1,
            "sort": "ID",
            **dailydemon.FILTERS,
        }

    def test_pick_is_stored_with_ttl_and_remembered(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r = patch_storage(dailydemon)
        level = make_gddl_level(31415, "Chosen")
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            FakeGddl(
                search_payload={"total": 500},
                by_index=level,
            ),
        )
        got, err = dailydemon.get_daily_demon(FIXED_DAY)
        assert got == level.ID
        assert err == ""
        assert (
            r.get("dailydemon_2026-07-26")
            == "31415"
        )
        assert (
            dailydemon.KEEP_SECONDS - 5
            <= r.ttl("dailydemon_2026-07-26")
            <= dailydemon.KEEP_SECONDS
        )
        assert r.get(dailydemon.RECENT_KEY) == [31415]

    def test_first_candidate_not_recent_stops_immediately(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        patch_storage(dailydemon)
        fake = FakeGddl(
            search_payload={"total": 500},
            by_index=make_gddl_level(1),
        )
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            fake,
        )
        dailydemon.get_daily_demon(FIXED_DAY)
        assert len(fake.index_calls) == 1

    def test_recent_collision_rerolls(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        patch_storage(
            dailydemon,
            initial={
                dailydemon.RECENT_KEY: [100]
            },
        )
        fresh = make_gddl_level(200)
        calls = {"n": 0}

        def _by_index(_index: int) -> GDDLSearchEntry:
            calls["n"] += 1
            return (
                make_gddl_level(100)
                if calls["n"] == 1
                else fresh
            )

        fake = FakeGddl(
            search_payload={"total": 500},
            by_index=_by_index,
        )
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            fake,
        )
        got, err = dailydemon.get_daily_demon(FIXED_DAY)
        assert got == fresh.ID
        assert err == ""
        assert len(fake.index_calls) == 2

    def test_gives_up_after_max_reroll_and_uses_the_last_one(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        patch_storage(
            dailydemon,
            initial={
                dailydemon.RECENT_KEY: [100]
            },
        )
        repeated = make_gddl_level(100)
        fake = FakeGddl(
            search_payload={"total": 1},
            by_index=repeated,
        )
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            fake,
        )
        got, err = dailydemon.get_daily_demon(FIXED_DAY)
        assert got == repeated.ID
        assert err == ""
        assert len(fake.index_calls) == dailydemon.MAX_REROLL
        assert fake.index_calls == [
            0
        ] * dailydemon.MAX_REROLL

    def test_all_lookups_fail(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r = patch_storage(dailydemon)
        fake = FakeGddl(
            search_payload={"total": 500},
            by_index=None,
        )
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            fake,
        )
        got, err = dailydemon.get_daily_demon(FIXED_DAY)
        assert got is None
        assert err
        assert len(fake.index_calls) == dailydemon.MAX_REROLL
        assert (
            r.get("dailydemon_2026-07-26")
            is None
        )
        assert (
            r.get(dailydemon.RECENT_KEY)
            is None
        )

    def test_two_different_days_pick_independently(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r = patch_storage(dailydemon)
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            FakeGddl(
                search_payload={"total": 500},
                by_index=lambda i: make_gddl_level(i + 1),
            ),
        )
        dailydemon.get_daily_demon(
            date(2026, 7, 26)
        )
        dailydemon.get_daily_demon(
            date(2026, 7, 27)
        )
        assert (
            r.get("dailydemon_2026-07-26")
            is not None
        )
        assert (
            r.get("dailydemon_2026-07-27")
            is not None
        )

    def test_same_day_twice_is_stable(
        self,
        patch_storage: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        patch_storage(dailydemon)
        first_level = make_gddl_level(4242)
        levels = {4242: first_level}
        fake = FakeGddl(
            search_payload={"total": 500},
            by_index=lambda _i: first_level,
            by_id=lambda lid: levels.get(int(lid)),
        )
        monkeypatch.setattr(
            dailydemon,
            "Gddl",
            fake,
        )
        a, _e1 = dailydemon.get_daily_demon(FIXED_DAY)
        fake.search_payload = {"total": 999}
        b, _e2 = dailydemon.get_daily_demon(FIXED_DAY)
        assert a == b
        assert len(fake.search_calls) == 1


# ==========================================================================
# icons
# ==========================================================================
def make_gduser(**over: Any) -> GDUser:
    """GDUser() 会把所有字段置 None，这里只填 icons 用得到的几个"""
    user = GDUser()
    user.user_name = "TestPlayer"
    user.color = 3
    user.color2 = 12
    user.acc_glow = 0
    for form in icons.FORMS:
        setattr(user, form.attr, 1)
    for key, value in over.items():
        setattr(user, key, value)
    return user


class TestIconForms:
    def test_nine_gamemodes_in_a_fixed_order(self) -> None:
        assert [f.key for f in icons.FORMS] == [
            "cube",
            "ship",
            "ball",
            "ufo",
            "wave",
            "robot",
            "spider",
            "swing",
            "jetpack",
        ]
        assert (
            icons.form_names()
            == " / ".join(f.key for f in icons.FORMS)
        )

    def test_forms_table_is_self_consistent(self) -> None:
        gduser_fields = {
            attr
            for attr, _ in GDUser.FIELD_MAP.values()
        }
        for form in icons.FORMS:
            assert form.attr in gduser_fields, form
        assert set(icons.FORM_BY_KEY) == {
            f.key for f in icons.FORMS
        }
        with zipfile.ZipFile(
            iconrender.ICONS_ZIP
        ) as zf:
            names = set(zf.namelist())
        for form in icons.FORMS:
            assert (
                f"{form.resource}_01-uhd.plist"
                in names
            ), form

    def test_resolve_form_accepts_every_key_and_alias(self) -> None:
        for form in icons.FORMS:
            assert (
                icons.resolve_form(form.key)
                is form
            ), form
            assert (
                icons.resolve_form(form.key.upper())
                is form
            ), form
        for alias, target in icons.ALIASES.items():
            assert (
                target in icons.FORM_BY_KEY
            ), alias
            assert (
                icons.resolve_form(alias)
                is icons.FORM_BY_KEY[target]
            ), alias
        assert (
            icons.resolve_form(icons.DEFAULT_FORM)
            is icons.FORM_BY_KEY["cube"]
        )

    def test_resolve_form_unknown(self) -> None:
        for name in (
            "",
            "nope",
            "cubes",
            "cu be",
            "立方体",
        ):
            assert icons.resolve_form(name) is None, name


class TestIconFetch:
    async def test_fetch_one_renders_the_requested_icon(self) -> None:
        user = make_gduser(
            acc_ship=47,
            color=9,
            color2=15,
            acc_glow=1,
        )
        img = await icons.fetch_one(
            user,
            icons.FORM_BY_KEY["ship"],
        )
        assert img is not None
        assert img.mode == "RGBA"
        assert img.width > 0 and img.height > 0

    @pytest.mark.parametrize(
        "icon_id",
        [1, 2, 98, 0, None, -5],
    )
    async def test_icon_id_floor_is_1(
        self,
        icon_id: Any,
    ) -> None:
        img = await icons.fetch_one(
            make_gduser(acc_icon=icon_id),
            icons.FORM_BY_KEY["cube"],
        )
        assert img is not None

    async def test_missing_attr_falls_back_to_1(self) -> None:
        user = make_gduser()
        del user.acc_swing
        img = await icons.fetch_one(
            user,
            icons.FORM_BY_KEY["swing"],
        )
        assert img is not None

    async def test_icon_not_in_local_atlas_returns_none(self) -> None:
        img = await icons.fetch_one(
            make_gduser(acc_icon=99999),
            icons.FORM_BY_KEY["cube"],
        )
        assert img is None

    async def test_fetch_all_covers_every_form(self) -> None:
        user = make_gduser()
        for i, form in enumerate(icons.FORMS):
            setattr(
                user,
                form.attr,
                1 + i % 8,
            )
        items = await icons.fetch_all(user)
        assert len(items) == len(icons.FORMS)
        assert [f for f, _ in items] == list(
            icons.FORMS
        )
        for form, img in items:
            assert img is not None, form
            assert img.mode == "RGBA"

    async def test_fetch_all_keeps_none_for_missing_resources(self) -> None:
        user = make_gduser()
        user.acc_spider = 99999
        items = await icons.fetch_all(user)
        by_key = {
            form.key: img
            for form, img in items
        }
        assert by_key["spider"] is None
        assert all(
            img is not None
            for key, img in by_key.items()
            if key != "spider"
        )


def _has_white_pixel(img: Image.Image) -> bool:
    """图里是否存在不透明且接近纯白的像素（UFO 圆顶是白色层）。"""
    px = img.convert("RGBA").load()
    for y in range(img.height):
        for x in range(img.width):
            r, g, b, a = px[x, y]
            if (
                a > 0
                and r > 240
                and g > 240
                and b > 240
            ):
                return True
    return False


class TestIconLayoutData:
    """robot/spider 的部件布局数据要自洽。"""

    def test_robot_spider_part_layouts_are_sane(self) -> None:
        assert set(iconrender.ROBOT_PARTS) == {
            "robot",
            "spider",
        }
        for form, layout in iconrender.ROBOT_PARTS.items():
            assert len(layout["slots"]) == len(
                layout["names"]
            ), form
            assert all(
                1 <= slot["part"] <= 4
                for slot in layout["slots"]
            ), form
            assert [
                slot["z"]
                for slot in layout["slots"]
            ] == list(range(len(layout["slots"]))), form
            for idx, tint in layout["tints"].items():
                assert (
                    0 <= int(idx) < len(layout["slots"])
                ), form
                assert 0 <= tint <= 255, form

    async def test_robot_and_spider_render_multi_part(self) -> None:
        for form, attr in (
            ("robot", "acc_robot"),
            ("spider", "acc_spider"),
        ):
            img = await icons.fetch_one(
                make_gduser(**{attr: 5}),
                icons.FORM_BY_KEY[form],
            )
            assert img is not None, form
            assert img.width >= 100 and img.height >= 100, form

    async def test_primary_color_covers_secondary(self) -> None:
        for form, attr, icon_id in (
            ("robot", "acc_robot", 59),
            ("spider", "acc_spider", 19),
        ):
            img = await icons.fetch_one(
                make_gduser(
                    **{
                        attr: icon_id,
                        "color": 15,
                        "color2": 12,
                        "acc_glow": 1,
                        "color3": 51,
                    }
                ),
                icons.FORM_BY_KEY[form],
            )
            assert img is not None, form
            px = img.convert("RGBA").load()
            white = 0
            black = 0
            for y in range(img.height):
                for x in range(img.width):
                    r, g, b, a = px[x, y]
                    if a == 0:
                        continue
                    if (
                        r > 240
                        and g > 240
                        and b > 240
                    ):
                        white += 1
                    elif (
                        r < 40
                        and g < 40
                        and b < 40
                    ):
                        black += 1
            assert black > white, form

    async def test_glow_color_applies_to_robot_and_spider(self) -> None:
        for form, attr in (
            ("robot", "acc_robot"),
            ("spider", "acc_spider"),
        ):
            with_color3 = await icons.fetch_one(
                make_gduser(
                    **{
                        attr: 5,
                        "color": 40,
                        "color2": 11,
                        "acc_glow": 1,
                        "color3": 3,
                    }
                ),
                icons.FORM_BY_KEY[form],
            )
            fallback = await icons.fetch_one(
                make_gduser(
                    **{
                        attr: 5,
                        "color": 40,
                        "color2": 11,
                        "acc_glow": 1,
                    }
                ),
                icons.FORM_BY_KEY[form],
            )
            assert (
                with_color3 is not None
                and fallback is not None
            ), form
            assert not _same_image(
                with_color3,
                fallback,
            ), form


class TestBakedColors:
    async def test_ball_75_keeps_red_tongue(self) -> None:
        img = await icons.fetch_one(
            make_gduser(
                acc_ball=75,
                color=1,
                color2=1,
                acc_glow=0,
            ),
            icons.FORM_BY_KEY["ball"],
        )
        assert img is not None
        px = img.convert("RGBA").load()
        red = 0
        for y in range(img.height):
            for x in range(img.width):
                r, g, b, a = px[x, y]
                if (
                    a > 0
                    and r > 120
                    and r > g + 60
                    and r > b + 60
                ):
                    red += 1
        assert red >= 100


class TestUfoDome:
    async def test_ufo_has_white_dome_but_cube_does_not(self) -> None:
        ufo = await icons.fetch_one(
            make_gduser(
                acc_bird=7,
                color=3,
                color2=1,
                acc_glow=0,
            ),
            icons.FORM_BY_KEY["ufo"],
        )
        cube = await icons.fetch_one(
            make_gduser(
                acc_icon=7,
                color=3,
                color2=1,
                acc_glow=0,
            ),
            icons.FORM_BY_KEY["cube"],
        )
        assert ufo is not None and cube is not None
        assert _has_white_pixel(ufo)
        assert not _has_white_pixel(cube)


def _same_image(
    a: Image.Image,
    b: Image.Image,
) -> bool:
    """两张图逐像素一致。注意 RGBA 的 getbbox 只认 alpha，得先转 RGB 再比。"""
    return (
        ImageChops.difference(
            a.convert("RGB"),
            b.convert("RGB"),
        ).getbbox()
        is None
    )


class TestIconGlowColor:
    """辉光颜色要跟 GD 一致：color3 优先，没设置就回退 color2。"""

    def test_glowc_none_falls_back_to_color2(self) -> None:
        default = iconrender.get_icon_from_cols(
            "player_ball",
            97,
            40,
            11,
            True,
            None,
        )
        explicit = iconrender.get_icon_from_cols(
            "player_ball",
            97,
            40,
            11,
            True,
            11,
        )
        assert _same_image(default, explicit)

    def test_glowc_overrides_color2(self) -> None:
        with_color2 = iconrender.get_icon_from_cols(
            "player_ball",
            97,
            40,
            11,
            True,
            11,
        )
        with_color3 = iconrender.get_icon_from_cols(
            "player_ball",
            97,
            40,
            11,
            True,
            3,
        )
        assert not _same_image(
            with_color2,
            with_color3,
        )

    def test_glow_off_ignores_glowc(self) -> None:
        a = iconrender.get_icon_from_cols(
            "player_ball",
            97,
            40,
            11,
            False,
            3,
        )
        b = iconrender.get_icon_from_cols(
            "player_ball",
            97,
            40,
            11,
            False,
            11,
        )
        assert _same_image(a, b)

    async def test_fetch_one_passes_color3_as_glow_color(self) -> None:
        with_color3 = await icons.fetch_one(
            make_gduser(
                acc_ball=97,
                color=40,
                color2=11,
                acc_glow=1,
                color3=3,
            ),
            icons.FORM_BY_KEY["ball"],
        )
        fallback = await icons.fetch_one(
            make_gduser(
                acc_ball=97,
                color=40,
                color2=11,
                acc_glow=1,
            ),
            icons.FORM_BY_KEY["ball"],
        )
        assert (
            with_color3 is not None
            and fallback is not None
        )
        assert not _same_image(
            with_color3,
            fallback,
        )


class TestIconRenderCache:
    """plist 解析和图集 PNG 解码走 lru_cache，且复用缓存图集不会互相污染。"""

    def test_plist_and_atlas_are_cached_across_renders(self) -> None:
        iconrender._load_plist.cache_clear()
        iconrender._load_atlas_image.cache_clear()

        first = iconrender.get_icon_from_cols("player", 1, 3, 12, False)
        second = iconrender.get_icon_from_cols("player", 1, 3, 12, False)
        recolored = iconrender.get_icon_from_cols("player", 1, 9, 15, True)

        plist_info = iconrender._load_plist.cache_info()
        atlas_info = iconrender._load_atlas_image.cache_info()
        assert plist_info.misses == 1
        assert plist_info.hits == 2
        assert atlas_info.misses == 1
        assert atlas_info.hits == 2
        assert _same_image(first, second)
        assert not _same_image(first, recolored)

    def test_lazy_archive_loads_once_and_retries_after_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(iconrender, "_archive", None)
        real_read = iconrender._read_archive
        calls = 0

        def flaky_read() -> dict[str, bytes]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("transient disk hiccup")
            return real_read()

        monkeypatch.setattr(iconrender, "_read_archive", flaky_read)
        iconrender._load_plist.cache_clear()
        iconrender._load_atlas_image.cache_clear()

        with pytest.raises(OSError):
            iconrender.get_icon_from_cols("player", 1, 3, 12, False)
        assert iconrender._archive is None

        rendered = iconrender.get_icon_from_cols("player", 1, 3, 12, False)
        again = iconrender.get_icon_from_cols("player", 2, 3, 12, False)
        assert rendered is not None and again is not None
        assert calls == 2

    def test_white_tint_preserves_rgba_pixels(self) -> None:
        src = Image.new("RGBA", (2, 1))
        src.putdata([(12, 34, 56, 200), (255, 0, 128, 90)])

        tinted = iconrender.tint_image(src, "#FFFFFF")

        assert [tinted.getpixel((0, 0)), tinted.getpixel((1, 0))] == [
            (12, 34, 56, 200),
            (255, 0, 128, 90),
        ]


def sheet_size(rows: int) -> tuple[int, int]:
    """按 icons 的几何常量算出 rows 行时画布该有多大。"""
    return (
        icons.PAD * 2
        + icons.CELL * icons.GRID_COLS,
        icons.PAD * 2
        + icons.TITLE_H
        + icons.CELL * rows,
    )


class TestIconCompose:
    pytestmark = pytest.mark.slow

    def test_canvas_geometry(self) -> None:
        for count, rows in [
            (0, 0),
            (1, 1),
            (3, 1),
            (4, 2),
            (6, 2),
            (7, 3),
            (9, 3),
            (10, 4),
        ]:
            items = [
                (
                    icons.FORMS[i % len(icons.FORMS)],
                    None,
                )
                for i in range(count)
            ]
            sheet = icons.compose_sheet(
                make_gduser(),
                items,
            )
            assert sheet.mode == "RGBA", count
            assert sheet.size == sheet_size(rows), count

    def test_nine_icons_sheet(self) -> None:
        items = [
            (
                f,
                Image.new(
                    "RGBA",
                    (60, 60),
                    (0, 128, 255, 255),
                ),
            )
            for f in icons.FORMS
        ]
        sheet = icons.compose_sheet(
            make_gduser(),
            items,
        )
        assert sheet.size == sheet_size(3)

    def test_missing_icons_are_skipped(self) -> None:
        items: list[
            tuple[icons.Form, Image.Image | None]
        ] = [
            (
                icons.FORMS[0],
                Image.new(
                    "RGBA",
                    (60, 60),
                    (255, 255, 255, 255),
                ),
            ),
            (icons.FORMS[1], None),
            (icons.FORMS[2], None),
        ]
        sheet = icons.compose_sheet(
            make_gduser(),
            items,
        )
        assert sheet.size == sheet_size(1)

    def test_nameless_user_gets_placeholder(self) -> None:
        sheet = icons.compose_sheet(
            make_gduser(user_name=None),
            [],
        )
        assert sheet.size == sheet_size(0)

    def test_oversized_icons_are_scaled_down(self) -> None:
        big = Image.new(
            "RGBA",
            (512, 512),
            (1, 2, 3, 255),
        )
        sheet = icons.compose_sheet(
            make_gduser(),
            [(icons.FORMS[0], big)],
        )
        assert sheet.size == sheet_size(1)

    def test_fit_scaling(self) -> None:
        box = icons.ICON_BOX
        for size, expected in [
            ((60, 60), (60, 60)),
            ((box, box), (box, box)),
            ((box * 2, box * 2), (box, box)),
            ((box * 2, box), (box, box // 2)),
            ((box, box * 2), (box // 2, box)),
            ((10000, 1), (box, 1)),
        ]:
            fitted = icons._fit(
                Image.new("RGBA", size),
                box,
            )
            assert fitted.size == expected, size

    def test_fit_returns_the_same_object_when_no_scaling_needed(
        self,
    ) -> None:
        img = Image.new("RGBA", (50, 50))
        assert (
            icons._fit(
                img,
                icons.ICON_BOX,
            )
            is img
        )


# ==========================================================================
# unratedlevels —— 手写的 unrated 白名单
#
# 这个文件里的数据是人手敲的，复制粘贴漏改 id 属于正常操作失误，所以除了
# 「加载器要能正确处理」之外，还得有一条直接读仓库里那份 json 的守卫用例。
# ==========================================================================
@pytest.fixture
def unrated_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """把白名单指到 tmp_path，收尾把三个模块级容器原样还回去。

    DATA_PATH 是 import 期就绑定好的常量，所以 patch 的是它本身而不是
    paths.DATA_DIR —— 改后者对这个模块没用。
    """
    levels_backup = list(unratedlevels.levels)
    names_backup = dict(unratedlevels.by_name)
    ids_backup = dict(unratedlevels.by_id)
    monkeypatch.setattr(unratedlevels, "DATA_PATH", tmp_path / "unrated_levels.json")

    def _write(payload: Any) -> Path:
        path = unratedlevels.DATA_PATH
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    try:
        yield _write
    finally:
        unratedlevels.levels[:] = levels_backup
        unratedlevels.by_name.clear()
        unratedlevels.by_name.update(names_backup)
        unratedlevels.by_id.clear()
        unratedlevels.by_id.update(ids_backup)


class TestUnratedLevelLoading:
    def test_duplicate_id_warns_and_names_both_levels(
        self, unrated_workspace: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """重复 id 必须报警，而且文案要能看出是谁覆盖了谁"""
        rec = RecordingLogger()
        monkeypatch.setattr(unratedlevels, "logger", rec)
        unrated_workspace(
            {
                "levels": [
                    {"id": 7, "name": "Sakureta", "creator": "mz", "note": "Mizureta v2"},
                    {"id": 7, "name": "SHIP22", "creator": "spark", "note": "why"},
                ]
            }
        )

        unratedlevels.reload()

        assert len(unratedlevels.levels) == 2
        assert unratedlevels.by_id[7].name == "SHIP22"  # 后者覆盖前者
        warned = [m for lvl, m in rec.lines if lvl == "warning"]
        assert len(warned) == 1
        assert "7" in warned[0]
        assert "Sakureta" in warned[0]
        assert "SHIP22" in warned[0]

    def test_no_warning_when_ids_are_unique(
        self, unrated_workspace: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = RecordingLogger()
        monkeypatch.setattr(unratedlevels, "logger", rec)
        unrated_workspace({"levels": [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]})

        unratedlevels.reload()

        assert [m for lvl, m in rec.lines if lvl == "warning"] == []
        assert set(unratedlevels.by_id) == {1, 2}

    def test_comment_rows_are_not_indexed(self, unrated_workspace: Any) -> None:
        """分节标题和 TEMPLATE 占位不进索引，也不该触发重复告警"""
        unrated_workspace(
            {
                "levels": [
                    {"note": "----Challenges----", "is_comment": True},
                    {"id": 3, "name": "VSC", "creator": "bobo"},
                    {"is_comment": True, "id": 0, "name": "TEMPLATE"},
                ]
            }
        )

        unratedlevels.reload()

        assert len(unratedlevels.levels) == 1
        assert list(unratedlevels.by_id) == [3]

    def test_get_note_by_id(self, unrated_workspace: Any) -> None:
        unrated_workspace(
            {
                "levels": [
                    {"id": 9, "name": "x", "note": "为什么它能火"},
                    {"id": 10, "name": "y"},
                    {"id": 11, "name": "z", "note": ""},
                ]
            }
        )
        unratedlevels.reload()
        facade = unratedlevels.UnratedLevels

        assert facade.get_note(9) == "为什么它能火"
        assert facade.get_note(10) is None  # 没写 note
        assert facade.get_note(11) is None  # 空串当 None
        assert facade.get_note(99) is None
        assert facade.get_note("abc") is None  # type: ignore[arg-type]

    def test_getlevelbyid_rejects_tombstone_and_pointers(self) -> None:
        from xiaozu_bot.plugins.gdlevelsearch.api import platapi

        assert platapi._plat_id("0") is None
        assert platapi._plat_id("") is None
        assert platapi._plat_id('See "X"') is None
        assert platapi._plat_id("-4") == -4
        assert platapi._plat_id("123") == 123

    def test_getlevelbyname_ignores_case_and_spaces(
        self, unrated_workspace: Any
    ) -> None:
        unrated_workspace({"levels": [{"id": 12, "name": "Azure Flare"}]})
        unratedlevels.reload()
        facade = unratedlevels.UnratedLevels

        assert facade.getlevelbyname("  azure FLARE ") is not None
        assert facade.getlevelbyname("Azure Flare").id == 12  # type: ignore[union-attr]
        assert facade.getlevelbyname("别瞎写") is None
        assert facade.getlevelbyname("") is None


class TestUnratedLevelDataFile:
    def test_tracked_whitelist_has_no_duplicate_ids(self, repo_root: Path) -> None:
        """仓库里那份 json 不能有重复 id —— 重复会让前者搜出后者的卡片"""
        path = repo_root / "xiaozu_bot/plugins/gdlevelsearch/data/unrated_levels.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        ids = [row["id"] for row in payload["levels"] if not row.get("is_comment")]

        assert ids, "白名单是空的？"
        assert len(ids) == len(set(ids))

    def test_index_size_agrees_with_the_tracked_file(self) -> None:
        """import 期 load() 的结果：有重复 id 时 by_id 会比 levels 短"""
        assert len(unratedlevels.by_id) == len(unratedlevels.levels)


# ==========================================================================
# aredlapi 快照落盘
# ==========================================================================
# aredl 的行由 tests/test_gdapi.py 的 aredl_dict_payload() 造：14 个键的 schema
# 在那边已经钉死，字段改名只需要改一处，两边的用例不会各自漂移。
AREDL_URL = "https://api.aredl.net/v2/api/aredl/levels"


def _raise_os_error(*_args: Any, **_kwargs: Any) -> None:
    """Stand-in for write_json_atomic when the disk is full or read-only."""
    raise OSError("disk full")


def _write_aredl_cache(
    path: Path, rows: list[dict[str, Any]], age_seconds: float
) -> None:
    """Write an AREDL snapshot that was produced age_seconds ago."""
    payload = {"timestamp": time.time() - age_seconds, "levels": rows}
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def aredl_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give aredlapi an empty data directory instead of the repo's data/."""
    workdir = tmp_path / "aredl_data"
    workdir.mkdir()
    monkeypatch.setattr(aredlapi, "WORK_FOLDER", workdir)
    return workdir


class TestAredlSnapshotWrite:
    """The on-disk AREDL snapshot has to survive a crash or a failed write."""

    def test_snapshot_goes_through_the_atomic_helper(
        self, stub_requests: Any, aredl_workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A refresh must land through write_json_atomic, not a plain open().

        A plain open() truncates the live file before json.dump writes a single
        byte, so a process killed mid-write leaves a corrupt snapshot and the
        next start throws the whole chart away and refetches on the startup
        path. The shared helper writes a sibling temp file and renames it, so a
        reader only ever sees a complete file.
        """
        cache = aredl_workdir / "aredl_levels.json"
        _write_aredl_cache(
            cache, [aredl_dict_payload(name="stale")], age_seconds=25 * 3600
        )
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(name="fresh")])

        calls: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []
        real_write = aredlapi.write_json_atomic

        def spy(path: Any, payload: Any, **kwargs: Any) -> None:
            calls.append((Path(path), payload, kwargs))
            real_write(path, payload, **kwargs)

        monkeypatch.setattr(aredlapi, "write_json_atomic", spy)

        assert [level.name for level in aredlapi.get_aredl_levels()] == ["fresh"]

        assert len(calls) == 1
        target, payload, kwargs = calls[0]
        assert target == cache
        # Same on-disk shape as before the change: {timestamp, levels} at indent 4.
        assert kwargs.get("indent") == 4
        assert set(payload) == {"timestamp", "levels"}
        assert [row["name"] for row in payload["levels"]] == ["fresh"]
        assert set(payload["levels"][0]) == set(aredl_dict_payload())
        # The temp file is renamed into place, so nothing else may be left over.
        assert [entry.name for entry in aredl_workdir.iterdir()] == [cache.name]

    def test_failed_write_keeps_the_previous_snapshot(
        self, stub_requests: Any, aredl_workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A raising write must fall back to the cache that is already on disk.

        The atomic helper leaves the old file untouched, so the refresh can keep
        serving it. Returning the freshly fetched rows instead would desync
        memory from disk, and letting the OSError escape would make the caller
        treat the whole source as broken.
        """
        cache = aredl_workdir / "aredl_levels.json"
        _write_aredl_cache(
            cache, [aredl_dict_payload(name="old-1")], age_seconds=25 * 3600
        )
        before = cache.read_bytes()
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(name="new-1")])
        monkeypatch.setattr(aredlapi, "write_json_atomic", _raise_os_error)

        levels = aredlapi.get_aredl_levels()

        assert [level.name for level in levels] == ["old-1"]
        assert cache.read_bytes() == before
        assert [entry.name for entry in aredl_workdir.iterdir()] == [cache.name]

    def test_failed_write_without_a_snapshot_keeps_the_fetched_rows(
        self, stub_requests: Any, aredl_workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without an old file to fall back to, the fetch still reaches memory."""
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(name="fresh")])
        monkeypatch.setattr(aredlapi, "write_json_atomic", _raise_os_error)

        assert [level.name for level in aredlapi.get_aredl_levels()] == ["fresh"]
        assert not (aredl_workdir / "aredl_levels.json").exists()


# ==========================================================================
# aredlapi 启动期读缓存
# ==========================================================================
def _clear_aredl_globals() -> None:
    """Empty every aredlapi table so a test starts from a known state."""
    aredlapi.aredllevels.clear()
    aredlapi.arepllevels.clear()
    aredlapi.aredl_dict.clear()
    aredlapi.aredl_position_dict.clear()
    aredlapi.aredl_solo_dict.clear()
    aredlapi.aredl_two_player_dict.clear()
    aredlapi.aredl_max_position = 0


@pytest.fixture
def aredl_state() -> Any:
    """Snapshot aredlapi's module globals and hand them back after the test.

    load_from_cache_only() republishes these tables in place and the rest of
    the plugin holds the same references, so a test that reaches the publish
    path must not leave its own rows behind for the next test.
    """
    saved_aredl = list(aredlapi.aredllevels)
    saved_arepl = list(aredlapi.arepllevels)
    saved_dict = dict(aredlapi.aredl_dict)
    saved_positions = dict(aredlapi.aredl_position_dict)
    saved_solo = dict(aredlapi.aredl_solo_dict)
    saved_two_player = dict(aredlapi.aredl_two_player_dict)
    saved_max = aredlapi.aredl_max_position
    try:
        yield
    finally:
        aredlapi.aredllevels[:] = saved_aredl
        aredlapi.arepllevels[:] = saved_arepl
        aredlapi.aredl_dict.clear()
        aredlapi.aredl_dict.update(saved_dict)
        aredlapi.aredl_position_dict.clear()
        aredlapi.aredl_position_dict.update(saved_positions)
        aredlapi.aredl_solo_dict.clear()
        aredlapi.aredl_solo_dict.update(saved_solo)
        aredlapi.aredl_two_player_dict.clear()
        aredlapi.aredl_two_player_dict.update(saved_two_player)
        aredlapi.aredl_max_position = saved_max


class TestAredlStartupCache:
    """load_from_cache_only() runs at import time, so a bad cache must not raise.

    It used to fail in two ways that both escaped the except clause of the old
    body: a top-level json value that is not an object made .get() raise
    AttributeError, and a single row missing one of the 14 keys made the list
    comprehension raise KeyError. Either one aborted the import of
    gdlevelsearch and took every GD command with it.
    """

    def test_a_readable_cache_loads_every_row_even_when_stale(
        self, stub_requests: Any, aredl_workdir: Path, aredl_state: Any
    ) -> None:
        """Freshness is the background reload's business, not the startup path's."""
        _write_aredl_cache(
            aredl_workdir / "aredl_levels.json",
            [
                aredl_dict_payload(level_id=100, position=1),
                aredl_dict_payload(level_id=200, position=2),
            ],
            age_seconds=99 * 3600,
        )
        _write_aredl_cache(
            aredl_workdir / "arepl_levels.json",
            [aredl_dict_payload(level_id=300)],
            age_seconds=99 * 3600,
        )
        _clear_aredl_globals()

        aredlapi.load_from_cache_only()

        assert [lv.level_id for lv in aredlapi.aredllevels] == [100, 200]
        assert [lv.level_id for lv in aredlapi.arepllevels] == [300]
        assert set(aredlapi.aredl_dict) == {100, 200, 300}
        assert aredlapi.Aredl.getmaxposition() == 2
        assert stub_requests.calls == []

    def test_a_toplevel_list_degrades_to_an_empty_chart(
        self, aredl_workdir: Path, aredl_state: Any
    ) -> None:
        """json.load(f).get() on a list raised AttributeError outside the try."""
        for name in ("aredl_levels.json", "arepl_levels.json"):
            (aredl_workdir / name).write_text(
                json.dumps([aredl_dict_payload(level_id=100)]), encoding="utf-8"
            )
        _clear_aredl_globals()

        aredlapi.load_from_cache_only()

        assert aredlapi.aredllevels == []
        assert aredlapi.arepllevels == []
        assert aredlapi.aredl_dict == {}
        assert aredlapi.Aredl.getmaxposition() == 0

    def test_a_toplevel_list_only_costs_its_own_source(
        self, aredl_workdir: Path, aredl_state: Any
    ) -> None:
        """The other snapshot is still readable and must still be loaded."""
        (aredl_workdir / "aredl_levels.json").write_text(
            json.dumps([aredl_dict_payload(level_id=100)]), encoding="utf-8"
        )
        _write_aredl_cache(
            aredl_workdir / "arepl_levels.json",
            [aredl_dict_payload(level_id=300)],
            age_seconds=0,
        )
        _clear_aredl_globals()

        aredlapi.load_from_cache_only()

        assert aredlapi.aredllevels == []
        assert [lv.level_id for lv in aredlapi.arepllevels] == [300]
        assert set(aredlapi.aredl_dict) == {300}

    def test_a_row_missing_a_field_is_skipped_not_fatal(
        self, aredl_workdir: Path, aredl_state: Any
    ) -> None:
        """One unparsable row used to take the whole list -- and the import -- down."""
        broken = aredl_dict_payload(level_id=100)
        del broken["points"]
        _write_aredl_cache(
            aredl_workdir / "aredl_levels.json",
            [broken, aredl_dict_payload(level_id=200)],
            age_seconds=0,
        )
        _write_aredl_cache(aredl_workdir / "arepl_levels.json", [], age_seconds=0)
        _clear_aredl_globals()

        aredlapi.load_from_cache_only()

        assert [lv.level_id for lv in aredlapi.aredllevels] == [200]
        assert set(aredlapi.aredl_dict) == {200}

    @pytest.mark.parametrize(
        "content",
        [None, "{oops", b"\xff\xfe\x00\x80"],
        ids=["missing-file", "truncated-json", "not-utf8"],
    )
    def test_an_unreadable_cache_is_skipped_without_raising(
        self, content: Any, aredl_workdir: Path, aredl_state: Any
    ) -> None:
        """Missing, truncated and non-UTF-8 caches all degrade to a warning.

        The rows already in memory have to survive: a file that cannot be read
        says nothing about whether the chart is empty, and the background
        refresh will replace it anyway.
        """
        sentinel = aredlapi.AREDLLevel(aredl_dict_payload(level_id=42))
        aredlapi.aredllevels[:] = [sentinel]
        aredlapi.arepllevels[:] = []
        aredlapi.aredl_dict.clear()
        aredlapi.aredl_dict[42] = sentinel
        aredlapi.aredl_max_position = 1

        for name in ("aredl_levels.json", "arepl_levels.json"):
            path = aredl_workdir / name
            if content is None:
                continue
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")

        aredlapi.load_from_cache_only()

        assert aredlapi.aredllevels == [sentinel]
        assert aredlapi.aredl_dict == {42: sentinel}
        assert aredlapi.Aredl.getmaxposition() == 1

    def test_a_non_numeric_timestamp_only_makes_the_cache_stale(
        self, aredl_workdir: Path, aredl_state: Any
    ) -> None:
        """time.time() - "2026-01-01" raised TypeError, again at import time."""
        (aredl_workdir / "aredl_levels.json").write_text(
            json.dumps(
                {
                    "timestamp": "2026-01-01T00:00:00Z",
                    "levels": [aredl_dict_payload(level_id=100)],
                }
            ),
            encoding="utf-8",
        )
        _write_aredl_cache(aredl_workdir / "arepl_levels.json", [], age_seconds=0)
        _clear_aredl_globals()

        aredlapi.load_from_cache_only()

        assert [lv.level_id for lv in aredlapi.aredllevels] == [100]

