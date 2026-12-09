import base64
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import unquote

import httpx
from nonebot import logger

from ..constants import HTTP_RETRY_STATUS_CODES
from . import cache, gdbrowserapi
from .http import RetryPolicy
from .http import request as http_request

DEMON_STARS = 10
LENGTH_PLAT = 5

# boomlings 是 RobTop 自己的服务器，经常半死不活。
# 网络请求必须带超时，一个卡住的连接能让调用方等到天荒地老。
# 8s 已经比正常响应（通常 <1s）宽出一个数量级；再长就等于让一条命令
# 替一次上游抖动买单。配合 GD_RETRY_POLICY 的两次尝试，单次调用最坏
# 约 16s，而不是原来 15s x 3 = 45s 的量级。
GD_TIMEOUT = 8
# 只有两次尝试：这个接口的失败几乎都是「服务器整体不可用」，
# 第 3 次重试换来的成功率远小于它带来的等待时间。
GD_RETRIES = 2
GD_RETRY_BACKOFF = 0.4
# 403 也重试一次：Cloudflare 的拒绝经常只在某一条出口上出现（直连被拒、
# 代理能过，或者反过来），http_client 的第二次尝试会自动换出口。
GD_RETRY_POLICY = RetryPolicy(
    attempts=GD_RETRIES,
    backoff=GD_RETRY_BACKOFF,
    retry_statuses=HTTP_RETRY_STATUS_CODES | frozenset({403}),
)
USER_AGENT = "" #似乎对于这个网站空ua更不容易被拦截

# GD 服务器一页固定给 10 条
GD_PAGE_SIZE = 10
# 响应里的 total 到这个数就是封顶了，不是真实条数。
# 实测：搜 bloodbath 不加筛选 total=9999，加 star=1 之后 total=5。
GD_TOTAL_CAP = 9999


class GDAPIUnavailable(RuntimeError):
    """Raised when the Geometry Dash level endpoint stays unreachable."""


class GDAPIBlocked(GDAPIUnavailable):
    """Raised when boomlings/Cloudflare rejects the server IP (error 1005)."""


def _raise_if_blocked(text: str, endpoint: str) -> None:
    """Distinguish an IP block from a normal "not found" response."""
    payload = text.strip()
    blocked = payload == "1005" or (
        "1005" in payload and "cloudflare" in payload.lower()
    )
    if blocked:
        raise GDAPIBlocked(
            f"{endpoint}: GD server blocked this IP (error 1005)"
        )


OFFICIAL_SONG_MAP = {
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


class GDLevel:
    """Geometry Dash 关卡数据类"""

    FIELD_MAP: Final = {
        1: ("level_id", int),
        2: ("level_name", str),
        3: ("description", "base64"),
        4: ("level_string", str),
        5: ("version", int),
        6: ("player_id", int),
        8: ("difficulty_denominator", int),
        9: ("difficulty_numerator", int),
        10: ("downloads", int),
        12: ("official_song", int),
        13: ("game_version", int),
        14: ("likes", int),
        15: ("length", int),
        17: ("is_demon", bool),
        18: ("stars", int),
        19: ("feature_score", int),
        25: ("is_auto", bool),
        27: ("password", str),
        28: ("upload_date", str),
        29: ("update_date", str),
        30: ("copied_id", int),
        31: ("is_two_player", bool),
        35: ("custom_song_id", int),
        36: ("extra_string", str),
        37: ("coins", int),
        38: ("verified_coins", bool),
        39: ("stars_requested", int),
        40: ("low_detail_mode", bool),
        41: ("daily_number", int),
        42: ("epic", int),
        43: ("demon_difficulty", int),
        44: ("is_gauntlet", bool),
        45: ("objects", int),
        46: ("editor_time", int),
        47: ("editor_time_copies", int),
        48: ("settings_string", str),
        52: ("song_ids", str),
        53: ("sfx_ids", str),
        54: ("unknown54", int),
        57: ("verification_time", int),
    }

    level_id: int
    level_name: str
    description: str
    level_string: str | None = None
    version: int
    player_id: int
    difficulty_denominator: int
    difficulty_numerator: int
    downloads: int
    official_song: int
    game_version: int
    likes: int
    length: int
    is_demon: bool
    stars: int = 0
    feature_score: int
    is_auto: bool
    password: str | None = None
    upload_date: str | None = None
    update_date: str | None = None
    copied_id: int
    is_two_player: bool
    custom_song_id: int
    extra_string: str
    coins: int
    verified_coins: bool
    stars_requested: int
    low_detail_mode: bool | None = None
    daily_number: int | None = None
    epic: int | None = None # The epic rating for the level. 0 = none, 1 = epic, 2 = legendary, 3 = mythic.
    demon_difficulty: int
    is_gauntlet: bool
    objects: int
    editor_time: int
    editor_time_copies: int
    song_ids: str | None = None # Comma-Separated List
    sfx_ids: str | None = None # Comma-Separated List
    verification_time: int | None = None

    creator_name: str | None = None
    song_info: dict[str, Any] | None = None

    # GDBrowser speaks human-readable names where boomlings uses the numeric
    # field codes, and it simply omits the fields nobody reads. These maps
    # translate back to the values the renderer already understands.
    _GDB_LENGTH: Final = {
        "tiny": 0,
        "short": 1,
        "medium": 2,
        "long": 3,
        "xl": 4,
        "plat": 5,
    }
    _GDB_DEMON: Final = {"hard": 1, "easy": 3, "medium": 4, "insane": 5, "extreme": 6}

    def __init__(self) -> None:
        for attr, _ in self.FIELD_MAP.values():
            setattr(self, attr, None)
        self.creator_name = None
        self.song_info = None

    @classmethod
    def from_gdbrowser(cls, payload: dict[str, Any]) -> "GDLevel":
        """Build a record from GDBrowser's JSON shape.

        Only the fields the renderer and search actually read are filled in;
        anything GDBrowser does not expose keeps GDLevel's None default so a
        wrong number is never invented.
        """
        instance = cls()

        def _int(key: str, default: int = 0) -> int:
            value = payload.get(key)
            try:
                return int(value)
            except (TypeError, ValueError):
                return default

        difficulty = str(payload.get("difficulty") or "")
        partial = str(payload.get("partialDiff") or "").lower()
        length_name = str(payload.get("length") or "").lower()
        demon_key = partial.removeprefix("demon-") if partial else ""

        instance.level_id = _int("id")
        instance.level_name = str(payload.get("name") or "")
        instance.description = str(payload.get("description") or "")
        instance.version = _int("version")
        instance.player_id = _int("playerID")
        instance.downloads = _int("downloads")
        instance.likes = _int("likes")
        instance.official_song = _int("officialSong")
        # GDBrowser reports "2.2"; GD's wire format uses 22 for the same thing.
        try:
            instance.game_version = round(
                float(payload.get("gameVersion") or 0) * 10
            )
        except (TypeError, ValueError):
            instance.game_version = 0
        instance.length = cls._GDB_LENGTH.get(length_name, 0)
        instance.is_demon = "demon" in difficulty.lower() or bool(demon_key)
        instance.stars = _int("stars")
        instance.feature_score = 1 if payload.get("featured") else 0
        instance.is_auto = difficulty.strip().lower() == "auto"
        instance.copied_id = _int("copiedID")
        instance.is_two_player = bool(payload.get("twoPlayer"))
        instance.custom_song_id = _int("customSong")
        instance.coins = _int("coins")
        instance.verified_coins = bool(payload.get("verifiedCoins"))
        instance.stars_requested = _int("starsRequested")
        instance.epic = _int("epicValue") or (1 if payload.get("epic") else 0)
        instance.demon_difficulty = (
            cls._GDB_DEMON.get(demon_key) if instance.is_demon else None
        )
        instance.is_gauntlet = False
        instance.objects = _int("objects")
        instance.editor_time = _int("editorTime")
        instance.editor_time_copies = 0
        instance.difficulty_denominator = 0
        instance.difficulty_numerator = 0
        instance.extra_string = ""
        instance.creator_name = str(payload.get("author") or "") or None

        if payload.get("platformer"):
            instance.length = LENGTH_PLAT
        if instance.custom_song_id:
            instance.song_info = {
                "id": instance.custom_song_id,
                "name": payload.get("songName") or "Unknown",
                "artist_name": payload.get("songAuthor") or "Unknown",
            }
        return instance

    @classmethod
    def from_server_response(cls, response: str) -> "GDLevel":
        """解析 key:value:key:value 字符串"""
        instance = cls()
        pairs = parse_server_key_value_pairs(response)
        for key, (attr, typ) in cls.FIELD_MAP.items():
            if key not in pairs:
                continue
            setattr(instance, attr, _parse_server_value(pairs[key], typ))
        return instance

    @property
    def song_id(self) -> int | None:
        """返回当前歌曲 ID：custom song 直接返回 custom_song_id，official song 返回负值。"""
        if self.custom_song_id and self.custom_song_id != 0:
            return self.custom_song_id
        if self.official_song is not None:
            return -self.official_song
        return None

    @property
    def song_name(self) -> Any:
        """返回歌曲名称的可读字符串，若无信息则返回 Unknown"""
        # 优先自定义歌曲
        if self.song_info:
            return self.song_info.get("name")
        # 用了自定义歌曲却拿不到 song_info（歌曲段里没这条）时，字段 12 通常是
        # 0，而 0 在 OFFICIAL_SONG_MAP 里正好是 Stereo Madness。直接查官方表
        # 会把每一首查不到信息的新曲都显示成 Stereo Madness，所以这里先返回
        # Unknown，交给上层去问 GDDL。
        if self.custom_song_id:
            return "Unknown"
        # 官方歌曲
        off_id = self.official_song
        # 部分关卡可能 custom_song_id 为 0 但官方歌曲空，需要检查
        if off_id is not None and off_id in OFFICIAL_SONG_MAP:
            name, _author = OFFICIAL_SONG_MAP[off_id]
            return name
        return "Unknown"

    @property
    def song_author(self) -> Any:
        """返回歌曲作者的可读字符串，若无信息则返回 Unknown"""
        # 优先自定义歌曲
        if self.song_info:
            return self.song_info.get("artist_name")
        # 同 song_name：自定义曲缺信息时不要退到官方表
        if self.custom_song_id:
            return "Unknown"
        # 官方歌曲
        off_id = self.official_song
        # 部分关卡可能 custom_song_id 为 0 但官方歌曲空，需要检查
        if off_id is not None and off_id in OFFICIAL_SONG_MAP:
            _name, author = OFFICIAL_SONG_MAP[off_id]
            return author
        return "Unknown"

    def is_plat(self) -> bool:
        return int(self.length) == LENGTH_PLAT if self.length is not None else False

    def is_pemon(self) -> bool:
        return self.is_plat() and self.is_demon

    def difficulty_label(self) -> str:
        """获取该关卡的难度标识"""
        stars = int(self.stars) if self.stars is not None else None
        if stars is None:
            return "Unknown"
        sign = "🌙" if self.is_plat() else "⭐"

        if stars < DEMON_STARS:  # nondemon
            return [
                "Unrated",
                f"1{sign}auto",
                f"2{sign}easy",
                f"3{sign}normal",
                f"4{sign}hard",
                f"5{sign}hard",
                f"6{sign}harder",
                f"7{sign}harder",
                f"8{sign}insane",
                f"9{sign}insane",
            ][stars]
        if self.demon_difficulty is not None:
            return f"{['Hard', 'Unknown', 'Unknown', 'Easy', 'Medium', 'Insane', 'Extreme'][self.demon_difficulty]} {'Pemon' if self.is_pemon() else 'Demon'}"
            # bro what is rubtap doing it dont make sense
        return "10⭐demon"

    @property
    def rarity(self) -> int:
        return self.epic + 1 if self.epic else 1 if self.feature_score else 0

    def __repr__(self) -> str:
        return f"<GDLevel {self.level_name!r} (ID:{self.level_id})>"

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def parse_server_key_value_pairs(response: str) -> dict[int, str]:
    """Parse a RobTop-style key:value key:value response into a dict."""
    parts = response.split(":")
    result: dict[int, str] = {}
    i = 0
    while i < len(parts) - 1:
        key_str = parts[i]
        value_str = parts[i + 1]
        try:
            key = int(key_str)
        except ValueError:
            i += 1
            continue
        result[key] = value_str
        i += 2
    return result


def _parse_server_value(value: str, typ: Any) -> Any:
    if typ is int:
        try:
            return int(value) if value != "" else 0
        except ValueError:
            return value
    if typ is bool:
        return value == "1"
    if typ == "base64":
        value = value.replace("-", "+").replace("_", "/")
        if len(value) % 4 != 0:
            value += "=" * (4 - (len(value) % 4))
        try:
            return base64.b64decode(value).decode("utf-8")
        except Exception as e:
            logger.error("base64解码错误：{} for {}", e, value)
            return value
    if typ == "comma_int_list":
        if not value:
            return []
        return [int(item) for item in value.split(",") if item != ""]
    if typ is str:
        return unquote(value) if "%" in value else value
    return value


class GDUser:
    """Geometry Dash 用户数据类，解析服务器 key:value 响应。"""

    FIELD_MAP: Final = {
        1: ("user_name", str),
        2: ("user_id", int),
        3: ("stars", int),
        4: ("demons_count", int),
        6: ("ranking", int),
        7: ("account_highlight", int),
        8: ("creator_points", int),
        9: ("icon_id", int),
        10: ("color", int),
        11: ("color2", int),
        13: ("secret_coins", int),
        14: ("icon_type", int),
        15: ("special", int),
        16: ("account_id", int),
        17: ("user_coins", int),
        18: ("message_state", int),
        19: ("friends_state", int),
        20: ("youtube", str),
        21: ("acc_icon", int),
        22: ("acc_ship", int),
        23: ("acc_ball", int),
        24: ("acc_bird", int),
        25: ("acc_dart", int),
        26: ("acc_robot", int),
        27: ("acc_streak", int),
        28: ("acc_glow", int),
        29: ("is_registered", bool),
        30: ("global_rank", int),
        31: ("friend_state", int),
        38: ("messages", int),
        39: ("friend_requests", int),
        40: ("new_friends", int),
        41: ("new_friend_request", bool),
        42: ("age", str),
        43: ("acc_spider", int),
        44: ("twitter", str),
        45: ("twitch", str),
        46: ("diamonds", int),
        48: ("acc_explosion", int),
        49: ("modlevel", int),
        50: ("comment_history_state", int),
        51: ("color3", int),
        52: ("moons", int),
        53: ("acc_swing", int),
        54: ("acc_jetpack", int),
        55: ("demons_breakdown", "comma_int_list"),
        56: ("classic_levels", "comma_int_list"),
        57: ("platformer_levels", "comma_int_list"),
        67: ("follower_count", int)
    }

    user_name: str
    user_id: int
    stars: int
    demons_count: int
    ranking: int | None = None
    account_highlight: int | None = None
    creator_points: int
    icon_id: int | None = None
    color: int
    color2: int
    secret_coins: int | None = None
    icon_type: int
    special: int | None = None
    account_id: int
    user_coins: int
    message_state: int | None = None
    friends_state: int | None = None
    youtube: str | None = None
    acc_icon: int
    acc_ship: int
    acc_ball: int
    acc_bird: int
    acc_dart: int
    acc_robot: int
    acc_streak: int | None = None
    acc_glow: int
    is_registered: bool | None = None
    global_rank: int | None = None
    friend_state: int | None = None
    messages: int | None = None
    friend_requests: int | None = None
    new_friends: int | None = None
    new_friend_request: bool | None = None
    age: str | None = None
    acc_spider: int
    twitter: str | None = None
    twitch: str | None = None
    diamonds: int
    acc_explosion: int | None = None
    modlevel: int | None = None
    comment_history_state: int | None = None
    color3: int | None = None
    moons: int
    acc_swing: int
    acc_jetpack: int
    demons_breakdown: list[int] | None = None
    classic_levels: list[int] | None = None
    platformer_levels: list[int] | None = None
    follower_count: int | None = None

    def __init__(self) -> None:
        for attr, _ in self.FIELD_MAP.values():
            setattr(self, attr, None)

    @classmethod
    def from_gdbrowser(cls, payload: dict[str, Any]) -> "GDUser":
        """Build a user record from GDBrowser's /api/profile JSON.

        That endpoint answers for both a username and an account id, so it
        replaces the two boomlings calls (getGJUsers20 -> getGJUserInfo20)
        with a single request when the official server is unreachable.
        """

        def _int(key: str, default: int = 0) -> int:
            value = payload.get(key)
            try:
                return int(value)
            except (TypeError, ValueError):
                return default

        def _int_from(block: Any, key: str) -> int:
            if not isinstance(block, dict):
                return 0
            try:
                return int(block.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        def _bucket(key: str, names: tuple[str, ...]) -> list[int]:
            block = payload.get(key)
            if not isinstance(block, dict):
                return [0] * len(names)
            return [_int_from(block, name) for name in names]

        classic_demons_block = payload.get("classicDemonsCompleted")
        classic_demons = _bucket(
            "classicDemonsCompleted", ("easy", "medium", "hard", "insane", "extreme")
        )
        platformer_demons = _bucket(
            "platformerDemonsCompleted",
            ("easy", "medium", "hard", "insane", "extreme"),
        )
        weekly = _int_from(classic_demons_block, "weekly")
        gauntlet = _int_from(classic_demons_block, "gauntlet")

        instance = cls()
        instance.user_name = str(payload.get("username") or "")
        instance.user_id = _int("playerID")
        instance.account_id = _int("accountID")
        instance.stars = _int("stars")
        instance.demons_count = _int("demons")
        instance.moons = _int("moons")
        instance.ranking = _int("rank") or None
        instance.global_rank = _int("rank")
        instance.creator_points = _int("cp")
        instance.diamonds = _int("diamonds")
        instance.user_coins = _int("userCoins")
        instance.secret_coins = _int("coins")
        instance.follower_count = _int("followers")
        instance.youtube = payload.get("youtube") or None
        instance.twitter = payload.get("twitter") or None
        instance.twitch = payload.get("twitch") or None
        instance.icon_id = _int("icon")
        instance.acc_icon = _int("cube")
        instance.acc_ship = _int("ship")
        instance.acc_ball = _int("ball")
        instance.acc_bird = _int("ufo")
        instance.acc_dart = _int("wave")
        instance.acc_robot = _int("robot")
        instance.acc_spider = _int("spider")
        instance.acc_swing = _int("swing")
        instance.acc_jetpack = _int("jetpack")
        instance.color = _int("col1")
        instance.color2 = _int("col2")
        instance.color3 = _int("colG")
        instance.acc_glow = 1 if payload.get("glow") else 0
        instance.icon_type = 0
        instance.is_registered = True
        instance.classic_levels = _bucket(
            "classicLevelsCompleted",
            ("auto", "easy", "normal", "hard", "harder", "insane", "daily", "gauntlet"),
        )
        instance.platformer_levels = _bucket(
            "platformerLevelsCompleted",
            ("auto", "easy", "normal", "hard", "harder", "insane"),
        )
        instance.demons_breakdown = [
            *classic_demons,
            *platformer_demons,
            weekly,
            gauntlet,
        ]
        return instance

    @classmethod
    def from_server_response(cls, response: str) -> "GDUser":
        """Parse a single user server response string into a GDUser."""
        instance = cls()
        pairs = parse_server_key_value_pairs(response)
        for key, (attr, typ) in cls.FIELD_MAP.items():
            if key not in pairs:
                continue
            setattr(instance, attr, _parse_server_value(pairs[key], typ))
        return instance

    def __repr__(self) -> str:
        return f"<GDUser {self.user_name!r} (ID:{self.user_id})>"

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()

class GDSongInfo:
    id: int
    name: str
    artist_id: int
    artist_name: str
    size: float
    level_count: int | None
    rated_count: int | None
    downloads: int | None
    usage_detail: list | None

    #: Every attribute above, reset to None by __init__. An unknown song id makes
    #: GD answer "-1", which parse_song_object turns into None, so from_dict()
    #: builds the instance without touching any field. Without this reset the
    #: result would have no attributes at all and `song.name` would raise
    #: AttributeError instead of reporting "not found".
    FIELDS: Final = (
        "id",
        "name",
        "artist_id",
        "artist_name",
        "size",
        "level_count",
        "rated_count",
        "downloads",
        "usage_detail",
    )

    def __init__(self) -> None:
        for attr in self.FIELDS:
            setattr(self, attr, None)

    @classmethod
    def from_dict(cls, song_dict: dict[str, Any] | None) -> "GDSongInfo":
        ret = cls()
        if not song_dict:
            return ret
        ret.id = song_dict["id"]
        ret.name = song_dict["name"]
        ret.artist_id = song_dict["artist_id"]
        ret.artist_name = song_dict["artist_name"]
        ret.size = song_dict["size"]
        return ret

    @classmethod
    def from_server_response(cls, response: str) -> "GDSongInfo":
        """Parse a single getGJSongInfo response string into a GDSongInfo."""
        instance = cls()
        song_dict = parse_song_object(response)
        return instance.from_dict(song_dict)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def parse_song_object(song_str: str) -> dict[str, Any] | None:
    tokens = song_str.split("~|~")
    song_data = {}
    needed = {
        1: "id",
        2: "name",
        3: "artist_id",
        4: "artist_name",
        5: "size",
        10: "link",
    }
    try:
        i = 0
        while i < len(tokens) - 1:
            key_str = tokens[i]
            value_str = tokens[i + 1]
            try:
                key = int(key_str)
            except ValueError:
                i += 1  # 跳过无法解析的部分
                continue
            if key in needed:
                attr = needed[key]
                if key in {1, 3}:
                    song_data[attr] = int(value_str) if value_str else 0
                elif key == 5:
                    song_data[attr] = float(value_str) if value_str else 0.0
                elif key == 10:
                    song_data[attr] = unquote(value_str) if value_str else ""
                else:
                    song_data[attr] = value_str
            i += 2
    except Exception as e:
        logger.warning("Song parse failed: {}", e)
        return None
    return song_data if "id" in song_data else None


def _parse_user_response(
    response: str,
    *,
    endpoint: str,
    require_account_id: bool = False,
) -> GDUser | None:
    """Parse a user response and reject incomplete or malformed payloads."""
    if not isinstance(response, str):
        logger.error("[gdapi] {} 返回了非文本响应", endpoint)
        return None

    payload = response.split("#", 1)[0].strip()
    if not payload or payload == "-1":
        return None

    try:
        user = GDUser.from_server_response(payload)
    except (TypeError, ValueError, IndexError) as e:
        logger.error("[gdapi] {} 响应解析失败: {}", endpoint, e)
        return None

    # A response without these fields is usually an HTML/error body or a
    # truncated GD response, not a usable user record.
    if (
        not isinstance(user.user_name, str)
        or not user.user_name
        or not isinstance(user.user_id, int)
        or (require_account_id and not isinstance(user.account_id, int))
    ):
        logger.error("[gdapi] {} 返回了不完整的用户信息", endpoint)
        return None
    return user


@dataclass
class SearchPage:
    """一次 getGJLevels21 请求的结果，带上响应里的分页信息。

    分页信息来自响应的第 4 段（`total:offset:pagesize`），
    以前 search_levels 把这段直接丢掉了。
    """

    levels: list["GDLevel"] = field(default_factory=list)
    total: int = 0
    offset: int = 0
    page_size: int = GD_PAGE_SIZE
    page: int = 0

    @property
    def total_is_capped(self) -> bool:
        """total 是不是封顶值。

        是的话说明服务器没给真实条数，别拿它去算总页数或者显示「共 N 条」。
        """
        return self.total >= GD_TOTAL_CAP

    @property
    def is_empty(self) -> bool:
        return not self.levels


def search_levels_page(
    query: str | None = None,
    page: int = 0,
    *,
    diff: str | int | None = None,
    demon_filter: int | None = None,
    star: bool | None = None,
    raise_on_request_error: bool = False,
) -> SearchPage:
    """和 search_levels 一样，但把分页信息一起返回。

    没有结果（服务器返回 -1）时返回一个空的 SearchPage，不抛异常 ——
    翻页翻过头和搜不到东西，服务器给的都是 -1。

    ``raise_on_request_error=True`` 把「请求重试耗尽」抛成 GDAPIUnavailable，
    让翻页会话能区分「服务器说这页是空的」和「这次没连上」。不区分的话，
    一次短暂的网络故障会被缓存成最后一页，用户看到的提示是「已经到底了」。
    """
    return _search_levels(
        query=query,
        page=page,
        diff=diff,
        demon_filter=demon_filter,
        star=star,
        raise_on_request_error=raise_on_request_error,
    )


def _search_levels(
    query: str | None = None,
    page: int = 0,
    *,
    diff: str | int | None = None,
    demon_filter: int | None = None,
    star: bool | None = None,
    raise_on_request_error: bool = False,
) -> SearchPage:
    """One getGJLevels21 request, including its pagination block."""
    url = "http://www.boomlings.com/database/getGJLevels21.php"
    headers = {"User-Agent": USER_AGENT}

    data = {
        "secret": "Wmfd2893gb7",
        "gameVersion": 22,
        "binaryVersion": 42,
        "type": 0,
        "page": page,
        "gdw": 0,
    }
    if query is not None:
        data["str"] = query
    if star is not None:
        data["star"] = "1" if star else "0"
    if diff is not None:
        data["diff"] = diff
    if demon_filter is not None:
        data["demonFilter"] = demon_filter

    try:
        resp = http_request(
            "POST",
            url,
            data=data,
            headers=headers,
            timeout=GD_TIMEOUT,
            policy=GD_RETRY_POLICY,
            allow_retry=True,
        )
    except httpx.HTTPError as e:
        logger.error(f"[gdapi] search request exhausted: {e}")
        if raise_on_request_error:
            raise GDAPIUnavailable(
                "Geometry Dash level service is temporarily unavailable"
            ) from e
        return SearchPage(page=page)
    text = resp.text.strip()
    # -1 有两种意思：搜不到东西，或者页码翻过头了。这里都当成空页返回，
    # 由调用方结合当前页码去区分。
    if text == "-1":
        return SearchPage(page=page)

    # 分割响应：关卡#作者#歌曲#分页信息#hash
    parts = text.split("#")
    if len(parts) < 4:
        raise ValueError(f"响应格式不正确: {text}")

    levels_raw = parts[0]
    creators_raw = parts[1] if len(parts) > 1 else ""
    songs_raw = parts[2] if len(parts) > 2 else ""

    # --- 分页信息：total:offset:pagesize ---
    total, offset, page_size = 0, page * GD_PAGE_SIZE, GD_PAGE_SIZE
    page_info = parts[3].split(":")
    if len(page_info) >= 3:
        try:
            total, offset, page_size = (int(x) for x in page_info[:3])
        except ValueError:
            logger.warning(f"分页信息解析失败，按默认值处理: {parts[3]!r}")

    # --- 关卡列表 ---
    level_strs = [s for s in levels_raw.split("|") if s.strip()]
    levels = [GDLevel.from_server_response(s) for s in level_strs]

    # --- 创作者解析，使用 player_id 准确匹配 ---
    creator_map: dict[int, str] = {}
    if creators_raw:
        for entry in creators_raw.split("|"):
            if not entry.strip():
                continue
            parts_c = entry.split(":")
            if len(parts_c) >= 2:
                try:
                    uid = int(parts_c[0])
                    uname = parts_c[1]
                    creator_map[uid] = uname
                except ValueError:
                    continue
    for level in levels:
        pid = level.player_id
        if pid is not None and pid in creator_map:
            level.creator_name = creator_map[pid]

    # --- 歌曲解析 ---
    song_entries = songs_raw.split("~:~") if songs_raw else []
    song_dict: dict[int, dict] = {}
    for s in song_entries:
        if not s.strip():
            continue
        info = parse_song_object(s)
        if info:
            song_dict[info["id"]] = info

    # 关联歌曲信息，优先 custom song，否则使用官方歌曲显示
    for level in levels:
        logger.debug(
            "Level {} (ID:{}) official_song={} custom_song_id={}",
            level.level_name,
            level.level_id,
            level.official_song,
            level.custom_song_id,
        )

        if level.custom_song_id and level.custom_song_id in song_dict:
            level.song_info = song_dict[level.custom_song_id]
        else:
            level.song_info = None
            if level.custom_song_id:
                logger.debug(
                    "关卡 {} (ID:{}) 的 custom_song_id={} 未在歌曲列表中找到",
                    level.level_name,
                    level.level_id,
                    level.custom_song_id,
                )

    return SearchPage(
        levels=levels,
        total=total,
        offset=offset,
        page_size=page_size or GD_PAGE_SIZE,
        page=page,
    )


def get_user_info(
    user_id: int
) -> GDUser | None:
    url = "http://www.boomlings.com/database/getGJUserInfo20.php"
    headers = {"User-Agent": USER_AGENT}

    data = {
        "secret": "Wmfd2893gb7",
        "targetAccountID": str(user_id)
    }
    try:
        resp = http_request(
            "POST",
            url,
            data=data,
            headers=headers,
            timeout=GD_TIMEOUT,
            policy=GD_RETRY_POLICY,
            allow_retry=True,
        )
    except httpx.HTTPError as e:
        logger.error(f"[gdapi] get_user_info({user_id}) 请求失败: {e}")
        return None
    text = resp.text.strip()
    logger.info(f"get_user_info({user_id}): {text}")
    _raise_if_blocked(text, f"get_user_info({user_id})")
    return _parse_user_response(text, endpoint=f"get_user_info({user_id})")

def search_user(
    name: str
) -> GDUser | None:
    url = "http://www.boomlings.com/database/getGJUsers20.php"
    headers = {"User-Agent": USER_AGENT}

    data = {
        "secret": "Wmfd2893gb7",
        "str": name
    }
    try:
        resp = http_request(
            "POST",
            url,
            data=data,
            headers=headers,
            timeout=GD_TIMEOUT,
            policy=GD_RETRY_POLICY,
            allow_retry=True,
        )
    except httpx.HTTPError as e:
        logger.error(f"[gdapi] search_user({name}) 请求失败: {e}")
        return None
    text = resp.text.strip()
    logger.info(f"search_user({name}): {text}")
    _raise_if_blocked(text, f"search_user({name})")
    return _parse_user_response(
        text,
        endpoint=f"search_user({name})",
        require_account_id=True,
    )

def get_song_usage(
    song_id: int
) -> tuple[int,int,int,list[list[int]]|None] | None:
    """Fetch the per-difficulty usage counts of one Newgrounds song.

    Returns None when the request fails or the payload cannot be parsed: GD
    answers "-1" for a song it has no usage data for, and a malformed body must
    not take the caller down with it. On success the tuple is
    (level_count, rated_count, downloads, grid), the grid being 5 rarities x
    7 difficulties.
    """
    url = "http://www.boomlings.com/database/getGJSongUsage.php"
    headers = {"User-Agent": USER_AGENT}

    data = {
        "secret": "Wmfd2893gb7",
        "songID": song_id
    }
    try:
        resp = http_request(
            "POST",
            url,
            data=data,
            headers=headers,
            timeout=GD_TIMEOUT,
            policy=GD_RETRY_POLICY,
            allow_retry=True,
        )
    except httpx.HTTPError as e:
        logger.error(f"[gdapi] get_song_usage({song_id}) 请求失败: {e}")
        return None
    text = resp.text.strip()
    logger.info(f"get_song_usage({song_id}): {text}")
    #schema: level,rated,download#usageinfo
    main, _, usage_str = text.strip().partition('#')
    try:
        level_count_str, rated_count_str, downloads_str = main.split(',')
        level_count = int(level_count_str)
        rated_count = int(rated_count_str)
        downloads = int(downloads_str)
    except ValueError:
        logger.warning("[gdapi] get_song_usage({}) 汇总段解析失败: {!r}", song_id, main)
        return None

    # 动态创建二维数组，初始值为 0
    usage = [[0] * 7 for _ in range(5)]

    if usage_str:
        for part in usage_str.split('|'):
            part = part.strip()
            if not part:
                continue

            try:
                i, j, value = map(int, part.split(':'))
                usage[i][j] = value
            except (ValueError, IndexError):
                logger.warning("[gdapi] get_song_usage({}) 格子解析失败: {!r}", song_id, part)
                return None

    return level_count, rated_count, downloads, usage


def get_song_info(
    song_id: int
) -> GDSongInfo | None:
    url = "http://www.boomlings.com/database/getGJSongInfo.php"
    headers = {"User-Agent": USER_AGENT}

    data = {
        "secret": "Wmfd2893gb7",
        "songID": str(song_id)
    }
    try:
        resp = http_request(
            "POST",
            url,
            data=data,
            headers=headers,
            timeout=GD_TIMEOUT,
            policy=GD_RETRY_POLICY,
            allow_retry=True,
        )
    except httpx.HTTPError as e:
        logger.error(f"[gdapi] get_song_info({song_id}) 请求失败: {e}")
        return None
    text = resp.text.strip()
    logger.info(f"get_song_info({song_id}): {text}")
    ret = GDSongInfo.from_server_response(text)
    song_usage = get_song_usage(song_id)
    if song_usage is not None:
        ret.level_count, ret.rated_count, ret.downloads, ret.usage_detail = song_usage
    return ret


def search_levels_by_name(name: str, page: int = 0) -> list[GDLevel]:
    """按名称搜索，返回 GDLevel 列表。"""
    return _search_levels(query=name, page=page).levels


OFFICIAL_LEVELS = {
    1:GDLevel.from_server_response("1:1:2:Clubstep:3:VGhpcyBpcyB0aGUgZmlyc3Qgb2ZmaWNpYWwgZGVtb24gYW5kIG15IGZpcnN0IGRlbW9uIGFuZCBJIGhhdmUgdG8gY29uc3RydWN0IGEgZmFrZSBsZXZlbCBkYXRhIGZvciB0aGlzIHByb2dyYW0gdG8gcmVhZCB0byBwcmV2ZW50IGV2ZXJ5dGhpbmcgdG8gZ28gd3Jvbmc=:12:13:15:3:17:1:18:10:43:1:"),
    2:GDLevel.from_server_response("1:2:2:Theory of everything 2:3:VGhpcyBpcyB0aGUgc2Vjb25kIGFuZCBtb3N0IGZvcmdldGFibGUgb2ZmaWNpYWwgZGVtb24gYW5kIEkgaGF2ZSB0byBjb25zdHJ1Y3QgYSBmYWtlIGxldmVsIGRhdGEgZm9yIHRoaXMgcHJvZ3JhbSB0byByZWFkIHRvIHByZXZlbnQgZXZlcnl0aGluZyB0byBnbyB3cm9uZw==:12:17:15:3:17:1:18:10:43:1:"),
    3:GDLevel.from_server_response("1:3:2:Deadlocked:3:VGhpcyBpcyB0aGUgdGhpcmQgYW5kIGZpbmFsIG9mZmljaWFsIGRlbW9uIGFuZCBJIGhhdmUgdG8gY29uc3RydWN0IGEgZmFrZSBsZXZlbCBkYXRhIGZvciB0aGlzIHByb2dyYW0gdG8gcmVhZCB0byBwcmV2ZW50IGV2ZXJ5dGhpbmcgdG8gZ28gd3Jvbmc=:12:19:15:3:17:1:18:10:43:1:"),
}

# Official levels that GDDL does not carry. They have no GD level id of their
# own, so they are addressed by a negative synthetic id: -4 is the fourth
# official level this bot knows about (see also platbatch.ID_FIX, which maps
# the platdiff cell "Main Level" onto it). The record is hand-built because
# boomlings has no row for the level; length 5 is the platformer marker, so the
# card renders the moon icon, and 7 stars is the "moons" count the chart lists.
OFFICIAL_LEVELS[-4] = GDLevel.from_server_response(
    "1:-4:2:The Secret Hollow:3:VGhlIGxhc3QgbGV2ZWwgb2YgdG93ZXIsIGZlYXR1cmVzIGEgbm90IHdlbGwgcmVjZWl2ZWQgYm9zc2ZpZ2h0IGF0IHRoZSBlbmQu:15:5:17:0:18:7:"
)
OFFICIAL_LEVELS[-4].creator_name = "RobTop"

def _store_level_cache(level: GDLevel) -> None:
    """Persist a complete record so a later outage has something to render."""
    if not level.level_id or level.level_id <= 0:
        return
    cache.write_json("levels", str(level.level_id), dict(level.to_dict()))


def _load_level_cache(level_id: int) -> GDLevel | None:
    payload = cache.read_json("levels", str(level_id))
    if not payload:
        return None
    level = GDLevel()
    for key, value in payload.items():
        if hasattr(level, key):
            setattr(level, key, value)
    if level.level_id != level_id:
        return None
    logger.warning(f"[gdapi] level {level_id} 使用本地缓存记录")
    return level


def _level_from_gdbrowser(level_id: int) -> GDLevel | None:
    """Last-resort level record from the GDBrowser mirror."""
    payload = gdbrowserapi.fetch_level_payload(level_id)
    if payload is None:
        return None
    level = GDLevel.from_gdbrowser(payload)
    if level.level_id != level_id:
        # GDBrowser answered with a different level; treating it as a match
        # would render someone else's card under the requested id.
        logger.warning(
            f"[gdapi] GDBrowser 返回的 id 不匹配: 期望 {level_id}, 实际 {level.level_id}"
        )
        return None
    logger.info(f"[gdapi] level {level_id} 使用 GDBrowser 兜底")
    return level


def get_level_by_id(level_id: int) -> GDLevel | None:
    """通过关卡 ID 获取单个关卡对象。"""
    if level_id in OFFICIAL_LEVELS:
        return OFFICIAL_LEVELS[level_id]
    try:
        page = _search_levels(
            query=str(level_id),
            raise_on_request_error=True,
        )
    except (GDAPIUnavailable, ValueError) as exc:
        # A Cloudflare block page also lands here: it has no "#" separators,
        # so the parser raises ValueError before any level is built.
        logger.warning(f"[gdapi] level {level_id} 官方接口失败，尝试 GDBrowser: {exc}")
        level = _level_from_gdbrowser(level_id)
        if level is None:
            level = _load_level_cache(level_id)
        else:
            _store_level_cache(level)
        return level
    if page.levels:
        level = page.levels[0]
        _store_level_cache(level)
        return level
    return None

def _user_from_gdbrowser(user_name: str) -> GDUser | None:
    payload = gdbrowserapi.fetch_profile_payload(user_name)
    if payload is None:
        return None
    logger.info(f"[gdapi] user {user_name} 使用 GDBrowser 兜底")
    return GDUser.from_gdbrowser(payload)


def get_user_by_name(user_name: str) -> GDUser | None:
    """通过用户名获取单个用户对象。

    GDBrowser's profile endpoint returns everything the card needs in one
    request, so it covers both boomlings calls when the official server is
    unreachable. A 1005 block used to surface as an error to the caller; with
    the fallback in place it just becomes a slower answer.
    """
    try:
        search_result = search_user(user_name)
    except GDAPIBlocked as exc:
        logger.warning(f"[gdapi] search_user({user_name}) 被拦截，尝试 GDBrowser: {exc}")
        return _user_from_gdbrowser(user_name)
    if search_result is not None and search_result.account_id is not None:
        info = get_user_info(search_result.account_id)
        if info is not None:
            return info
    return _user_from_gdbrowser(user_name)
