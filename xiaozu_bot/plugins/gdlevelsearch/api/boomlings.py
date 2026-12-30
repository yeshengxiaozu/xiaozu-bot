"""Boomlings (official Geometry Dash server) HTTP client and wire parsers.

Boomlings exposes an undocumented colon/tilde-delimited text protocol over
plain HTTP and frequently rejects datacenter/mainland egress IPs with HTTP 403
or Cloudflare error 1005. This module isolates all Boomlings transport, retry
policy, block detection, and text-format parsing from the domain models in
``gdapi.py`` and the GDBrowser fallback in ``gdbrowserapi.py``.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import httpx
from nonebot import logger

from xiaozu_bot.utils.http_client import RetryPolicy
from xiaozu_bot.utils.http_client import request as http_request

from ..constants import HTTP_RETRY_STATUS_CODES

if TYPE_CHECKING:
    from .gdapi import GDLevel, GDSongInfo, GDUser, SearchPage

# Boomlings is RobTop's official server and frequently stalls. Bound each
# attempt to 8s with 2 attempts so a single command worst-case stays ~16s.
GD_TIMEOUT = 8
GD_RETRIES = 2
GD_RETRY_BACKOFF = 0.4
# Retry 403 once: Cloudflare rejections often apply to only one egress path
# (direct vs proxy), and http_client alternates transports on the second try.
GD_RETRY_POLICY = RetryPolicy(
    attempts=GD_RETRIES,
    backoff=GD_RETRY_BACKOFF,
    retry_statuses=HTTP_RETRY_STATUS_CODES | frozenset({403}),
)
# Empty User-Agent avoids RobTop/Cloudflare bot heuristics on boomlings.
USER_AGENT = ""

# Boomlings returns 10 levels per page and caps reported total at 9999.
GD_PAGE_SIZE = 10
GD_TOTAL_CAP = 9999

BOOMLINGS_BASE = "http://www.boomlings.com/database"
# Public Geometry Dash client protocol token, not a credential.
BOOMLINGS_SECRET = "Wmfd2893gb7"  # noqa: S105


class GDAPIUnavailable(RuntimeError):
    """Raised when the Geometry Dash level endpoint stays unreachable."""


class GDAPIBlocked(GDAPIUnavailable):
    """Raised when boomlings/Cloudflare rejects the server IP (error 1005)."""


def _raise_if_blocked(text: str, endpoint: str) -> None:
    """Distinguish an IP block from a normal 'not found' response."""
    payload = text.strip()
    blocked = payload == "1005" or (
        "1005" in payload and "cloudflare" in payload.lower()
    )
    if blocked:
        raise GDAPIBlocked(
            f"{endpoint}: GD server blocked this IP (error 1005)"
        )


def parse_server_key_value_pairs(response: str) -> dict[int, str]:
    """Parse a RobTop-style key:value:key:value response into a dict."""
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


def parse_song_object(song_str: str) -> dict[str, Any] | None:
    """Parse one '~|~'-delimited Newgrounds song entry."""
    tokens = song_str.split("~|~")
    song_data: dict[str, Any] = {}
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
                i += 1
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
    from .gdapi import GDUser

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


def _search_levels(
    query: str | None = None,
    page: int = 0,
    *,
    search_type: int = 0,
    diff: str | int | None = None,
    demon_filter: int | None = None,
    star: bool | None = None,
    lengths: str | None = None,
    allow_retry: bool | None = None,
    raise_on_request_error: bool = False,
) -> SearchPage:
    """One getGJLevels21 request, including its pagination block."""
    from .gdapi import GDLevel, SearchPage

    url = f"{BOOMLINGS_BASE}/getGJLevels21.php"
    headers = {"User-Agent": USER_AGENT}
    effective_retry = (lengths is None) if allow_retry is None else allow_retry

    data: dict[str, Any] = {
        "secret": BOOMLINGS_SECRET,
        "gameVersion": 22,
        "binaryVersion": 42,
        "type": search_type,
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
    if lengths is not None:
        data["len"] = lengths

    try:
        resp = http_request(
            "POST",
            url,
            data=data,
            headers=headers,
            timeout=GD_TIMEOUT,
            policy=GD_RETRY_POLICY,
            # A blocked batch scan must stop on the first rejection.
            allow_retry=effective_retry,
        )
    except httpx.HTTPError as e:
        logger.error(f"[gdapi] search request exhausted: {e}")
        if raise_on_request_error:
            raise GDAPIUnavailable(
                "Geometry Dash level service is temporarily unavailable"
            ) from e
        return SearchPage(page=page)

    if not effective_retry and resp.status_code != 200:
        raise GDAPIUnavailable(f"Boomlings search: HTTP {resp.status_code}")
    text = resp.text.strip()
    if not effective_retry:
        _raise_if_blocked(text, "getGJLevels21")
    if text == "-1":
        return SearchPage(page=page)

    # Response sections: levels#creators#songs#page_info#hash
    parts = text.split("#")
    if len(parts) < 4:
        raise ValueError(f"响应格式不正确: {text}")

    levels_raw = parts[0]
    creators_raw = parts[1] if len(parts) > 1 else ""
    songs_raw = parts[2] if len(parts) > 2 else ""

    total, offset, page_size = 0, page * GD_PAGE_SIZE, GD_PAGE_SIZE
    page_info = parts[3].split(":")
    if len(page_info) >= 3:
        try:
            total, offset, page_size = (int(x) for x in page_info[:3])
        except ValueError:
            logger.warning(f"分页信息解析失败，按默认值处理: {parts[3]!r}")

    level_strs = [s for s in levels_raw.split("|") if s.strip()]
    levels = [GDLevel.from_server_response(s) for s in level_strs]

    creator_map: dict[int, tuple[str, int | None]] = {}
    if creators_raw:
        for entry in creators_raw.split("|"):
            if not entry.strip():
                continue
            parts_c = entry.split(":")
            if len(parts_c) >= 2:
                try:
                    uid = int(parts_c[0])
                except ValueError:
                    continue
                try:
                    account_id = int(parts_c[2])
                except (IndexError, ValueError):
                    account_id = None
                creator_map[uid] = (parts_c[1], account_id)
    for level in levels:
        pid = level.player_id
        if pid is not None and pid in creator_map:
            level.creator_name, level.creator_account_id = creator_map[pid]

    song_entries = songs_raw.split("~:~") if songs_raw else []
    song_dict: dict[int, dict[str, Any]] = {}
    for s in song_entries:
        if not s.strip():
            continue
        info = parse_song_object(s)
        if info:
            song_dict[info["id"]] = info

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


def rated_demon_page(demon_filter: int, *, platformer: bool, page: int = 0) -> SearchPage:
    """Read one filtered Rated Demon page, without retries."""
    return _search_levels(
        query="", page=page, diff=-2, demon_filter=demon_filter, star=True,
        lengths="5" if platformer else "0,1,2,3,4", raise_on_request_error=True,
    )


def awarded_demon_page(page: int = 0) -> SearchPage:
    """Read one Awarded (type=11) Demon page across both modes and all five difficulties."""
    return _search_levels(
        page=page,
        search_type=11,
        diff=-2,
        allow_retry=False,
        raise_on_request_error=True,
    )


def search_levels_page(
    query: str | None = None,
    page: int = 0,
    *,
    diff: str | int | None = None,
    demon_filter: int | None = None,
    star: bool | None = None,
    raise_on_request_error: bool = False,
) -> SearchPage:
    """Fetch one paginated getGJLevels21 page, returning empty on '-1'."""
    return _search_levels(
        query=query,
        page=page,
        diff=diff,
        demon_filter=demon_filter,
        star=star,
        raise_on_request_error=raise_on_request_error,
    )


def search_levels_by_name(name: str, page: int = 0) -> list[GDLevel]:
    """Search levels by name on boomlings and return the level list."""
    return _search_levels(query=name, page=page).levels


def get_user_info(user_id: int) -> GDUser | None:
    url = f"{BOOMLINGS_BASE}/getGJUserInfo20.php"
    headers = {"User-Agent": USER_AGENT}
    data = {
        "secret": BOOMLINGS_SECRET,
        "targetAccountID": str(user_id),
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


def search_user(name: str) -> GDUser | None:
    url = f"{BOOMLINGS_BASE}/getGJUsers20.php"
    headers = {"User-Agent": USER_AGENT}
    data = {
        "secret": BOOMLINGS_SECRET,
        "str": name,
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
    song_id: int,
) -> tuple[int, int, int, list[list[int]] | None] | None:
    """Fetch per-difficulty usage counts of one Newgrounds song.

    Returns None when the request fails or the payload cannot be parsed. On
    success returns ``(level_count, rated_count, downloads, grid)`` where grid
    is 5 rarities x 7 difficulties.
    """
    url = f"{BOOMLINGS_BASE}/getGJSongUsage.php"
    headers = {"User-Agent": USER_AGENT}
    data = {
        "secret": BOOMLINGS_SECRET,
        "songID": song_id,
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
    # Schema: level,rated,download#usageinfo
    main, _, usage_str = text.strip().partition("#")
    try:
        level_count_str, rated_count_str, downloads_str = main.split(",")
        level_count = int(level_count_str)
        rated_count = int(rated_count_str)
        downloads = int(downloads_str)
    except ValueError:
        logger.warning(
            "[gdapi] get_song_usage({}) 汇总段解析失败: {!r}", song_id, main
        )
        return None

    usage = [[0] * 7 for _ in range(5)]
    if usage_str:
        for part in usage_str.split("|"):
            part = part.strip()
            if not part:
                continue
            try:
                i, j, value = map(int, part.split(":"))
                usage[i][j] = value
            except (ValueError, IndexError):
                logger.warning(
                    "[gdapi] get_song_usage({}) 格子解析失败: {!r}", song_id, part
                )
                return None

    return level_count, rated_count, downloads, usage


def get_song_info(song_id: int) -> GDSongInfo | None:
    from .gdapi import GDSongInfo

    url = f"{BOOMLINGS_BASE}/getGJSongInfo.php"
    headers = {"User-Agent": USER_AGENT}
    data = {
        "secret": BOOMLINGS_SECRET,
        "songID": str(song_id),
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
        ret.level_count, ret.rated_count, ret.downloads, ret.usage_detail = (
            song_usage
        )
    return ret
