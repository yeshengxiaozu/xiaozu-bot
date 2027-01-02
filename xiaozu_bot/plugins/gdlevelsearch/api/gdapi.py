"""Geometry Dash domain models, official static tables, and fallback orchestration.

Transport and wire-format parsing are split by upstream source:
- ``api/boomlings.py``: official Boomlings HTTP endpoints and colon/tilde parsers.
- ``api/gdbrowserapi.py``: GDBrowser JSON fallback client, model mappers, and
  fallback logging.

This module keeps the shared models (``GDLevel``, ``GDUser``, ``GDSongInfo``,
``SearchPage``), local disk cache, Boomlings -> GDBrowser -> cache orchestration,
and the public GD query facade (``get_song_info``, ``search_levels_by_name``,
``search_levels_page``) while leaving low-level transport settings in
``api/boomlings.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final

from nonebot import logger

from . import cache, gdbrowserapi
from .boomlings import (
    GD_PAGE_SIZE,
    GD_TOTAL_CAP,
    GDAPIBlocked,
    GDAPIUnavailable,
    _parse_server_value,
    _search_levels,
    get_song_info,
    get_user_info,
    parse_server_key_value_pairs,
    parse_song_object,
    search_levels_by_name,
    search_levels_page,
    search_user,
)
from .difficulty import FACE_NAMES, face_index

DEMON_STARS = 10
LENGTH_PLAT = 5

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
    """Geometry Dash level record parsed from boomlings or GDBrowser."""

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
    epic: int | None = None  # 0 = none, 1 = epic, 2 = legendary, 3 = mythic
    demon_difficulty: int
    is_gauntlet: bool
    objects: int
    editor_time: int
    editor_time_copies: int
    song_ids: str | None = None  # Comma-separated list
    sfx_ids: str | None = None  # Comma-separated list
    verification_time: int | None = None

    creator_name: str | None = None
    creator_account_id: int | None = None
    song_info: dict[str, Any] | None = None

    _GDB_LENGTH: Final = gdbrowserapi.GDB_LENGTH
    _GDB_DEMON: Final = gdbrowserapi.GDB_DEMON

    def __init__(self) -> None:
        for attr, _ in self.FIELD_MAP.values():
            setattr(self, attr, None)
        self.creator_name = None
        self.song_info = None

    @classmethod
    def from_gdbrowser(cls, payload: dict[str, Any]) -> GDLevel:
        """Build a record from GDBrowser's ``/api/level`` JSON shape."""
        return gdbrowserapi.level_from_payload(payload)

    @classmethod
    def from_server_response(cls, response: str) -> GDLevel:
        """Parse a boomlings key:value:key:value level response string."""
        instance = cls()
        pairs = parse_server_key_value_pairs(response)
        for key, (attr, typ) in cls.FIELD_MAP.items():
            if key not in pairs:
                continue
            setattr(instance, attr, _parse_server_value(pairs[key], typ))
        return instance

    @property
    def song_id(self) -> int | None:
        """Return custom_song_id for custom songs or -(official_song + 1) for official.

        Boomlings field 12 is 0-based (0 = Stereo Madness, 13 = Clubstep,
        -1 = Practice). Shifting by +1 before negating maps main levels to
        their negative 1-based numbers (-1..-22) and Practice to 0, avoiding
        collisions with positive Newgrounds song IDs.
        """
        if self.custom_song_id and self.custom_song_id != 0:
            return self.custom_song_id
        if self.official_song is not None:
            return -(self.official_song + 1)
        return None

    @property
    def song_name(self) -> Any:
        """Return readable song name, or 'Unknown' when missing."""
        if self.song_info:
            return self.song_info.get("name")
        # Field 12 defaults to 0 (Stereo Madness) when a custom song is set; do
        # not fall back to OFFICIAL_SONG_MAP if custom_song_id is non-zero.
        if self.custom_song_id:
            return "Unknown"
        off_id = self.official_song
        if off_id is not None and off_id in OFFICIAL_SONG_MAP:
            name, _author = OFFICIAL_SONG_MAP[off_id]
            return name
        return "Unknown"

    @property
    def song_author(self) -> Any:
        """Return readable song author, or 'Unknown' when missing."""
        if self.song_info:
            return self.song_info.get("artist_name")
        if self.custom_song_id:
            return "Unknown"
        off_id = self.official_song
        if off_id is not None and off_id in OFFICIAL_SONG_MAP:
            _name, author = OFFICIAL_SONG_MAP[off_id]
            return author
        return "Unknown"

    def is_plat(self) -> bool:
        return int(self.length) == LENGTH_PLAT if self.length is not None else False

    def is_pemon(self) -> bool:
        return self.is_plat() and self.is_demon

    def difficulty_label(self) -> str:
        """Format the level's difficulty badge text."""
        stars = int(self.stars) if self.stars is not None else None
        if stars is None:
            return "Unknown"
        sign = "🌙" if self.is_plat() else "⭐"

        if stars < DEMON_STARS:
            if stars == 0:
                return "Unrated"
            # Preserve the legacy negative-index fallback for malformed rewards.
            reward = stars if stars > 0 else range(10)[stars]
            index = face_index(self)
            label = FACE_NAMES[index if 1 <= index <= 9 else reward]
            return f"{reward}{sign}{label}"
        if self.demon_difficulty is not None:
            return (
                f"{['Hard', 'Unknown', 'Unknown', 'Easy', 'Medium', 'Insane', 'Extreme'][self.demon_difficulty]} "
                f"{'Pemon' if self.is_pemon() else 'Demon'}"
            )
        return "10⭐demon"

    @property
    def rarity(self) -> int:
        return self.epic + 1 if self.epic else 1 if self.feature_score else 0

    def __repr__(self) -> str:
        return f"<GDLevel {self.level_name!r} (ID:{self.level_id})>"

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


class GDUser:
    """Geometry Dash user record parsed from boomlings or GDBrowser."""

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
        67: ("follower_count", int),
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
    def from_gdbrowser(cls, payload: dict[str, Any]) -> GDUser:
        """Build a user record from GDBrowser's ``/api/profile`` JSON."""
        return gdbrowserapi.user_from_payload(payload)

    @classmethod
    def from_server_response(cls, response: str) -> GDUser:
        """Parse a single boomlings user response string into a GDUser."""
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

    # Reset every field to None on construction so "-1" (not found) still
    # yields an object whose attributes can be read without AttributeError.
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
    def from_dict(cls, song_dict: dict[str, Any] | None) -> GDSongInfo:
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
    def from_server_response(cls, response: str) -> GDSongInfo:
        """Parse a single getGJSongInfo response string into a GDSongInfo."""
        instance = cls()
        song_dict = parse_song_object(response)
        return instance.from_dict(song_dict)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class SearchPage:
    """One getGJLevels21 result page together with its pagination footer."""

    levels: list[GDLevel] = field(default_factory=list)
    total: int = 0
    offset: int = 0
    page_size: int = GD_PAGE_SIZE
    page: int = 0

    @property
    def total_is_capped(self) -> bool:
        """True when Boomlings capped total at 9999 instead of a real count."""
        return self.total >= GD_TOTAL_CAP

    @property
    def is_empty(self) -> bool:
        return not self.levels


OFFICIAL_LEVELS = {
    1: GDLevel.from_server_response(
        "1:1:2:Clubstep:3:VGhpcyBpcyB0aGUgZmlyc3Qgb2ZmaWNpYWwgZGVtb24gYW5kIG15IGZpcnN0IGRlbW9uIGFuZCBJIGhhdmUgdG8gY29uc3RydWN0IGEgZmFrZSBsZXZlbCBkYXRhIGZvciB0aGlzIHByb2dyYW0gdG8gcmVhZCB0byBwcmV2ZW50IGV2ZXJ5dGhpbmcgdG8gZ28gd3Jvbmc=:12:13:15:3:17:1:18:10:37:3:43:1:"
    ),
    2: GDLevel.from_server_response(
        "1:2:2:Theory of everything 2:3:VGhpcyBpcyB0aGUgc2Vjb25kIGFuZCBtb3N0IGZvcmdldGFibGUgb2ZmaWNpYWwgZGVtb24gYW5kIEkgaGF2ZSB0byBjb25zdHJ1Y3QgYSBmYWtlIGxldmVsIGRhdGEgZm9yIHRoaXMgcHJvZ3JhbSB0byByZWFkIHRvIHByZXZlbnQgZXZlcnl0aGluZyB0byBnbyB3cm9uZw==:12:17:15:3:17:1:18:10:37:3:43:1:"
    ),
    3: GDLevel.from_server_response(
        "1:3:2:Deadlocked:3:VGhpcyBpcyB0aGUgdGhpcmQgYW5kIGZpbmFsIG9mZmljaWFsIGRlbW9uIGFuZCBJIGhhdmUgdG8gY29uc3RydWN0IGEgZmFrZSBsZXZlbCBkYXRhIGZvciB0aGlzIHByb2dyYW0gdG8gcmVhZCB0byBwcmV2ZW50IGV2ZXJ5dGhpbmcgdG8gZ28gd3Jvbmc=:12:19:15:3:17:1:18:10:37:3:43:1:"
    ),
}

# Official internal id for The Secret Hollow (The Tower platformer level).
OFFICIAL_LEVELS[5004] = GDLevel.from_server_response(
    "1:5004:2:The Secret Hollow:3:VGhlIGxhc3QgbGV2ZWwgb2YgdG93ZXIsIGZlYXR1cmVzIGEgbm90IHdlbGwgcmVjZWl2ZWQgYm9zc2ZpZ2h0IGF0IHRoZSBlbmQu:15:5:17:0:18:7:"
)
OFFICIAL_LEVELS[5004].creator_name = "RobTop"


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


def _level_from_gdbrowser(level_id: int, *, reason: str = "") -> GDLevel | None:
    """Last-resort level record from the GDBrowser mirror."""
    return gdbrowserapi.fetch_level(level_id, reason=reason)


def get_level_by_id(level_id: int) -> GDLevel | None:
    """Fetch a single level by id: official table -> boomlings -> GDBrowser -> cache."""
    if level_id in OFFICIAL_LEVELS:
        return OFFICIAL_LEVELS[level_id]
    try:
        page = _search_levels(
            query=str(level_id),
            raise_on_request_error=True,
        )
    except (GDAPIUnavailable, ValueError) as exc:
        # Cloudflare block pages also land here: they lack "#" separators and
        # trigger ValueError before any level is parsed.
        level = _level_from_gdbrowser(level_id, reason=f"boomlings 失败: {exc}")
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


def _user_from_gdbrowser(user_name: str, *, reason: str = "") -> GDUser | None:
    return gdbrowserapi.fetch_user(user_name, reason=reason)


def get_user_by_name(user_name: str) -> GDUser | None:
    """Fetch a single user by name: boomlings (search + info) -> GDBrowser."""
    try:
        search_result = search_user(user_name)
    except GDAPIBlocked as exc:
        return _user_from_gdbrowser(
            user_name, reason=f"boomlings search_user 被拦截: {exc}"
        )
    if search_result is None or search_result.account_id is None:
        return _user_from_gdbrowser(
            user_name, reason="boomlings search_user 未返回有效用户"
        )
    try:
        info = get_user_info(search_result.account_id)
    except GDAPIBlocked as exc:
        return _user_from_gdbrowser(
            user_name,
            reason=f"boomlings get_user_info({search_result.account_id}) 被拦截: {exc}",
        )
    if info is not None:
        return info
    return _user_from_gdbrowser(
        user_name,
        reason=f"boomlings get_user_info({search_result.account_id}) 未返回结果",
    )


__all__ = [
    "DEMON_STARS",
    "GD_PAGE_SIZE",
    "GD_TOTAL_CAP",
    "LENGTH_PLAT",
    "OFFICIAL_LEVELS",
    "OFFICIAL_SONG_MAP",
    "GDAPIBlocked",
    "GDAPIUnavailable",
    "GDLevel",
    "GDSongInfo",
    "GDUser",
    "SearchPage",
    "cache",
    "gdbrowserapi",
    "get_level_by_id",
    "get_song_info",
    "get_user_by_name",
    "get_user_info",
    "parse_server_key_value_pairs",
    "parse_song_object",
    "search_levels_by_name",
    "search_levels_page",
    "search_user",
]
