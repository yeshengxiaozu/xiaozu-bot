"""Match sheet levels to official Geometry Dash level ids.

The official boomlings search is the only matching source. The third-party
GDDL history mirror lagged behind newly added levels, so a fresh list entry
could end up matched against another level that merely shared its name; that
wrong id was then cached forever and every later update reused it.

Cache, unmatched-list and manual-fix behavior is unchanged. A name-only hit
is accepted only when it is the lone same-name candidate: the official server
is authoritative and every rated list level is in it, so a single hit is
almost always the right level with a changed credit. When several same-name
candidates exist, the creator must pick exactly one.
"""

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePath
from threading import Lock

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

from ...api.gdapi import DEMON_STARS, GDLevel, search_levels_page

CACHE_FILENAME = "metadata.json"
UNMATCHED_FILENAME = "metadata_unmatched.json"
# Which sheet an unmatched row came from. getmetadata passes the label so
# *gdsearch_manage can tell the admin where to look for the right name.
SOURCE_LABELS = {
    "nlw_levels.json": "NLW",
    "ids_levels.json": "IDS",
    "lw_levels.json": "LW",
    "hds_levels.json": "HDS",
    "idl.json": "IDL",
}
# Boomlings is happier with a few concurrent requests than with a burst.
MAX_CONCURRENT = 3
REQUEST_INTERVAL = 0.5
# A common name can match dozens of rated levels. Five pages (50 results)
# contains every same-name demon we have seen; "hope" needs the 4th page
# (37 rated results). Beyond that stop and let the row go to manual matching
# instead of crawling the whole search.
MAX_SEARCH_PAGES = 5

# "Alice and more", "Alice & more", "Alice, more" are all credit suffixes, not
# separate creators. Split the rest on the usual collaborator separators.
_MORE_SUFFIX = re.compile(r"(?:,?\s*(?:and|&|\+)\s*more)\s*$", re.IGNORECASE)
_CREATOR_SPLIT = re.compile(r"\s*(?:,|&|\+|\band\b)\s*", re.IGNORECASE)


class AmbiguousLevelMatch(Exception):
    """Same-name candidates exist, but the creator cannot pick exactly one."""


def normalize_creator_name(name: str) -> str:
    """Normalize a creator name for the metadata cache key."""
    return name.replace("&", "and").strip().lower()


def _normalize_text(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _creator_parts(value: object) -> list[str]:
    text = _normalize_text(value)
    text = _MORE_SUFFIX.sub("", text)
    return [part.strip() for part in _CREATOR_SPLIT.split(text) if part.strip()]


def _creators_match(sheet_creator: object, gd_creator: object) -> bool:
    """True when the sheet credit and the in-game creator overlap.

    Sheet cells list collaborators ("Alice, Bob & Carol", "Alice and more")
    while boomlings stores one uploader account. A shared component is enough;
    short prefixes are tolerated because Boomlings and the sheets disagree on
    trailing digits ("nikver" vs "nikver19"). Anything shorter than four
    characters must match exactly so "A" does not match every creator.
    """
    for left in _creator_parts(sheet_creator):
        for right in _creator_parts(gd_creator):
            if left == right:
                return True
            short, long = (left, right) if len(left) <= len(right) else (right, left)
            if len(short) >= 4 and short in long:
                return True
    return False


def _is_exact_demon(level: GDLevel, normalized_name: str) -> bool:
    try:
        stars = int(level.stars or 0)
    except (TypeError, ValueError):
        return False
    return stars >= DEMON_STARS and _normalize_text(level.level_name) == normalized_name


def fetch_level_id(name: str, creator: str) -> int | None:
    """Return the id of the one official level matching name + creator.

    Returns None when the search contains no exact-name demon at all.
    Raises AmbiguousLevelMatch when exact-name candidates exist but zero or
    several of them match the creator; those rows need a human. Network errors
    propagate so the caller can skip the row without recording it as
    "not found".
    """
    normalized_name = _normalize_text(name)
    if not normalized_name:
        return None

    candidates: dict[int, GDLevel] = {}
    page = 0
    while page < MAX_SEARCH_PAGES:
        result = search_levels_page(
            query=name,
            page=page,
            star=True,
            raise_on_request_error=True,
        )
        for level in result.levels:
            if not isinstance(level.level_id, int) or level.level_id <= 0:
                continue
            if _is_exact_demon(level, normalized_name):
                candidates[level.level_id] = level

        page_size = result.page_size or len(result.levels) or 1
        total = result.total or 0
        if not result.levels or len(result.levels) < page_size:
            break
        if total and (page + 1) * page_size >= total:
            break
        page += 1

    if not candidates:
        return None

    matches = [
        level
        for level in candidates.values()
        if _creators_match(creator, level.creator_name)
    ]
    if len(matches) == 1:
        return matches[0].level_id
    if not matches and len(candidates) == 1:
        # Credit changes (a new uploader, a removed collaborator) can leave
        # the sheet without any overlap with the official creator list. A
        # lone same-name demon is still overwhelmingly likely to be the
        # right level, and accepting it avoids a manual match for every
        # such rename.
        only = next(iter(candidates.values()))
        logger.warning(
            f"Unique same-name fallback for {name!r} by {creator!r}: "
            f"official creator is {only.creator_name!r}"
        )
        return only.level_id
    raise AmbiguousLevelMatch(
        f"{name!r} by {creator!r}: {len(candidates)} same-name demon(s), "
        f"{len(matches)} creator match(es)"
    )


def save_metadata_cache(cache: list[dict], cache_dir: str):
    """保存 metadata 缓存到文件"""
    path = Path(cache_dir) / CACHE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, cache, indent=4)
    return []


def load_metadata_cache(cache_dir: Path):
    """读取 metadata 缓存到文件"""
    path = Path(cache_dir) / CACHE_FILENAME
    if path.exists():
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.warning("Failed to load metadata cache, starting fresh")
    return []


def load_unmatched(cache_dir: Path) -> list[dict]:
    """读取「自动匹配确定失败」的关卡清单（name + creator + 失败原因）。"""
    path = Path(cache_dir) / UNMATCHED_FILENAME
    if path.exists():
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception:
            logger.warning("Failed to load unmatched cache, starting fresh")
    return []


def save_unmatched(cache_dir: Path, entries: list[dict]) -> None:
    """写入「自动匹配确定失败」的关卡清单。"""
    path = Path(cache_dir) / UNMATCHED_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, entries, indent=4)


def _prune_unmatched(cache_dir: Path, unmatched_map: dict, resolved_keys: set) -> None:
    """把本轮已自动解决的条目从清单移除并写回，其余按关卡名排序保留。"""
    for key in resolved_keys:
        unmatched_map.pop(key, None)
    save_unmatched(
        cache_dir,
        sorted(
            unmatched_map.values(),
            key=lambda e: (e.get("name", "").lower(), e.get("creator", "").lower()),
        ),
    )


class RateLimiter:
    """简单的间隔控速器"""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._last = 0.0
        self._lock = Lock()

    def wait(self):
        with self._lock:
            elapsed = time.time() - self._last
            if elapsed < self.interval:
                time.sleep(self.interval - elapsed)
            self._last = time.time()


def source_label(filename: str) -> str:
    """Human-readable sheet label for an unmatched entry, e.g. ``NLW``."""
    name = PurePath(filename).name
    return SOURCE_LABELS.get(name, PurePath(name).stem)


# ---------- 主功能：为关卡列表填充 ID ----------
def enrich_levels_with_ids(
    levels: list[dict],
    cache_dir: Path,
    max_workers: int = MAX_CONCURRENT,
    interval: float = REQUEST_INTERVAL,
    source: str = "",
) -> None:
    """为 levels 列表中的每个关卡添加 'id' 字段（官方服 level_id）。

    该操作直接修改传入的 levels 对象。

    levels: 列表，每个元素应包含 'name' 和 'creator' 键。
    cache_dir: 缓存目录，会在此目录下读写 metadata.json。
    source: 这批关卡来自哪个榜单，只用于给未匹配清单标注来源。
    """
    effective_workers = min(max(1, max_workers), MAX_CONCURRENT)
    logger.info(
        f"Metadata fetch concurrency: requested={max_workers}, "
        f"effective={effective_workers}"
    )

    # 加载现有缓存
    cache = load_metadata_cache(cache_dir)
    # 建立快速查找： (name, normalized_creator) -> id
    cache_map = {}
    for entry in cache:
        key = (entry["name"], entry["creator"])
        cache_map[key] = int(entry["id"])

    # 未匹配清单：上一轮「确定失败」的关卡；本轮自动解决掉的移除，仍失败的保留/新增
    unmatched = load_unmatched(cache_dir)
    unmatched_map = {(e["name"], e["creator"]): e for e in unmatched}
    resolved_keys: set[tuple[str, str]] = set()

    # 找出需要抓取的关卡
    to_fetch = []
    for level in levels:
        name = level["name"]
        creator_norm = normalize_creator_name(level["creator"])
        key = (name, creator_norm)
        if key in cache_map:
            level["id"] = cache_map[key]
            resolved_keys.add(key)
        else:
            to_fetch.append((level, name, level["creator"], creator_norm))

    if not to_fetch:
        logger.info("All levels already have metadata cached.")
        _prune_unmatched(cache_dir, unmatched_map, resolved_keys)
        return

    logger.info(f"Fetching metadata for {len(to_fetch)} levels...")
    rate_limiter = RateLimiter(interval)
    lock = Lock()
    new_entries = []

    def record_unmatched(name: str, creator_norm: str, reason: str) -> None:
        """记一条「自动匹配确定失败」：已有条目只更新原因，不重复加。"""
        with lock:
            key = (name, creator_norm)
            entry = unmatched_map.get(key)
            if entry is None:
                unmatched_map[key] = {
                    "name": name,
                    "creator": creator_norm,
                    "reason": reason,
                    "source": source,
                    "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            else:
                entry["reason"] = reason
                if source:
                    entry["source"] = source

    def fetch_one(level_obj, name, creator_raw, creator_norm):
        # 查询前再次检查缓存（防止并发重复插入）
        with lock:
            if (name, creator_norm) in cache_map:
                level_obj["id"] = cache_map[(name, creator_norm)]
                return

        rate_limiter.wait()

        try:
            level_id = fetch_level_id(name, creator_raw)
        except AmbiguousLevelMatch as exc:
            logger.info(f"Multiple same-name candidates: {exc}")
            record_unmatched(name, creator_norm, "ambiguous")
            return
        except Exception as e:
            # 网络/格式异常不落盘：多半是瞬时的，下一次跑大概率自愈。
            logger.error(
                f"Error fetching metadata for '{name}' by '{creator_raw}': "
                f"{type(e).__name__}: {e}"
            )
            return

        if level_id is None:
            logger.error(f"Could not find metadata for '{name}' by '{creator_raw}'")
            record_unmatched(name, creator_norm, "not-found")
            return

        level_obj["id"] = int(level_id)
        entry = {"name": name, "creator": creator_norm, "id": level_id}

        with lock:
            cache_map[(name, creator_norm)] = level_id
            new_entries.append(entry)
            resolved_keys.add((name, creator_norm))

    # 使用线程池并发
    with ThreadPoolExecutor(max_workers=effective_workers) as executor:
        futures = [
            executor.submit(fetch_one, level, name, creator_raw, creator_norm)
            for level, name, creator_raw, creator_norm in to_fetch
        ]
        # 等待所有任务完成
        for future in as_completed(futures):
            future.result()  # 抛出异常（如果有）

    # 保存缓存，并清理未匹配清单
    cache.extend(new_entries)
    save_metadata_cache(cache, cache_dir)
    _prune_unmatched(cache_dir, unmatched_map, resolved_keys)
    logger.info(f"Metadata fetch complete. {len(new_entries)} new entries added to cache.")
