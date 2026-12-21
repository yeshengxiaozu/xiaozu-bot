# https://api.aredl.net/v2/docs
# get /api/aredl/levels/{level_id}
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from nonebot import logger

from xiaozu_bot.utils.http_client import request as http_request
from xiaozu_bot.utils.json_storage import write_json_atomic

from ..constants import HTTP_NOT_FOUND, HTTP_OK
from ..paths import DATA_DIR as WORK_FOLDER

# 外网请求超时。不设的话客户端会一直等，
# 而这个模块在 import 期就会去抓，等于能把 bot 卡死在启动阶段。
AREDL_TIMEOUT = 15

# Reject a refresh that lost most of its rows. Kept in sync with
# updater.paths.MIN_KEEP_RATIO; importing that module here would pull in the
# updater package (and its scheduler setup) from an api module.
MIN_KEEP_RATIO = 0.5

"""get /api/aredl/levels SCHEMA (v2, current as of 2026-12)
[{
id*: uuid           # the code didn't use the internal id of aredl
name*: string
position*: integer | null
points*: integer
status*: enum       # Pending┃MainList┃Legacy┃Removed
requires_raw_footage*: boolean
level_id*: integer
two_player*: bool   # Whether this is the 2P version of a level or not.
tags*: [string or null]
song: integer or null
edel_enjoyment: number or null
is_edel_pending*: boolean
gddl_tier: number or null
nlw_tier: string or null
nlw_tier_estimate: string or null
}]

The list endpoints (AREDL and AREPL alike) no longer return ``description``
(and ``publisher_id`` was dropped too); descriptions only exist on the
per-level detail endpoint. ``description`` is therefore optional here —
requiring it used to reject every row after the upstream change and left the
chart frozen on the old snapshot.
"""
class AREDLLevel:
    id: str
    name: str
    position: int
    points: int #100x of actual display point
    status: str
    level_id: int
    two_player: bool
    tags: list[str]
    description: str | None
    song: int | None
    edel_enjoyment: float | None
    is_edel_pending: bool
    gddl_tier: float | None
    nlw_tier: str | None

    def __init__(self, jsondict: dict[str,Any]) -> None:
        self.id = jsondict["id"]
        self.position = jsondict["position"]
        self.name = jsondict["name"]
        self.points = jsondict["points"]
        self.status = jsondict["status"]
        self.level_id = jsondict["level_id"]
        self.two_player = jsondict["two_player"]
        self.tags = jsondict["tags"]
        # Removed from the list endpoints; only the detail endpoint has it.
        self.description = jsondict.get("description")
        self.song = jsondict["song"]
        self.edel_enjoyment = jsondict["edel_enjoyment"]
        self.is_edel_pending = jsondict["is_edel_pending"]
        self.gddl_tier = jsondict["gddl_tier"]
        self.nlw_tier = jsondict["nlw_tier"]

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()

def _parse_rows(rows: object) -> tuple[list[AREDLLevel], list[int], int]:
    """Parse level rows one by one instead of all-or-nothing.

    A single renamed or null field used to make the whole list comprehension
    raise, which meant the daily refresh silently kept yesterday's chart. Now
    the bad row is skipped and its level id is reported back so the caller can
    reuse the previous snapshot entry for that specific level.

    Returns (levels, skipped_ids, malformed_rows).
    """
    levels: list[AREDLLevel] = []
    skipped_ids: list[int] = []
    malformed = 0
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            malformed += 1
            continue
        try:
            levels.append(AREDLLevel(row))
        except (KeyError, TypeError, ValueError) as exc:
            malformed += 1
            level_id = row.get("level_id")
            if isinstance(level_id, int) and level_id > 0:
                skipped_ids.append(level_id)
            logger.warning(
                f"[aredlapi] 跳过一条无法解析的榜单记录 level_id={level_id}: {exc}"
            )
    return levels, skipped_ids, malformed


def _fetch_levels(url: str) -> tuple[list[AREDLLevel], list[int]]:
    try:
        response = http_request(
            "GET", url, headers={"Content-Type": "application/json"}, timeout=AREDL_TIMEOUT
        )
    except httpx.HTTPError as e:
        logger.error(f"[aredlapi] 拉取失败 {url}: {e}")
        return [], []
    if response.status_code != HTTP_OK:
        logger.error(f"failed to fetch from {url}")
        return [], []
    try:
        rows = response.json()
    except (ValueError, TypeError):
        logger.error(f"[aredlapi] 响应不是合法 JSON: {url}")
        return [], []
    levels, skipped_ids, malformed = _parse_rows(rows)
    if malformed:
        logger.warning(
            f"[aredlapi] {url}：{malformed} 条记录解析失败，"
            f"其中 {len(skipped_ids)} 条有可用的 level_id"
        )
    logger.info(f"successfully fetch {len(levels)} levels from {url}")
    return levels, skipped_ids


def fetch_aredl_levels() -> list[AREDLLevel]:
    return _fetch_levels("https://api.aredl.net/v2/api/aredl/levels")[0]


def fetch_arepl_levels() -> list[AREDLLevel]:
    return _fetch_levels("https://api.aredl.net/v2/api/arepl/levels")[0]


def _fetch_aredl() -> tuple[list[AREDLLevel], list[int]]:
    return _fetch_levels("https://api.aredl.net/v2/api/aredl/levels")


def _fetch_arepl() -> tuple[list[AREDLLevel], list[int]]:
    return _fetch_levels("https://api.aredl.net/v2/api/arepl/levels")


# Detail endpoint: the path segment accepts a UUID, a list rank or a GD id;
# only the GD id form matters here. A 2P entry keeps the same GD id and adds
# the "_2p" suffix. The list feeds no longer carry ``description``, so that
# field is only available from this endpoint.
DETAIL_URL = "https://api.aredl.net/v2/api/{list_name}/levels/{level_id}{suffix}"
_DETAIL_ERROR = object()
_DETAIL_ABSENT = object()


def _probe_detail_description(
    level_id: int, list_name: str, two_player: bool
) -> str | object:
    """Query one detail URL and distinguish confirmed empty from errors/404s.

    Returns:
    - non-empty ``str``: trimmed description text;
    - ``""``: confirmed match for ``(level_id, two_player)`` with an explicit
      null/empty ``description`` field;
    - ``_DETAIL_ABSENT``: HTTP 404 or rank/UUID path collision;
    - ``_DETAIL_ERROR``: transient network error, non-200/404, or unexpected
      schema (callers must not negatively cache this).
    """
    suffix = "_2p" if two_player else ""
    url = DETAIL_URL.format(
        list_name=list_name, level_id=level_id, suffix=suffix
    )
    try:
        response = http_request(
            "GET",
            url,
            headers={"Content-Type": "application/json"},
            timeout=AREDL_TIMEOUT,
        )
    except (httpx.HTTPError, ValueError) as e:
        logger.warning(f"[aredlapi] 详情请求失败 {url}: {e}")
        return _DETAIL_ERROR
    if response.status_code == HTTP_NOT_FOUND:
        return _DETAIL_ABSENT
    if response.status_code != HTTP_OK:
        return _DETAIL_ERROR
    try:
        data = response.json()
    except (ValueError, TypeError):
        return _DETAIL_ERROR
    if not isinstance(data, dict):
        return _DETAIL_ERROR
    # A small GD id can collide with a list rank or UUID path segment and
    # resolve to a different level; only accept the row we asked for. Missing
    # or malformed level_id indicates a broken payload rather than absence.
    raw_level_id = data.get("level_id")
    if (
        isinstance(raw_level_id, bool)
        or not isinstance(raw_level_id, int)
        or raw_level_id <= 0
    ):
        return _DETAIL_ERROR
    if raw_level_id != level_id:
        return _DETAIL_ABSENT
    raw_two_player = data.get("two_player")
    if not isinstance(raw_two_player, bool) or raw_two_player != two_player:
        return _DETAIL_ERROR
    if "description" not in data:
        return _DETAIL_ERROR
    description = data["description"]
    if description is None:
        return ""
    if isinstance(description, str):
        return description.strip()
    return _DETAIL_ERROR


def _probe_list_description(
    level_id: int, two_player: bool, list_name: str
) -> str | object:
    """Probe solo (and 2P when needed) for one list, keeping transient errors distinct."""
    variants = (False, True) if two_player else (False,)
    saw_error = False
    saw_empty = False
    for use_two_player in variants:
        outcome = _probe_detail_description(level_id, list_name, use_two_player)
        if isinstance(outcome, str) and outcome:
            return outcome
        if outcome == "":
            saw_empty = True
        elif outcome is _DETAIL_ERROR:
            saw_error = True
    if saw_error:
        return _DETAIL_ERROR
    if saw_empty:
        return ""
    return _DETAIL_ABSENT


def _fetch_detail_description(
    level_id: int, list_name: str, two_player: bool
) -> str | None:
    outcome = _probe_detail_description(level_id, list_name, two_player)
    return outcome if isinstance(outcome, str) else None


def fetch_description(
    level_id: int, two_player: bool = False, list_name: str = "aredl"
) -> str | None:
    """Fetch one level's description from the AREDL detail endpoint.

    Returns a non-empty string when present, ``""`` when upstream confirmed the
    level has no description, and ``None`` on 404, ID collision, or errors.
    """
    outcome = _probe_list_description(level_id, two_player, list_name)
    return outcome if isinstance(outcome, str) else None


def _load_cached_levels(path: Path) -> tuple[list[AREDLLevel], bool, bool]:
    """Load a cache and report (levels, fresh, readable).

    readable is False only when the file is absent or cannot be parsed at all.
    The startup path needs that bit separately from fresh: an unreadable file
    must keep whatever is already in memory, while a readable file without
    usable rows does mean the chart is empty. Freshness only ever drives the
    background refresh.
    """
    if not path.exists():
        return [], False, False
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        # ValueError also covers JSONDecodeError and UnicodeDecodeError: this
        # runs at import time, so a half-written or non-UTF-8 snapshot must
        # degrade to "no cache" instead of breaking the plugin load.
        logger.exception(f"[aredlapi] 缓存读不了，当过期处理: {path}")
        return [], False, False
    if not isinstance(data, dict):
        logger.warning(f"[aredlapi] 缓存顶层不是对象，当过期处理: {path}")
        return [], False, True
    levels, _skipped, malformed = _parse_rows(data.get("levels", []))
    timestamp = data.get("timestamp")
    # A cache that lost rows to parsing is not "fresh": refetch rather than
    # serving a silently shrunken chart from disk. A hand-edited snapshot can
    # carry a non-numeric timestamp; that only makes it stale, it must not
    # raise TypeError out of the import-time path.
    fresh = (
        isinstance(timestamp, int | float)
        and time.time() - timestamp < 24 * 3600
        and not malformed
    )
    return levels, fresh, True


def _retain_previous(
    levels: list[AREDLLevel], skipped_ids: list[int], path: Path
) -> tuple[list[AREDLLevel], int]:
    """Reuse the previous snapshot entry for ids whose new row failed to parse.

    Only the affected levels are carried over; everything else comes from this
    run, so a format change in one field degrades to "that level is one day
    stale" instead of "the whole chart is one day stale".
    """
    if not skipped_ids:
        return levels, 0
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        rows = data.get("levels") if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return levels, 0
    if not isinstance(rows, list):
        return levels, 0

    wanted = set(skipped_ids)
    merged = list(levels)
    retained = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("level_id") not in wanted:
            continue
        try:
            merged.append(AREDLLevel(row))
        except (KeyError, TypeError, ValueError):
            logger.warning(
                f"[aredlapi] 旧快照里这条也解析不了 level_id={row.get('level_id')}"
            )
            continue
        retained += 1
    return merged, retained


def _load_levels(
    filename: str,
    label: str,
    fetcher: Callable[[], tuple[list[AREDLLevel], list[int]]],
    force: bool = False,
) -> tuple[list[AREDLLevel], bool]:
    """Load a cached source, returning (levels, refreshed_from_network)."""
    path = WORK_FOLDER / filename
    cached_levels, fresh, _readable = _load_cached_levels(path)
    if fresh and not force:
        logger.info(f"successly load {len(cached_levels)} levels from {filename}")
        return cached_levels, False
    if force:
        logger.info(f"force refresh {label}, trying to re-fetch levels...")
    else:
        logger.info("cache expired, trying to re-fetch levels...")
    fetched_levels, skipped_ids = fetcher()
    if skipped_ids:
        fetched_levels, retained = _retain_previous(fetched_levels, skipped_ids, path)
        logger.warning(
            f"[aredlapi] {label}：{len(skipped_ids)} 条记录本次解析失败，"
            f"沿用旧快照中的 {retained} 条"
        )
    if not fetched_levels and cached_levels:
        logger.warning(f"[aredlapi] 刷新失败，继续使用过期的 {label} 缓存")
        return cached_levels, False
    refreshed = False
    if fetched_levels:
        # Same guard as updater.paths.publish(): a snapshot that lost most of
        # its rows is almost always an upstream format change, not a real
        # shrink. Keep the old file instead of overwriting it with a stub.
        if cached_levels and len(fetched_levels) < len(cached_levels) * MIN_KEEP_RATIO:
            logger.error(
                f"[aredlapi] {label} 新数据只有 {len(fetched_levels)} 条，"
                f"旧缓存有 {len(cached_levels)} 条，拒绝覆写，继续使用旧缓存"
            )
            return cached_levels, False
        levels_data = [level.to_dict() for level in fetched_levels]
        try:
            write_json_atomic(
                path, {"timestamp": time.time(), "levels": levels_data}, indent=4
            )
        except OSError:
            # The atomic helper leaves the previous snapshot untouched on failure,
            # so serving it keeps memory and disk in agreement. Without a usable
            # snapshot, keep this run's rows rather than wiping the chart.
            logger.exception(f"[aredlapi] {label} 快照写入失败，保留旧缓存: {path}")
            return cached_levels or fetched_levels, False
        refreshed = True
    else:
        logger.error(f"failed to save 0 {label} level datas")
    return fetched_levels, refreshed


def get_aredl_levels(force: bool = False) -> list[AREDLLevel]:
    return _load_levels("aredl_levels.json", "AREDL", _fetch_aredl, force=force)[0]


def get_arepl_levels(force: bool = False) -> list[AREDLLevel]:
    return _load_levels("arepl_levels.json", "AREPL", _fetch_arepl, force=force)[0]


aredllevels: list[AREDLLevel] = []
arepllevels: list[AREDLLevel] = []
aredl_dict: dict[int, AREDLLevel] = {}
# level_id -> the AREDL entry of the solo version / the 2P version.
# aredl_dict keeps only one entry per level id (the better placement), so it
# cannot answer "what are both ranks" for a level listed on the solo and the
# 2P charts at once. Both indexes come from aredllevels only, same reason as
# the position index below: AREPL positions are a separate ranking.
aredl_solo_dict: dict[int, AREDLLevel] = {}
aredl_two_player_dict: dict[int, AREDLLevel] = {}
# position -> level, built from aredllevels only. AREPL has its own numbering,
# so platformer placements must not leak into the AREDL rank lookup.
aredl_position_dict: dict[int, AREDLLevel] = {}
# Highest rank currently on the AREDL list (0 when nothing is loaded).
# Commands use it to reject out-of-range input without touching the dict.
aredl_max_position: int = 0
# level_id -> list name ("aredl" / "arepl") the entry came from. Detail
# requests need the right list in the path; AREPL-only rows are reachable
# through aredl_dict too, so the dict key alone does not tell them apart.
_level_lists: dict[int, str] = {}

# The updater reloads these tables on a worker thread while searches read them.
# New tables are built outside the lock and swapped in place under it; readers
# take the same lock so they never observe an empty or half-built index.
_lock = threading.RLock()


def _publish(new_aredl: list[AREDLLevel], new_arepl: list[AREDLLevel]) -> None:
    """Build every index from fresh lists, then swap them in under the lock."""
    global aredl_max_position

    by_id: dict[int, AREDLLevel] = {}
    positions: dict[int, AREDLLevel] = {}
    solo: dict[int, AREDLLevel] = {}
    two_player: dict[int, AREDLLevel] = {}
    level_lists: dict[int, str] = {}
    for level in new_aredl:
        # Keep the first entry per position, same tie-break as aredl_dict.
        by_id.setdefault(level.level_id, level)
        positions.setdefault(level.position, level)
        level_lists.setdefault(level.level_id, "aredl")
        target = two_player if level.two_player else solo
        target.setdefault(level.level_id, level)
    for level in new_arepl:
        by_id.setdefault(level.level_id, level)
        level_lists.setdefault(level.level_id, "arepl")

    with _lock:
        aredllevels[:] = new_aredl
        arepllevels[:] = new_arepl
        aredl_dict.clear()
        aredl_dict.update(by_id)
        aredl_position_dict.clear()
        aredl_position_dict.update(positions)
        aredl_solo_dict.clear()
        aredl_solo_dict.update(solo)
        aredl_two_player_dict.clear()
        aredl_two_player_dict.update(two_player)
        _level_lists.clear()
        _level_lists.update(level_lists)
        aredl_max_position = max(positions, default=0)


def reload(allow_network: bool = True, force: bool = False) -> bool:
    """重新拉取 AREDL / AREPL 数据并重建查询字典。

    注意这里必须原地改 list/dict（clear + extend/update）而不是重新赋值：
    别的模块是 `from .aredlapi import aredllevels` 拿走引用的，重新赋值它们看不到。
    新数据先在局部变量里建好（抓取可能很慢，全程不碰共享状态），再在锁内一次性替换。

    ``allow_network=False`` 只读本地缓存，缓存缺失/损坏时保留内存里的旧数据。
    ``force=True`` 忽略 24 小时缓存窗口，强制从上游重新抓取。
    Returns whether both snapshots were refreshed from the network this call.
    """
    refreshed = False
    if allow_network:
        new_aredl, aredl_refreshed = _load_levels(
            "aredl_levels.json", "AREDL", _fetch_aredl, force=force
        )
        new_arepl, arepl_refreshed = _load_levels(
            "arepl_levels.json", "AREPL", _fetch_arepl, force=force
        )
        refreshed = aredl_refreshed and arepl_refreshed
    else:
        new_aredl, _fresh, _readable = _load_cached_levels(
            WORK_FOLDER / "aredl_levels.json"
        )
        new_arepl, _fresh, _readable = _load_cached_levels(
            WORK_FOLDER / "arepl_levels.json"
        )
        # An empty read is not evidence that the chart is empty; keep memory.
        if not new_aredl:
            new_aredl = list(aredllevels)
        if not new_arepl:
            new_arepl = list(arepllevels)

    _publish(new_aredl, new_arepl)

    logger.info(
        f"[aredlapi] 已加载 {len(aredl_dict)} 条关卡，"
        f"AREDL 最大排名 {aredl_max_position}"
    )
    return refreshed


def load_from_cache_only() -> None:
    """Load the on-disk snapshots without ever touching the network.

    This runs at import time, so it must never raise: a missing, corrupt or
    wrongly shaped cache only costs the chart until the background refresh
    started by the startup hook replaces it. A readable snapshot is used as-is
    even when its timestamp is old -- freshness only decides whether reload()
    refetches, never whether the startup path may read the file.
    """
    aredl_levels, _fresh_aredl, aredl_readable = _load_cached_levels(
        WORK_FOLDER / "aredl_levels.json"
    )
    arepl_levels, _fresh_arepl, arepl_readable = _load_cached_levels(
        WORK_FOLDER / "arepl_levels.json"
    )
    # An unreadable file is not evidence that the chart is empty: keep the
    # current tables and let the background refresh fill them in. At import
    # time they are both empty, so this is just "start without data".
    if not (aredl_readable and arepl_readable):
        logger.warning("[aredlapi] 启动时没读到可用缓存，等后台刷新")
        return

    _publish(aredl_levels, arepl_levels)
    logger.info(f"[aredlapi] 启动时从缓存载入 {len(aredl_dict)} 条关卡")


# import 期只读本地缓存。
# 以前这里直接 reload()，缓存超过 24 小时就会在插件加载阶段同步打两次外网 ——
# api.aredl.net 一慢，nonebot 的 load_from_toml 就卡死，bot 起不来也不报错。
# 真正的刷新挪到 gdlevelsearch/__init__.py 的 startup 钩子里后台做。
load_from_cache_only()


class Aredl:
    @staticmethod
    def getlevelbyid(level_id: int) -> AREDLLevel | None:
        with _lock:
            level = aredl_dict.get(level_id)
        if level is not None:
            logger.trace(f"Level ID {level_id} found in aredl_dict as #{level.position}")
        return level

    @staticmethod
    def getlevelbyposition(position: int) -> AREDLLevel | None:
        """Look a level up by its AREDL rank (1-based)."""
        with _lock:
            return aredl_position_dict.get(position)

    @staticmethod
    def getmaxposition() -> int:
        """Highest AREDL rank currently loaded; 0 when the list is empty."""
        with _lock:
            return aredl_max_position

    @staticmethod
    def getrankpair(level_id: int) -> tuple[AREDLLevel | None, AREDLLevel | None]:
        """Return (solo, 2P) AREDL entries for one GD level id.

        Either side is None when that version is not on the list. Only the
        AREDL chart feeds these indexes; AREPL entries are unreachable here.
        """
        with _lock:
            return aredl_solo_dict.get(level_id), aredl_two_player_dict.get(level_id)

    @staticmethod
    def getdescription(level_id: int, two_player: bool = False) -> str | None:
        """Fetch the description on demand from the detail endpoint.

        Returns ``""`` only when all required detail probes succeeded and
        confirmed the level has no description, so callers can cache ``""``
        without turning transient failures into permanent blanks.
        """
        with _lock:
            list_name = _level_lists.get(level_id)
        # Ad-hoc entries built outside _publish (tests, partial caches) have
        # no list mapping; try AREDL first and AREPL after that.
        candidates = (list_name,) if list_name else ("aredl", "arepl")
        saw_error = False
        saw_empty = False
        for candidate in candidates:
            outcome = _probe_list_description(level_id, two_player, candidate)
            if isinstance(outcome, str) and outcome:
                return outcome
            if outcome == "":
                saw_empty = True
            elif outcome is _DETAIL_ERROR:
                saw_error = True
        if not saw_error and saw_empty:
            return ""
        return None

# 这里原本自己挂了一个 3 点的 scheduled_job，但它是坏的：赋值的是局部变量，
# 没有 global，抓完数据就丢了，模块全局一直是启动时那份。
# 现在统一由 gdlevelsearch 的 reload_all() 在每日更新跑完后调用上面的 reload()。
