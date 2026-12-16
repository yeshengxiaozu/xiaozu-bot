"""GDBrowser fallback source and JSON-to-model translation for GD records.

boomlings is the only authoritative source, but it rejects datacenter and
mainland-China egress IPs (HTTP 403 / Cloudflare 1005) and is generally flaky.
GDBrowser mirrors the same records behind a community host, so it is used as a
second source whenever the official endpoint fails or misses.

Covered here:
- ``/api/level/<id>`` -> ``GDLevel``
- ``/api/profile/<name>`` -> ``GDUser`` (the old ``/api/user/`` endpoint is gone)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import httpx
from nonebot import logger

from xiaozu_bot.utils.http_client import RetryPolicy, TransportMode
from xiaozu_bot.utils.http_client import request as http_request

if TYPE_CHECKING:
    from .gdapi import GDLevel, GDUser

GDBROWSER_BASE = "https://gdbrowser.com"
GDBROWSER_TIMEOUT = 8
GDBROWSER_POLICY = RetryPolicy(attempts=2, backoff=0.4)

# GDBrowser uses human-readable labels where boomlings uses numeric codes.
GDB_LENGTH: Final = {
    "tiny": 0,
    "short": 1,
    "medium": 2,
    "long": 3,
    "xl": 4,
    "plat": 5,
}
GDB_DEMON: Final = {"hard": 1, "easy": 3, "medium": 4, "insane": 5, "extreme": 6}


def _fetch_json(path: str, label: str) -> dict[str, Any] | None:
    """GET one GDBrowser endpoint and return its JSON object.

    Every failure returns None so a fallback outage never turns into an
    unhandled exception for callers that already handle missing records.
    """
    url = f"{GDBROWSER_BASE}{path}"
    try:
        response = http_request(
            "GET",
            url,
            timeout=GDBROWSER_TIMEOUT,
            policy=GDBROWSER_POLICY,
            mode=TransportMode.AUTO,
        )
    except httpx.HTTPError as exc:
        logger.warning(f"[gdbrowser] {label} 请求失败: {exc}")
        return None

    if response.status_code != 200:
        logger.warning(f"[gdbrowser] {label} 返回 HTTP {response.status_code}")
        return None
    try:
        payload = response.json()
    except ValueError:
        logger.warning(f"[gdbrowser] {label} 返回的不是 JSON")
        return None
    if not isinstance(payload, dict) or not payload:
        logger.warning(f"[gdbrowser] {label} 记录不完整")
        return None
    return payload


def fetch_level_payload(level_id: int) -> dict[str, Any] | None:
    """GDBrowser's JSON record for one level, or None."""
    payload = _fetch_json(f"/api/level/{level_id}", f"level {level_id}")
    if payload is None or not payload.get("id"):
        return None
    return payload


def fetch_profile_payload(user_name: str) -> dict[str, Any] | None:
    """GDBrowser's profile record for a username, or None.

    Used only as a boomlings fallback, so the username must match exactly:
    GDBrowser resolves names case-insensitively but a fuzzy hit would render
    another player's stats under the requested name.
    """
    payload = _fetch_json(f"/api/profile/{user_name}", f"profile {user_name}")
    if payload is None or not payload.get("accountID"):
        return None
    resolved = str(payload.get("username") or "")
    if resolved.casefold() != user_name.casefold():
        logger.warning(
            f"[gdbrowser] profile 用户名不匹配: 期望 {user_name!r}, 实际 {resolved!r}"
        )
        return None
    return payload


def level_from_payload(payload: dict[str, Any]) -> GDLevel:
    """Build a ``GDLevel`` from GDBrowser's ``/api/level`` JSON shape.

    Only fields read by the renderer and search are populated; anything
    GDBrowser does not expose keeps ``GDLevel``'s None default.
    """
    from .gdapi import LENGTH_PLAT, GDLevel

    instance = GDLevel()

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
        instance.game_version = round(float(payload.get("gameVersion") or 0) * 10)
    except (TypeError, ValueError):
        instance.game_version = 0
    instance.length = GDB_LENGTH.get(length_name, 0)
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
        GDB_DEMON.get(demon_key) if instance.is_demon else None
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


def user_from_payload(payload: dict[str, Any]) -> GDUser:
    """Build a ``GDUser`` from GDBrowser's ``/api/profile`` JSON.

    Replaces the two boomlings calls (getGJUsers20 -> getGJUserInfo20) with a
    single request when the official server is unreachable.
    """
    from .gdapi import GDUser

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

    instance = GDUser()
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


def fetch_level(level_id: int, *, reason: str = "") -> GDLevel | None:
    """Fetch one level via GDBrowser fallback and log every fallback attempt."""
    suffix = f"（原因: {reason}）" if reason else ""
    logger.warning(f"[gdbrowser] fallback 到 GDBrowser 查询 level {level_id}{suffix}")
    payload = fetch_level_payload(level_id)
    if payload is None:
        logger.warning(f"[gdbrowser] level {level_id} GDBrowser 兜底未命中")
        return None
    level = level_from_payload(payload)
    if level.level_id != level_id:
        logger.warning(
            f"[gdbrowser] level id 不匹配: 期望 {level_id}, 实际 {level.level_id}"
        )
        return None
    logger.info(
        f"[gdbrowser] level {level_id} 已通过 GDBrowser 兜底命中: {level.level_name!r}"
    )
    return level


def fetch_user(user_name: str, *, reason: str = "") -> GDUser | None:
    """Fetch one user profile via GDBrowser fallback and log every attempt."""
    suffix = f"（原因: {reason}）" if reason else ""
    logger.warning(
        f"[gdbrowser] fallback 到 GDBrowser 查询 user {user_name!r}{suffix}"
    )
    payload = fetch_profile_payload(user_name)
    if payload is None:
        logger.warning(f"[gdbrowser] user {user_name!r} GDBrowser 兜底未命中")
        return None
    user = user_from_payload(payload)
    logger.info(
        f"[gdbrowser] user {user_name!r} 已通过 GDBrowser 兜底命中"
        f" (account_id={user.account_id})"
    )
    return user
