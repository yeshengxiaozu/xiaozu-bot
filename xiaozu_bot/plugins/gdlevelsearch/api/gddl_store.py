"""Local GDDL level snapshot and offline query helpers."""

from __future__ import annotations

import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

from ..paths import DATA_DIR
from .gddl_fields import normalize_snapshot_row

DATA_FILE = DATA_DIR / "gddl_levels.json"

PAGE_SIZE = 25
FETCH_INTERVAL = 3
FETCH_WORKERS = 3
# Backoff between attempts on the same page. Three escalating waits give a
# rate-limit window time to refill while keeping total scan time bounded.
RETRY_DELAYS = (5, 15, 30)
# Escalate partial snapshot publication from WARNING to ERROR once this many
# pages fail to recover; isolated page blips are safely covered by old data.
PARTIAL_ERROR_THRESHOLD = 10

levels: list[dict[str, Any]] = []
by_id: dict[int, dict[str, Any]] = {}
_by_name: dict[str, list[dict[str, Any]]] = {}
fetched_at: str | None = None

# Readers run on search/render worker threads while the updater reloads the
# snapshot on its own thread. Rebuilding "clear then refill" in place would let
# a reader observe an empty or half-filled table, so every read and the whole
# swap below happen under this lock.
_lock = threading.RLock()


@dataclass(frozen=True)
class FetchResult:
    """Outcome of one best-effort snapshot scan."""

    levels: list[dict[str, Any]]
    failed_pages: list[int]
    fetched_at: str


def get_by_id(level_id: str | int) -> dict[str, Any] | None:
    try:
        key = int(level_id)
    except (TypeError, ValueError):
        return None
    with _lock:
        return by_id.get(key)


def get_by_name(name: str) -> list[dict[str, Any]]:
    with _lock:
        return list(_by_name.get(name.strip().lower(), ()))


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _matches(level: dict[str, Any], filters: dict[str, Any]) -> bool:
    name = filters.get("name")
    if name is not None and str(level.get("name") or "").strip().lower() != str(name).strip().lower():
        return False

    difficulty = filters.get("difficulty")
    if difficulty is not None and (
        str(level.get("difficulty") or "").strip().lower()
        != str(difficulty).strip().lower()
    ):
        return False

    rating = _number(level.get("rating"))
    enjoyment = _number(level.get("enjoyment"))
    bounds = (
        (rating, "minRating", "maxRating"),
        (enjoyment, "minEnjoyment", "maxEnjoyment"),
    )
    for value, minimum, maximum in bounds:
        if filters.get(minimum) is not None:
            lower = _number(filters[minimum])
            if lower is None or value is None or value < lower:
                return False
        if filters.get(maximum) is not None:
            upper = _number(filters[maximum])
            if upper is None or value is None or value > upper:
                return False
    return True


def _snapshot() -> list[dict[str, Any]]:
    """Copy the level list so a concurrent reload cannot truncate iteration."""
    with _lock:
        return list(levels)


def search_levels(
    page: int = 0,
    limit: int = 1,
    sort: str = "ID",
    sort_direction: str | None = None,
    **filters: Any,
) -> dict[str, Any] | None:
    """Run the subset of GDDL search supported by the local snapshot.

    The payload uses the same keys as the remote search endpoint (notably the
    rows under "data"), because Gddl.searchlevels hands either source to the
    same callers.
    """
    supported = {
        "name",
        "difficulty",
        "minRating",
        "maxRating",
        "minEnjoyment",
        "maxEnjoyment",
        "minSubmissionCount",
    }
    if any(key not in supported and value is not None for key, value in filters.items()):
        return None

    result = [level for level in _snapshot() if _matches(level, filters)]

    # Submission counts are not part of the snapshot rows, so a query that
    # requires a minimum cannot be answered from it. Saying "no answer" is the
    # only honest reply: returning the unfiltered pool made *dailydemon cache a
    # level with a handful of submissions, and that answer stuck for the day.
    minimum_submissions = filters.get("minSubmissionCount")
    if minimum_submissions is not None:
        minimum = _number(minimum_submissions)
        if minimum is None:
            return None
        filtered = []
        for level in result:
            submissions = _number(level.get("submissionCount"))
            if submissions is None:
                return None
            if submissions >= minimum:
                filtered.append(level)
        result = filtered

    direction = (sort_direction or "asc").lower()
    if not result:
        return None
    page = max(0, int(page))
    limit = max(1, int(limit))
    start = page * limit
    total = len(result)
    if sort.lower() == "random":
        if start == 0 and limit < total:
            page_rows = random.sample(result, limit)
        else:
            random.shuffle(result)
            page_rows = result[start : start + limit]
    elif sort.lower() == "id":
        result.sort(
            key=lambda level: int(level.get("id", 0)),
            reverse=direction == "desc",
        )
        page_rows = result[start : start + limit]
    else:
        return None

    return {
        "total": total,
        "limit": limit,
        "page": page,
        "data": page_rows,
    }


def _rebuild_indexes(
    new_levels: list[dict[str, Any]],
    stamp: str | None,
    *,
    normalized: bool = False,
) -> None:
    """Replace all lookup indexes from one validated snapshot.

    The new tables are built completely before the shared names are touched;
    the in-place swap then happens under ``_lock`` so no reader ever sees an
    empty or partially filled index. The swap must stay in place because other
    modules hold references to these containers.
    """
    global fetched_at
    fresh_levels: list[dict[str, Any]] = []
    fresh_by_id: dict[int, dict[str, Any]] = {}
    fresh_by_name: dict[str, list[dict[str, Any]]] = {}
    for level in new_levels:
        # Accept both the v3 snapshot rows and raw v4 rows (levelId + UUID id)
        # so an older or newer file on disk always loads into one shape.
        row = level if normalized else normalize_snapshot_row(level)
        if row is None:
            continue
        level_id = row["id"]
        fresh_levels.append(row)
        fresh_by_id[level_id] = row
        name = str(row.get("name") or "").strip().lower()
        if name:
            fresh_by_name.setdefault(name, []).append(row)

    with _lock:
        levels[:] = fresh_levels
        by_id.clear()
        by_id.update(fresh_by_id)
        _by_name.clear()
        _by_name.update(fresh_by_name)
        fetched_at = stamp


def reload(path: Path | None = None) -> None:
    """Load a usable local snapshot and rebuild its in-memory indexes."""
    if path is None:
        path = DATA_FILE
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        logger.info(f"[gddl_store] no usable snapshot at {path}")
        return
    new_levels = payload.get("levels") if isinstance(payload, dict) else None
    if not isinstance(new_levels, list) or not new_levels:
        return
    usable_levels = []
    for level in new_levels:
        row = normalize_snapshot_row(level)
        if row is not None and _valid_id(row):
            usable_levels.append(row)
    if not usable_levels:
        return
    _rebuild_indexes(
        usable_levels, payload.get("fetchedAt"), normalized=True
    )
    with _lock:
        count, stamp = len(levels), fetched_at
    logger.info(f"[gddl_store] loaded {count} levels ({stamp})")


def _merge_old_data_for_failed_pages(
    new_levels: list[dict[str, Any]],
    failed_pages: list[int],
    path: Path,
) -> tuple[list[dict[str, Any]], int]:
    """Merge old records only for IDs not returned by the successful scan.

    Remote data always wins for an ID, so page-boundary shifts cannot overwrite
    a newer snapshot record with stale data. Any old ID the scan did not return
    is kept: pagination is ordered by rank, not by ID range, so
    ``id // PAGE_SIZE`` does not tell which page a record belonged to and would
    drop most of the old data whenever a page failed.
    """
    if not failed_pages:
        return new_levels, 0

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = None
    old_levels = payload.get("levels") if isinstance(payload, dict) else None
    if not isinstance(old_levels, list):
        old_levels = []

    merged: dict[int, dict[str, Any]] = {}
    for level in new_levels:
        row = normalize_snapshot_row(level)
        if row is not None and _valid_id(row):
            merged[row["id"]] = row
    retained = 0
    for level in old_levels:
        row = normalize_snapshot_row(level)
        if row is None or not _valid_id(row):
            continue
        level_id = row["id"]
        if level_id in merged:
            continue
        merged[level_id] = row
        retained += 1

    return list(merged.values()), retained


def _valid_id(level: dict[str, Any]) -> bool:
    """Real GD level ids are positive; 0 marks a level that does not exist."""
    try:
        return int(level["id"]) > 0
    except (KeyError, TypeError, ValueError):
        return False


def _save(
    new_levels: list[dict[str, Any]],
    failed_pages: list[int],
    path: Path | None = None,
) -> str:
    if path is None:
        path = DATA_FILE
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    stored_levels = []
    for level in new_levels:
        stored = level.copy()
        stored.setdefault("fetchedAt", stamp)
        stored_levels.append(stored)
    payload = {
        "fetchedAt": stamp,
        "total": len(stored_levels),
        "partial": bool(failed_pages),
        "failedPages": failed_pages,
        "levels": stored_levels,
    }
    # 走公共的原子写：临时文件名带随机后缀，03:00 的后台抓取和 07:00 的
    # 快照刷新各写各的，不会互相截断同一个 .tmp 再把它 replace 成坏文件。
    write_json_atomic(path, payload, indent=None)
    return stamp


def fetch_all_levels() -> FetchResult | None:
    """Fetch a remote snapshot while tolerating failures on non-initial pages.

    Page zero is required because it establishes the total page count. Data
    for failed later pages is merged back by ID during publication.
    """
    try:
        from .gddlapi import Gddl
    except ImportError:  # standalone updater script mode
        from gddlapi import Gddl

    cooldown_lock = threading.Lock()
    cooldown_until = 0.0

    def push_cooldown(delay: float) -> None:
        nonlocal cooldown_until
        target = time.monotonic() + delay
        with cooldown_lock:
            cooldown_until = max(cooldown_until, target)

    def wait_for_cooldown() -> None:
        with cooldown_lock:
            remaining = cooldown_until - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

    def page(number: int) -> dict[str, Any] | None:
        return Gddl._searchlevels_online(
            page=number,
            limit=PAGE_SIZE,
            sort="ID",
            sort_direction="asc",
            quiet=True,
        )

    def fetch_with_retry(number: int) -> dict[str, Any] | None:
        wait_for_cooldown()
        payload = page(number)
        for delay in RETRY_DELAYS:
            if payload is not None:
                return payload
            push_cooldown(delay)
            logger.warning(f"[gddl_store] page {number} failed; retrying in {delay}s")
            time.sleep(delay)
            payload = page(number)
        return payload

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as executor:
        # Fetch page zero first because it provides the total page count, and
        # through the same retry path: one hiccup here used to abandon a scan
        # that would otherwise have taken twenty minutes of fetching anyway.
        first = executor.submit(fetch_with_retry, 0).result()
        if not first or not first.get("data"):
            logger.warning("[gddl_store] first page was empty; abandoning scan")
            return None
        total = int(first.get("total") or 0)
        pages = max(1, -(-total // PAGE_SIZE))
        seen: dict[int, dict[str, Any]] = {}
        failed_pages: list[int] = []
        for level in first.get("data") or []:
            row = normalize_snapshot_row(level)
            if row is not None:
                seen[row["id"]] = row

        for batch_start in range(1, pages, FETCH_WORKERS):
            # Keep a pause between batches, extending it if any worker recently
            # triggered a shared rate-limit cooldown.
            with cooldown_lock:
                remaining = cooldown_until - time.monotonic()
            time.sleep(max(FETCH_INTERVAL, remaining))
            batch = range(batch_start, min(batch_start + FETCH_WORKERS, pages))
            futures = {
                executor.submit(fetch_with_retry, number): number for number in batch
            }
            for future in as_completed(futures):
                number = futures[future]
                payload = future.result()
                if payload is None:
                    logger.warning(
                        f"[gddl_store] page {number} failed after "
                        f"{1 + len(RETRY_DELAYS)} attempts; will retain old records"
                    )
                    failed_pages.append(number)
                    continue
                for level in payload.get("data") or []:
                    row = normalize_snapshot_row(level)
                    if row is not None:
                        seen[row["id"]] = row
                if number % 50 == 0:
                    logger.info(f"[gddl_store] page {number} fetched")

    return FetchResult(
        levels=list(seen.values()),
        failed_pages=failed_pages,
        fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def refresh(path: Path | None = None, reload_after: bool = True) -> bool:
    if path is None:
        path = DATA_FILE
    result = fetch_all_levels()
    if result is None:
        return False
    levels_to_save, retained_count = _merge_old_data_for_failed_pages(
        result.levels, result.failed_pages, path
    )
    try:
        stamp = _save(levels_to_save, result.failed_pages, path)
    except OSError:
        logger.exception("[gddl_store] snapshot write failed")
        return False
    if result.failed_pages:
        summary = (
            f"[gddl_store] partial snapshot published: failed_pages={result.failed_pages}, "
            f"reused_old_levels={retained_count}"
        )
        if len(result.failed_pages) >= PARTIAL_ERROR_THRESHOLD:
            logger.error(summary)
        else:
            logger.warning(summary)
    if reload_after:
        _rebuild_indexes(levels_to_save, stamp)
    return True


reload()
