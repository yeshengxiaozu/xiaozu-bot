"""`gdlevelsearch/gdapi.py` 与 `gdlevelsearch/aredlapi.py` 的测试。

两个模块都是「把外部数据源的响应解析成结构化对象」，所以测试重点是：

* 纯解析函数在畸形 / 截断 / 缺字段输入下走的到底是哪条兜底分支；
* 整张整数↔标签映射表（官方歌曲表、难度表、恶魔难度表）逐项钉死；
* 网络层只测「请求发了什么」和「响应变成了什么」，请求本身全部打桩。

所有 HTTP 都走 conftest 的 stub_requests，飞机上也能跑过。
aredlapi 有模块级全局（aredllevels / arepllevels / aredl_dict）和落盘缓存，
这里分别用 aredl_globals / aredl_workdir 两个局部 fixture 隔离，
绝不碰仓库工作区里的 data/*.json。
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import requests

from xiaozu_bot.plugins.gdlevelsearch.api import aredlapi, boomlings, gdapi
from xiaozu_bot.plugins.gdlevelsearch.api.aredlapi import Aredl, AREDLLevel
from xiaozu_bot.plugins.gdlevelsearch.api.gdapi import (
    GDLevel,
    GDSongInfo,
    GDUser,
    SearchPage,
    parse_server_key_value_pairs,
    parse_song_object,
)
from xiaozu_bot.utils import http_client as http_transport

# --------------------------------------------------------------------------
# 常量 / 小工具
# --------------------------------------------------------------------------
GD_LEVELS_URL = "http://www.boomlings.com/database/getGJLevels21.php"
GD_USERINFO_URL = "http://www.boomlings.com/database/getGJUserInfo20.php"
GD_USERS_URL = "http://www.boomlings.com/database/getGJUsers20.php"
GD_SONGINFO_URL = "http://www.boomlings.com/database/getGJSongInfo.php"
GD_SONGUSAGE_URL = "http://www.boomlings.com/database/getGJSongUsage.php"
GD_SECRET = "Wmfd2893gb7"

AREDL_URL = "https://api.aredl.net/v2/api/aredl/levels"
AREPL_URL = "https://api.aredl.net/v2/api/arepl/levels"

# 恶魔难度：响应字段 43 的取值 → 显示名。源码 gdapi.py:286 那个字面量列表。
DEMON_NAMES = ["Hard", "Unknown", "Unknown", "Easy", "Medium", "Insane", "Extreme"]


def kv(fields: dict[int, str]) -> str:
    """把 {字段号: 值} 拼成 RobTop 那种 `key:value:key:value` 串。"""
    return ":".join(f"{key}:{value}" for key, value in fields.items())


def b64(text: str) -> str:
    """按 GD 的习惯做 url-safe base64（描述字段用的就是这个）。"""
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def make_level(**fields: Any) -> GDLevel:
    """直接构造一个 GDLevel，只设指定的属性，其余保持 None。"""
    level = GDLevel()
    for name, value in fields.items():
        setattr(level, name, value)
    return level


# --- 一条尽量真实的 demon 关卡（Bloodbath 的字段形状） -----------------------
DESC_A = "The hardest level in Geometry Dash. Good luck."
LEVEL_A_FIELDS: dict[int, str] = {
    1: "10565740",
    2: "Bloodbath",
    3: b64(DESC_A),
    5: "3",
    6: "503085",
    8: "10",
    9: "50",
    10: "26559300",
    12: "0",
    13: "21",
    14: "1479489",
    15: "3",
    17: "1",
    18: "10",
    19: "12746",
    25: "0",
    28: "2015-06-14",
    29: "2015-06-14",
    30: "0",
    31: "0",
    35: "467339",
    37: "3",
    38: "1",
    39: "10",
    42: "0",
    43: "6",
    44: "0",
    45: "24746",
}
LEVEL_A = kv(LEVEL_A_FIELDS)

# --- 一条 platformer、未评级、用官方歌曲的关卡 ------------------------------
DESC_B = "just a plat"
LEVEL_B_FIELDS: dict[int, str] = {
    1: "90000001",
    2: "Plat Test",
    3: b64(DESC_B),
    6: "999888",
    12: "21",
    15: "5",
    17: "0",
    18: "0",
    35: "0",
    42: "0",
    43: "0",
}
LEVEL_B = kv(LEVEL_B_FIELDS)

SONG_467339 = (
    "1~|~467339~|~2~|~At the Speed of Light~|~3~|~50531~|~4~|~Dimrain47"
    "~|~5~|~9.56~|~6~|~~|~10~|~" + quote("https://audio.ngfiles.com/467000/467339.mp3", safe="")
)

CREATORS_RAW = "503085:Riot:16|999888:PlatGuy:77"


def search_response(
    levels: str = LEVEL_A + "|" + LEVEL_B,
    creators: str = CREATORS_RAW,
    songs: str = SONG_467339,
    page_info: str = "27:0:10",
    tail: str = "deadbeefhash",
) -> str:
    """拼一条 getGJLevels21 的完整响应：关卡#作者#歌曲#分页#hash。"""
    return "#".join([levels, creators, songs, page_info, tail])


# ==========================================================================
# OFFICIAL_SONG_MAP：整张表
# ==========================================================================
class TestOfficialSongMap:
    """官方歌曲表必须逐项钉死，改一条就要有人来改测试。"""

    EXPECTED = {
        -1: ("Practice: Stay Inside Me", "OcularNebula"),
        0: ("Stereo Madness", "Foreverbound"),
        1: ("Back on Track", "DJVI"),
        2: ("Polargeist", "Step"),
        3: ("Dry Out", "DJVI"),
        4: ("Base after Base", "DJVI"),
        5: ("Cant Let Go", "DJVI"),
        6: ("Jumper", "Waterflame"),
        7: ("Time Machine", "Waterflame"),
        8: ("Cycles", "DJVI"),
        9: ("xStep", "DJVI"),
        10: ("Clutterfunk", "Waterflame"),
        11: ("Theory of Everything", "DJ-Nate"),
        12: ("Electroman Adventures", "Waterflame"),
        13: ("Clubstep", "DJ-Nate"),
        14: ("Electrodynamix", "DJ-Nate"),
        15: ("Hexagon Force", "Waterflame"),
        16: ("Blast Processing", "Waterflame"),
        17: ("Theory of Everything 2", "DJ-Nate"),
        18: ("Geometrical Dominator", "Waterflame"),
        19: ("Deadlocked", "F-777"),
        20: ("Fingerdash", "MDK"),
        21: ("Dash", "MDK"),
        22: ("Explorers", "Hinkik"),
        23: ("The Seven Seas", "F-777"),
        24: ("Viking Arena", "F-777"),
        25: ("Airborne Robots", "F-777"),
        26: ("Secret", "RobTop"),
        27: ("Payload", "Dex Arson"),
        28: ("Beast Mode", "Dex Arson"),
        29: ("Machina", "Dex Arson"),
        30: ("Years", "Dex Arson"),
        31: ("Frontlines", "Dex Arson"),
        32: ("Space Pirates", "Waterflame"),
        33: ("Striker", "Waterflame"),
        34: ("Embers", "Dex Arson"),
        35: ("Round 1", "Dex Arson"),
        36: ("Monster Dance Off", "F-777"),
        37: ("Press Start", "MDK"),
        38: ("Nock Em", "Bossfight"),
        39: ("Power Trip", "Boom Kitty"),
    }

    def test_whole_table(self) -> None:
        """整张表逐项相等，不多不少；而且 id 必须连号，中间不能缺。

        连号那一句是从 EXPECTED 自己算边界的：RobTop 加一首歌时只要改 EXPECTED
        这一处，不用再同步维护一个写死的 range(-1, 40)。
        """
        assert gdapi.OFFICIAL_SONG_MAP == self.EXPECTED
        assert sorted(gdapi.OFFICIAL_SONG_MAP) == list(
            range(min(self.EXPECTED), max(self.EXPECTED) + 1)
        )

    def test_constants(self) -> None:
        """几个魔数常量本身也是接口的一部分。"""
        assert gdapi.DEMON_STARS == 10
        assert gdapi.LENGTH_PLAT == 5
        assert gdapi.GD_PAGE_SIZE == 10
        assert gdapi.GD_TOTAL_CAP == 9999
        assert boomlings.GD_TIMEOUT == 8

    def test_retry_budget_stays_short(self) -> None:
        """超时和重试次数是绑在一起的一笔预算。

        一次 `*gdsearch <id>` 只该等一次 boomlings 调用；8s x 2 加上退避
        后仍在 20s 以内。调大任何一个都要重新算这笔账，别让上游抖动
        变成用户侧的一分钟等待。
        """
        assert boomlings.GD_RETRIES == 2
        assert boomlings.GD_RETRY_POLICY.attempts == boomlings.GD_RETRIES
        worst = boomlings.GD_TIMEOUT * boomlings.GD_RETRIES + boomlings.GD_RETRY_BACKOFF
        assert worst < 20


# ==========================================================================
# parse_server_key_value_pairs
# ==========================================================================
class TestParseServerKeyValuePairs:
    def test_well_formed(self) -> None:
        assert parse_server_key_value_pairs("1:128:2:Bloodbath:18:10") == {
            1: "128",
            2: "Bloodbath",
            18: "10",
        }

    def test_empty_string(self) -> None:
        """空串没有任何 pair。"""
        assert parse_server_key_value_pairs("") == {}

    def test_single_token_dropped(self) -> None:
        """只有 key 没有 value 时循环根本不进，返回空。"""
        assert parse_server_key_value_pairs("1") == {}

    def test_dangling_key_at_end_dropped(self) -> None:
        """结尾多出来的孤零零的 key 会被丢掉，不会拿下一段当值。"""
        assert parse_server_key_value_pairs("1:128:2") == {1: "128"}

    def test_trailing_colon_gives_empty_value(self) -> None:
        """GD 真实响应常以冒号结尾，最后一个字段的值是空串（不是 None）。"""
        assert parse_server_key_value_pairs("1:128:2:") == {1: "128", 2: ""}

    def test_non_numeric_key_resyncs_by_one(self) -> None:
        """key 不是整数时只前进一格重新对齐，后面的 pair 还能救回来。"""
        assert parse_server_key_value_pairs("junk:1:128") == {1: "128"}

    def test_duplicate_key_last_wins(self) -> None:
        assert parse_server_key_value_pairs("1:aaa:1:bbb") == {1: "bbb"}

    def test_negative_key_accepted(self) -> None:
        """int() 认负号，所以负数 key 会被当成合法 key 收下。"""
        assert parse_server_key_value_pairs("-1:x") == {-1: "x"}

    def test_value_may_look_like_key(self) -> None:
        """值本身是数字也不影响对齐，因为是严格两格一跳。"""
        assert parse_server_key_value_pairs("1:2:3:4") == {1: "2", 3: "4"}


# ==========================================================================
# _parse_server_value
# ==========================================================================
class TestParseServerValueInt:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("128", 128),
            ("0", 0),
            ("-5", -5),
            ("", 0),  # 空串当 0，不是 None
            ("007", 7),
        ],
    )
    def test_int_ok(self, raw: str, expected: int) -> None:
        assert gdapi._parse_server_value(raw, int) == expected

    @pytest.mark.parametrize("raw", ["abc", "1.5", "1,2"])
    def test_int_falls_back_to_raw_string(self, raw: str) -> None:
        """int 解析失败时返回**原始字符串**而不是 None —— 下游要小心类型。"""
        result = gdapi._parse_server_value(raw, int)
        assert result == raw
        assert isinstance(result, str)


class TestParseServerValueBool:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("1", True), ("0", False), ("", False), ("true", False), ("2", False)],
    )
    def test_bool_is_strict_equality_to_one(self, raw: str, expected: bool) -> None:
        """只有恰好等于 "1" 才是 True，"true"/"2" 都是 False。"""
        assert gdapi._parse_server_value(raw, bool) is expected


class TestParseServerValueBase64:
    def test_standard_base64(self) -> None:
        assert gdapi._parse_server_value(b64("hello world"), "base64") == "hello world"

    def test_url_safe_alphabet(self) -> None:
        """GD 用的是 url-safe 字母表，`-`/`_` 要先换回 `+`/`/` 才解得开。"""
        text = "这是一条 Bloodbath 的关卡描述"
        raw = base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")
        # 这条用例挑的明文保证密文里 `-` 和 `_` 都出现，两条替换都被覆盖到
        assert "-" in raw
        assert "_" in raw
        assert gdapi._parse_server_value(raw, "base64") == text
        # 标准字母表的同一份数据当然也要能解
        std = base64.b64encode(text.encode("utf-8")).decode("ascii")
        assert gdapi._parse_server_value(std, "base64") == text

    def test_missing_padding_is_repaired(self) -> None:
        """GD 经常把结尾的 `=` 吃掉，解析器会自己补回来。"""
        padded = b64("abc")  # "YWJj" 长度正好 4
        unpadded = b64("abcd").rstrip("=")  # "YWJjZA" 长度 6，缺 2 个 =
        assert gdapi._parse_server_value(padded, "base64") == "abc"
        assert gdapi._parse_server_value(unpadded, "base64") == "abcd"

    def test_undecodable_returns_the_repaired_string(self) -> None:
        """解不开时返回的是**替换加补位之后**的串，不是原始输入。"""
        # "//4=" 解出 b"\xff\xfe"，不是合法 utf-8 → UnicodeDecodeError → 走兜底
        assert gdapi._parse_server_value("//4=", "base64") == "//4="
        # "a-b_c" 会先变成 "a+b/c" 再补 "===" 才去解码，兜底返回的是补过的那个
        assert gdapi._parse_server_value("a-b_c", "base64") == "a+b/c==="

    def test_garbage_decodes_to_empty_string(self) -> None:
        """b64decode 默认忽略字母表外的字符，全是垃圾时解出空串而不是报错。"""
        assert gdapi._parse_server_value("!!!!", "base64") == ""


class TestParseServerValueCommaIntList:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", []),
            ("5", [5]),
            ("1,2,3", [1, 2, 3]),
            ("1,,3", [1, 3]),  # 空段被跳过
            ("1,2,", [1, 2]),  # 结尾逗号
        ],
    )
    def test_ok(self, raw: str, expected: list[int]) -> None:
        assert gdapi._parse_server_value(raw, "comma_int_list") == expected

    def test_non_numeric_item_raises(self) -> None:
        """这里没有 try/except：脏数据会把 ValueError 一路抛到 from_server_response 外。

        看起来是个健壮性缺口（其它类型都有兜底，只有这个没有）。
        """
        with pytest.raises(ValueError, match="invalid literal for int"):
            gdapi._parse_server_value("1,a", "comma_int_list")


class TestParseServerValueStr:
    def test_percent_triggers_unquote(self) -> None:
        assert gdapi._parse_server_value("Hello%20World", str) == "Hello World"

    def test_no_percent_is_passed_through(self) -> None:
        """没有 % 就完全不动，`+` 之类不会被当成空格。"""
        assert gdapi._parse_server_value("a+b c", str) == "a+b c"

    def test_unknown_type_is_passed_through(self) -> None:
        """FIELD_MAP 之外的类型标记走最后那条 return value。"""
        assert gdapi._parse_server_value("whatever", "no-such-type") == "whatever"


# ==========================================================================
# GDLevel 解析
# ==========================================================================
class TestGDLevelFromServerResponse:
    def test_field_map_has_no_duplicate_attrs(self) -> None:
        """一个字段号对应一个属性名，重复的话后面的会静默盖掉前面的。"""
        attrs = [attr for attr, _ in GDLevel.FIELD_MAP.values()]
        assert len(attrs) == len(set(attrs))

    def test_fresh_instance_is_all_none(self) -> None:
        """__init__ 把 FIELD_MAP 里所有属性都置 None（注意类注解里的默认值不生效）。"""
        level = GDLevel()
        for attr, _ in GDLevel.FIELD_MAP.values():
            assert getattr(level, attr) is None, attr
        assert level.creator_name is None
        assert level.song_info is None
        # 类注解上写了 stars: int = 0，但实例上其实是 None
        assert level.stars is None

    def test_full_payload(self) -> None:
        level = GDLevel.from_server_response(LEVEL_A)
        assert level.level_id == 10565740
        assert level.level_name == "Bloodbath"
        assert level.description == DESC_A
        assert level.version == 3
        assert level.player_id == 503085
        assert level.difficulty_denominator == 10
        assert level.difficulty_numerator == 50
        assert level.downloads == 26559300
        assert level.official_song == 0
        assert level.game_version == 21
        assert level.likes == 1479489
        assert level.length == 3
        assert level.is_demon is True
        assert level.stars == 10
        assert level.feature_score == 12746
        assert level.is_auto is False
        assert level.upload_date == "2015-06-14"
        assert level.copied_id == 0
        assert level.is_two_player is False
        assert level.custom_song_id == 467339
        assert level.coins == 3
        assert level.verified_coins is True
        assert level.stars_requested == 10
        assert level.epic == 0
        assert level.demon_difficulty == 6
        assert level.is_gauntlet is False
        assert level.objects == 24746

    def test_absent_fields_stay_none(self) -> None:
        """响应里没给的字段保持 None，而不是变成 0 / 空串。"""
        level = GDLevel.from_server_response(LEVEL_A)
        assert level.level_string is None
        assert level.password is None
        assert level.daily_number is None
        assert level.editor_time is None
        assert level.verification_time is None

    def test_unknown_field_numbers_ignored(self) -> None:
        """服务器加了新字段号不会炸，只是被忽略。"""
        level = GDLevel.from_server_response("1:7:999:brand-new:2:X")
        assert level.level_id == 7
        assert level.level_name == "X"
        assert not hasattr(level, "unknown_999")

    def test_truncated_payload_keeps_what_it_could_read(self) -> None:
        """截断在半路的响应不抛异常，读到哪算哪。"""
        level = GDLevel.from_server_response("1:10565740:2:Bloodbath:18")
        assert level.level_id == 10565740
        assert level.level_name == "Bloodbath"
        assert level.stars is None  # 18 后面没值，整对被丢弃

    def test_repr(self) -> None:
        level = GDLevel.from_server_response(LEVEL_A)
        assert repr(level) == "<GDLevel 'Bloodbath' (ID:10565740)>"

    def test_to_dict_is_a_copy(self) -> None:
        level = GDLevel.from_server_response(LEVEL_A)
        dumped = level.to_dict()
        assert dumped is not level.__dict__
        assert dumped["level_name"] == "Bloodbath"
        assert "creator_name" in dumped
        assert "song_info" in dumped
        dumped["level_name"] = "changed"
        assert level.level_name == "Bloodbath"


# ==========================================================================
# GDLevel 歌曲相关
# ==========================================================================
# song_id / song_name / song_author 读的是同一组输入
# （song_info、official_song、custom_song_id），分支一一对应，
# 所以合成一张表：(song_info, official_song, custom_song_id) -> 三个输出。
SONG_TABLE: list[tuple[Any, Any, Any, Any, str, str]] = [
    # song_info 存在时压过一切（song_id 仍然只看 custom_song_id）
    (
        {"name": "NONG", "artist_name": "Nobody", "id": 1},
        13, 467339,
        467339, "NONG", "Nobody",
    ),
    # 有自定义歌曲 ID 但没拿到歌曲信息
    (None, None, 467339, 467339, "Unknown", "Unknown"),
    # Official songs map to -(official_song + 1): main levels become negative
    # 1-based level numbers (-1..-22) and Practice (-1) becomes 0.
    (None, 13, 0, -14, "Clubstep", "DJ-Nate"),
    (None, 0, 0, -1, "Stereo Madness", "Foreverbound"),
    (None, -1, 0, 0, "Practice: Stay Inside Me", "OcularNebula"),
    # custom_song_id is None: fall back to official song.
    (None, 21, None, -22, "Dash", "MDK"),
    # Missing both custom and official song.
    (None, None, None, None, "Unknown", "Unknown"),
    # Unknown official song numbers fall back to Unknown name/author.
    (None, 999, 0, -1000, "Unknown", "Unknown"),
    (None, -2, 0, 1, "Unknown", "Unknown"),
]


class TestGDLevelSong:
    def test_song_lookup_table(self) -> None:
        """整张歌曲取舍表一次走完，三个输出一起对。"""
        for row in SONG_TABLE:
            song_info, official, custom, song_id, name, author = row
            level = make_level(
                song_info=song_info, official_song=official, custom_song_id=custom
            )
            assert level.song_id == song_id, row
            assert level.song_name == name, row
            assert level.song_author == author, row

    def test_song_info_missing_keys_returns_none(self) -> None:
        """song_info 存在但缺 key 时返回 None（不会退回官方歌曲表）。"""
        level = make_level(official_song=13, song_info={"id": 1})
        assert level.song_name is None
        assert level.song_author is None


# ==========================================================================
# GDLevel 长度 / demon 判定
# ==========================================================================
class TestGDLevelFlags:
    # (length, is_demon) -> (is_plat, is_pemon)
    # 两个方法读的是同一对字段，合成一张表一次走完。
    FLAG_TABLE: list[tuple[Any, Any, bool, bool]] = [
        (4, False, False, False),
        (5, False, True, False),      # 长度 5 就是 platformer
        (6, False, False, False),     # 越界的长度也不算 plat
        (None, False, False, False),  # 长度缺失时不算 plat，而不是报错
        ("5", False, True, False),    # int() 转换是显式的，字符串 "5" 也算
        (3, True, False, False),      # 普通 demon
        (5, True, True, True),        # platformer demon = pemon
        (None, True, False, False),   # 长度缺失时按非 plat 处理
    ]

    def test_flag_table(self) -> None:
        for row in self.FLAG_TABLE:
            length, is_demon, plat, pemon = row
            level = make_level(length=length, is_demon=is_demon)
            assert level.is_plat() is plat, row
            assert level.is_pemon() is pemon, row


# ==========================================================================
# difficulty_label：整张难度表
# ==========================================================================
class TestDifficultyLabel:
    NON_DEMON = [
        "Unrated",
        "1{sign}auto",
        "2{sign}easy",
        "3{sign}normal",
        "4{sign}hard",
        "5{sign}hard",
        "6{sign}harder",
        "7{sign}harder",
        "8{sign}insane",
        "9{sign}insane",
    ]

    @pytest.mark.parametrize(("length", "sign"), [(3, "⭐"), (5, "🌙")])
    def test_nondemon_table(self, length: int, sign: str) -> None:
        """0~9 星的整张表：非 plat 用 ⭐、platformer 用 🌙，其余文案完全一样。

        表本身是 NON_DEMON（对着源码 gdapi.py:275 那个字面量列表抄的），
        表加一行时这里自动跟着多校验一行，不用再写一个函数。
        0 星那一格是纯 "Unrated"，没有星号，两种 sign 下都一样。
        """
        for stars, template in enumerate(self.NON_DEMON):
            level = make_level(stars=stars, length=length, is_demon=False)
            assert level.difficulty_label() == template.format(sign=sign), stars

    @pytest.mark.parametrize(("length", "word"), [(3, "Demon"), (5, "Pemon")])
    def test_demon_table(self, length: int, word: str) -> None:
        """字段 43 的整张恶魔难度表：0=Hard, 1/2=Unknown, 3=Easy, 4=Medium, 5=Insane, 6=Extreme。

        platformer 的 demon 显示成 Pemon，名字部分和普通 demon 共用同一张表。
        """
        for code, name in enumerate(DEMON_NAMES):
            level = make_level(
                stars=10, length=length, is_demon=True, demon_difficulty=code
            )
            assert level.difficulty_label() == f"{name} {word}", code

    def test_demon_without_demon_difficulty(self) -> None:
        """10 星但没给字段 43 时退回统一的 "10⭐demon"（注意这里写死了星号）。"""
        level = make_level(stars=10, length=3, is_demon=True, demon_difficulty=None)
        assert level.difficulty_label() == "10⭐demon"

    def test_plat_demon_without_demon_difficulty_still_says_star(self) -> None:
        """兜底串是硬编码的 "10⭐demon"，plat 也不会变成月亮 —— 看着像个小瑕疵。"""
        level = make_level(stars=10, length=5, is_demon=True, demon_difficulty=None)
        assert level.difficulty_label() == "10⭐demon"

    def test_stars_none_is_unknown(self) -> None:
        assert make_level(stars=None).difficulty_label() == "Unknown"

    def test_stars_above_ten_uses_demon_branch(self) -> None:
        """星数 >10（moons 那套）也走 demon 分支。"""
        level = make_level(stars=14, length=3, is_demon=True, demon_difficulty=5)
        assert level.difficulty_label() == "Insane Demon"

    def test_demon_difficulty_out_of_range_raises(self) -> None:
        """字段 43 超出 0~6 会直接 IndexError —— 解析外部数据时没有兜底。"""
        level = make_level(stars=10, length=3, is_demon=True, demon_difficulty=7)
        with pytest.raises(IndexError):
            level.difficulty_label()

    def test_negative_stars_indexes_from_the_end(self) -> None:
        """负星数会被 Python 的负下标吃掉，静默返回表尾的标签，而不是报错。"""
        level = make_level(stars=-1, length=3, is_demon=False)
        assert level.difficulty_label() == "9⭐insane"

    def test_label_reads_stars_via_int(self) -> None:
        """stars 是字符串时也能工作（int() 显式转换过）。"""
        assert make_level(stars="4", length=3).difficulty_label() == "4⭐hard"


# ==========================================================================
# GDUser
# ==========================================================================
# GDBrowser /api/profile 的最小形状，字段名按站点真实返回的 camelCase 写。
GDB_USER_PROFILE: dict[str, Any] = {
    "username": "Riot",
    "playerID": "503085",
    "accountID": "777",
    "rank": 112,
    "stars": 25554,
    "diamonds": 8763,
    "coins": 149,
    "userCoins": 9432,
    "demons": 1502,
    "moons": 1024,
    "cp": 1085,
    "followers": 9,
    "icon": 48,
    "cube": 48,
    "ship": 40,
    "ball": 12,
    "ufo": 11,
    "wave": 17,
    "robot": 3,
    "spider": 5,
    "swing": 2,
    "jetpack": 1,
    "col1": 12,
    "col2": 9,
    "colG": 3,
    "glow": True,
    "youtube": "https://youtube.com/riot",
    "classicDemonsCompleted": {
        "easy": 100,
        "medium": 200,
        "hard": 300,
        "insane": 400,
        "extreme": 500,
        "weekly": 6,
        "gauntlet": 7,
    },
    "platformerDemonsCompleted": {
        "easy": 10,
        "medium": 20,
        "hard": 30,
        "insane": 40,
        "extreme": 50,
    },
    "classicLevelsCompleted": {
        "auto": 1,
        "easy": 2,
        "normal": 3,
        "hard": 4,
        "harder": 5,
        "insane": 6,
        "daily": 7,
        "gauntlet": 8,
    },
    "platformerLevelsCompleted": {
        "auto": 9,
        "easy": 10,
        "normal": 11,
        "hard": 12,
        "harder": 13,
        "insane": 14,
    },
}

USER_RESPONSE = kv(
    {
        1: "Riot",
        2: "503085",
        3: "25554",
        4: "1502",
        8: "1085",
        10: "12",
        11: "9",
        13: "149",
        14: "0",
        16: "503085",
        17: "9432",
        18: "0",
        19: "0",
        20: quote("https://youtube.com/riot", safe=""),
        21: "48",
        22: "40",
        29: "1",
        30: "112",
        43: "17",
        46: "8763",
        49: "0",
        52: "1024",
        55: "1,2,3,4,5,6",
        56: "10,20,30,40,50",
        57: "1,2,3",
    }
)


class TestGDUser:
    def test_field_map_has_no_duplicate_attrs(self) -> None:
        attrs = [attr for attr, _ in GDUser.FIELD_MAP.values()]
        assert len(attrs) == len(set(attrs))

    def test_fresh_instance_is_all_none(self) -> None:
        user = GDUser()
        for attr, _ in GDUser.FIELD_MAP.values():
            assert getattr(user, attr) is None, attr

    def test_full_payload(self) -> None:
        user = GDUser.from_server_response(USER_RESPONSE)
        assert user.user_name == "Riot"
        assert user.user_id == 503085
        assert user.stars == 25554
        assert user.demons_count == 1502
        assert user.creator_points == 1085
        assert user.secret_coins == 149
        assert user.account_id == 503085
        assert user.user_coins == 9432
        assert user.youtube == "https://youtube.com/riot"
        assert user.is_registered is True
        assert user.global_rank == 112
        assert user.diamonds == 8763
        assert user.moons == 1024

    def test_comma_int_lists(self) -> None:
        """55/56/57 三个字段是逗号分隔的整数列表。"""
        user = GDUser.from_server_response(USER_RESPONSE)
        assert user.demons_breakdown == [1, 2, 3, 4, 5, 6]
        assert user.classic_levels == [10, 20, 30, 40, 50]
        assert user.platformer_levels == [1, 2, 3]

    def test_absent_fields_stay_none(self) -> None:
        user = GDUser.from_server_response(USER_RESPONSE)
        assert user.twitter is None
        assert user.twitch is None
        assert user.ranking is None
        assert user.age is None

    def test_dirty_comma_list_propagates_valueerror(self) -> None:
        """脏的列表字段会让整个用户解析抛异常（comma_int_list 没有兜底）。"""
        with pytest.raises(ValueError, match="invalid literal for int"):
            GDUser.from_server_response("1:Riot:2:1:55:1,oops")

    def test_repr(self) -> None:
        user = GDUser.from_server_response(USER_RESPONSE)
        assert repr(user) == "<GDUser 'Riot' (ID:503085)>"

    def test_to_dict_is_a_copy(self) -> None:
        user = GDUser.from_server_response(USER_RESPONSE)
        dumped = user.to_dict()
        assert dumped is not user.__dict__
        assert dumped["user_name"] == "Riot"


# ==========================================================================
# parse_song_object
# ==========================================================================
class TestParseSongObject:
    def test_full_song(self) -> None:
        assert parse_song_object(SONG_467339) == {
            "id": 467339,
            "name": "At the Speed of Light",
            "artist_id": 50531,
            "artist_name": "Dimrain47",
            "size": 9.56,
            "link": "https://audio.ngfiles.com/467000/467339.mp3",
        }

    def test_unneeded_keys_are_dropped(self) -> None:
        """只保留 needed 里那 6 个键，其它（6/7/8...）全丢。"""
        result = parse_song_object("1~|~1~|~6~|~x~|~7~|~y~|~8~|~1")
        assert result == {"id": 1}

    def test_without_id_returns_none(self) -> None:
        """没有字段 1 就没法索引，直接判定为无效。"""
        assert parse_song_object("2~|~NoId~|~4~|~Someone") is None

    def test_empty_string_returns_none(self) -> None:
        assert parse_song_object("") is None

    def test_empty_numeric_values_get_zero_defaults(self) -> None:
        """空值不报错：id/artist_id → 0，size → 0.0，link → ""。"""
        assert parse_song_object("1~|~~|~3~|~~|~5~|~~|~10~|~") == {
            "id": 0,
            "artist_id": 0,
            "size": 0.0,
            "link": "",
        }

    def test_non_numeric_key_resyncs(self) -> None:
        """key 位置上是垃圾时只前进一格，后面的键值对还能对上。"""
        assert parse_song_object("junk~|~1~|~7") == {"id": 7}

    def test_dangling_key_dropped(self) -> None:
        """结尾孤零零的 key 没有值，被循环条件挡掉。"""
        assert parse_song_object("1~|~5~|~2") == {"id": 5}

    @pytest.mark.parametrize("bad", ["1~|~notanint", "1~|~1~|~5~|~notafloat", "1~|~1~|~3~|~x"])
    def test_bad_number_swallows_everything(self, bad: str) -> None:
        """任何一个数值字段解析失败，整首歌都作废返回 None（异常被 except 吞掉）。"""
        assert parse_song_object(bad) is None

    def test_name_is_not_unquoted(self) -> None:
        """只有 link（字段 10）会 unquote，歌名保持原样。"""
        result = parse_song_object("1~|~1~|~2~|~a%20b")
        assert result is not None
        assert result["name"] == "a%20b"


# ==========================================================================
# GDSongInfo
# ==========================================================================
class TestGDSongInfo:
    def test_fresh_instance_exposes_every_declared_field(self) -> None:
        """查不到的歌曲 id 会一路走到 from_dict(None)，所以空实例上每个属性都得在。

        以前 __init__ 是 `pass`，拿到的是个一个属性都没有的对象，
        命令层的 `song.name is None` 直接变成 AttributeError。
        """
        song = GDSongInfo()
        for attr in GDSongInfo.FIELDS:
            assert getattr(song, attr) is None, attr
        assert song.name is None  # 命令层读的就是这一个

    def test_fields_covers_every_annotation(self) -> None:
        """FIELDS 是手写的清单，加了字段忘了同步就会漏掉初始化（实例上没这个属性）。

        `FIELDS` 自己也是一条带注解的赋值，比对时先把它摘掉。
        """
        declared = set(GDSongInfo.__annotations__) - {"FIELDS"}
        assert set(GDSongInfo.FIELDS) == declared

    def test_from_dict_none_is_a_blank_instance_not_none(self) -> None:
        """parse_song_object 对 GD 的 "-1" 回 None，from_dict 必须接住。"""
        song = GDSongInfo.from_dict(None)
        assert isinstance(song, GDSongInfo)
        assert song.id is None
        assert song.name is None

    def test_from_dict_empty_dict_is_also_blank(self) -> None:
        """空 dict 是 falsy，和 None 走同一条兜底。"""
        assert GDSongInfo.from_dict({}).name is None

    def test_from_dict_maps_the_documented_keys(self) -> None:
        payload = {
            "id": 467339,
            "name": "At the Speed of Light",
            "artist_id": 50531,
            "artist_name": "Dimrain47",
            "size": 9.56,
            "link": "https://audio.ngfiles.com/467000/467339.mp3",
        }
        song = GDSongInfo.from_dict(payload)
        assert (song.id, song.name, song.artist_id, song.artist_name, song.size) == (
            467339,
            "At the Speed of Light",
            50531,
            "Dimrain47",
            9.56,
        )
        # link 不是 GDSongInfo 的字段；usage 那几个要 get_song_usage 之后才补
        assert not hasattr(song, "link")
        assert (song.level_count, song.rated_count, song.downloads) == (None, None, None)
        assert song.usage_detail is None

    def test_from_dict_partial_payload_raises_keyerror(self) -> None:
        """只有 id 的残缺 payload 会 KeyError —— 没有兜底，这里钉住现状。"""
        with pytest.raises(KeyError):
            GDSongInfo.from_dict({"id": 467339})

    def test_from_server_response_parses_a_real_song(self) -> None:
        song = GDSongInfo.from_server_response(SONG_467339)
        assert song.id == 467339
        assert song.name == "At the Speed of Light"
        assert song.artist_id == 50531
        assert song.artist_name == "Dimrain47"
        assert song.size == 9.56

    def test_from_server_response_minus_one_is_a_blank_instance(self) -> None:
        """GD 用 "-1" 表示「没有这首歌」，返回值必须能安全读 .name。"""
        song = GDSongInfo.from_server_response("-1")
        assert isinstance(song, GDSongInfo)
        assert song.name is None

    def test_to_dict_is_a_copy(self) -> None:
        song = GDSongInfo.from_server_response(SONG_467339)
        dumped = song.to_dict()
        assert dumped is not song.__dict__
        assert dumped["name"] == "At the Speed of Light"
        dumped["name"] = "changed"
        assert song.name == "At the Speed of Light"


def usage_grid(cells: dict[tuple[int, int], int]) -> list[list[int]]:
    """造 get_song_usage 返回的那张 5x7 矩阵：{(稀有度下标, 难度下标): 次数}。"""
    grid = [[0] * 7 for _ in range(5)]
    for (rarity, difficulty), value in cells.items():
        grid[rarity][difficulty] = value
    return grid


# ==========================================================================
# get_song_usage
# ==========================================================================
class TestGetSongUsage:
    def test_request_payload(self, stub_requests: Any) -> None:
        stub_requests.post(GD_SONGUSAGE_URL, text="5,1,100#")
        boomlings.get_song_usage(467339)

        call = stub_requests.calls[0]
        assert call["method"] == "POST"
        assert call["url"] == GD_SONGUSAGE_URL
        assert call["headers"] == {"User-Agent": boomlings.USER_AGENT}
        assert call["timeout"] == boomlings.GD_TIMEOUT
        # 注意：这儿的 songID 是 int，get_song_info 那边发的是 str（两个接口不一致）
        assert call["data"] == {"secret": GD_SECRET, "songID": 467339}

    def test_counts_and_grid(self, stub_requests: Any) -> None:
        stub_requests.post(GD_SONGUSAGE_URL, text="128,64,34567#0:0:12|1:6:3|4:3:9")

        assert boomlings.get_song_usage(1) == (
            128,
            64,
            34567,
            usage_grid({(0, 0): 12, (1, 6): 3, (4, 3): 9}),
        )

    @pytest.mark.parametrize("text", ["5,1,100", "5,1,100#", "5,1,100#||"])
    def test_missing_or_empty_usage_section_gives_a_zero_grid(
        self, stub_requests: Any, text: str
    ) -> None:
        """没有 usage 段时回的是 5x7 全零矩阵，不是 None。"""
        stub_requests.post(GD_SONGUSAGE_URL, text=text)

        assert boomlings.get_song_usage(1) == (5, 1, 100, usage_grid({}))

    def test_blank_segments_are_skipped(self, stub_requests: Any) -> None:
        stub_requests.post(GD_SONGUSAGE_URL, text="5,1,100#|  |0:0:7|")

        assert boomlings.get_song_usage(1) == (5, 1, 100, usage_grid({(0, 0): 7}))

    def test_repeated_cell_last_one_wins(self, stub_requests: Any) -> None:
        stub_requests.post(GD_SONGUSAGE_URL, text="5,1,100#0:0:1|0:0:2")

        assert boomlings.get_song_usage(1) == (5, 1, 100, usage_grid({(0, 0): 2}))

    def test_response_is_stripped(self, stub_requests: Any) -> None:
        stub_requests.post(GD_SONGUSAGE_URL, text="  5,1,100#0:0:1\n")

        assert boomlings.get_song_usage(1) == (5, 1, 100, usage_grid({(0, 0): 1}))

    @pytest.mark.parametrize(
        "text",
        [
            "",             # 空响应
            "-1",           # GD 的「这首歌没有 usage 数据」哨兵
            "1,2",          # 汇总段缺一列
            "1,2,3,4",      # 汇总段多一列
            "a,b,c",        # 汇总段不是数字
            "1,2,3#0:0",    # usage 段缺一列
            "1,2,3#x:0:1",  # usage 段的坐标不是数字
            "1,2,3#5:0:1",  # 稀有度下标越界
            "1,2,3#0:7:1",  # 难度下标越界
        ],
    )
    def test_malformed_payload_returns_none(
        self, stub_requests: Any, text: str
    ) -> None:
        """畸形响应一律当成「没有 usage 数据」，不往调用方抛异常。

        尤其 "-1"：get_song_info 是无条件调这个函数的，以前这里抛 ValueError
        会把整条 *gdsong 命令带崩，连**存在**的歌曲也查不了。
        """
        stub_requests.post(GD_SONGUSAGE_URL, text=text)

        assert boomlings.get_song_usage(1) is None

    def test_request_failure_returns_none(
        self, stub_requests: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(http_transport.time, "sleep", lambda _seconds: None)
        stub_requests.post(GD_SONGUSAGE_URL, requests.Timeout("boomlings 又死了"))

        assert boomlings.get_song_usage(1) is None
        assert len(stub_requests.calls) == boomlings.GD_RETRIES


# ==========================================================================
# get_song_info
# ==========================================================================
class TestGetSongInfo:
    def test_request_payload_and_call_order(self, stub_requests: Any) -> None:
        stub_requests.post(GD_SONGINFO_URL, text=SONG_467339)
        stub_requests.post(GD_SONGUSAGE_URL, text="1,2,3#")
        gdapi.get_song_info(467339)

        call = stub_requests.calls[0]
        assert call["method"] == "POST"
        assert call["url"] == GD_SONGINFO_URL
        assert call["headers"] == {"User-Agent": boomlings.USER_AGENT}
        assert call["timeout"] == boomlings.GD_TIMEOUT
        # 这个接口要字符串 id（get_song_usage 那边是 int，见上）
        assert call["data"] == {"secret": GD_SECRET, "songID": "467339"}
        # 先拿歌曲信息，再去补 usage
        assert stub_requests.urls == [GD_SONGINFO_URL, GD_SONGUSAGE_URL]

    def test_merges_song_info_and_usage(self, stub_requests: Any) -> None:
        stub_requests.post(GD_SONGINFO_URL, text=SONG_467339)
        stub_requests.post(GD_SONGUSAGE_URL, text="128,64,34567#0:0:12|2:3:5")

        song = gdapi.get_song_info(467339)

        assert song is not None
        assert (song.id, song.name, song.artist_id, song.artist_name, song.size) == (
            467339,
            "At the Speed of Light",
            50531,
            "Dimrain47",
            9.56,
        )
        assert (song.level_count, song.rated_count, song.downloads) == (128, 64, 34567)
        assert song.usage_detail == usage_grid({(0, 0): 12, (2, 3): 5})

    def test_unknown_song_is_a_readable_not_found(self, stub_requests: Any) -> None:
        """查不到的 id：GD 回 "-1"，返回值必须能安全读 .name 和 .id。

        `*gdsong` 就靠 `song.name is None` 回「没有找到对应的歌曲」；
        以前这里返回的对象一个属性都没有，命令直接 AttributeError 崩掉。
        """
        stub_requests.post(GD_SONGINFO_URL, text="-1")
        stub_requests.post(GD_SONGUSAGE_URL, text="0,0,0#")

        song = gdapi.get_song_info(999999999)

        assert song is not None
        assert song.id is None
        assert song.name is None
        assert song.artist_name is None
        # usage 字段和歌曲信息无关，照常补进来
        assert (song.level_count, song.rated_count, song.downloads) == (0, 0, 0)
        assert song.usage_detail == usage_grid({})

    def test_usage_failure_still_returns_the_song(
        self, stub_requests: Any, monkeypatch: Any
    ) -> None:
        """usage 请求挂了不能把已经拿到的歌曲信息一起丢掉。"""
        monkeypatch.setattr(http_transport.time, "sleep", lambda _seconds: None)
        stub_requests.post(GD_SONGINFO_URL, text=SONG_467339)
        stub_requests.post(GD_SONGUSAGE_URL, requests.Timeout("usage down"))

        song = gdapi.get_song_info(467339)

        assert song is not None
        assert song.name == "At the Speed of Light"
        assert (
            song.level_count,
            song.rated_count,
            song.downloads,
            song.usage_detail,
        ) == (None, None, None, None)

    def test_malformed_usage_response_leaves_the_usage_unset(
        self, stub_requests: Any
    ) -> None:
        """usage 响应畸形（GD 用 "-1" 表示这首歌没有数据）时只丢 usage，歌曲照常返回。"""
        stub_requests.post(GD_SONGINFO_URL, text=SONG_467339)
        stub_requests.post(GD_SONGUSAGE_URL, text="-1")

        song = gdapi.get_song_info(467339)

        assert song is not None
        assert song.name == "At the Speed of Light"
        assert (
            song.level_count,
            song.rated_count,
            song.downloads,
            song.usage_detail,
        ) == (None, None, None, None)


# ==========================================================================
# SearchPage
# ==========================================================================
class TestSearchPage:
    def test_defaults(self) -> None:
        page = SearchPage()
        assert page.levels == []
        assert page.total == 0
        assert page.offset == 0
        assert page.page_size == gdapi.GD_PAGE_SIZE
        assert page.page == 0
        assert page.is_empty is True

    def test_levels_default_is_not_shared(self) -> None:
        """dataclass 用的是 default_factory，两个实例不能共用同一个 list。"""
        a, b = SearchPage(), SearchPage()
        a.levels.append(make_level())
        assert b.levels == []

    def test_total_is_capped(self) -> None:
        """total 到封顶值就是服务器没给真实条数，不能拿去算总页数。

        边界直接从 gdapi.GD_TOTAL_CAP 算，常量改了这里不用跟着改。
        """
        cap = gdapi.GD_TOTAL_CAP
        for total, capped in [(0, False), (cap - 1, False), (cap, True), (cap + 1, True)]:
            assert SearchPage(total=total).total_is_capped is capped, total

    def test_is_empty(self) -> None:
        assert SearchPage(levels=[make_level()]).is_empty is False


# ==========================================================================
# _search_levels：请求构造
# ==========================================================================
class TestSearchLevelsRequest:
    def test_default_payload(self, stub_requests: Any) -> None:
        stub_requests.post(GD_LEVELS_URL, text="-1")
        gdapi._search_levels(query="bloodbath")
        call = stub_requests.calls[0]
        assert call["method"] == "POST"
        assert call["url"] == GD_LEVELS_URL
        assert call["headers"] == {"User-Agent": boomlings.USER_AGENT}
        assert call["timeout"] == boomlings.GD_TIMEOUT
        assert call["data"] == {
            "secret": GD_SECRET,
            "gameVersion": 22,
            "binaryVersion": 42,
            "type": 0,
            "page": 0,
            "gdw": 0,
            "str": "bloodbath",
        }

    def test_query_none_omits_str(self, stub_requests: Any) -> None:
        """query 为 None 时不发 str 参数（用来做「按类型列表」而不是关键词搜）。"""
        stub_requests.post(GD_LEVELS_URL, text="-1")
        gdapi._search_levels(query=None, page=3)
        data = stub_requests.calls[0]["data"]
        assert "str" not in data
        assert data["page"] == 3

    def test_empty_query_is_still_sent(self, stub_requests: Any) -> None:
        """空串不是 None，会被原样发出去。"""
        stub_requests.post(GD_LEVELS_URL, text="-1")
        gdapi._search_levels(query="")
        assert stub_requests.calls[0]["data"]["str"] == ""

    def test_filters_are_mapped_to_gd_names(self, stub_requests: Any) -> None:
        stub_requests.post(GD_LEVELS_URL, text="-1")
        gdapi._search_levels(query="x", diff=-2, demon_filter=5, star=True)
        data = stub_requests.calls[0]["data"]
        assert data["diff"] == -2
        assert data["demonFilter"] == 5
        assert data["star"] == "1"


# ==========================================================================
# _search_levels：响应解析
# ==========================================================================
class TestSearchLevelsResponse:
    def test_full_response(self, stub_requests: Any) -> None:
        stub_requests.post(GD_LEVELS_URL, text=search_response())
        page = gdapi.search_levels_page(query="bloodbath", page=0)

        assert isinstance(page, SearchPage)
        assert page.total == 27
        assert page.offset == 0
        assert page.page_size == 10
        assert page.page == 0
        assert page.is_empty is False
        assert page.total_is_capped is False
        assert [lv.level_id for lv in page.levels] == [10565740, 90000001]
        assert [lv.level_name for lv in page.levels] == ["Bloodbath", "Plat Test"]

    def test_creators_matched_by_player_id(self, stub_requests: Any) -> None:
        """作者是按 player_id 匹配的，不是按顺序 —— 把作者段倒过来结果应该一样。"""
        reversed_creators = "999888:PlatGuy:77|503085:Riot:16"
        stub_requests.post(
            GD_LEVELS_URL, text=search_response(creators=reversed_creators)
        )
        page = gdapi.search_levels_page(query="x")
        assert [lv.creator_name for lv in page.levels] == ["Riot", "PlatGuy"]

    def test_missing_creator_leaves_none(self, stub_requests: Any) -> None:
        stub_requests.post(GD_LEVELS_URL, text=search_response(creators="1:Nobody:2"))
        page = gdapi.search_levels_page(query="x")
        assert [lv.creator_name for lv in page.levels] == [None, None]

    def test_malformed_creator_entries_are_skipped(self, stub_requests: Any) -> None:
        """作者段里混了脏数据不会拖垮整次解析。"""
        creators = "notanid:Bad:1||503085:Riot:16|onlyonefield"
        stub_requests.post(GD_LEVELS_URL, text=search_response(creators=creators))
        page = gdapi.search_levels_page(query="x")
        assert page.levels[0].creator_name == "Riot"
        assert page.levels[1].creator_name is None

    def test_song_attached_to_matching_level_only(self, stub_requests: Any) -> None:
        stub_requests.post(GD_LEVELS_URL, text=search_response())
        page = gdapi.search_levels_page(query="x")
        assert page.levels[0].song_info is not None
        assert page.levels[0].song_info["name"] == "At the Speed of Light"
        # 第二条是官方歌曲，song_info 明确置 None
        assert page.levels[1].song_info is None
        assert page.levels[1].song_name == "Dash"

    def test_unknown_custom_song_is_not_mistaken_for_an_official_one(
        self, stub_requests: Any
    ) -> None:
        """custom_song_id 在歌曲段里找不到时，song_info 为 None。

        用自定义歌曲的关卡，字段 12（official_song）真实值就是 0，而 0 在
        OFFICIAL_SONG_MAP 里正好是 Stereo Madness。早先这里会**错误地**
        显示成 "Stereo Madness"，把每一首查不到信息的新曲都归到官方曲上。
        现在返回 Unknown，由渲染层继续去问 GDDL。
        """
        stub_requests.post(GD_LEVELS_URL, text=search_response(songs=""))
        page = gdapi.search_levels_page(query="x")
        level = page.levels[0]
        assert level.custom_song_id == 467339
        assert level.official_song == 0
        assert level.song_info is None
        assert level.song_name == "Unknown"
        assert level.song_author == "Unknown"

    def test_not_loaded_branch_needs_absent_official_song(
        self, stub_requests: Any
    ) -> None:
        """只有响应里根本没给字段 12 时，song_name 才落到 Unknown。"""
        no_track = kv({k: v for k, v in LEVEL_A_FIELDS.items() if k != 12})
        stub_requests.post(GD_LEVELS_URL, text=search_response(levels=no_track, songs=""))
        level = gdapi.search_levels_page(query="x").levels[0]
        assert level.official_song is None
        assert level.song_name == "Unknown"

    def test_multiple_songs(self, stub_requests: Any) -> None:
        second = "1~|~123~|~2~|~Other~|~3~|~9~|~4~|~Someone~|~5~|~1.0~|~10~|~x"
        stub_requests.post(
            GD_LEVELS_URL, text=search_response(songs=SONG_467339 + "~:~" + second)
        )
        page = gdapi.search_levels_page(query="x")
        assert page.levels[0].song_info["id"] == 467339

    def test_invalid_song_entry_is_skipped(self, stub_requests: Any) -> None:
        """歌曲段里有一条解析不出来，其它条不受影响。"""
        broken = "2~|~no-id-here"
        stub_requests.post(
            GD_LEVELS_URL, text=search_response(songs=broken + "~:~" + SONG_467339)
        )
        page = gdapi.search_levels_page(query="x")
        assert page.levels[0].song_info["id"] == 467339

    def test_blank_level_segments_skipped(self, stub_requests: Any) -> None:
        """关卡段里的空串（连着两个 |）被忽略，不会造出一个全空的 GDLevel。"""
        stub_requests.post(
            GD_LEVELS_URL, text=search_response(levels=LEVEL_A + "||" + LEVEL_B)
        )
        page = gdapi.search_levels_page(query="x")
        assert len(page.levels) == 2

    def test_response_is_stripped(self, stub_requests: Any) -> None:
        """响应两头的空白会被 strip 掉，"-1\\n" 也算空页。"""
        stub_requests.post(GD_LEVELS_URL, text="  -1\n")
        assert gdapi.search_levels_page(query="x").is_empty is True


class TestSearchLevelsPagination:
    def test_pagination_parsed(self, stub_requests: Any) -> None:
        stub_requests.post(GD_LEVELS_URL, text=search_response(page_info="153:20:10"))
        page = gdapi.search_levels_page(query="x", page=2)
        assert (page.total, page.offset, page.page_size, page.page) == (153, 20, 10, 2)

    def test_capped_total(self, stub_requests: Any) -> None:
        """搜宽泛关键词时 GD 直接给 9999，这时候不能拿它算总页数。"""
        stub_requests.post(GD_LEVELS_URL, text=search_response(page_info="9999:0:10"))
        page = gdapi.search_levels_page(query="x")
        assert page.total == 9999
        assert page.total_is_capped is True

    def test_short_page_info_falls_back_to_defaults(self, stub_requests: Any) -> None:
        """分页段不足 3 段时用默认值：total=0、offset=page*10、page_size=10。"""
        stub_requests.post(GD_LEVELS_URL, text=search_response(page_info="153:20"))
        page = gdapi.search_levels_page(query="x", page=4)
        assert (page.total, page.offset, page.page_size) == (0, 40, 10)

    def test_non_numeric_page_info_falls_back_to_defaults(
        self, stub_requests: Any
    ) -> None:
        """三段都在但不是数字时同样退回默认值，而且是**整组**退回，不会只填一半。"""
        stub_requests.post(GD_LEVELS_URL, text=search_response(page_info="a:b:c"))
        page = gdapi.search_levels_page(query="x", page=3)
        assert (page.total, page.offset, page.page_size) == (0, 30, 10)

    def test_partially_numeric_page_info_falls_back_entirely(
        self, stub_requests: Any
    ) -> None:
        """前两段是数字、第三段不是 —— 整组一起退回默认值。"""
        stub_requests.post(GD_LEVELS_URL, text=search_response(page_info="153:20:x"))
        page = gdapi.search_levels_page(query="x", page=1)
        assert (page.total, page.offset, page.page_size) == (0, 10, 10)

    def test_zero_page_size_becomes_default(self, stub_requests: Any) -> None:
        """服务器给 page_size=0 时改用 GD_PAGE_SIZE，免得下游拿它做除数。"""
        stub_requests.post(GD_LEVELS_URL, text=search_response(page_info="5:0:0"))
        page = gdapi.search_levels_page(query="x")
        assert page.page_size == gdapi.GD_PAGE_SIZE

    def test_extra_page_info_segments_ignored(self, stub_requests: Any) -> None:
        stub_requests.post(GD_LEVELS_URL, text=search_response(page_info="5:0:10:99"))
        page = gdapi.search_levels_page(query="x")
        assert (page.total, page.offset, page.page_size) == (5, 0, 10)


class TestSearchLevelsErrorPaths:
    @pytest.mark.parametrize("page", [0, 5])
    def test_minus_one_is_an_empty_page(self, stub_requests: Any, page: int) -> None:
        """搜不到 / 翻页翻过头，服务器都给 -1，这里统一当空页，不抛异常。"""
        stub_requests.post(GD_LEVELS_URL, text="-1")
        result = gdapi.search_levels_page(query="nope", page=page)
        assert result.levels == []
        assert result.is_empty is True
        assert result.page == page
        assert result.total == 0
        # 注意：这条路径上的 offset 是 dataclass 默认的 0，不是 page*10
        assert result.offset == 0
        assert result.page_size == gdapi.GD_PAGE_SIZE

    def test_request_exception_returns_empty_page(self, stub_requests: Any) -> None:
        """网络挂了返回空页而不是抛异常，页码保留。"""
        stub_requests.post(GD_LEVELS_URL, requests.Timeout("boomlings 又死了"))
        result = gdapi.search_levels_page(query="x", page=2)
        assert result.is_empty is True
        assert result.page == 2

    def test_request_exception_is_retried(self, stub_requests: Any, monkeypatch) -> None:
        monkeypatch.setattr(http_transport.time, "sleep", lambda _seconds: None)
        stub_requests.post(GD_LEVELS_URL, requests.Timeout("boomlings 又死了"))

        result = gdapi.search_levels_page(query="x")

        assert result.is_empty is True
        assert len(stub_requests.calls) == boomlings.GD_RETRIES

    @pytest.mark.parametrize(
        "text",
        ["", "garbage", "a#b", "a#b#c"],
    )
    def test_too_few_sections_raise_valueerror(
        self, stub_requests: Any, text: str
    ) -> None:
        """段数不足 4 段（关卡#作者#歌曲#分页）时直接抛 ValueError。"""
        stub_requests.post(GD_LEVELS_URL, text=text)
        with pytest.raises(ValueError, match="响应格式不正确"):
            gdapi.search_levels_page(query="x")

    def test_exactly_four_sections_is_accepted(self, stub_requests: Any) -> None:
        """没有末尾 hash 段也能解析（只要凑够 4 段）。"""
        stub_requests.post(GD_LEVELS_URL, text=f"{LEVEL_A}#{CREATORS_RAW}##1:0:10")
        page = gdapi.search_levels_page(query="x")
        assert len(page.levels) == 1
        assert page.total == 1

    def test_empty_level_section_gives_no_levels(self, stub_requests: Any) -> None:
        """段数够但关卡段是空的 —— 空列表，不报错。"""
        stub_requests.post(GD_LEVELS_URL, text="###0:0:10#hash")
        page = gdapi.search_levels_page(query="x")
        assert page.levels == []
        assert page.is_empty is True


# ==========================================================================
# get_level_by_id / OFFICIAL_LEVELS
# ==========================================================================
class TestOfficialLevels:
    @pytest.mark.parametrize(
        ("level_id", "name", "official_song"),
        [
            (1, "Clubstep", 13),
            (2, "Theory of everything 2", 17),
            (3, "Deadlocked", 19),
        ],
    )
    def test_hardcoded_official_demons(
        self, level_id: int, name: str, official_song: int
    ) -> None:
        """三个官方 demon 是写死在模块里的假响应，import 期就解析好了。"""
        level = gdapi.OFFICIAL_LEVELS[level_id]
        assert level.level_id == level_id
        assert level.level_name == name
        assert level.official_song == official_song
        assert level.is_demon is True
        assert level.stars == 10
        assert level.length == 3
        assert level.is_plat() is False

    def test_official_level_song_lookup(self) -> None:
        assert gdapi.OFFICIAL_LEVELS[3].song_name == "Deadlocked"
        assert gdapi.OFFICIAL_LEVELS[3].song_author == "F-777"

    def test_official_level_description_decoded(self) -> None:
        assert gdapi.OFFICIAL_LEVELS[1].description.startswith(
            "This is the first official demon"
        )

    def test_official_demon_difficulty_renders_as_unknown(self) -> None:
        """三条假数据的字段 43 都写成 1，而 1 在难度表里是 "Unknown"。

        Clubstep / ToE2 / Deadlocked 现实里都是 Hard Demon，字段 43 应该是 0。
        看着是硬编码数据填错了，这里只钉住现状。
        """
        for level_id in (1, 2, 3):
            assert gdapi.OFFICIAL_LEVELS[level_id].demon_difficulty == 1
            assert gdapi.OFFICIAL_LEVELS[level_id].difficulty_label() == "Unknown Demon"

    @pytest.mark.parametrize("level_id", [1, 2, 3])
    def test_get_level_by_id_shortcuts_official(
        self, stub_requests: Any, level_id: int
    ) -> None:
        """官方关卡直接查表，一个请求都不发。"""
        result = gdapi.get_level_by_id(level_id)
        assert result is gdapi.OFFICIAL_LEVELS[level_id]
        assert stub_requests.calls == []


class TestGetLevelById:
    def test_returns_first_result(self, stub_requests: Any) -> None:
        """按 ID 搜其实是拿 ID 当关键词搜，取第一条。"""
        stub_requests.post(GD_LEVELS_URL, text=search_response())
        level = gdapi.get_level_by_id(10565740)
        assert level is not None
        assert level.level_id == 10565740
        assert stub_requests.calls[0]["data"]["str"] == "10565740"

    def test_not_found_returns_none(self, stub_requests: Any) -> None:
        stub_requests.post(GD_LEVELS_URL, text="-1")
        assert gdapi.get_level_by_id(999999999) is None

    def test_network_failure_falls_back_to_gdbrowser(
        self, stub_requests: Any, monkeypatch
    ) -> None:
        """boomlings 连不上时不再向上抛，而是尝试 GDBrowser。"""
        monkeypatch.setattr(http_transport.time, "sleep", lambda _seconds: None)
        stub_requests.post(GD_LEVELS_URL, requests.ConnectionError("no route"))
        seen: list[int] = []
        monkeypatch.setattr(
            gdapi.gdbrowserapi,
            "fetch_level_payload",
            seen.append,
        )

        assert gdapi.get_level_by_id(999999999) is None
        assert len(stub_requests.calls) == boomlings.GD_RETRIES
        assert seen == [999999999]

    def test_network_failure_can_recover_on_retry(
        self, stub_requests: Any, make_response: Any, monkeypatch
    ) -> None:
        monkeypatch.setattr(http_transport.time, "sleep", lambda _seconds: None)
        attempts = 0

        def flaky(**_kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise requests.Timeout("temporary outage")
            return make_response(200, text=search_response())

        stub_requests.post(GD_LEVELS_URL, flaky)

        level = gdapi.get_level_by_id(10565740)

        assert level is not None
        assert attempts == 2

    def test_search_is_unfiltered(self, stub_requests: Any) -> None:
        """只带 str，不带任何筛选参数（page 默认 0）。"""
        stub_requests.post(GD_LEVELS_URL, text="-1")
        gdapi.get_level_by_id(123)
        assert stub_requests.calls[0]["data"] == {
            "secret": GD_SECRET,
            "gameVersion": 22,
            "binaryVersion": 42,
            "type": 0,
            "page": 0,
            "gdw": 0,
            "str": "123",
        }


# ==========================================================================
# 用户相关接口
# ==========================================================================
class TestGetUserInfo:
    def test_ok(self, stub_requests: Any) -> None:
        stub_requests.post(GD_USERINFO_URL, text=USER_RESPONSE + "#hash#more")
        user = gdapi.get_user_info(503085)
        assert user is not None
        assert user.user_name == "Riot"
        assert user.account_id == 503085
        call = stub_requests.calls[0]
        assert call["url"] == GD_USERINFO_URL
        assert call["data"] == {"secret": GD_SECRET, "targetAccountID": "503085"}
        assert call["headers"] == {"User-Agent": boomlings.USER_AGENT}
        assert call["timeout"] == boomlings.GD_TIMEOUT

    def test_only_first_section_is_parsed(self, stub_requests: Any) -> None:
        """`#` 后面是校验段，不能混进 key:value 解析。"""
        stub_requests.post(GD_USERINFO_URL, text="1:Riot:2:1#1:NOTAUSER:2:2")
        user = gdapi.get_user_info(1)
        assert user is not None
        assert user.user_name == "Riot"

    def test_minus_one_returns_none(self, stub_requests: Any) -> None:
        stub_requests.post(GD_USERINFO_URL, text="-1")
        assert gdapi.get_user_info(1) is None

    @pytest.mark.parametrize(
        "text",
        ["", "garbage", "1:Riot:2:not-a-number", "1:Riot:2:1:55:1,oops"],
    )
    def test_invalid_response_returns_none(
        self, stub_requests: Any, text: str
    ) -> None:
        """空响应和无法解析的响应不能变成一个空的 GDUser。"""
        stub_requests.post(GD_USERINFO_URL, text=text)
        assert gdapi.get_user_info(1) is None

    def test_request_exception_returns_none(self, stub_requests: Any) -> None:
        stub_requests.post(GD_USERINFO_URL, requests.Timeout("timeout"))
        assert gdapi.get_user_info(1) is None


class TestSearchUser:
    def test_ok(self, stub_requests: Any) -> None:
        stub_requests.post(GD_USERS_URL, text=USER_RESPONSE + "#9:0:10")
        user = gdapi.search_user("Riot")
        assert user is not None
        assert user.user_name == "Riot"
        call = stub_requests.calls[0]
        assert call["url"] == GD_USERS_URL
        assert call["data"] == {"secret": GD_SECRET, "str": "Riot"}

    def test_minus_one_returns_none(self, stub_requests: Any) -> None:
        stub_requests.post(GD_USERS_URL, text="-1")
        assert gdapi.search_user("nobody") is None

    @pytest.mark.parametrize("text", ["", "garbage", "1:Riot:2:503085"])
    def test_invalid_response_returns_none(
        self, stub_requests: Any, text: str
    ) -> None:
        stub_requests.post(GD_USERS_URL, text=text)
        assert gdapi.search_user("Riot") is None

    def test_request_exception_returns_none(self, stub_requests: Any) -> None:
        stub_requests.post(GD_USERS_URL, requests.ConnectionError("down"))
        assert gdapi.search_user("Riot") is None


GDB_LEVEL = {
    "name": "cabbit",
    "id": "114502561",
    "description": "celeste be like",
    "author": "dpoopoop",
    "playerID": "82530172",
    "difficulty": "Extreme Demon",
    "downloads": 45616,
    "likes": 1249,
    "length": "Plat",
    "platformer": True,
    "stars": 10,
    "featured": True,
    "epic": False,
    "epicValue": 0,
    "gameVersion": "2.2",
    "version": 3,
    "copiedID": "0",
    "twoPlayer": False,
    "officialSong": 0,
    "customSong": "10010308",
    "coins": 1,
    "verifiedCoins": True,
    "starsRequested": 10,
    "ldm": False,
    "objects": 65535,
    "partialDiff": "demon-extreme",
    "songName": "War Machine",
    "songAuthor": "Dryskill",
}


class TestGDLevelFromGDBrowser:
    def test_maps_platformer_demon(self) -> None:
        level = GDLevel.from_gdbrowser(GDB_LEVEL)

        assert level.level_id == 114502561
        assert level.level_name == "cabbit"
        assert level.creator_name == "dpoopoop"
        assert level.player_id == 82530172
        assert level.is_demon is True
        assert level.is_plat() is True
        assert level.demon_difficulty == 6  # extreme
        assert level.stars == 10
        assert level.game_version == 22  # "2.2" on the wire
        assert level.downloads == 45616
        assert level.likes == 1249
        assert level.objects == 65535
        assert level.custom_song_id == 10010308
        assert level.song_info is not None
        assert level.song_info["name"] == "War Machine"
        assert level.rarity >= 1  # featured

    def test_maps_nondemon(self) -> None:
        level = GDLevel.from_gdbrowser(
            {
                "id": "1",
                "name": "Stereo Madness",
                "difficulty": "Easy",
                "stars": 2,
                "length": "Tiny",
                "gameVersion": "1.9",
            }
        )

        assert level.is_demon is False
        assert level.is_plat() is False
        assert level.demon_difficulty is None
        assert level.length == 0
        assert level.game_version == 19
        assert level.creator_name is None

    def test_demon_difficulty_names(self) -> None:
        table = {
            "demon-easy": 3,
            "demon-medium": 4,
            "demon-hard": 1,
            "demon-insane": 5,
            "demon-extreme": 6,
        }
        for partial, expected in table.items():
            level = GDLevel.from_gdbrowser(
                {"id": "1", "name": "x", "difficulty": "Demon",
                 "partialDiff": partial, "stars": 10}
            )
            assert level.demon_difficulty == expected, partial

    def test_missing_fields_do_not_raise(self) -> None:
        level = GDLevel.from_gdbrowser({"id": 42})

        assert level.level_id == 42
        assert level.stars == 0
        assert level.game_version == 0
        assert level.downloads == 0


class TestGetUserByName:
    def test_chains_search_then_info(self, stub_requests: Any) -> None:
        """先按名字搜到 account_id，再用 account_id 拉完整资料。"""
        stub_requests.post(GD_USERS_URL, text="1:Riot:2:503085:16:777#9:0:10")
        stub_requests.post(GD_USERINFO_URL, text=USER_RESPONSE + "#hash")
        user = gdapi.get_user_by_name("Riot")
        assert user is not None
        assert user.diamonds == 8763  # 只有第二次请求的完整响应里才有
        assert stub_requests.urls == [GD_USERS_URL, GD_USERINFO_URL]
        # 第二次请求用的是搜索结果里的 account_id（字段 16），不是 user_id（字段 2）
        assert stub_requests.calls[1]["data"]["targetAccountID"] == "777"

    def test_search_miss_short_circuits(self, stub_requests: Any, monkeypatch) -> None:
        """搜不到就不发第二个请求，但仍会问一次 GDBrowser。"""
        stub_requests.post(GD_USERS_URL, text="-1")
        seen: list[str] = []
        monkeypatch.setattr(
            gdapi.gdbrowserapi,
            "fetch_profile_payload",
            seen.append,
        )
        assert gdapi.get_user_by_name("nobody") is None
        assert stub_requests.urls == [GD_USERS_URL]
        assert seen == ["nobody"]

    def test_info_failure_returns_none(self, stub_requests: Any, monkeypatch) -> None:
        stub_requests.post(GD_USERS_URL, text="1:Riot:2:1:16:777#9:0:10")
        stub_requests.post(GD_USERINFO_URL, text="-1")
        monkeypatch.setattr(
            gdapi.gdbrowserapi, "fetch_profile_payload", lambda _name: None
        )
        assert gdapi.get_user_by_name("Riot") is None

    def test_bare_1005_falls_back_to_gdbrowser(
        self, stub_requests: Any, monkeypatch
    ) -> None:
        """Boomlings answers 1005 when the caller IP is blocked."""
        stub_requests.post(GD_USERS_URL, text="1005")
        monkeypatch.setattr(
            gdapi.gdbrowserapi,
            "fetch_profile_payload",
            lambda _name: GDB_USER_PROFILE,
        )
        user = gdapi.get_user_by_name("Riot")
        assert user is not None
        assert user.account_id == 777
        assert user.user_name == "Riot"

    def test_cloudflare_1005_page_falls_back(
        self, stub_requests: Any, monkeypatch
    ) -> None:
        """Cloudflare block pages must not be parsed as user records."""
        stub_requests.post(
            GD_USERS_URL,
            text="<title>Error 1005 | www.boomlings.com | Cloudflare</title>",
        )
        monkeypatch.setattr(
            gdapi.gdbrowserapi, "fetch_profile_payload", lambda _name: None
        )
        assert gdapi.get_user_by_name("Riot") is None

    def test_1005_in_username_is_not_a_block(self, stub_requests: Any) -> None:
        """A valid name containing 1005 must still go through normal parsing."""
        stub_requests.post(GD_USERS_URL, text="1:player1005:2:1:16:777#9:0:10")
        stub_requests.post(GD_USERINFO_URL, text=USER_RESPONSE + "#hash")
        assert gdapi.get_user_by_name("player1005") is not None


class TestGDUserFromGDBrowser:
    def test_maps_profile_fields(self) -> None:
        user = GDUser.from_gdbrowser(GDB_USER_PROFILE)

        assert user.user_name == "Riot"
        assert user.account_id == 777
        assert user.user_id == 503085
        assert user.stars == 25554
        assert user.moons == 1024
        assert user.demons_count == 1502
        assert user.diamonds == 8763
        assert user.creator_points == 1085
        assert user.follower_count == 9
        assert user.user_coins == 9432
        assert user.secret_coins == 149
        assert user.global_rank == 112
        assert user.is_registered is True
        assert user.acc_glow == 1
        assert user.acc_bird == 11  # GDBrowser calls the ufo "ufo"
        assert user.acc_swing == 2

    def test_breakdown_order_matches_boomlings(self) -> None:
        """gduser 的输出按 boomlings 的顺序下标取值，顺序错了就是张冠李戴。"""
        user = GDUser.from_gdbrowser(GDB_USER_PROFILE)

        assert user.demons_breakdown == [
            100, 200, 300, 400, 500,   # classic easy..extreme
            10, 20, 30, 40, 50,        # platformer easy..extreme
            6,                         # weekly
            7,                         # gauntlet
        ]
        assert user.classic_levels == [1, 2, 3, 4, 5, 6, 7, 8]
        assert user.platformer_levels == [9, 10, 11, 12, 13, 14]

    def test_missing_breakdown_blocks_become_zeros(self) -> None:
        user = GDUser.from_gdbrowser({"username": "x", "accountID": "1"})

        assert user.demons_breakdown == [0] * 12
        assert user.classic_levels == [0] * 8
        assert user.platformer_levels == [0] * 6
        assert user.follower_count == 0


# ==========================================================================
# aredlapi
# ==========================================================================
AREDL_SAMPLE: dict[str, Any] = {
    "id": "94fddf8f-5edf-4db6-8ba7-9106d5b67d08",
    "name": "Society",
    "position": 1,
    "points": 5000,
    "status": "MainList",
    "level_id": 127323087,
    "two_player": False,
    "tags": ["2.2", "Long", "NONG"],
    "description": "The sequel to Escalator.",
    "song": None,
    "edel_enjoyment": None,
    "is_edel_pending": False,
    "gddl_tier": 39.0,
    "nlw_tier": None,
}
AREDL_KEYS = tuple(AREDL_SAMPLE)


def aredl_dict_payload(**over: Any) -> dict[str, Any]:
    """造一条 AREDL 关卡 json（旧形状，带 description 键）。"""
    data = dict(AREDL_SAMPLE)
    data.update(over)
    return data


@pytest.fixture
def aredl_globals() -> Any:
    """快照 aredlapi 的模块级全局，测完原样还回去。

    这些全局是 import 期 `load_from_cache_only()` 填好的，别的测试文件
    （以及 gdlevelsearch 本身）都拿着同一份引用，不还原会污染整轮测试。
    """
    saved_aredl = list(aredlapi.aredllevels)
    saved_arepl = list(aredlapi.arepllevels)
    saved_dict = dict(aredlapi.aredl_dict)
    saved_positions = dict(aredlapi.aredl_position_dict)
    saved_solo = dict(aredlapi.aredl_solo_dict)
    saved_two_player = dict(aredlapi.aredl_two_player_dict)
    saved_lists = dict(aredlapi._level_lists)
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
        aredlapi._level_lists.clear()
        aredlapi._level_lists.update(saved_lists)
        aredlapi.aredl_max_position = saved_max


@pytest.fixture
def aredl_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 aredlapi 的数据目录挪到 tmp_path，绝对不能写进仓库工作区。"""
    workdir = tmp_path / "aredl_data"
    workdir.mkdir()
    monkeypatch.setattr(aredlapi, "WORK_FOLDER", workdir)
    return workdir


def write_cache(path: Path, levels: list[dict[str, Any]], age_seconds: float) -> None:
    """写一份 age_seconds 秒前生成的缓存文件。"""
    payload = {"timestamp": time.time() - age_seconds, "levels": levels}
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestAREDLLevel:
    def test_every_key_lands_on_the_attribute_of_the_same_name(self) -> None:
        """14 个键原样落到同名属性上；可空字段填了值也要留住。

        照着 AREDL_SAMPLE 的键走，样本加一个字段这里自动跟着校验。
        """
        payloads = [
            AREDL_SAMPLE,
            # 五个可空字段全部填上真值，确认不是被写死成 None
            aredl_dict_payload(
                status="legacy",
                song=489111,
                edel_enjoyment=42.5,
                is_edel_pending=True,
                nlw_tier="Top Extreme",
            ),
        ]
        for payload in payloads:
            level = AREDLLevel(payload)
            for key in AREDL_KEYS:
                assert getattr(level, key) == payload[key], key

    def test_to_dict_round_trip(self) -> None:
        """to_dict 出来的 14 个键正好能再喂回构造函数。"""
        level = AREDLLevel(AREDL_SAMPLE)
        dumped = level.to_dict()
        assert set(dumped) == set(AREDL_KEYS)
        assert AREDLLevel(dumped).to_dict() == dumped
        assert dumped is not level.__dict__

    @pytest.mark.parametrize(
        "missing", [key for key in AREDL_KEYS if key != "description"]
    )
    def test_any_missing_key_raises(self, missing: str) -> None:
        """除 description 外其余键都用 [] 硬取，缺任何一个都是 KeyError。"""
        payload = dict(AREDL_SAMPLE)
        del payload[missing]
        with pytest.raises(KeyError, match=missing):
            AREDLLevel(payload)

    def test_missing_description_is_allowed(self) -> None:
        """2026-12 上游把 description / publisher_id 从列表接口移除了。

        AREDL 和 AREPL 的列表响应里都不再有 description，还要求这个键会把
        整张榜判成解析失败、只能一直吃旧快照。
        """
        payload = dict(AREDL_SAMPLE)
        del payload["description"]
        payload["requires_raw_footage"] = False
        payload["nlw_tier_estimate"] = None
        level = AREDLLevel(payload)
        assert level.description is None
        assert level.level_id == AREDL_SAMPLE["level_id"]


class TestFetchAredlLevels:
    def test_ok(self, stub_requests: Any) -> None:
        payload = [
            aredl_dict_payload(),
            aredl_dict_payload(position=2, level_id=119544028, name="Thinking Space II"),
        ]
        stub_requests.get(AREDL_URL, json_data=payload)
        levels = aredlapi.fetch_aredl_levels()
        assert [lv.level_id for lv in levels] == [127323087, 119544028]
        assert all(isinstance(lv, AREDLLevel) for lv in levels)
        call = stub_requests.calls[0]
        assert call["method"] == "GET"
        assert call["url"] == AREDL_URL
        assert call["headers"] == {"Content-Type": "application/json"}
        assert call["timeout"] == aredlapi.AREDL_TIMEOUT

    def test_empty_list(self, stub_requests: Any) -> None:
        stub_requests.get(AREDL_URL, json_data=[])
        assert aredlapi.fetch_aredl_levels() == []

    @pytest.mark.parametrize("status", [404, 429, 500, 503])
    def test_non_200_returns_empty(self, stub_requests: Any, status: int) -> None:
        """非 200 直接返回空列表，连 json() 都不碰。"""
        stub_requests.get(AREDL_URL, status_code=status)
        assert aredlapi.fetch_aredl_levels() == []

    @pytest.mark.parametrize(
        "exc",
        [requests.Timeout("timeout"), requests.ConnectionError("dns"), requests.RequestException("?")],
    )
    def test_request_exception_returns_empty(
        self, stub_requests: Any, exc: Exception
    ) -> None:
        stub_requests.get(AREDL_URL, exc)
        assert aredlapi.fetch_aredl_levels() == []

    def test_retry_budget_is_shared(self, stub_requests: Any, monkeypatch) -> None:
        """失败就是失败，不重试 —— 只发一次请求。"""
        stub_requests.get(AREDL_URL, requests.Timeout("timeout"))
        monkeypatch.setattr(http_transport.time, "sleep", lambda _seconds: None)
        aredlapi.fetch_aredl_levels()
        assert len(stub_requests.calls) == http_transport.DEFAULT_POLICY.attempts

    def test_one_bad_row_does_not_drop_the_whole_chart(
        self, stub_requests: Any
    ) -> None:
        """上游某个字段改名时，坏行跳过，好行照收。

        以前是列表推导整份解析，一处 KeyError 就让当天的榜单更新静默失败。
        """
        bad = aredl_dict_payload(level_id=2)
        del bad["tags"]
        stub_requests.get(
            AREDL_URL,
            json_data=[aredl_dict_payload(level_id=1), bad, aredl_dict_payload(level_id=3)],
        )

        assert [lv.level_id for lv in aredlapi.fetch_aredl_levels()] == [1, 3]

    def test_skipped_row_keeps_the_previous_snapshot_entry(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        """没能解析的那一条，用上一份快照里的同名 ID 顶上，而不是整条消失。"""
        cache = aredl_workdir / "aredl_levels.json"
        write_cache(
            cache,
            [
                aredl_dict_payload(level_id=1, name="old-1"),
                aredl_dict_payload(level_id=2, name="old-2"),
            ],
            age_seconds=25 * 3600,
        )
        bad = aredl_dict_payload(level_id=2, name="new-2")
        del bad["tags"]
        stub_requests.get(
            AREDL_URL, json_data=[aredl_dict_payload(level_id=1, name="new-1"), bad]
        )

        levels = aredlapi.get_aredl_levels()

        assert [(lv.level_id, lv.name) for lv in levels] == [
            (1, "new-1"),
            (2, "old-2"),
        ]
        saved = json.loads(cache.read_text(encoding="utf-8"))
        assert [(row["level_id"], row["name"]) for row in saved["levels"]] == [
            (1, "new-1"),
            (2, "old-2"),
        ]


class TestFetchAreplLevels:
    def test_uses_the_arepl_endpoint(self, stub_requests: Any) -> None:
        """AREPL 是另一个 URL（platformer 榜），别和 AREDL 搞混。"""
        stub_requests.get(AREPL_URL, json_data=[aredl_dict_payload(level_id=42)])
        levels = aredlapi.fetch_arepl_levels()
        assert [lv.level_id for lv in levels] == [42]
        assert stub_requests.urls == [AREPL_URL]

    def test_non_200_returns_empty(self, stub_requests: Any) -> None:
        stub_requests.get(AREPL_URL, status_code=500)
        assert aredlapi.fetch_arepl_levels() == []

    def test_request_exception_returns_empty(self, stub_requests: Any) -> None:
        stub_requests.get(AREPL_URL, requests.Timeout("timeout"))
        assert aredlapi.fetch_arepl_levels() == []


class TestGetAredlLevels:
    def test_fresh_cache_skips_network(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        """24 小时内的缓存直接用，一个请求都不发。"""
        write_cache(
            aredl_workdir / "aredl_levels.json", [aredl_dict_payload()], age_seconds=60
        )
        levels = aredlapi.get_aredl_levels()
        assert [lv.level_id for lv in levels] == [127323087]
        assert stub_requests.calls == []

    def test_expired_cache_refetches_and_rewrites(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        """超过 24 小时就重新拉，并把新数据连同新时间戳写回去。"""
        cache = aredl_workdir / "aredl_levels.json"
        write_cache(cache, [aredl_dict_payload(name="stale")], age_seconds=25 * 3600)
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(name="fresh")])

        before = time.time()
        levels = aredlapi.get_aredl_levels()

        assert [lv.name for lv in levels] == ["fresh"]
        saved = json.loads(cache.read_text(encoding="utf-8"))
        assert saved["timestamp"] >= before
        assert [lv["name"] for lv in saved["levels"]] == ["fresh"]
        assert set(saved["levels"][0]) == set(AREDL_KEYS)

    def test_missing_timestamp_counts_as_expired(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        cache = aredl_workdir / "aredl_levels.json"
        cache.write_text(json.dumps({"levels": [aredl_dict_payload()]}), encoding="utf-8")
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(name="fresh")])
        assert [lv.name for lv in aredlapi.get_aredl_levels()] == ["fresh"]

    def test_zero_timestamp_counts_as_expired(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        """timestamp=0 是 falsy，一样当过期处理。"""
        cache = aredl_workdir / "aredl_levels.json"
        cache.write_text(
            json.dumps({"timestamp": 0, "levels": [aredl_dict_payload()]}),
            encoding="utf-8",
        )
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(name="fresh")])
        assert [lv.name for lv in aredlapi.get_aredl_levels()] == ["fresh"]

    def test_corrupt_cache_counts_as_expired(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        """缓存文件坏了不能把整个流程带崩，当过期重新拉。"""
        (aredl_workdir / "aredl_levels.json").write_text("{not json", encoding="utf-8")
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(name="fresh")])
        assert [lv.name for lv in aredlapi.get_aredl_levels()] == ["fresh"]

    def test_no_cache_file_fetches(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload()])
        assert len(aredlapi.get_aredl_levels()) == 1
        assert (aredl_workdir / "aredl_levels.json").exists()

    def test_empty_fetch_does_not_write_cache(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        """拉到 0 条时不写文件，免得把好缓存覆盖成空的。"""
        stub_requests.get(AREDL_URL, json_data=[])
        assert aredlapi.get_aredl_levels() == []
        assert not (aredl_workdir / "aredl_levels.json").exists()

    def test_failed_fetch_leaves_stale_cache_intact(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        cache = aredl_workdir / "aredl_levels.json"
        write_cache(cache, [aredl_dict_payload(name="stale")], age_seconds=25 * 3600)
        stub_requests.get(AREDL_URL, requests.Timeout("timeout"))
        assert [level.name for level in aredlapi.get_aredl_levels()] == ["stale"]
        saved = json.loads(cache.read_text(encoding="utf-8"))
        assert [lv["name"] for lv in saved["levels"]] == ["stale"]

    def test_shrunk_fetch_does_not_overwrite_the_cache(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        """上游只回一条而本地有十份时，不能把缓存覆写成这一条。

        publish() 有 MIN_KEEP_RATIO 下限保护，但 aredl 自己写自己的文件，
        绕过了那套保护；对齐之后才不会再出现「磁盘上只剩 1 条」。
        """
        cache = aredl_workdir / "aredl_levels.json"
        write_cache(
            cache,
            [aredl_dict_payload(level_id=i, name=f"old-{i}") for i in range(10)],
            age_seconds=25 * 3600,
        )
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(level_id=0, name="only")])

        levels = aredlapi.get_aredl_levels()

        assert [lv.name for lv in levels] == [f"old-{i}" for i in range(10)]
        saved = json.loads(cache.read_text(encoding="utf-8"))
        assert len(saved["levels"]) == 10


class TestGetAreplLevels:
    def test_fresh_cache_skips_network(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        write_cache(
            aredl_workdir / "arepl_levels.json",
            [aredl_dict_payload(level_id=555)],
            age_seconds=60,
        )
        assert [lv.level_id for lv in aredlapi.get_arepl_levels()] == [555]
        assert stub_requests.calls == []

    def test_expired_cache_refetches(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        cache = aredl_workdir / "arepl_levels.json"
        write_cache(cache, [aredl_dict_payload(name="stale")], age_seconds=25 * 3600)
        stub_requests.get(AREPL_URL, json_data=[aredl_dict_payload(name="fresh")])
        assert [lv.name for lv in aredlapi.get_arepl_levels()] == ["fresh"]
        assert json.loads(cache.read_text(encoding="utf-8"))["levels"][0]["name"] == "fresh"

    def test_empty_fetch_does_not_write_cache(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        stub_requests.get(AREPL_URL, json_data=[])
        assert aredlapi.get_arepl_levels() == []
        assert not (aredl_workdir / "arepl_levels.json").exists()

    def test_failed_fetch_keeps_stale_cache_in_memory(
        self, stub_requests: Any, aredl_workdir: Path
    ) -> None:
        write_cache(
            aredl_workdir / "arepl_levels.json",
            [aredl_dict_payload(name="stale")],
            age_seconds=25 * 3600,
        )
        stub_requests.get(AREPL_URL, requests.Timeout("timeout"))

        assert [level.name for level in aredlapi.get_arepl_levels()] == ["stale"]


class TestReload:
    def test_offline_reload_never_touches_the_network(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """`*gdsearch_manage` 的「重载」对用户承诺不抓网络数据。

        缓存过期时 reload() 会自己去抓，所以管理命令必须走 allow_network=False。
        """
        write_cache(
            aredl_workdir / "aredl_levels.json",
            [aredl_dict_payload(level_id=11)],
            age_seconds=25 * 3600,
        )
        write_cache(
            aredl_workdir / "arepl_levels.json",
            [aredl_dict_payload(level_id=22)],
            age_seconds=25 * 3600,
        )

        aredlapi.reload(allow_network=False)

        assert stub_requests.calls == []
        assert [lv.level_id for lv in aredlapi.aredllevels] == [11]
        assert [lv.level_id for lv in aredlapi.arepllevels] == [22]

    def test_offline_reload_keeps_memory_when_cache_is_missing(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """离线且没有缓存文件时，不能顺手把内存里的数据清空。"""
        aredlapi.aredllevels[:] = [AREDLLevel(aredl_dict_payload(level_id=7))]

        aredlapi.reload(allow_network=False)

        assert [lv.level_id for lv in aredlapi.aredllevels] == [7]
        assert stub_requests.calls == []

    def test_force_refetches_even_when_cache_is_fresh(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """*gdsearch_aredl_update 要跳过 24 小时窗口强制抓一次。"""
        write_cache(
            aredl_workdir / "aredl_levels.json",
            [aredl_dict_payload(level_id=100, name="cached")],
            age_seconds=60,
        )
        write_cache(
            aredl_workdir / "arepl_levels.json",
            [aredl_dict_payload(level_id=200, name="cached")],
            age_seconds=60,
        )
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(level_id=100, name="fresh")])
        stub_requests.get(AREPL_URL, json_data=[aredl_dict_payload(level_id=200, name="fresh")])

        assert aredlapi.reload(force=True) is True
        assert [lv.name for lv in aredlapi.aredllevels] == ["fresh"]
        assert [lv.name for lv in aredlapi.arepllevels] == ["fresh"]

    def test_force_reload_reports_false_when_fetch_fails(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """强制刷新失败时返回 False，命令才能提示用户而不是假装成功。"""
        write_cache(
            aredl_workdir / "aredl_levels.json",
            [aredl_dict_payload(level_id=100, name="cached")],
            age_seconds=60,
        )
        write_cache(
            aredl_workdir / "arepl_levels.json",
            [aredl_dict_payload(level_id=200, name="cached")],
            age_seconds=60,
        )
        stub_requests.get(AREDL_URL, requests.Timeout("timeout"))
        stub_requests.get(AREPL_URL, requests.Timeout("timeout"))

        assert aredlapi.reload(force=True) is False
        assert [lv.name for lv in aredlapi.aredllevels] == ["cached"]
        assert [lv.name for lv in aredlapi.arepllevels] == ["cached"]

    def test_rebuilds_globals_in_place(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """必须原地改 list/dict —— 别的模块是 `from .aredlapi import aredllevels` 拿的引用。"""
        levels_obj = aredlapi.aredllevels
        plat_obj = aredlapi.arepllevels
        dict_obj = aredlapi.aredl_dict

        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(level_id=100)])
        stub_requests.get(AREPL_URL, json_data=[aredl_dict_payload(level_id=200)])
        aredlapi.reload()

        assert aredlapi.aredllevels is levels_obj
        assert aredlapi.arepllevels is plat_obj
        assert aredlapi.aredl_dict is dict_obj
        assert [lv.level_id for lv in aredlapi.aredllevels] == [100]
        assert [lv.level_id for lv in aredlapi.arepllevels] == [200]
        assert set(aredlapi.aredl_dict) == {100, 200}

    def test_duplicate_level_id_keeps_the_higher_placement(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """同一个 level_id 出现两次（2P 版本）时保留排位靠前的那条。"""
        stub_requests.get(
            AREDL_URL,
            json_data=[
                aredl_dict_payload(level_id=100, position=1, name="solo"),
                aredl_dict_payload(level_id=100, position=50, name="2p", two_player=True),
            ],
        )
        stub_requests.get(AREPL_URL, json_data=[])
        aredlapi.reload()
        assert len(aredlapi.aredllevels) == 2
        assert aredlapi.aredl_dict[100].name == "solo"
        assert aredlapi.aredl_dict[100].position == 1

    def test_arepl_does_not_override_aredl(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """AREDL 先入字典，AREPL 里同 ID 的条目不覆盖，只补新的。"""
        stub_requests.get(
            AREDL_URL, json_data=[aredl_dict_payload(level_id=100, name="from-aredl")]
        )
        stub_requests.get(
            AREPL_URL,
            json_data=[
                aredl_dict_payload(level_id=100, name="from-arepl"),
                aredl_dict_payload(level_id=300, name="plat-only"),
            ],
        )
        aredlapi.reload()
        assert aredlapi.aredl_dict[100].name == "from-aredl"
        assert aredlapi.aredl_dict[300].name == "plat-only"

    def test_total_failure_empties_everything(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """两个源都拉失败时全局会被清空 —— 旧数据不会保留。"""
        stub_requests.get(AREDL_URL, requests.Timeout("timeout"))
        stub_requests.get(AREPL_URL, requests.Timeout("timeout"))
        aredlapi.reload()
        assert aredlapi.aredllevels == []
        assert aredlapi.arepllevels == []
        assert aredlapi.aredl_dict == {}


class TestLoadFromCacheOnly:
    def test_loads_both_caches_without_network(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """启动路径：只读盘，绝不联网（时间戳新不新都读）。"""
        write_cache(
            aredl_workdir / "aredl_levels.json",
            [aredl_dict_payload(level_id=100)],
            age_seconds=99 * 3600,
        )
        write_cache(
            aredl_workdir / "arepl_levels.json",
            [aredl_dict_payload(level_id=300)],
            age_seconds=99 * 3600,
        )
        aredlapi.load_from_cache_only()
        assert [lv.level_id for lv in aredlapi.aredllevels] == [100]
        assert [lv.level_id for lv in aredlapi.arepllevels] == [300]
        assert set(aredlapi.aredl_dict) == {100, 300}
        assert stub_requests.calls == []

    def test_missing_cache_leaves_globals_untouched(
        self, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """读不到缓存时直接返回，不清空已有数据（第二个文件缺失也算）。"""
        write_cache(
            aredl_workdir / "aredl_levels.json",
            [aredl_dict_payload(level_id=100)],
            age_seconds=0,
        )
        sentinel = AREDLLevel(aredl_dict_payload(level_id=42))
        aredlapi.aredllevels[:] = [sentinel]
        aredlapi.arepllevels[:] = []
        aredlapi.aredl_dict.clear()
        aredlapi.aredl_dict[42] = sentinel

        aredlapi.load_from_cache_only()  # arepl_levels.json 不存在

        assert aredlapi.aredllevels == [sentinel]
        assert aredlapi.aredl_dict == {42: sentinel}

    def test_corrupt_cache_leaves_globals_untouched(
        self, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        (aredl_workdir / "aredl_levels.json").write_text("{oops", encoding="utf-8")
        (aredl_workdir / "arepl_levels.json").write_text("{oops", encoding="utf-8")
        sentinel = AREDLLevel(aredl_dict_payload(level_id=42))
        aredlapi.aredllevels[:] = [sentinel]
        aredlapi.aredl_dict.clear()
        aredlapi.aredl_dict[42] = sentinel

        aredlapi.load_from_cache_only()

        assert aredlapi.aredllevels == [sentinel]
        assert aredlapi.aredl_dict == {42: sentinel}

    def test_cache_without_levels_key_gives_empty_globals(
        self, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """文件是合法 json 但没有 levels 键时按空处理（不抛异常）。"""
        for name in ("aredl_levels.json", "arepl_levels.json"):
            (aredl_workdir / name).write_text("{}", encoding="utf-8")
        aredlapi.load_from_cache_only()
        assert aredlapi.aredllevels == []
        assert aredlapi.aredl_dict == {}


class TestAredlRankPairIndex:
    """solo / 2P 两条排位的索引：渲染时要同时画出两个名次。"""

    def test_both_entries_are_indexed_separately(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        stub_requests.get(
            AREDL_URL,
            json_data=[
                aredl_dict_payload(level_id=100, position=83, name="solo"),
                aredl_dict_payload(
                    level_id=100, position=1059, name="2p", two_player=True
                ),
            ],
        )
        stub_requests.get(AREPL_URL, json_data=[])
        aredlapi.reload()

        solo, two_player = Aredl.getrankpair(100)

        assert solo is not None and solo.position == 83 and solo.two_player is False
        assert two_player is not None
        assert two_player.position == 1059
        assert two_player.two_player is True

    def test_2p_entry_can_outrank_the_solo_one(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """2P 名次比 solo 靠前时（DICHOTOMY），索引不能被 aredl_dict 的取舍带偏。"""
        stub_requests.get(
            AREDL_URL,
            json_data=[
                aredl_dict_payload(
                    level_id=100, position=10, name="2p", two_player=True
                ),
                aredl_dict_payload(level_id=100, position=11, name="solo"),
            ],
        )
        stub_requests.get(AREPL_URL, json_data=[])
        aredlapi.reload()

        assert aredlapi.aredl_dict[100].two_player is True
        solo, two_player = Aredl.getrankpair(100)
        assert solo is not None and solo.position == 11
        assert two_player is not None and two_player.position == 10

    def test_solo_only_level_has_no_2p_entry(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(level_id=100)])
        stub_requests.get(AREPL_URL, json_data=[])
        aredlapi.reload()

        solo, two_player = Aredl.getrankpair(100)

        assert solo is not None and solo.position == 1
        assert two_player is None

    def test_arepl_entries_stay_out_of_the_pair_index(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """AREPL 自己一套编号，混进来会让 2P 名次指向错误的榜。"""
        stub_requests.get(AREDL_URL, json_data=[])
        stub_requests.get(
            AREPL_URL,
            json_data=[aredl_dict_payload(level_id=300, two_player=True)],
        )
        aredlapi.reload()

        assert Aredl.getrankpair(300) == (None, None)

    def test_startup_cache_fills_the_pair_index(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """启动只读缓存时也要建好索引，否则重启后第一张图就少了 2P 名次。"""
        write_cache(
            aredl_workdir / "aredl_levels.json",
            [
                aredl_dict_payload(level_id=100, position=83),
                aredl_dict_payload(level_id=100, position=1059, two_player=True),
            ],
            age_seconds=0,
        )
        write_cache(aredl_workdir / "arepl_levels.json", [], age_seconds=0)
        aredlapi.load_from_cache_only()

        solo, two_player = Aredl.getrankpair(100)
        assert solo is not None and solo.position == 83
        assert two_player is not None and two_player.position == 1059
        assert stub_requests.calls == []

    def test_reload_clears_stale_pairs(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """空榜也要把旧的 2P 索引清掉，不能留着上一轮的名次。"""
        stale = AREDLLevel(aredl_dict_payload(level_id=100, two_player=True))
        aredlapi.aredl_solo_dict[100] = stale
        aredlapi.aredl_two_player_dict[100] = stale

        stub_requests.get(AREDL_URL, json_data=[])
        stub_requests.get(AREPL_URL, json_data=[])
        aredlapi.reload()

        assert aredlapi.aredl_solo_dict == {}
        assert aredlapi.aredl_two_player_dict == {}
        assert Aredl.getrankpair(100) == (None, None)


class TestAredlGetLevelById:
    def test_dict_hit(self, aredl_globals: Any) -> None:
        level = AREDLLevel(aredl_dict_payload(level_id=100))
        aredlapi.aredl_dict.clear()
        aredlapi.aredl_dict[100] = level
        assert Aredl.getlevelbyid(100) is level

    def test_dict_wins_over_list(self, aredl_globals: Any) -> None:
        from_dict = AREDLLevel(aredl_dict_payload(level_id=100, name="dict"))
        from_list = AREDLLevel(aredl_dict_payload(level_id=100, name="list"))
        aredlapi.aredl_dict.clear()
        aredlapi.aredl_dict[100] = from_dict
        aredlapi.aredllevels[:] = [from_list]
        assert Aredl.getlevelbyid(100) is from_dict

    def test_miss_returns_none(self, aredl_globals: Any) -> None:
        aredlapi.aredl_dict.clear()
        aredlapi.aredllevels[:] = [AREDLLevel(aredl_dict_payload(level_id=100))]
        assert Aredl.getlevelbyid(999) is None

    def test_arepl_only_level_is_reachable(self, aredl_globals: Any) -> None:
        """platformer 榜的关卡是通过 aredl_dict 暴露的（aredllevels 里没有）。"""
        plat = AREDLLevel(aredl_dict_payload(level_id=300))
        aredlapi.aredl_dict.clear()
        aredlapi.aredl_dict[300] = plat
        aredlapi.aredllevels[:] = []
        aredlapi.arepllevels[:] = [plat]
        assert Aredl.getlevelbyid(300) is plat


class TestAredlDescriptionDetail:
    """列表接口不再带 description；渲染时按需从详情接口补一次。"""

    SOLO_URL = AREDL_URL + "/100"
    TWO_PLAYER_URL = AREDL_URL + "/100_2p"

    def test_solo_detail_returns_description(self, stub_requests: Any) -> None:
        stub_requests.get(
            self.SOLO_URL,
            json_data={"level_id": 100, "two_player": False, "description": "solo-desc"},
        )

        assert aredlapi.fetch_description(100) == "solo-desc"
        assert stub_requests.urls == [self.SOLO_URL]

    def test_two_player_tries_solo_detail_first(self, stub_requests: Any) -> None:
        stub_requests.get(
            self.SOLO_URL,
            json_data={"level_id": 100, "two_player": False, "description": "solo-desc"},
        )

        assert aredlapi.fetch_description(100, two_player=True) == "solo-desc"
        assert stub_requests.urls == [self.SOLO_URL]

    def test_two_player_falls_back_to_the_2p_detail(self, stub_requests: Any) -> None:
        """只有 2P 版本的关卡 solo 路径是 404，要再试一次 _2p。"""
        stub_requests.get(self.SOLO_URL, status_code=404, json_data={})
        stub_requests.get(
            self.TWO_PLAYER_URL,
            json_data={"level_id": 100, "two_player": True, "description": "2p-desc"},
        )

        assert aredlapi.fetch_description(100, two_player=True) == "2p-desc"
        assert stub_requests.urls == [self.SOLO_URL, self.TWO_PLAYER_URL]

    def test_rejects_a_row_for_another_level(self, stub_requests: Any) -> None:
        """小 id 可能被上游当成名次解析，返回别的关卡时必须丢弃。"""
        stub_requests.get(
            self.SOLO_URL,
            json_data={"level_id": 149, "two_player": False, "description": "wrong"},
        )

        assert aredlapi.fetch_description(100) is None

    def test_reload_records_the_source_list_for_arepl_entries(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        arepl_detail = AREPL_URL + "/300"
        stub_requests.get(AREDL_URL, json_data=[])
        stub_requests.get(
            AREPL_URL,
            json_data=[aredl_dict_payload(level_id=300, two_player=False)],
        )
        stub_requests.get(
            arepl_detail,
            json_data={"level_id": 300, "two_player": False, "description": "plat"},
        )
        aredlapi.reload()

        assert Aredl.getdescription(300) == "plat"
        assert arepl_detail in stub_requests.urls
        assert AREDL_URL + "/300" not in stub_requests.urls

    def test_confirmed_empty_description_returns_empty_string(
        self, stub_requests: Any
    ) -> None:
        stub_requests.get(
            self.SOLO_URL,
            json_data={"level_id": 100, "two_player": False, "description": None},
        )

        assert aredlapi.fetch_description(100) == ""

    def test_two_player_solo_empty_plus_2p_error_does_not_confirm_empty(
        self, stub_requests: Any
    ) -> None:
        stub_requests.get(
            self.SOLO_URL,
            json_data={"level_id": 100, "two_player": False, "description": None},
        )
        stub_requests.get(self.TWO_PLAYER_URL, status_code=502, json_data={})

        assert aredlapi.fetch_description(100, two_player=True) is None

    def test_missing_schema_fields_are_not_treated_as_confirmed_empty(
        self, stub_requests: Any
    ) -> None:
        stub_requests.get(self.SOLO_URL, json_data={"level_id": 100})

        assert aredlapi.fetch_description(100) is None

    def test_2p_empty_object_payload_does_not_poison_empty_cache(
        self, stub_requests: Any
    ) -> None:
        stub_requests.get(
            self.SOLO_URL,
            json_data={"level_id": 100, "two_player": False, "description": None},
        )
        stub_requests.get(self.TWO_PLAYER_URL, json_data={})

        assert aredlapi.fetch_description(100, two_player=True) is None


class TestAredlPositionIndex:
    """position -> level 索引和最大排名：*aredlrank 用它们做边界判断。"""

    def test_reload_builds_index_and_max_position(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        stub_requests.get(
            AREDL_URL,
            json_data=[
                aredl_dict_payload(level_id=100, position=1),
                aredl_dict_payload(level_id=200, position=2),
                aredl_dict_payload(level_id=300, position=42),
            ],
        )
        stub_requests.get(AREPL_URL, json_data=[])
        aredlapi.reload()

        assert aredlapi.aredl_position_dict is not None
        assert Aredl.getmaxposition() == 42
        assert Aredl.getlevelbyposition(2).level_id == 200
        assert Aredl.getlevelbyposition(3) is None

    def test_arepl_positions_do_not_move_the_bound(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """AREPL 自己一套编号，不能把 AREDL 的最大排名顶上去。"""
        stub_requests.get(AREDL_URL, json_data=[aredl_dict_payload(level_id=100, position=1)])
        stub_requests.get(
            AREPL_URL,
            json_data=[aredl_dict_payload(level_id=300, position=99)],
        )
        aredlapi.reload()

        assert Aredl.getmaxposition() == 1
        assert Aredl.getlevelbyposition(99) is None

    def test_startup_cache_builds_index_and_max_position(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        """启动路径也要建索引，否则重启后命令要等后台刷新才能用。"""
        write_cache(
            aredl_workdir / "aredl_levels.json",
            [
                aredl_dict_payload(level_id=100, position=1),
                aredl_dict_payload(level_id=200, position=7),
            ],
            age_seconds=0,
        )
        write_cache(aredl_workdir / "arepl_levels.json", [], age_seconds=0)
        aredlapi.load_from_cache_only()

        assert Aredl.getmaxposition() == 7
        assert Aredl.getlevelbyposition(7).level_id == 200
        assert stub_requests.calls == []

    def test_empty_list_reports_zero(
        self, stub_requests: Any, aredl_workdir: Path, aredl_globals: Any
    ) -> None:
        stub_requests.get(AREDL_URL, json_data=[])
        stub_requests.get(AREPL_URL, json_data=[])
        aredlapi.reload()

        assert Aredl.getmaxposition() == 0
        assert Aredl.getlevelbyposition(1) is None



@pytest.mark.parametrize(("num", "icon", "label"), [(10, 2, "easy"), (20, 3, "normal"), (0, 9, "insane")])
def test_non_demon_face_independent_of_reward(num, icon, label):
    from xiaozu_bot.plugins.gdlevelsearch.render.viewmodel import (
        FetchedData,
        _resolve_diff_and_fx,
    )

    level = make_level(stars=9, difficulty_numerator=num, difficulty_denominator=10,
                       is_demon=False, demon_difficulty=3, length=3)
    assert level.difficulty_label() == f"9⭐{label}"
    assert _resolve_diff_and_fx(FetchedData(71681909, gdlevel=level))[0].name == f"diffIcon_{icon}.png"
