"""gdlevelsearch 里 search.py / fullsearch.py / ratings.py 的测试。

fullsearch / ratings 的 docstring 明说了「刻意不 import nonebot 的 matcher」，
所以参数解析、翻页会话、排版都能当普通函数直接测；三个命令的 matcher 级行为
（并发、超时清理、输入边界、出错文案）走 tests.conftest 的 run_handler。

网络一律桩掉，两种方式：
  1. 换掉模块级的 `search_levels_page` / `Gddl`（测这两个模块自己的逻辑）；
  2. 用 stub_requests 从真的 requests 层拦下来（测 as_api_kwargs 真的
     能被下游接口吃进去，参数名没写错）。
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from typing import Any, NamedTuple

import pytest
import requests

from xiaozu_bot.plugins.gdlevelsearch import gdapi, gddlapi
from xiaozu_bot.plugins.gdlevelsearch.api.gdapi import (
    GD_PAGE_SIZE,
    GD_TOTAL_CAP,
    GDLevel,
    SearchPage,
)
from xiaozu_bot.plugins.gdlevelsearch.api.gddlapi import (
    GDDL_SUBMISSION_LIMIT,
    PROGRESS_FILTERS,
    SORT_DIRECTIONS,
    SUBMISSION_SORTS,
    Gddl,
    GDDLLevel,
    GDDLSearchEntry,
    Submission,
    SubmissionPage,
)
from xiaozu_bot.plugins.gdlevelsearch.commands import fullsearch, ratings
from xiaozu_bot.plugins.gdlevelsearch.commands import search as cmd_search
from xiaozu_bot.plugins.gdlevelsearch.services.search import SearchResult, SearchResults
from xiaozu_bot.utils.adapter_compat import get_user_context_id
from xiaozu_bot.utils.gd_args import SORT_ALIASES

# ---------------------------------------------------------------------------
# 公共小工具
# ---------------------------------------------------------------------------


def _gd_level(**attrs: Any) -> GDLevel:
    """造一个 GDLevel：先按真构造函数把所有字段置 None，再覆盖要用的那几个。"""
    level = GDLevel()
    for key, value in attrs.items():
        setattr(level, key, value)
    return level


def _gddl_level(
    level_id: int, name: str, rating: float | None = None
) -> GDDLSearchEntry:
    """造一个搜索接口返回的精简 GDDL 条目。"""
    return GDDLSearchEntry(
        {
            "id": level_id,
            "rating": rating,
            "enjoyment": None,
            "name": name,
            "difficulty": "Extreme",
            "rarity": 0,
            "publisherName": "Publisher",
            "songName": "Stereo Madness",
        }
    )


def _gddl_detail(level_id: int, name: str) -> GDDLLevel:
    """The detail endpoint still returns the full, nested DTO."""
    return GDDLLevel(
        {
            "ID": level_id,
            "Rating": None,
            "Enjoyment": None,
            "Deviation": None,
            "RatingCount": 0,
            "EnjoymentCount": 0,
            "SubmissionCount": 0,
            "TwoPlayerRating": None,
            "TwoPlayerEnjoyment": None,
            "TwoPlayerDeviation": None,
            "DefaultRating": None,
            "Showcase": None,
            "Meta": {
                "ID": level_id,
                "Name": name,
                "Description": None,
                "SongID": -1,
                "Length": 3,
                "IsTwoPlayer": False,
                "Difficulty": "Extreme",
                "Rarity": 0,
                "Song": {"ID": -1, "Name": "Stereo Madness", "Author": "Foreverbound"},
            },
        }
    )


def _sub(
    rating: float | None = None,
    enjoyment: float | None = None,
    *,
    name: str | None = None,
    user_id: int | None = None,
    second: str | None = None,
) -> dict[str, Any]:
    """一条 SubmissionDTO 的原始 json"""
    payload: dict[str, Any] = {
        "ID": 1,
        "Rating": rating,
        "Enjoyment": enjoyment,
        "UserID": user_id,
        "User": {"Name": name} if name is not None else None,
    }
    if second is not None:
        payload["SecondaryUser"] = {"Name": second}
    return payload


def _sub_page(
    subs: list[dict[str, Any]],
    *,
    total: int = 0,
    limit: int = GDDL_SUBMISSION_LIMIT,
    page: int = 0,
) -> SubmissionPage:
    return SubmissionPage(
        {"total": total, "limit": limit, "page": page, "data": subs}
    )


class FakeGddl:
    """ratings 模块里 Gddl 的替身，记录调用参数。

    ratings 用的是 `Gddl.getsubmissions(...)` 这种类属性调用，
    换成实例之后就是绑定方法，参数照样对得上。
    """

    def __init__(
        self,
        pages: dict[int, SubmissionPage | None] | None = None,
        *,
        by_name: list[Any] | None = None,
        by_id: Any = None,
    ) -> None:
        self.pages = pages or {}
        self.by_name = by_name if by_name is not None else []
        self.by_id = by_id
        self.calls: list[dict[str, Any]] = []
        self.name_queries: list[str] = []
        self.id_queries: list[int] = []
        self.id_with_tags: list[bool] = []

    def getsubmissions(
        self,
        level_id: Any,
        page: int = 0,
        limit: int = GDDL_SUBMISSION_LIMIT,
        **kwargs: Any,
    ) -> SubmissionPage | None:
        self.calls.append(
            {"level_id": level_id, "page": page, "limit": limit, **kwargs}
        )
        return self.pages.get(page)

    def getlevelsbyname(self, name: str) -> list[Any]:
        self.name_queries.append(name)
        return list(self.by_name)

    def getlevelbyid(self, level_id: Any, with_tags: bool = True) -> Any:
        self.id_queries.append(level_id)
        self.id_with_tags.append(with_tags)
        return self.by_id


class FakeSearch:
    """fullsearch 模块里 search_levels_page 的替身"""

    def __init__(self, pages: dict[int, SearchPage] | None = None) -> None:
        self.pages = pages or {}
        self.calls: list[dict[str, Any]] = []

    def __call__(self, *, query: str, page: int = 0, **kwargs: Any) -> SearchPage:
        self.calls.append({"query": query, "page": page, **kwargs})
        return self.pages.get(page, SearchPage(page=page))


def _search_page(levels: list[GDLevel], *, total: int = 0, page: int = 0) -> SearchPage:
    return SearchPage(
        levels=levels,
        total=total,
        offset=page * GD_PAGE_SIZE,
        page_size=GD_PAGE_SIZE,
        page=page,
    )


def _pages_for(total: int, page_size: int) -> int:
    """总条数 -> 总页数（向上取整，至少一页）。

    分页期望值一律用这个算，别把 10 抄进断言里 —— GD_PAGE_SIZE 真要调，
    改常数就行，不用回来改一堆用例。
    """
    return max(1, -(-total // page_size))


class _ModSpec(NamedTuple):
    """fullsearch / ratings 里那些「除了名字不一样、行为完全一样」的部分。

    生产代码里这两个模块就是复制粘贴的兄弟（各自的 docstring 都写了），
    共通行为参数化到模块上一起测：改了一个忘了改另一个，这里就红。
    """

    mod: Any
    keyword_attr: str   # 解析结果里放关键词的字段名
    only_flags: str     # 一串只有开关、没有关键词的输入
    bare_flag: str      # 一个不吃后面那个词的开关，用来把关键词切成两段


MOD_SPECS = [
    pytest.param(_ModSpec(fullsearch, "query", "-a", "-a"), id="fullsearch"),
    pytest.param(_ModSpec(ratings, "target", "-asc -v", "-asc"), id="ratings"),
]


@pytest.mark.parametrize("spec", MOD_SPECS)
class TestParseArgsSharedShape:
    """两个 parse_args 共通的那部分：关键词怎么拼、没关键词怎么报错"""

    def test_empty_text_raises_with_usage(self, spec: _ModSpec) -> None:
        """报错里要带上用法 —— 用法怎么写是模块自己的事，从常量里取"""
        with pytest.raises(spec.mod.ArgError) as exc:
            spec.mod.parse_args("")

        assert spec.mod.USAGE in str(exc.value)

    def test_whitespace_only_raises(self, spec: _ModSpec) -> None:
        with pytest.raises(spec.mod.ArgError):
            spec.mod.parse_args("   \t  ")

    def test_only_flags_without_a_keyword_raises(self, spec: _ModSpec) -> None:
        """全是开关没给关键词，走的是循环之后那处「请提供…」"""
        with pytest.raises(spec.mod.ArgError):
            spec.mod.parse_args(spec.only_flags)

    def test_keywords_are_joined_with_single_spaces(self, spec: _ModSpec) -> None:
        """text.split() 吃掉连续空白，拼回来只剩单空格"""
        query = spec.mod.parse_args("  the   nightmare  ")

        assert getattr(query, spec.keyword_attr) == "the nightmare"

    def test_keywords_split_by_a_flag_are_joined_in_order(self, spec: _ModSpec) -> None:
        """关键词被开关切开的话，是按出现顺序用单空格拼起来的"""
        query = spec.mod.parse_args(f"the {spec.bare_flag} nightmare")

        assert getattr(query, spec.keyword_attr) == "the nightmare"

    def test_unknown_dash_token_becomes_part_of_the_keyword(
        self, spec: _ModSpec
    ) -> None:
        """不认识的 -xxx 不报错，会被当成关键词的一部分（现状如此）"""
        query = spec.mod.parse_args("-x bloodbath")

        assert getattr(query, spec.keyword_attr) == "-x bloodbath"


# ===========================================================================
# ratings.py
# ===========================================================================


class TestSortAliases:
    """SORT_ALIASES 这张表本身。

    表是纯数据，逐行抄一遍等于把表写两份 —— 只守住它必须成立的那几条不变式，
    加别名 / 改别名都不用回来动这里。
    """

    def test_every_alias_points_at_a_field_the_api_accepts(self) -> None:
        """表里每个别名指向的字段都必须是 gddlapi 认的排序字段。

        gddlapi.getsubmissions 会把不认识的 sort 直接丢掉（只 warning），
        所以别名表写错了不会报错，只是排序悄悄失效 —— 必须在这里拦住。
        """
        assert set(SORT_ALIASES.values()) <= SUBMISSION_SORTS

    def test_every_field_has_a_chinese_alias(self) -> None:
        """这张表就是给用户看的 UI，每个字段的中文别名都不能漏"""
        with_chinese = {
            field for alias, field in SORT_ALIASES.items() if not alias.isascii()
        }

        assert with_chinese == set(SORT_ALIASES.values())

    def test_username_sort_is_deliberately_not_exposed(self) -> None:
        """注释说 API 的 username 排序实测无效，所以别名表里不该有它"""
        assert "username" in SUBMISSION_SORTS
        assert "username" not in SORT_ALIASES.values()

    def test_alias_table_has_no_uppercase_keys(self) -> None:
        """parse_args 是拿 lower() 之后的词去查表的，表里有大写就永远命不中"""
        assert all(key == key.lower() for key in SORT_ALIASES)


class TestRatingsParseArgs:
    """*gdratings <关卡> [-s <排序>] [-asc] [-v] 的解析。

    「关键词怎么拼、没关键词怎么报错」这部分和 fullsearch 一模一样，
    在 TestParseArgsSharedShape 里一起测了，这里只放 ratings 自己的开关。
    """

    def test_plain_target(self) -> None:
        query = ratings.parse_args("bloodbath")

        assert query.target == "bloodbath"
        assert query.sort is None
        assert query.sort_direction is None
        assert query.victors_only is False

    def test_desc_flag(self) -> None:
        assert ratings.parse_args("bloodbath -desc").sort_direction == "desc"

    def test_asc_and_desc_conflict(self) -> None:
        """两个方向开关是互斥的：同时写就报错，不猜用户想要哪个"""
        for text in ("bloodbath -asc -desc", "bloodbath -desc -asc"):
            with pytest.raises(ratings.ArgError):
                ratings.parse_args(text)

    def test_sort_flag_alone_without_target_raises(self) -> None:
        """`-s tier` 把 tier 吃掉当排序字段了，剩下的关键词是空的"""
        with pytest.raises(ratings.ArgError):
            ratings.parse_args("-s tier")

    def test_every_alias_parses(self) -> None:
        """-s 后面接表里任意一个别名都能解析出对应字段（表加了别名自动跟着测）"""
        for alias, api_field in SORT_ALIASES.items():
            assert ratings.parse_args(f"bloodbath -s {alias}").sort == api_field

    def test_flags_are_case_insensitive(self) -> None:
        """开关和排序字段都是 lower() 之后比对的"""
        query = ratings.parse_args("bloodbath -S TIER -ASC -V")

        assert query.sort == "rating"
        assert query.sort_direction == "asc"
        assert query.victors_only is True
        assert ratings.parse_args("bloodbath -DESC").sort_direction == "desc"

    def test_unknown_sort_raises_and_echoes_what_the_user_wrote(self) -> None:
        with pytest.raises(ratings.ArgError) as exc:
            ratings.parse_args("bloodbath -s StArS")

        # 原样回显用户写的那个词（不是 lower 之后的），方便他自己看出打错了
        assert "StArS" in str(exc.value)

    def test_sort_flag_missing_value_raises(self) -> None:
        """-s 在末尾没值就报错，不能把 -s 自己当成排序字段"""
        with pytest.raises(ratings.ArgError):
            ratings.parse_args("bloodbath -s")

    def test_victors_long_and_short_flag(self) -> None:
        assert ratings.parse_args("bloodbath -v").victors_only is True
        assert ratings.parse_args("bloodbath -victors").victors_only is True

    def test_flags_in_any_order(self) -> None:
        """开关放哪都一样，关键词只取剩下的词"""
        a = ratings.parse_args("-v -s tier -asc bloodbath")
        b = ratings.parse_args("bloodbath -asc -s tier -v")

        assert a == b
        assert a.target == "bloodbath"
        assert a.sort == "rating"
        assert a.sort_direction == "asc"
        assert a.victors_only is True

    def test_repeated_flags_raise(self) -> None:
        """每个开关只能写一次：重复了直接报错，不猜用户想要哪个"""
        for text in ("bloodbath -s tier -s enj", "bloodbath -asc -asc", "bloodbath -v -victors"):
            with pytest.raises(ratings.ArgError):
                ratings.parse_args(text)

    def test_numeric_id_target_is_kept_as_text(self) -> None:
        """parse_args 不负责解析 id，原样留给 resolve_level"""
        assert ratings.parse_args("10565740").target == "10565740"


class TestRatingsQueryApiKwargs:
    """RatingsQuery.as_api_kwargs()"""

    def test_sort_and_direction_are_independent(self) -> None:
        """sort 和 sort_direction 各管各的：给了哪个才发哪个。

        以前是「只要给了 sort 就一定补一个方向（不写 -asc 就是 desc）」，
        现在方向默认交给接口，只有用户显式写了 -asc / -desc 才出现在请求里。
        """
        assert ratings.RatingsQuery(target="x", sort_direction=None).as_api_kwargs() == {}
        assert ratings.RatingsQuery(
            target="x", sort_direction=None, sort="rating"
        ).as_api_kwargs() == {"sort": "rating"}
        assert ratings.RatingsQuery(
            target="x", sort_direction="asc", sort="rating"
        ).as_api_kwargs() == {"sort": "rating", "sort_direction": "asc"}
        assert ratings.RatingsQuery(
            target="x", sort_direction="desc", sort="rating"
        ).as_api_kwargs() == {"sort": "rating", "sort_direction": "desc"}

    def test_direction_without_sort_is_still_sent(self) -> None:
        """只给 -desc 不给 -s 也照发 —— 方向可以单独覆盖接口的默认排序"""
        assert ratings.RatingsQuery(
            target="x", sort_direction="desc"
        ).as_api_kwargs() == {"sort_direction": "desc"}

    def test_victors_only_maps_to_progress_filter(self) -> None:
        assert ratings.RatingsQuery(
            target="x", sort_direction=None, victors_only=True
        ).as_api_kwargs() == {"progress_filter": "victors"}
        # 三个开关一起给的时候互不干扰
        assert ratings.RatingsQuery(
            target="x", sort_direction="asc", sort="enjoyment", victors_only=True
        ).as_api_kwargs() == {
            "sort": "enjoyment",
            "sort_direction": "asc",
            "progress_filter": "victors",
        }

    def test_emitted_values_are_accepted_by_gddlapi(self) -> None:
        """产出的方向 / 过滤值必须落在 gddlapi 的白名单里，否则会被静默丢掉"""
        assert {"asc", "desc"} <= SORT_DIRECTIONS
        assert "victors" in PROGRESS_FILTERS

    def test_kwarg_names_match_getsubmissions_signature(self) -> None:
        """键名写错了不会报错（**kwargs 都能收），只能靠这条守住"""
        from xiaozu_bot.plugins.gdlevelsearch.api.gddlapi import Gddl

        params = set(inspect.signature(Gddl.getsubmissions).parameters)
        emitted = ratings.RatingsQuery(
            target="x", sort_direction="asc", sort="rating", victors_only=True
        ).as_api_kwargs()

        assert set(emitted) <= params


class TestRatingsQueryDescribe:
    """RatingsQuery.describe()。

    摘要怎么措辞随便改，这里只守「什么时候有摘要、不同条件的摘要区分得开」。
    """

    def test_nothing_to_describe_is_empty(self) -> None:
        assert ratings.RatingsQuery(target="x", sort_direction=None).describe() == ""

    def test_each_condition_gets_its_own_summary(self) -> None:
        """不同排序字段 / 只看通关 的摘要必须互不相同"""
        rating = ratings.RatingsQuery(
            target="x", sort_direction=None, sort="rating"
        ).describe()
        enj = ratings.RatingsQuery(
            target="x", sort_direction=None, sort="enjoyment"
        ).describe()
        victors = ratings.RatingsQuery(
            target="x", sort_direction=None, victors_only=True
        ).describe()

        assert len({rating, enj, victors}) == 3
        assert all([rating, enj, victors])

    def test_direction_appears_only_when_specified(self) -> None:
        """方向写进摘要的条件是用户显式给了 -asc / -desc。

        接口自己的默认方向没法确认，所以不写方向时摘要里也不该冒出「正序/倒序」；
        写了才追加一段，正序和倒序的摘要要区分得开。
        """
        base = ratings.RatingsQuery(
            target="x", sort_direction=None, sort="rating"
        ).describe()
        asc = ratings.RatingsQuery(
            target="x", sort_direction="asc", sort="rating"
        ).describe()
        desc = ratings.RatingsQuery(
            target="x", sort_direction="desc", sort="rating"
        ).describe()

        assert len({base, asc, desc}) == 3
        assert base in asc and base in desc  # 只是多追加一段，不重写原摘要
        # 光给方向不给 -s 也有一句摘要（跟 as_api_kwargs 一致）
        assert ratings.RatingsQuery(target="x", sort_direction="asc").describe() != ""

    def test_multiple_conditions_are_all_carried(self) -> None:
        """几个条件一起给的时候，每一段都得在摘要里"""
        both = ratings.RatingsQuery(
            target="x", sort_direction="asc", sort="enjoyment", victors_only=True
        ).describe()

        assert (
            ratings.RatingsQuery(
                target="x", sort_direction="asc", sort="enjoyment"
            ).describe()
            in both
        )
        assert (
            ratings.RatingsQuery(
                target="x", sort_direction=None, victors_only=True
            ).describe()
            in both
        )

    def test_describe_uses_api_field_name_not_alias(self) -> None:
        """用户写 -s tier，describe 里显示的是 API 字段名 rating"""
        summary = ratings.parse_args("bloodbath -s tier").describe()

        assert "rating" in summary
        assert "tier" not in summary


class TestResolveLevel:
    """resolve_level()：关卡名或 id -> level_id"""

    def test_pure_digits_longer_than_min_go_to_id_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl(by_id=_gddl_detail(10565740, "Bloodbath"))
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, name, err = ratings.resolve_level("10565740")

        assert (level_id, name, err) == (10565740, "Bloodbath", "")
        assert fake.id_queries == [10565740]
        assert fake.id_with_tags == [False]
        # 名字那边也要查一次：纯数字可能同时是另一个关卡的名字，不查就
        # 没法发现"用户想查的其实是那个叫 10565740 的关卡"。
        assert fake.name_queries == ["10565740"]

    def test_explicit_id_prefix_also_disables_tags_fetch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl(by_id=_gddl_detail(10565740, "Bloodbath"))
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, name, err = ratings.resolve_level("id:10565740")

        assert (level_id, name, err) == (10565740, "Bloodbath", "")
        assert fake.id_with_tags == [False]

    def test_id_lookup_failure_still_returns_the_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GDDL 查不到这个 id 也照样用它去拉评分，只是没关卡名"""
        monkeypatch.setattr(ratings, "Gddl", FakeGddl(by_id=None))

        assert ratings.resolve_level("10565740") == (10565740, None, "")

    def test_exactly_min_id_len_digits_is_treated_as_an_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """判定是 `len >= MIN_ID_LEN`，所以 4 位纯数字也按 id 查。

        GD 上存在 1000-9999 的合法 id，写成 `>` 会把这些关卡当名字去搜。
        """
        assert ratings.MIN_ID_LEN == 4
        fake = FakeGddl(by_id=_gddl_detail(1234, "Old Level"))
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, name, err = ratings.resolve_level("1234")

        assert (level_id, name, err) == (1234, "Old Level", "")
        assert fake.id_queries == [1234]
        assert fake.name_queries == ["1234"]

    def test_short_digits_with_no_such_id_fall_back_to_the_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """短数字先按 id 查，查不到再按名字查 —— 两边都不能丢。"""
        fake = FakeGddl(by_name=[])
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, _name, err = ratings.resolve_level("123")

        assert level_id is None
        assert fake.id_queries == [123]
        # 先查名字判断歧义，没命中之后再按名字搜一遍（这里就是同一次查询）
        assert fake.name_queries == ["123"]
        # 走的是「按名字搜、搜不到」这一支，提示里要把用户输的东西回显出来
        assert "123" in err

    def test_short_digits_resolve_as_an_id_when_it_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GD 上 1-3 位的 id 也是真关卡，不能一律当名字搜。

        命令帮助写的是「名或 id」，用户输 id 却拿去搜名字，结果是查不到
        （或者撞上一个名字正好是这串数字的关卡）。
        """
        fake = FakeGddl(by_id=_gddl_detail(7, "First Levels"))
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, name, err = ratings.resolve_level("7")

        assert (level_id, name, err) == (7, "First Levels", "")
        assert fake.name_queries == ["7"]

    def test_number_that_is_both_an_id_and_another_level_name_asks_which(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """数字两边都命中且指向不同关卡时不能替用户选。

        以前只看 ID：ID 存在就直接用，于是想查那个名字叫 "1000" 的关卡时
        拿到的是 ID=1000 的另一关，界面没有任何提示。
        """
        fake = FakeGddl(
            by_id=_gddl_detail(1000, "Not The One"),
            by_name=[_gddl_level(555, "1000")],
        )
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, name, err = ratings.resolve_level("1000")

        assert level_id is None and name is None
        assert "id:1000" in err, "要告诉用户怎么强制按 ID 查"
        assert "555" in err and "Not The One" in err, "候选要列全"

    def test_id_prefix_forces_the_id_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`id:1000` 明确按 ID 查，绕过同名的另一关。"""
        fake = FakeGddl(
            by_id=_gddl_detail(1000, "Not The One"),
            by_name=[_gddl_level(555, "1000")],
        )
        monkeypatch.setattr(ratings, "Gddl", fake)

        assert ratings.resolve_level("id:1000") == (1000, "Not The One", "")
        assert fake.name_queries == []

    def test_id_prefix_requires_a_positive_integer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl()
        monkeypatch.setattr(ratings, "Gddl", fake)

        for bad in ("id:", "id:abc", "id:0", "id:-5"):
            level_id, _name, err = ratings.resolve_level(bad)
            assert level_id is None
            assert "正整数" in err

    @pytest.mark.parametrize("bad", ["id:²", "id:" + "9" * 4301])
    def test_id_prefix_digits_int_cannot_parse_are_a_usage_error(
        self, bad: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """isdigit() 为真不等于 int() 收：一个抛 ValueError，一个超位数上限。"""
        fake = FakeGddl()
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, _name, err = ratings.resolve_level(bad)

        assert level_id is None
        assert "正整数" in err
        assert fake.id_queries == []

    def test_isdigit_character_that_int_rejects_falls_back_to_the_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """不能因为 int("²") 抛异常就把整条命令打成「查询出错」。"""
        fake = FakeGddl(by_name=[])
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, _name, err = ratings.resolve_level("²")

        assert level_id is None
        assert "²" in err  # 走的是「按名字没找到」，不是异常

    def test_numeric_level_name_still_resolves_when_the_id_is_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """叫 "1000" 的关卡：没有同号 id 时仍然能按名字找到。"""
        fake = FakeGddl(by_id=None, by_name=[_gddl_level(555, "1000")])
        monkeypatch.setattr(ratings, "Gddl", fake)

        assert ratings.resolve_level("1000")[0] == 555

    def test_digits_mixed_with_letters_go_to_name_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl(by_name=[_gddl_level(1, "level 42")])
        monkeypatch.setattr(ratings, "Gddl", fake)

        assert ratings.resolve_level("level 42")[0] == 1
        assert fake.id_queries == []

    def test_single_name_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            ratings, "Gddl", FakeGddl(by_name=[_gddl_level(123, "Cataclysm")])
        )

        assert ratings.resolve_level("cataclysm") == (123, "Cataclysm", "")

    def test_no_match_returns_no_level(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ratings, "Gddl", FakeGddl(by_name=[]))

        level_id, name, err = ratings.resolve_level("不存在的关")

        assert (level_id, name) == (None, None)
        assert "不存在的关" in err  # 搜不到时要回显用户输的关卡名

    def test_name_lookup_failure_returns_retryable_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl(by_name=[])
        monkeypatch.setattr(fake, "getlevelsbyname", lambda _name: None)
        monkeypatch.setattr(ratings, "Gddl", fake)

        level_id, name, err = ratings.resolve_level("Bloodbath")

        assert (level_id, name) == (None, None)
        assert "没响应" in err

    def test_exact_name_match_wins_over_fuzzy_ones(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """搜索接口是模糊匹配，名字完全相同的那条要优先，不该弹歧义列表"""
        monkeypatch.setattr(
            ratings,
            "Gddl",
            FakeGddl(
                by_name=[
                    _gddl_level(1, "Bloodbath II"),
                    _gddl_level(2, "BloodBath"),
                    _gddl_level(3, "Bloodbath Remake"),
                ]
            ),
        )

        # 大小写和首尾空格都会被 normalize 掉
        assert ratings.resolve_level(" bloodbath ") == (2, "BloodBath", "")

    def test_multiple_matches_lists_candidates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ratings,
            "Gddl",
            FakeGddl(
                by_name=[
                    _gddl_level(731, "Sonic Wave", rating=19.456),
                    _gddl_level(842, "Sonic Wave Rebirth"),
                ]
            ),
        )

        level_id, name, err = ratings.resolve_level("sonic")

        assert (level_id, name) == (None, None)
        # 认不出是哪一关的时候要把候选一条一行列出来，让用户拿 id 再查一次
        lines = err.splitlines()
        assert len(lines) == 1 + 2  # 一行说明 + 两个候选
        assert "Sonic Wave" in lines[1]
        assert "731" in lines[1]
        assert "19.46" in lines[1]  # Rating 保留两位小数
        assert "Sonic Wave Rebirth" in lines[2]
        assert "842" in lines[2]

    def test_candidate_list_is_capped_at_ten(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ratings,
            "Gddl",
            FakeGddl(by_name=[_gddl_level(i, f"Level {i}") for i in range(1, 14)]),
        )

        _, _, err = ratings.resolve_level("level")
        lines = err.splitlines()

        # 一行说明 + 10 个候选 + 一行「剩下的」
        assert len(lines) == 1 + 10 + 1
        assert "Level 1" in lines[1]
        assert "Level 10" in lines[10]
        assert "Level 11" not in err  # 第 11 个开始就不列了
        assert "3" in lines[-1]       # 溢出行要说清楚还剩几个

    def test_exactly_ten_candidates_has_no_overflow_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ratings,
            "Gddl",
            FakeGddl(by_name=[_gddl_level(i, f"Level {i}") for i in range(1, 11)]),
        )

        _, _, err = ratings.resolve_level("level")

        # 正好 10 个就没有溢出那一行：说明 + 10 个候选
        assert len(err.splitlines()) == 1 + 10

    def test_zero_rating_shows_no_tier_suffix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rating 是 0 / None 都不显示 tier（判的是真值不是 is None）"""
        monkeypatch.setattr(
            ratings,
            "Gddl",
            FakeGddl(
                by_name=[
                    _gddl_level(1, "A one", rating=0),
                    _gddl_level(2, "A two", rating=None),
                ]
            ),
        )

        _, _, err = ratings.resolve_level("a")

        assert "A one" in err
        assert "A two" in err
        # 两条 id 里都没有 0：rating 那个 0 要是漏判成真值，err 里就会冒出个 0 来
        assert "0" not in err

    def test_none_entries_from_the_api_are_filtered_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """列表里混进 None 不该炸，会被 pool 过滤掉"""
        monkeypatch.setattr(
            ratings, "Gddl", FakeGddl(by_name=[None, _gddl_level(7, "Deadlocked")])
        )

        assert ratings.resolve_level("dead") == (7, "Deadlocked", "")


class TestFormatSubmissionLine:
    """format_submission_line()。

    一行里该有的东西：tier、enjoyment、谁提交的。排版怎么写不管。
    """

    def test_line_carries_the_values_and_who_submitted(self) -> None:
        fmt = ratings.format_submission_line

        line = fmt(Submission(_sub(21, 8.5, name="Riot", user_id=99)))
        assert "21" in line
        assert "8.5" in line
        assert "Riot" in line

        # 双人提交两个名字都要出现
        both = fmt(Submission(_sub(30, 9, name="A", user_id=1, second="B")))
        assert "A" in both
        assert "B" in both

    def test_zero_is_not_confused_with_missing(self) -> None:
        """判的是 `is not None`，所以 0 分要老老实实显示成 0，不能当成没填"""
        fmt = ratings.format_submission_line

        zero = fmt(Submission(_sub(0, 0, name="Riot", user_id=99)))
        missing = fmt(Submission(_sub(None, None, name="Riot", user_id=99)))

        assert zero != missing
        assert "0" in zero

    def test_user_name_falls_back_to_user_id(self) -> None:
        """用的是 `or`，None 和空字符串一样兜底到用户 id"""
        fmt = ratings.format_submission_line

        assert "4242" in fmt(Submission(_sub(10, 5, user_id=4242)))
        assert "4242" in fmt(Submission(_sub(10, 5, name="", user_id=4242)))


class TestRatingsSessionFetch:
    """RatingsSession.fetch()：缓存、总数、失败"""

    def _session(self, fake: FakeGddl, **query_kw: Any) -> ratings.RatingsSession:
        query_kw.setdefault("sort_direction", None)
        return ratings.RatingsSession(
            query=ratings.RatingsQuery(target="bloodbath", **query_kw),
            level_id=10565740,
            level_name="Bloodbath",
        )

    def test_fetch_records_total_and_pages(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeGddl({0: _sub_page([_sub(1, 1, name="a")], total=12)})
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake)

        subs = session.fetch(0)

        assert subs is not None
        assert len(subs) == 1
        assert session.total == 12
        assert session.total_pages == 2  # 12 条 / 每页 10 条，向上取整

    def test_fetch_passes_paging_and_query_kwargs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl({0: _sub_page([], total=0)})
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(
            fake, sort="rating", sort_direction="asc", victors_only=True
        )

        session.fetch(0)

        assert fake.calls == [
            {
                "level_id": 10565740,
                "page": 0,
                "limit": GDDL_SUBMISSION_LIMIT,
                "sort": "rating",
                "sort_direction": "asc",
                "progress_filter": "victors",
            }
        ]

    def test_second_fetch_of_same_page_uses_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl({0: _sub_page([_sub(1, 1, name="a")], total=1)})
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake)

        first = session.fetch(0)
        second = session.fetch(0)

        assert first is second
        assert len(fake.calls) == 1

    def test_failed_request_returns_none_and_caches_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """接口挂了返回 None，不能把 None 塞进缓存"""
        fake = FakeGddl({})  # 任何页都返回 None
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake)

        assert session.fetch(0) is None
        assert session.pages == {}
        assert session.total == 0
        assert session.total_pages == 1

        session.fetch(0)
        assert len(fake.calls) == 2  # 失败没缓存，会重新请求


class TestRatingsSessionPaging:
    """go_next / go_prev"""

    def _session(
        self, fake: FakeGddl, *, page: int = 0, total_pages: int = 1
    ) -> ratings.RatingsSession:
        session = ratings.RatingsSession(
            query=ratings.RatingsQuery(target="bloodbath", sort_direction=None),
            level_id=10565740,
            level_name="Bloodbath",
            page=page,
        )
        session.total_pages = total_pages
        session.pages = {page: [Submission(_sub(1, 1, name="a"))]}
        return session

    def test_next_moves_forward(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeGddl({1: _sub_page([_sub(2, 2, name="b")], total=12)})
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake, total_pages=2)

        ok, msg = session.go_next()

        assert (ok, msg) == (True, "")
        assert session.page == 1
        assert fake.calls[-1]["page"] == 1

    def test_next_past_last_page_is_refused_without_a_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl({})
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake, page=1, total_pages=2)

        ok, msg = session.go_next()

        assert (ok, bool(msg)) == (False, True)  # 翻不动，而且说明了原因
        assert session.page == 1
        assert fake.calls == []  # 越界判断在请求之前

    def test_single_page_session_cannot_go_next(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl({})
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake, total_pages=1)

        ok, msg = session.go_next()

        assert (ok, bool(msg)) == (False, True)
        assert fake.calls == []

    def test_next_with_failed_request_keeps_the_page(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl({})  # 第 1 页请求失败
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake, total_pages=2)

        ok, msg = session.go_next()

        assert (ok, bool(msg)) == (False, True)
        assert session.page == 0
        # 和「越界不请求」那条区分开：这里是真发了请求才失败的
        assert len(fake.calls) == 1

    def test_prev_before_first_page_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl({})
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake, total_pages=3)

        ok, msg = session.go_prev()

        assert (ok, bool(msg)) == (False, True)
        assert session.page == 0

    def test_prev_uses_cache_and_never_requests(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl({})
        monkeypatch.setattr(ratings, "Gddl", fake)
        session = self._session(fake, page=1, total_pages=2)

        ok, msg = session.go_prev()

        assert (ok, msg) == (True, "")
        assert session.page == 0
        assert fake.calls == []

    def test_current_is_empty_for_a_page_that_was_never_fetched(self) -> None:
        session = ratings.RatingsSession(
            query=ratings.RatingsQuery(target="x", sort_direction=None), level_id=1, page=5
        )

        assert session.current == []


class TestRatingsRender:
    """RatingsSession.render()"""

    def _session(self, **kw: Any) -> ratings.RatingsSession:
        defaults: dict[str, Any] = {
            "query": ratings.RatingsQuery(target="bloodbath", sort_direction=None),
            "level_id": 10565740,
            "level_name": "Bloodbath",
        }
        defaults.update(kw)
        return ratings.RatingsSession(**defaults)

    def _filled(self, *, page: int = 0, total: int, total_pages: int, **kw: Any):
        session = self._session(page=page, **kw)
        session.total = total
        session.total_pages = total_pages
        session.pages = {page: [Submission(_sub(1, 1, name="a"))]}
        return session

    def test_first_page_of_two(self) -> None:
        session = self._session()
        session.total = 12
        session.total_pages = 2
        session.pages = {
            0: [
                Submission(_sub(21, 8, name="Riot")),
                Submission(_sub(None, 3, user_id=42)),
            ]
        }

        lines = session.render().splitlines()

        # 标题行只断言会随行为变的：关卡名、总条数。怎么排版随便改
        assert "Bloodbath" in lines[0]
        assert str(session.total) in lines[0]
        # 中间是每条提交一行，顺序和 pages 里一致
        assert len(lines) == 1 + 2 + 1  # 标题 + 两条提交 + 提示行
        assert lines[1] == ratings.format_submission_line(session.current[0])
        assert lines[2] == ratings.format_submission_line(session.current[1])

    def test_hints_depend_on_where_the_page_is(self) -> None:
        """翻页提示只在真能翻的方向上出现 —— 四个位置的提示互不相同"""
        first = self._filled(total=25, total_pages=3).render().splitlines()[-1]
        middle = self._filled(page=1, total=25, total_pages=3).render().splitlines()[-1]
        last = self._filled(page=2, total=25, total_pages=3).render().splitlines()[-1]
        only = self._filled(total=1, total_pages=1).render().splitlines()[-1]

        assert len({first, middle, last, only}) == 4

    def test_query_description_is_appended_to_the_header(self) -> None:
        session = self._filled(
            total=2,
            total_pages=1,
            query=ratings.RatingsQuery(
                target="bloodbath",
                sort_direction="asc",
                sort="rating",
                victors_only=True,
            ),
        )

        head = session.render().splitlines()[0]

        # 只断言 describe() 的内容被带进了标题行，标题怎么排版不管
        assert session.query.describe() in head

    def test_empty_page_is_a_single_line_message(self) -> None:
        """一条提交都没有时不列表格、不给翻页提示，只发一句话"""
        text = self._session().render()

        assert len(text.splitlines()) == 1
        assert "Bloodbath" in text

    def test_title_falls_back_to_level_id(self) -> None:
        session = self._filled(total=1, total_pages=1, level_name=None)

        assert "10565740" in session.render().splitlines()[0]


class TestRatingsStartSession:
    """start_session()：解析 -> 定位关卡 -> 取第一页"""

    def test_arg_error_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ArgError 不在这里接，调用方（matcher）自己接"""
        monkeypatch.setattr(ratings, "Gddl", FakeGddl({}))

        with pytest.raises(ratings.ArgError):
            ratings.start_session("")

    def test_level_not_found_returns_the_resolver_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ratings, "Gddl", FakeGddl(by_name=[]))

        session, err = ratings.start_session("不存在的关")

        assert session is None
        # 定位失败时把 resolve_level 的原话透传出去
        assert err == ratings.resolve_level("不存在的关")[2]
        assert "不存在的关" in err

    def test_request_failure_and_no_submissions_are_different_branches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """关卡找得到、但拉评分的请求挂了 —— 和「没人提交」是两条不同的提示"""
        level = [_gddl_level(1, "Cataclysm")]

        monkeypatch.setattr(ratings, "Gddl", FakeGddl({}, by_name=level))
        failed_session, failed_err = ratings.start_session("cataclysm")

        monkeypatch.setattr(
            ratings, "Gddl", FakeGddl({0: _sub_page([], total=0)}, by_name=level)
        )
        empty_session, empty_err = ratings.start_session("cataclysm")

        assert (failed_session, empty_session) == (None, None)
        assert failed_err and empty_err
        assert failed_err != empty_err   # 请求挂了 ≠ 没人提交
        assert "Cataclysm" in empty_err  # 没人提交时要说清是哪一关

    def test_success_returns_a_primed_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGddl(
            {0: _sub_page([_sub(21, 8, name="Riot")], total=12)},
            by_name=[_gddl_level(10565740, "Bloodbath")],
        )
        monkeypatch.setattr(ratings, "Gddl", fake)

        session, err = ratings.start_session("bloodbath -s tier -asc -v")

        assert err == ""
        assert session is not None
        assert session.level_id == 10565740
        assert session.level_name == "Bloodbath"
        assert session.page == 0
        assert session.total == 12
        assert session.total_pages == 2
        assert list(session.pages) == [0]  # 第一页已经在缓存里了
        assert session.query.as_api_kwargs() == {
            "sort": "rating",
            "sort_direction": "asc",
            "progress_filter": "victors",
        }


class TestRatingsAgainstStubbedHttp:
    """走真的 gddlapi + requests（被 stub_requests 拦住），确认参数名没写错"""

    def test_api_kwargs_reach_the_wire_as_query_params(self, stub_requests) -> None:
        url = "https://gdladder.com/api/levels/10565740/submissions"
        stub_requests.get(
            url,
            json_data={
                "total": 12,
                "limit": 10,
                "page": 0,
                "data": [
                    {"ID": 1, "Rating": 21, "Enjoyment": 8, "User": {"Name": "Riot"}}
                ],
            },
        )
        session = ratings.RatingsSession(
            query=ratings.RatingsQuery(
                target="bloodbath",
                sort_direction="asc",
                sort="rating",
                victors_only=True,
            ),
            level_id=10565740,
            level_name="Bloodbath",
        )

        subs = session.fetch(0)

        assert subs is not None
        assert stub_requests.urls == [url]
        assert stub_requests.calls[0]["params"] == {
            "page": 0,
            "limit": 10,
            "sort": "rating",
            "sortDirection": "asc",
            "progressFilter": "victors",
        }
        # 响应也要被吃进会话里：总条数原样收下，总页数由每页条数推出来
        assert len(subs) == 1
        assert session.total == 12
        assert session.total_pages == _pages_for(12, GDDL_SUBMISSION_LIMIT)

    def test_http_error_becomes_a_failed_fetch(self, stub_requests) -> None:
        """接口 500 时 gddlapi 返回 None，会话保持原样"""
        stub_requests.get(
            "https://gdladder.com/api/levels/1/submissions", status_code=500, text="boom"
        )
        session = ratings.RatingsSession(
            query=ratings.RatingsQuery(target="1", sort_direction=None), level_id=1
        )

        assert session.fetch(0) is None
        assert session.pages == {}

    def test_name_timeout_is_not_reported_as_an_empty_match(
        self, stub_requests, monkeypatch
    ) -> None:
        """A timed-out remote lookup must remain distinguishable from [] ."""
        stub_requests.get("https://gdladder.com/api/levels", requests.Timeout("timeout"))
        monkeypatch.setattr(gddlapi.gddl_store, "get_by_name", lambda _name: [])

        assert Gddl.getlevelsbyname("Bloodbath") is None

    def test_name_empty_response_is_a_successful_empty_match(
        self, stub_requests, monkeypatch
    ) -> None:
        stub_requests.get(
            "https://gdladder.com/api/levels",
            json_data={"data": []},
        )
        monkeypatch.setattr(gddlapi.gddl_store, "get_by_name", lambda _name: [])

        assert Gddl.getlevelsbyname("Nope") == []


# ===========================================================================
# fullsearch.py
# ===========================================================================


class TestFullSearchParseArgs:
    """*gdfullsearch <关键词> [-a] [-d [难度]] [-u <难度>] 的解析。

    「关键词怎么拼、没关键词怎么报错」这部分和 ratings 一模一样，
    在 TestParseArgsSharedShape 里一起测了，这里只放 fullsearch 自己的开关。
    """

    def test_defaults_are_rated_only(self) -> None:
        query = fullsearch.parse_args("bloodbath")

        assert query.query == "bloodbath"
        assert query.rated_only is True
        assert query.diff is None
        assert query.demon_filter is None

    def test_all_flag_drops_rated_only(self) -> None:
        assert fullsearch.parse_args("bloodbath -a").rated_only is False

    def test_flags_are_case_insensitive(self) -> None:
        query = fullsearch.parse_args("bloodbath -A -D EXTREME")

        assert query.rated_only is False
        assert query.demon_filter == 5

    def test_any_difficulty_word_sets_diff_only(self) -> None:
        """`-d any`：只要 demon，不限难度（-d 必须带值，所以这是唯一写法）"""
        query = fullsearch.parse_args("bloodbath -d any")

        assert query.diff == fullsearch.DIFF_DEMON
        assert query.demon_filter is None

    def test_bare_demon_flag_raises(self) -> None:
        """-d 后面没有值就报错，不再有「只写 -d」这种形式"""
        with pytest.raises(fullsearch.ArgError):
            fullsearch.parse_args("bloodbath -d")

    def test_every_demon_alias_is_consumed(self) -> None:
        """-d 后面接表里任意一个别名都会被吃掉（表加了别名自动跟着测）"""
        for alias, value in fullsearch.DEMON_DIFFICULTIES.items():
            query = fullsearch.parse_args(f"bloodbath -d {alias}")

            assert query.demon_filter == value
            assert query.diff == fullsearch.DIFF_DEMON
            assert query.query == "bloodbath"

    def test_demon_flag_always_takes_the_next_word(self) -> None:
        """-d 后面那个词一定是难度：不是合法难度就报错，不会被留给关键词"""
        with pytest.raises(fullsearch.ArgError):
            fullsearch.parse_args("-d bloodbath")

    def test_demon_scale_six_is_not_a_valid_filter(self) -> None:
        """响应字段 43 里 6=extreme，但 demonFilter 只到 5，所以 -d 6 直接报错"""
        with pytest.raises(fullsearch.ArgError) as exc:
            fullsearch.parse_args("nine circles -d 6")

        assert "6" in str(exc.value)

    def test_keyword_before_flag_survives(self) -> None:
        """关键词写前面、-d 写最后：难度用 any 表示不限"""
        query = fullsearch.parse_args("extreme demon -d any")

        assert query.query == "extreme demon"
        assert query.demon_filter is None
        assert query.diff == fullsearch.DIFF_DEMON

    def test_difficulty_right_after_the_flag_is_eaten(self) -> None:
        """反过来写就会被吃掉一个词"""
        query = fullsearch.parse_args("-d extreme demon")

        assert query.query == "demon"
        assert query.demon_filter == 5

    def test_demon_flag_eating_the_only_keyword_raises(self) -> None:
        """`-d easy` 里的 easy 被当难度吃掉了，一个关键词都不剩"""
        with pytest.raises(fullsearch.ArgError):
            fullsearch.parse_args("-d easy")

    def test_every_nondemon_alias_parses(self) -> None:
        for alias, value in fullsearch.NONDEMON_DIFFICULTIES.items():
            query = fullsearch.parse_args(f"bloodbath -u {alias}")

            assert query.diff == value
            assert query.demon_filter is None

    def test_nondemon_flag_without_value_raises(self) -> None:
        """-u 后面什么都没有就报错，报错里要带上用法"""
        with pytest.raises(fullsearch.ArgError) as exc:
            fullsearch.parse_args("bloodbath -u")

        assert fullsearch.USAGE in str(exc.value)

    def test_unknown_nondemon_difficulty_raises(self) -> None:
        """demon 不是合法的「非 demon 难度」，-u 不认它"""
        with pytest.raises(fullsearch.ArgError):
            fullsearch.parse_args("bloodbath -u demon")

    def test_nondemon_flag_always_eats_the_next_token(self) -> None:
        """-u 后面那个词一定会被当成难度（不合法就直接报错）"""
        with pytest.raises(fullsearch.ArgError):
            fullsearch.parse_args("-u bloodbath")

    def test_demon_and_nondemon_together_raise(self) -> None:
        """两个开关谁先谁后都要拦住（难度本身都是合法的，只可能是冲突炸的）"""
        for text in ("bloodbath -d any -u 3", "bloodbath -u 3 -d any", "bloodbath -d 5 -u 3"):
            with pytest.raises(fullsearch.ArgError):
                fullsearch.parse_args(text)

    @pytest.mark.parametrize(
        "text",
        [
            "x -d 1 -d 5",
            "x -u 1 -u 5",
            "x -a -a",
        ],
    )
    def test_repeated_flags_raise(self, text: str) -> None:
        """每个开关只能写一次：重复了直接报错，不猜用户想要哪个"""
        with pytest.raises(fullsearch.ArgError):
            fullsearch.parse_args(text)


class TestFullSearchQueryApiKwargs:
    """FullSearchQuery.as_api_kwargs()"""

    def test_star_is_sent_only_for_rated_only(self) -> None:
        """注释：-a 的时候是「不传 star」而不是「传 star=0」"""
        assert fullsearch.FullSearchQuery(query="x").as_api_kwargs() == {"star": True}
        assert (
            fullsearch.FullSearchQuery(query="x", rated_only=False).as_api_kwargs() == {}
        )

    def test_diff_and_demon_filter_pass_through(self) -> None:
        assert fullsearch.FullSearchQuery(
            query="x", diff=fullsearch.DIFF_DEMON, demon_filter=5
        ).as_api_kwargs() == {"star": True, "diff": -2, "demon_filter": 5}
        # 非 demon 只有 diff，没有 demon_filter
        assert fullsearch.FullSearchQuery(
            query="x", rated_only=False, diff=-3
        ).as_api_kwargs() == {"diff": -3}

    def test_kwarg_names_match_the_gdapi_signature(self) -> None:
        """search_levels_page 是 **kwargs 收的，键名写错了不会报错，只能这么守"""
        params = set(inspect.signature(gdapi._search_levels).parameters)
        emitted = fullsearch.FullSearchQuery(
            query="x", diff=-2, demon_filter=5
        ).as_api_kwargs()

        assert set(emitted) <= params


class TestFullSearchDescribe:
    """FullSearchQuery.describe()。

    摘要是给用户看的一句话，措辞随便改；这里只守「每种筛选都说得出话、
    而且互相区分得开」—— 从命令行原文一路走到摘要，describe() 的分支全覆盖到了。
    """

    def test_every_filter_combo_gets_its_own_summary(self) -> None:
        texts = [
            "bloodbath",         # 默认只搜 rated
            "bloodbath -a",      # 全部关卡
            "bloodbath -d any",  # 只说 demon，没具体难度
            "bloodbath -d 2",    # 有 demon_filter 就走它那一支
            "bloodbath -a -d ex",
            "bloodbath -u 0",    # 非 demon，0 就是 auto
            "bloodbath -u 4",
        ]

        summaries = [fullsearch.parse_args(t).describe() for t in texts]

        assert all(summaries)                      # 每种组合都得说点什么
        assert len(set(summaries)) == len(texts)   # 而且互相区分得开


class TestFormatLevelLine:
    """format_level_line()"""

    def test_line_carries_index_name_creator_difficulty_and_id(self) -> None:
        """一行里该有的东西：序号、关卡名、作者、难度标签、id。排版怎么写不管"""
        level = _gd_level(
            level_id=128, level_name="Nine Circles", creator_name="Zobros", stars=9, length=3
        )

        line = fullsearch.format_level_line(7, level)

        assert "7" in line  # 序号原样用，不重新编号
        assert "Nine Circles" in line
        assert "Zobros" in line
        assert level.difficulty_label() in line  # "9⭐insane"
        assert "128" in line

    def test_missing_fields_do_not_blow_up(self) -> None:
        """名字 / 作者 / 星数缺了都不能炸，各有各的兜底"""
        no_name = _gd_level(level_id=7, level_name=None, stars=1, length=3)
        no_creator = _gd_level(level_id=7, level_name="Unrated one", stars=0, length=3)
        # stars 是 None 时 difficulty_label 返回 Unknown，也不会加星数前缀
        no_stars = _gd_level(level_id=7, level_name="X", stars=None, length=3)

        for level in (no_name, no_creator, no_stars):
            line = fullsearch.format_level_line(1, level)

            assert line.strip()                       # 兜底之后不能是空行
            assert "None" not in line                 # 更不能把 None 印出来
            assert "7" in line                        # id 一定还在
            assert level.difficulty_label() in line   # 难度标签原样透传

    def test_demon_line_gets_a_star_prefix(self) -> None:
        """difficulty_label() 对 demon 只给 "Extreme Demon"，星数是这里补的"""
        level = _gd_level(
            level_id=10565740,
            level_name="Bloodbath",
            creator_name="Riot",
            stars=10,
            length=3,
            is_demon=True,
            demon_difficulty=6,
        )

        line = fullsearch.format_level_line(3, level)

        assert f"10⭐{level.difficulty_label()}" in line
        assert "Bloodbath" in line
        assert "Riot" in line
        assert "10565740" in line

    def test_platformer_demon_uses_the_moon_sign(self) -> None:
        level = _gd_level(
            level_id=1,
            level_name="Plat",
            creator_name="Someone",
            stars=10,
            length=5,  # LENGTH_PLAT
            is_demon=True,
            demon_difficulty=6,
        )

        # plat 关卡补的是月亮不是星星
        assert f"10🌙{level.difficulty_label()}" in fullsearch.format_level_line(1, level)

    def test_ten_star_level_without_demon_difficulty_keeps_one_prefix(self) -> None:
        """stars>=10 但没有 demon_difficulty 时 difficulty_label() 兜底返回 "10⭐demon"，
        自己就带了星数，format_level_line 不能再补一次（以前是 "10⭐10⭐demon"）。
        """
        level = _gd_level(
            level_id=1, level_name="X", stars=10, length=3, demon_difficulty=None
        )
        label = level.difficulty_label()

        line = fullsearch.format_level_line(1, level)

        assert label in line              # 标签原样透传
        assert line.count("⭐") == 1       # 只有标签自带的那一个星号，没被补第二次

    def test_other_self_starred_labels_also_keep_one_prefix(self) -> None:
        """plat 和 11 星走的是同一个「标签自带星数就别再补」的判断。

        兜底串是 gdapi 硬编码的 "10⭐demon"（星号不是月亮），那是
        difficulty_label() 自己的小瑕疵，这里只保证不再翻倍成 "11⭐10⭐demon"。
        """
        plat = _gd_level(level_id=1, level_name="X", stars=10, length=5, demon_difficulty=None)
        above_ten = _gd_level(
            level_id=1, level_name="X", stars=11, length=3, demon_difficulty=None
        )

        for level in (plat, above_ten):
            line = fullsearch.format_level_line(1, level)

            assert level.difficulty_label() in line
            assert line.count("⭐") == 1
            assert "🌙" not in line

    def test_below_ten_stars_never_gets_an_extra_prefix(self) -> None:
        """difficulty_label() 在 10 星以下已经把星数写进去了，这里一个字都不该加。

        比的是 difficulty_label() 的返回值 —— 要守的是「原样透传」，
        标签本身长什么样是 gdapi 的事。
        """
        for stars in range(gdapi.DEMON_STARS):
            level = _gd_level(level_id=1, level_name="X", stars=stars, length=3)
            label = level.difficulty_label()

            line = fullsearch.format_level_line(1, level)

            assert label in line
            assert line.count("⭐") == label.count("⭐")  # 一颗星都没多加

    def test_demon_labels_all_get_exactly_one_prefix(self) -> None:
        """有 demon_difficulty 的那一支返回纯文字（"Extreme Demon"），星数得这里补"""
        for demon_difficulty in (0, 3, 4, 5, 6):
            level = _gd_level(
                level_id=1,
                level_name="X",
                stars=10,
                length=3,
                is_demon=True,
                demon_difficulty=demon_difficulty,
            )
            label = level.difficulty_label()

            assert "⭐" not in label  # 前提：这一支不自带星数
            line = fullsearch.format_level_line(1, level)

            assert f"10⭐{label}" in line
            assert line.count("⭐") == 1

    def test_line_built_from_a_real_server_response(self) -> None:
        """用真的服务器 key:value 串解析出来的关卡也排得对"""
        level = GDLevel.from_server_response(
            "1:11097037:2:Sonic Wave:5:1:6:1497203:9:50:10:9000000:12:0:13:21:"
            "14:600000:15:3:17:1:18:10:19:14003:43:5:45:12000"
        )
        level.creator_name = "Cyclic"

        line = fullsearch.format_level_line(2, level)

        # 解析出来的字段一样样都得进这一行
        assert "Sonic Wave" in line
        assert "Cyclic" in line
        assert "11097037" in line
        assert f"10⭐{level.difficulty_label()}" in line


class TestFullSearchSessionFetch:
    """FullSearchSession.fetch()：缓存、total、越界"""

    def _session(self, **query_kw: Any) -> fullsearch.FullSearchSession:
        return fullsearch.FullSearchSession(
            query=fullsearch.FullSearchQuery(query="bloodbath", **query_kw)
        )

    def test_fetch_records_total_when_not_capped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        level = _gd_level(level_id=1, level_name="X", stars=0, length=3)
        fake = FakeSearch({0: _search_page([level], total=25)})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session()

        levels = session.fetch(0)

        assert levels == [level]
        assert session.total == 25
        assert session.total_is_capped is False
        assert session.known_last_page == 2  # ceil(25/10) - 1

    def test_capped_total_stays_capped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """服务器给 9999 就是封顶，不能拿它算总页数"""
        level = _gd_level(level_id=1, level_name="X", stars=0, length=3)
        fake = FakeSearch({0: _search_page([level], total=GD_TOTAL_CAP)})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session()

        session.fetch(0)

        assert session.total_is_capped is True
        assert session.known_last_page is None

    def test_fetch_passes_query_and_kwargs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeSearch({})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session(rated_only=False, diff=-2, demon_filter=5)

        session.fetch(2)

        # raise_on_request_error 是这里的关键：翻页失败要说"服务不可用"，
        # 不能把它缓存成"服务器说这页是空的"（那就是假的最后一页）。
        assert fake.calls == [
            {
                "query": "bloodbath",
                "page": 2,
                "raise_on_request_error": True,
                "diff": -2,
                "demon_filter": 5,
            }
        ]

    def test_cached_page_is_not_refetched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        level = _gd_level(level_id=1, level_name="X", stars=0, length=3)
        fake = FakeSearch({0: _search_page([level], total=25)})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session()

        first = session.fetch(0)
        second = session.fetch(0)

        assert first is second
        assert len(fake.calls) == 1

    def test_empty_page_marks_the_previous_one_as_last(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """服务器回 -1 = 翻过头了，上一页就是最后一页"""
        fake = FakeSearch({})  # 任何页都空
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session()
        session.page = 2

        levels = session.fetch(3)

        assert levels == []
        assert session.last_page == 2
        assert session.known_last_page == 2

    def test_empty_first_page_clamps_last_page_to_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(fullsearch, "search_levels_page", FakeSearch({}))
        session = self._session()

        session.fetch(0)

        assert session.last_page == 0  # max(0, -1)

    def test_empty_page_is_still_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeSearch({})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session()

        session.fetch(1)
        session.fetch(1)

        assert session.pages[1] == []
        assert len(fake.calls) == 1

    def test_empty_page_does_not_overwrite_a_known_total(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        level = _gd_level(level_id=1, level_name="X", stars=0, length=3)
        fake = FakeSearch({0: _search_page([level], total=25)})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session()

        session.fetch(0)
        session.fetch(1)  # 空页

        assert session.total == 25
        assert session.total_is_capped is False


class TestFullSearchKnownLastPage:
    """known_last_page 的两个来源"""

    def _session(self) -> fullsearch.FullSearchSession:
        return fullsearch.FullSearchSession(
            query=fullsearch.FullSearchQuery(query="x")
        )

    def test_unknown_by_default(self) -> None:
        session = self._session()

        assert session.total_is_capped is True
        assert session.known_last_page is None

    @pytest.mark.parametrize(
        ("total", "expected"), [(1, 0), (10, 0), (11, 1), (25, 2), (30, 2)]
    )
    def test_derived_from_an_uncapped_total(self, total: int, expected: int) -> None:
        session = self._session()
        session.total = total
        session.total_is_capped = False

        assert session.known_last_page == expected

    def test_zero_total_gives_unknown(self) -> None:
        session = self._session()
        session.total = 0
        session.total_is_capped = False

        assert session.known_last_page is None

    def test_probed_last_page_wins_over_the_computed_one(self) -> None:
        session = self._session()
        session.total = 25
        session.total_is_capped = False
        session.last_page = 1

        assert session.known_last_page == 1


class TestFullSearchSessionPaging:
    """go_next / go_prev"""

    def _session(self, fake: FakeSearch, **kw: Any) -> fullsearch.FullSearchSession:
        session = fullsearch.FullSearchSession(
            query=fullsearch.FullSearchQuery(query="bloodbath"), **kw
        )
        session.pages = {
            session.page: [_gd_level(level_id=1, level_name="X", stars=0, length=3)]
        }
        return session

    def test_next_moves_forward(self, monkeypatch: pytest.MonkeyPatch) -> None:
        level = _gd_level(level_id=2, level_name="Y", stars=0, length=3)
        fake = FakeSearch({1: _search_page([level], total=GD_TOTAL_CAP, page=1)})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session(fake)

        ok, msg = session.go_next()

        assert (ok, msg) == (True, "")
        assert session.page == 1
        assert session.current_levels == [level]

    def test_next_past_a_known_last_page_never_requests(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeSearch({})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session(fake)
        session.total = 5
        session.total_is_capped = False  # known_last_page == 0

        ok, msg = session.go_next()

        assert (ok, bool(msg)) == (False, True)  # 翻不动，而且说明了原因
        assert session.page == 0
        assert fake.calls == []

    def test_next_onto_an_empty_page_reports_last_page(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """total 封顶时只能靠翻过头才知道到底了"""
        fake = FakeSearch({})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session(fake)

        ok, msg = session.go_next()

        assert (ok, bool(msg)) == (False, True)
        assert session.page == 0
        assert len(fake.calls) == 1
        # 探到底之后再翻就不请求了
        assert session.go_next()[0] is False
        assert len(fake.calls) == 1

    def test_prev_before_first_page_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeSearch({})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session(fake)

        ok, msg = session.go_prev()

        assert (ok, bool(msg)) == (False, True)
        assert session.page == 0
        assert fake.calls == []

    def test_prev_uses_the_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeSearch({})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)
        session = self._session(fake, page=1)
        session.pages[0] = [_gd_level(level_id=9, level_name="Z", stars=0, length=3)]

        ok, msg = session.go_prev()

        assert (ok, msg) == (True, "")
        assert session.page == 0
        assert session.current_levels[0].level_id == 9
        assert fake.calls == []

    def test_failed_page_is_not_cached_as_the_last_page(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """一次网络抖动不能被记成"已经到底了"。

        以前重试耗尽返回的是和"服务器明确回 -1"一样的空页，会话把它写进
        页缓存、把 last_page 定死，用户被告知到底了，网络恢复后同一会话
        再输 n 也不会重试。
        """
        level = _gd_level(level_id=2, level_name="Y", stars=0, length=3)
        attempts: list[int] = []

        def flaky(*, query: str, page: int = 0, **kwargs: Any) -> SearchPage:
            attempts.append(page)
            if page == 1 and attempts.count(1) == 1:
                raise fullsearch.GDAPIUnavailable("boom")
            return _search_page([level], total=GD_TOTAL_CAP, page=page)

        monkeypatch.setattr(fullsearch, "search_levels_page", flaky)
        session = self._session(FakeSearch({}))

        ok, msg = session.go_next()

        assert ok is False
        assert "不可用" in msg
        assert 1 not in session.pages, "失败页不能被缓存成空页"
        assert session.last_page is None
        assert session.page == 0

        ok, msg = session.go_next()

        assert (ok, msg) == (True, "")
        assert session.page == 1
        assert attempts == [1, 1]

    def test_current_levels_is_empty_for_an_unfetched_page(self) -> None:
        session = fullsearch.FullSearchSession(
            query=fullsearch.FullSearchQuery(query="x"), page=3
        )

        assert session.current_levels == []


class TestFullSearchRender:
    """FullSearchSession.render()"""

    def _session(self, **kw: Any) -> fullsearch.FullSearchSession:
        defaults: dict[str, Any] = {"query": fullsearch.FullSearchQuery(query="bloodbath")}
        defaults.update(kw)
        session = fullsearch.FullSearchSession(**defaults)
        session.pages = {
            session.page: [
                _gd_level(
                    level_id=10565740,
                    level_name="Bloodbath",
                    creator_name="Riot",
                    stars=10,
                    length=3,
                    is_demon=True,
                    demon_difficulty=6,
                ),
                _gd_level(
                    level_id=128, level_name="Nine Circles", creator_name="Zobros",
                    stars=9, length=3,
                ),
            ]
        }
        return session

    def _uncapped(self, total: int, *, page: int = 0) -> fullsearch.FullSearchSession:
        session = self._session(page=page)
        session.total = total
        session.total_is_capped = False
        return session

    def test_capped_total_hides_the_count(self) -> None:
        """total 是 9999 那种封顶值，不能显示出来骗人"""
        session = self._session()
        session.total = GD_TOTAL_CAP

        lines = session.render().splitlines()

        assert "bloodbath" in lines[0]                 # 搜的是什么词要写出来
        assert str(GD_TOTAL_CAP) not in lines[0]       # 封顶值一个字都不能露出来
        assert len(lines) == 1 + 2 + 1                 # 标题 + 两条结果 + 提示行
        assert "Bloodbath" in lines[1]
        assert "Nine Circles" in lines[2]

    def test_uncapped_total_shows_count_and_page_count(self) -> None:
        """总条数和总页数都要出现在标题里，总页数由 GD_PAGE_SIZE 推出来"""
        head = self._uncapped(25).render().splitlines()[0]

        assert "25" in head
        assert str(_pages_for(25, GD_PAGE_SIZE)) in head

    def test_hints_depend_on_where_the_page_is(self) -> None:
        """能往哪翻就只提示哪边 —— 四个位置的提示互不相同"""
        first = self._uncapped(25).render().splitlines()[-1]
        middle = self._uncapped(25, page=1).render().splitlines()[-1]
        last = self._uncapped(25, page=2).render().splitlines()[-1]
        only = self._uncapped(2).render().splitlines()[-1]  # 一页就装下了

        assert len({first, middle, last, only}) == 4

        # total 封顶时不知道哪一页是最后一页，只能一直给「下一页」，跟中间页一样
        capped = self._session(page=3)
        capped.total = GD_TOTAL_CAP
        assert capped.render().splitlines()[-1] == middle

    def test_filters_are_shown_in_the_header(self) -> None:
        session = self._session(
            query=fullsearch.FullSearchQuery(
                query="bloodbath", rated_only=False, diff=-2, demon_filter=5
            )
        )
        session.total = GD_TOTAL_CAP

        head = session.render().splitlines()[0]

        assert session.query.describe() in head

    def test_empty_page_message_includes_the_filters(self) -> None:
        """一条都没搜到时要说清楚是带着哪些筛选没搜到"""
        session = fullsearch.FullSearchSession(
            query=fullsearch.FullSearchQuery(query="bloodbath", diff=3)
        )

        text = session.render()

        assert len(text.splitlines()) == 1  # 没结果就不列表、不给翻页提示
        assert session.query.describe() in text

    def test_numbering_starts_at_one_on_every_page(self) -> None:
        """序号是每页从 1 开始的（选中时按当前页的序号找）"""
        session = self._session(page=2)
        session.total = GD_TOTAL_CAP
        lines = session.render().splitlines()
        levels = session.current_levels

        assert lines[1] == fullsearch.format_level_line(1, levels[0])
        assert lines[2] == fullsearch.format_level_line(2, levels[1])


class TestFullSearchStartSession:
    """start_session()"""

    def test_arg_error_propagates(self) -> None:
        with pytest.raises(fullsearch.ArgError):
            fullsearch.start_session("")

    def test_no_results_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeSearch({})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)

        session, err = fullsearch.start_session("bloodbath -a -d 5")

        assert session is None
        # 提示里要带上关键词和筛选条件，用户才知道是「哪一次搜索」没结果
        assert "bloodbath" in err
        assert fullsearch.parse_args("bloodbath -a -d 5").describe() in err

    def test_success_returns_a_primed_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        level = _gd_level(level_id=1, level_name="X", stars=0, length=3)
        fake = FakeSearch({0: _search_page([level], total=25)})
        monkeypatch.setattr(fullsearch, "search_levels_page", fake)

        session, err = fullsearch.start_session("bloodbath -u 3")

        assert err == ""
        assert session is not None
        assert session.page == 0
        assert list(session.pages) == [0]
        assert session.query.diff == 3
        assert fake.calls == [
            {
                "query": "bloodbath",
                "page": 0,
                "raise_on_request_error": True,
                "star": True,
                "diff": 3,
            }
        ]


class TestFullSearchAgainstStubbedHttp:
    """走真的 gdapi + requests（被 stub_requests 拦住）"""

    GD_URL = "http://www.boomlings.com/database/getGJLevels21.php"

    def _response_text(self) -> str:
        """一段最小但格式真实的 getGJLevels21 响应：关卡#作者#歌曲#分页#hash"""
        levels = "|".join(
            [
                "1:10565740:2:Bloodbath:5:2:6:503085:8:10:9:50:10:26758346:12:0:"
                "13:21:14:1387586:15:3:17:1:18:10:19:14003:43:6:45:24746",
                "1:11097037:2:Sonic Wave:5:1:6:1497203:8:10:9:50:10:9000000:12:0:"
                "13:21:14:600000:15:3:18:9:19:0:45:12000",
            ]
        )
        creators = "503085:Riot:16|1497203:Cyclic:16"
        return f"{levels}#{creators}##5:0:10#somehash"

    def test_full_round_trip(self, stub_requests, make_response) -> None:
        stub_requests.post(self.GD_URL, make_response(200, text=self._response_text()))

        session, err = fullsearch.start_session("bloodbath")

        assert err == ""
        assert session is not None
        # -a 没给 -> star=1；没给 -d/-u -> 请求里根本不带 diff / demonFilter
        sent = stub_requests.calls[0]["data"]
        assert sent["str"] == "bloodbath"
        assert sent["star"] == "1"
        assert sent["page"] == 0
        assert "diff" not in sent
        assert "demonFilter" not in sent

        # 响应整段被解析进会话：total、两条关卡、以及另一段里的作者名
        assert session.total == 5
        assert session.total_is_capped is False
        assert _pages_for(session.total, GD_PAGE_SIZE) == 1  # 5 条一页放得下
        levels = session.current_levels
        assert [lv.level_id for lv in levels] == [10565740, 11097037]
        assert [lv.level_name for lv in levels] == ["Bloodbath", "Sonic Wave"]
        assert [lv.creator_name for lv in levels] == ["Riot", "Cyclic"]

    def test_filters_are_translated_into_request_fields(
        self, stub_requests, make_response
    ) -> None:
        stub_requests.post(self.GD_URL, make_response(200, text=self._response_text()))

        fullsearch.start_session("bloodbath -a -d extreme")
        sent = stub_requests.calls[0]["data"]

        assert "star" not in sent  # -a = 不传 star
        assert sent["diff"] == fullsearch.DIFF_DEMON
        assert sent["demonFilter"] == 5

    def test_server_minus_one_is_an_empty_result(self, stub_requests, make_response) -> None:
        """搜不到东西服务器就回 -1，这里要变成友好提示而不是异常"""
        stub_requests.post(self.GD_URL, make_response(200, text="-1"))

        session, err = fullsearch.start_session("绝对搜不到的关卡")

        assert session is None
        assert "绝对搜不到的关卡" in err  # 提示里要回显搜的是什么

    def test_network_failure_is_reported_as_unavailable(self, stub_requests) -> None:
        """网络挂了不等于「没有这个关卡」：提示要说服务不可用，而不是搜不到。"""
        import requests as _requests

        stub_requests.post(self.GD_URL, _requests.ConnectTimeout("boom"))

        session, err = fullsearch.start_session("bloodbath")

        assert session is None
        assert "不可用" in err
        assert "没有找到" not in err


# ==========================================================================
# 同一会话的并发翻页
# ==========================================================================
class TestConcurrentPaging:
    """两次「下一页」同时进来时，只能有一页被取到，页码也只能加一次。

    没有串行化时两边都读到同一个旧页码、各取同一页，返回后又各加一次，
    最终指向一个从没取过的页 —— 用户看到"刚拿到数据却显示空列表"。
    """

    @staticmethod
    async def _wait_until(predicate: Any, timeout: float = 5.0) -> None:
        for _ in range(int(timeout / 0.01)):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("等待超时")

    async def test_fullsearch_two_next_presses_fetch_each_page_once(
        self, fake_bot: Any, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.conftest import run_handler

        started = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def slow(*, query: str, page: int = 0, **kwargs: Any) -> SearchPage:
            calls.append(page)
            if page == 1:
                started.set()
                assert release.wait(10), "测试没有及时放行第一页"
            return _search_page(
                [_gd_level(level_id=page * 10, level_name=f"P{page}", stars=0, length=3)],
                total=GD_TOTAL_CAP,
                page=page,
            )

        monkeypatch.setattr(fullsearch, "search_levels_page", slow)
        monkeypatch.setattr(fullsearch, "_arm_timeout", lambda *a, **k: None)

        session = fullsearch.FullSearchSession(
            query=fullsearch.FullSearchQuery(query="bloodbath")
        )
        session.pages[0] = [_gd_level(level_id=0, level_name="P0", stars=0, length=3)]
        event = make_group_event("n")
        fullsearch.fullsearch_sessions[event.get_session_id()] = session
        try:
            first = asyncio.create_task(
                run_handler(fullsearch.gdfullsearchselect, fake_bot, event)
            )
            await self._wait_until(started.is_set)
            second = asyncio.create_task(
                run_handler(fullsearch.gdfullsearchselect, fake_bot, event)
            )
            await asyncio.sleep(0.05)

            assert calls == [1], "第二次翻页不能和第一次同时取同一页"

            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
        finally:
            fullsearch.fullsearch_sessions.clear()
            release.set()

        assert calls == [1, 2]
        assert session.page == 2
        assert session.current_levels, "翻到第二页之后不能是空列表"

    async def test_ratings_two_next_presses_fetch_each_page_once(
        self, fake_bot: Any, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.conftest import run_handler

        started = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        class SlowGddl(FakeGddl):
            def getsubmissions(self, level_id: Any, page: int = 0, limit: int = 10, **kw: Any):
                calls.append(page)
                if page == 1:
                    started.set()
                    assert release.wait(10), "测试没有及时放行第一页"
                return SubmissionPage(
                    {
                        "total": 30,
                        "limit": limit,
                        "page": page,
                        "data": [
                            {"ID": page + 1, "Rating": 3, "User": {"Name": "u"}}
                        ],
                    }
                )

        monkeypatch.setattr(ratings, "Gddl", SlowGddl())
        monkeypatch.setattr(ratings, "_arm_ratings_timeout", lambda *a, **k: None)

        session = ratings.RatingsSession(
            query=ratings.RatingsQuery(target="x"), level_id=1
        )
        session.pages[0] = []
        session.total = 30
        session.total_pages = 3
        event = make_group_event("n")
        ratings.ratings_sessions[event.get_session_id()] = session
        try:
            first = asyncio.create_task(
                run_handler(ratings.gdratingsselect, fake_bot, event)
            )
            await self._wait_until(started.is_set)
            second = asyncio.create_task(
                run_handler(ratings.gdratingsselect, fake_bot, event)
            )
            await asyncio.sleep(0.05)

            assert calls == [1], "第二次翻页不能和第一次同时取同一页"

            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
        finally:
            ratings.ratings_sessions.clear()
            release.set()

        assert calls == [1, 2]
        assert session.page == 2
        assert session.current, "翻到第二页之后不能是空列表"

# ==========================================================================
# 并发命令会话：慢的那一次不能覆盖新会话
# ==========================================================================
async def _wait_until(predicate: Any, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待超时")


class TestSupersededHandlerDoesNotPublish:
    """同一条命令并发两次：先发的那次慢、后发的那次快。

    没有代际号时，慢的那次在 to_thread 返回后照样写会话，把快的那次（用户
    真正在等的）覆盖掉，还把它的超时任务从字典里挤掉 —— 那个任务从此没人
    能取消，30 秒后它会把新会话一并删掉。
    """

    async def test_slow_gdsearch_cannot_overwrite_the_newer_session(
        self, fake_bot: Any, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.conftest import run_handler, sent_texts

        started = threading.Event()
        release = threading.Event()
        slow_results = SearchResults(
            [
                SearchResult(1, "Slow one", difficulty="Insane"),
                SearchResult(2, "Slow two", difficulty="Insane"),
            ]
        )
        fast_results = SearchResults(
            [
                SearchResult(3, "Fast one", difficulty="Insane"),
                SearchResult(4, "Fast two", difficulty="Insane"),
            ]
        )

        def fake_search(name: str) -> SearchResults:
            if name == "slow":
                started.set()
                assert release.wait(10), "测试没有及时放行慢查询"
                return slow_results
            return fast_results

        monkeypatch.setattr(cmd_search, "search_by_name", fake_search)

        event = make_group_event("*gdsearch")
        session_key = get_user_context_id(event)
        try:
            slow = asyncio.create_task(
                run_handler(cmd_search.gdsearch, fake_bot, event, arg="slow")
            )
            await _wait_until(started.is_set)
            fast = asyncio.create_task(
                run_handler(cmd_search.gdsearch, fake_bot, event, arg="fast")
            )
            await _wait_until(
                lambda: cmd_search.search_cache.get(session_key) is fast_results
            )
            # 快的那次已经挂上自己的超时任务；慢的那次返回后不能把它顶掉。
            fast_timeout = cmd_search.timeout_tasks[session_key]

            release.set()
            await asyncio.wait_for(asyncio.gather(slow, fast), timeout=10)

            assert cmd_search.search_cache[session_key] is fast_results
            assert cmd_search.timeout_tasks[session_key] is fast_timeout
            assert not fast_timeout.cancelled()
            assert len(cmd_search.timeout_tasks) == 1
            texts = sent_texts(fake_bot)
            assert len(texts) == 1, f"慢的那次不该再发一条选择器：{texts}"
            assert "Slow" not in texts[0]
        finally:
            release.set()
            for task in cmd_search.timeout_tasks.values():
                task.cancel()
            await asyncio.sleep(0)
            cmd_search.search_cache.clear()
            cmd_search.timeout_tasks.clear()

    async def test_slow_gdfullsearch_cannot_overwrite_the_newer_session(
        self, fake_bot: Any, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """fullsearch 的会话发布走同一套代际号。"""
        from tests.conftest import run_handler, sent_texts

        started = threading.Event()
        release = threading.Event()

        def make_session(name: str) -> fullsearch.FullSearchSession:
            session = fullsearch.FullSearchSession(
                query=fullsearch.FullSearchQuery(query=name)
            )
            session.pages[0] = [
                _gd_level(level_id=1, level_name=f"{name} A", stars=0, length=3),
                _gd_level(level_id=2, level_name=f"{name} B", stars=0, length=3),
            ]
            return session

        slow_session = make_session("slow")
        fast_session = make_session("fast")

        def fake_start(text: str):
            if text == "slow":
                started.set()
                assert release.wait(10), "测试没有及时放行慢查询"
                return slow_session, ""
            return fast_session, ""

        monkeypatch.setattr(fullsearch, "start_session", fake_start)

        event = make_group_event("*gdfullsearch")
        session_id = event.get_session_id()
        try:
            slow = asyncio.create_task(
                run_handler(fullsearch.gdfullsearch, fake_bot, event, arg="slow")
            )
            await _wait_until(started.is_set)
            fast = asyncio.create_task(
                run_handler(fullsearch.gdfullsearch, fake_bot, event, arg="fast")
            )
            await _wait_until(
                lambda: fullsearch.fullsearch_sessions.get(session_id) is fast_session
            )
            fast_timeout = fullsearch.fullsearch_timeouts[session_id]

            release.set()
            await asyncio.wait_for(asyncio.gather(slow, fast), timeout=10)

            assert fullsearch.fullsearch_sessions[session_id] is fast_session
            assert fullsearch.fullsearch_timeouts[session_id] is fast_timeout
            assert not fast_timeout.cancelled()
            assert len(fullsearch.fullsearch_timeouts) == 1
            texts = sent_texts(fake_bot)
            assert len(texts) == 1, f"慢的那次不该再发一条列表：{texts}"
            assert "slow" not in texts[0]
        finally:
            release.set()
            for task in fullsearch.fullsearch_timeouts.values():
                task.cancel()
            await asyncio.sleep(0)
            fullsearch.fullsearch_sessions.clear()
            fullsearch.fullsearch_timeouts.clear()

    async def test_slow_gdratings_cannot_overwrite_the_newer_session(
        self, fake_bot: Any, make_group_event: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ratings 的会话发布走同一套代际号。"""
        from tests.conftest import run_handler, sent_texts

        started = threading.Event()
        release = threading.Event()

        def make_session(name: str) -> ratings.RatingsSession:
            session = ratings.RatingsSession(
                query=ratings.RatingsQuery(target=name, sort_direction=None),
                level_id=1,
                level_name=name,
            )
            session.total = 12
            session.total_pages = 2
            session.pages[0] = [Submission(_sub(1, 1, name="someone"))]
            return session

        slow_session = make_session("slow")
        fast_session = make_session("fast")

        def fake_start(text: str):
            if text == "slow":
                started.set()
                assert release.wait(10), "测试没有及时放行慢查询"
                return slow_session, ""
            return fast_session, ""

        monkeypatch.setattr(ratings, "start_session", fake_start)

        event = make_group_event("*gdratings")
        session_id = event.get_session_id()
        try:
            slow = asyncio.create_task(
                run_handler(ratings.gdratings, fake_bot, event, arg="slow")
            )
            await _wait_until(started.is_set)
            fast = asyncio.create_task(
                run_handler(ratings.gdratings, fake_bot, event, arg="fast")
            )
            await _wait_until(
                lambda: ratings.ratings_sessions.get(session_id) is fast_session
            )
            fast_timeout = ratings.ratings_timeouts[session_id]

            release.set()
            await asyncio.wait_for(asyncio.gather(slow, fast), timeout=10)

            assert ratings.ratings_sessions[session_id] is fast_session
            assert ratings.ratings_timeouts[session_id] is fast_timeout
            assert not fast_timeout.cancelled()
            assert len(ratings.ratings_timeouts) == 1
            texts = sent_texts(fake_bot)
            assert len(texts) == 1, f"慢的那次不该再发一条列表：{texts}"
            assert "slow" not in texts[0]
        finally:
            release.set()
            for task in ratings.ratings_timeouts.values():
                task.cancel()
            await asyncio.sleep(0)
            ratings.ratings_sessions.clear()
            ratings.ratings_timeouts.clear()

# ==========================================================================
# 超时任务只清理自己那一代会话
# ==========================================================================
class _TimeoutSpec(NamedTuple):
    mod: Any
    clear_name: str
    timeout_const: str
    session_attr: str
    timeout_attr: str


TIMEOUT_SPECS = [
    pytest.param(
        _TimeoutSpec(
            cmd_search,
            "clear_search_cache",
            "SEARCH_TIMEOUT",
            "search_cache",
            "timeout_tasks",
        ),
        id="search",
    ),
    pytest.param(
        _TimeoutSpec(
            fullsearch,
            "clear_fullsearch",
            "SESSION_TIMEOUT",
            "fullsearch_sessions",
            "fullsearch_timeouts",
        ),
        id="fullsearch",
    ),
    pytest.param(
        _TimeoutSpec(
            ratings,
            "clear_ratings",
            "SESSION_TIMEOUT",
            "ratings_sessions",
            "ratings_timeouts",
        ),
        id="ratings",
    ),
]


@pytest.mark.parametrize("spec", TIMEOUT_SPECS)
class TestTimeoutOnlyClearsItsOwnSession:
    @staticmethod
    def _slot(spec: _TimeoutSpec) -> tuple[Any, dict, dict]:
        return (
            getattr(spec.mod, spec.clear_name),
            getattr(spec.mod, spec.session_attr),
            getattr(spec.mod, spec.timeout_attr),
        )

    async def test_a_task_that_lost_the_slot_leaves_the_new_session_alone(
        self,
        spec: _TimeoutSpec,
        fake_bot: Any,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """慢的那次的超时任务醒过来时，槽位已经是新一代的了。"""
        from tests.conftest import sent_texts

        clear, sessions, timeouts = self._slot(spec)
        event = make_group_event("*gdsearch X")
        key = "slot"
        session = object()
        sessions[key] = session

        # 先让旧任务带着很短的超时进入 sleep，再把它换掉；新任务用回正常值，
        # 这样旧任务一定会先醒，测试不用真的等 30 秒。
        monkeypatch.setattr(spec.mod, spec.timeout_const, 0.01)
        stale = asyncio.create_task(clear(fake_bot, event, key))
        await asyncio.sleep(0.005)
        monkeypatch.setattr(spec.mod, spec.timeout_const, 30)
        newer = asyncio.create_task(clear(fake_bot, event, key))
        timeouts[key] = newer
        try:
            await asyncio.sleep(0.05)

            assert sessions.get(key) is session, "旧任务不能删掉别人那一代会话"
            assert timeouts.get(key) is newer
            assert stale.done() and not stale.cancelled()
            assert sent_texts(fake_bot) == [], "旧任务也不该发超时提示"
        finally:
            newer.cancel()
            await asyncio.sleep(0)
            sessions.pop(key, None)
            timeouts.pop(key, None)

    async def test_the_owner_still_clears_and_notifies(
        self,
        spec: _TimeoutSpec,
        fake_bot: Any,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.conftest import sent_texts

        clear, sessions, timeouts = self._slot(spec)
        event = make_group_event("*gdsearch X")
        key = "slot"
        sessions[key] = object()

        monkeypatch.setattr(spec.mod, spec.timeout_const, 0.01)
        task = asyncio.create_task(clear(fake_bot, event, key))
        timeouts[key] = task
        try:
            await asyncio.sleep(0.05)

            assert key not in sessions
            assert key not in timeouts
            assert len(sent_texts(fake_bot)) == 1
        finally:
            task.cancel()
            await asyncio.sleep(0)
            sessions.pop(key, None)
            timeouts.pop(key, None)

# ==========================================================================
# 序号输入的边界
# ==========================================================================
@pytest.mark.parametrize(
    "mod", [pytest.param(cmd_search, id="search"), pytest.param(fullsearch, id="fullsearch")]
)
class TestChoiceParser:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("1", 1),
            ("23", 23),
            ("0012", 12),
            ("0", 0),
            ("9" * 6, 999999),
            ("１", None),        # 全角数字：int() 收，但用户没打这个序号
            ("²", None),         # isdigit() 为真、int() 抛 ValueError
            ("9" * 4301, None),  # CPython 的 int-from-str 位数上限
            ("9" * 7, None),     # 序号没这么长
            ("", None),
            ("1 ", None),
        ],
    )
    def test_plain_ascii_digits_only(
        self, mod: Any, text: str, expected: int | None
    ) -> None:
        assert mod._parse_choice(text) == expected


class TestChoiceInputBoundary:
    """认不出的数字既不能抛异常，也不能当成序号。"""

    @staticmethod
    def _results() -> SearchResults:
        return SearchResults(
            [
                SearchResult(11, "First", difficulty="Insane"),
                SearchResult(22, "Second", difficulty="Insane"),
            ]
        )

    @pytest.mark.parametrize("choice", ["１", "²", "9" * 4301, "1234567"])
    async def test_gdsearch_ignores_a_number_it_does_not_understand(
        self,
        choice: str,
        fake_bot: Any,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.conftest import run_handler, sent_texts

        sent: list[int] = []

        async def fake_send(
            bot: Any, event: Any, level_id: int, *args: Any, **kwargs: Any
        ) -> None:
            sent.append(level_id)

        monkeypatch.setattr(cmd_search, "send_result", fake_send)

        event = make_group_event(choice)
        session_key = get_user_context_id(event)
        results = self._results()
        cmd_search.search_cache[session_key] = results
        try:
            await run_handler(cmd_search.gdsearchselect, fake_bot, event)

            assert sent == [], "认不出的数字不能被当成序号"
            assert sent_texts(fake_bot) == [], "也不该回一句抱怨"
            assert cmd_search.search_cache[session_key] is results
        finally:
            cmd_search.search_cache.clear()
            cmd_search.timeout_tasks.clear()

    @pytest.mark.parametrize("choice", ["１", "²", "9" * 4301, "1234567"])
    async def test_fullsearch_ignores_a_number_it_does_not_understand(
        self,
        choice: str,
        fake_bot: Any,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.conftest import run_handler, sent_texts

        sent: list[int] = []

        async def fake_send(
            bot: Any, event: Any, level_id: int, *args: Any, **kwargs: Any
        ) -> None:
            sent.append(level_id)

        monkeypatch.setattr(fullsearch, "send_result", fake_send)

        event = make_group_event(choice)
        session_id = event.get_session_id()
        session = fullsearch.FullSearchSession(
            query=fullsearch.FullSearchQuery(query="x")
        )
        session.pages[0] = [
            _gd_level(level_id=7, level_name="A", stars=0, length=3),
            _gd_level(level_id=8, level_name="B", stars=0, length=3),
        ]
        fullsearch.fullsearch_sessions[session_id] = session
        try:
            await run_handler(fullsearch.gdfullsearchselect, fake_bot, event)

            assert sent == []
            assert sent_texts(fake_bot) == []
            assert fullsearch.fullsearch_sessions[session_id] is session
        finally:
            for task in fullsearch.fullsearch_timeouts.values():
                task.cancel()
            fullsearch.fullsearch_sessions.clear()
            fullsearch.fullsearch_timeouts.clear()

# ==========================================================================
# 出错文案不能带上异常原文
# ==========================================================================
class TestFailureMessagesDoNotLeak:
    @pytest.mark.parametrize(
        "mod,matcher_name",
        [
            pytest.param(fullsearch, "gdfullsearch", id="fullsearch"),
            pytest.param(ratings, "gdratings", id="ratings"),
        ],
    )
    async def test_upstream_failure_text_stays_out_of_the_reply(
        self,
        mod: Any,
        matcher_name: str,
        fake_bot: Any,
        make_group_event: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.conftest import only_text, run_handler

        def boom(_text: str):
            raise RuntimeError(
                "<html>upstream 502</html> C:\\Users\\secret\\cache.json"
            )

        monkeypatch.setattr(mod, "start_session", boom)

        await run_handler(
            getattr(mod, matcher_name),
            fake_bot,
            make_group_event(f"*{matcher_name}"),
            arg="x",
        )

        text = only_text(fake_bot)
        assert text
        # 上游 HTML / 本机路径只该进日志，不该出现在给用户的那句话里
        assert "html" not in text.lower()
        assert "upstream" not in text.lower()
        assert "secret" not in text.lower()


# ==========================================================================
# SessionStore 单元测试
# ==========================================================================
class TestSessionStore:
    def test_publish_rejects_superseded_or_dropped_generation(self) -> None:
        from xiaozu_bot.plugins.gdlevelsearch.commands.session import SessionStore

        store: SessionStore[str] = SessionStore()
        armed: list[str] = []

        g1 = store.begin("k")
        g2 = store.begin("k")

        assert store.is_latest("k", g1) is False
        assert store.is_latest("k", g2) is True
        assert (
            store.publish(
                "k",
                g1,
                "old",
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                lambda *a: armed.append("old"),
            )
            is False
        )
        assert "k" not in store.sessions
        assert armed == []

        assert (
            store.publish(
                "k",
                g2,
                "new",
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                lambda *a: armed.append("new"),
            )
            is True
        )
        assert store.sessions["k"] == "new"
        assert armed == ["new"]

        store.drop("k")
        assert store.is_latest("k", g2) is False
        assert "k" not in store.sessions

    async def test_arm_timeout_cancels_previous_and_expire_notifies(
        self, fake_bot: Any, make_group_event: Any
    ) -> None:
        from tests.conftest import sent_texts
        from xiaozu_bot.plugins.gdlevelsearch.commands.session import SessionStore

        store: SessionStore[str] = SessionStore()
        event = make_group_event("x")
        g1 = store.begin("k")

        async def clear_slow(bot: Any, ev: Any, key: str) -> None:
            await store.expire(bot, ev, key, 30.0, "slow")

        async def clear_fast(bot: Any, ev: Any, key: str) -> None:
            await store.expire(bot, ev, key, 0.01, "fast")

        store.publish(
            "k",
            g1,
            "val",
            fake_bot,
            event,
            lambda b, e, k: store.arm_timeout(b, e, k, clear_slow),
        )
        first_task = store.timeouts["k"]

        second_task = store.arm_timeout(fake_bot, event, "k", clear_fast)
        await asyncio.sleep(0)
        assert first_task.cancelled()
        assert store.timeouts["k"] is second_task

        await asyncio.sleep(0.05)
        assert "k" not in store.sessions
        assert "k" not in store.timeouts
        assert store.is_latest("k", g1) is False
        assert sent_texts(fake_bot) == ["fast"]

