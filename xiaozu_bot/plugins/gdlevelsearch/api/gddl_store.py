"""Local GDDL level snapshot and offline query helpers."""

from __future__ import annotations

import json
import random
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

from ..paths import DATA_DIR
from .gddl_fields import (
    is_two_player_row,
    normalize_snapshot_row,
    normalize_two_player_api_row,
    normalize_two_player_snapshot_row,
)

DATA_FILE = DATA_DIR / "gddl_levels.json"
# Separate sidecar keeps gddl_levels.json unchanged for downstream readers.
TWO_PLAYER_DATA_FILE = DATA_DIR / "gddl_two_player_ids.json"

PAGE_SIZE = 25
FETCH_INTERVAL = 1.25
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
two_player_levels: list[dict[str, Any]] = []
two_player_by_id: dict[int, dict[str, Any]] = {}
_two_player_ids: set[int] = set()
fetched_at: str | None = None
two_player_fetched_at: str | None = None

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


def is_two_player(level_id: str | int) -> bool:
    """Return whether the local GDDL 2P sidecar lists this game level id."""
    if isinstance(level_id, bool):
        return False
    try:
        key = int(level_id)
    except (TypeError, ValueError):
        return False
    if key <= 0:
        return False
    with _lock:
        return key in _two_player_ids


def get_two_player_by_id(level_id: str | int) -> dict[str, Any] | None:
    """Return the normalized GDDL 2P snapshot row for a game level id, if present."""
    if isinstance(level_id, bool):
        return None
    try:
        key = int(level_id)
    except (TypeError, ValueError):
        return None
    if key <= 0:
        return None
    with _lock:
        return two_player_by_id.get(key)


def _parse_two_player_id_list(raw: Any) -> list[int]:
    if not isinstance(raw, list):
        return []
    return sorted({item for item in raw if type(item) is int and item > 0})


def _rebuild_two_player_indexes(
    new_levels: list[dict[str, Any]],
    stamp: str | None,
    *,
    fallback_ids: list[int] | None = None,
    normalized: bool = False,
) -> None:
    """Swap all 2P lookup containers atomically under _lock."""
    global two_player_fetched_at
    fresh_levels: list[dict[str, Any]] = []
    fresh_by_id: dict[int, dict[str, Any]] = {}
    for level in new_levels:
        row = level if normalized else normalize_two_player_snapshot_row(level)
        if row is None or not _valid_id(row):
            continue
        level_id = row["id"]
        fresh_levels.append(row)
        fresh_by_id[level_id] = row

    fresh_ids = set(fresh_by_id) if fresh_by_id else set(fallback_ids or ())
    with _lock:
        two_player_levels[:] = fresh_levels
        two_player_by_id.clear()
        two_player_by_id.update(fresh_by_id)
        _two_player_ids.clear()
        _two_player_ids.update(fresh_ids)
        two_player_fetched_at = stamp


def reload_two_player_ids(path: Path | None = None) -> None:
    """Load the GDDL two-player snapshot (full rows or legacy levelIds-only)."""
    if path is None:
        path = TWO_PLAYER_DATA_FILE
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        logger.info(f"[gddl_store] no usable 2P snapshot at {path}")
        return
    if not isinstance(payload, dict):
        logger.warning(f"[gddl_store] malformed 2P snapshot at {path}")
        return
    raw_levels = payload.get("levels")
    raw_ids = payload.get("levelIds")
    if not isinstance(raw_levels, list) and not isinstance(raw_ids, list):
        logger.warning(f"[gddl_store] malformed 2P snapshot at {path}")
        return
    usable_levels: list[dict[str, Any]] = []
    if isinstance(raw_levels, list):
        for item in raw_levels:
            row = normalize_two_player_snapshot_row(item)
            if row is not None and _valid_id(row):
                usable_levels.append(row)
    fallback_ids = _parse_two_player_id_list(raw_ids) if not usable_levels else None
    stamp = payload.get("fetchedAt")
    _rebuild_two_player_indexes(
        usable_levels,
        stamp if isinstance(stamp, str) else None,
        fallback_ids=fallback_ids,
        normalized=True,
    )
    with _lock:
        id_count = len(_two_player_ids)
        row_count = len(two_player_by_id)
        loaded_stamp = two_player_fetched_at
    logger.info(
        f"[gddl_store] loaded {id_count} 2P level ids ({row_count} full rows, {loaded_stamp})"
    )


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


def random_uncompleted(excluded, **filters):
    rows = _snapshot()
    if not rows:
        return None, "本地快照不可用，请稍后再试"
    matched = {int(row["id"]) for row in rows if _valid_id(row) and _matches(row, filters)}
    if not matched:
        return None, "本地快照中没有符合条件的关卡"
    available = matched - excluded
    if not available:
        return None, "本地快照中符合条件的关卡均已被排除"
    return random.choice(tuple(available)), None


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
        # Never index tombstones even when the published file retains them.
        row = level if normalized else normalize_snapshot_row(level)
        if row is None or not _valid_id(row):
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
    load_sidecar = path is None
    if path is None:
        path = DATA_FILE
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        logger.info(f"[gddl_store] no usable snapshot at {path}")
        if load_sidecar:
            reload_two_player_ids()
        return
    new_levels = payload.get("levels") if isinstance(payload, dict) else None
    if not isinstance(new_levels, list) or not new_levels:
        if load_sidecar:
            reload_two_player_ids()
        return
    usable_levels = []
    for level in new_levels:
        row = normalize_snapshot_row(level)
        if row is not None and _valid_id(row):
            usable_levels.append(row)
    if not usable_levels:
        if load_sidecar:
            reload_two_player_ids()
        return
    _rebuild_indexes(
        usable_levels, payload.get("fetchedAt"), normalized=True
    )
    with _lock:
        count, stamp = len(levels), fetched_at
    logger.info(f"[gddl_store] loaded {count} levels ({stamp})")
    if load_sidecar:
        reload_two_player_ids()


def _merge_old_data_for_failed_pages(
    new_levels: list[dict[str, Any]],
    failed_pages: list[int],
    path: Path,
    *,
    old_levels: list | None = None,
    normalizer: Callable[[Any], dict[str, Any] | None] = normalize_snapshot_row,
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

    if old_levels is None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        old_levels = payload.get("levels") if isinstance(payload, dict) else None
        if not isinstance(old_levels, list):
            old_levels = []

    merged: dict[int, dict[str, Any]] = {}
    for level in new_levels:
        row = normalizer(level)
        if row is not None and _valid_id(row):
            merged[row["id"]] = row
    retained = 0
    for level in old_levels:
        row = normalizer(level)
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
    *,
    partial_runs: int = 0,
    extra_fields: dict[str, Any] | None = None,
) -> str:
    if path is None:
        path = DATA_FILE
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    stored_levels = []
    for level in new_levels:
        stored = level.copy()
        stored.setdefault("fetchedAt", stamp)
        stored_levels.append(stored)
    payload: dict[str, Any] = {
        "fetchedAt": stamp,
        "total": len(stored_levels),
        "partial": bool(failed_pages),
        "partialRuns": partial_runs,
        "failedPages": failed_pages,
    }
    if extra_fields:
        payload.update(extra_fields)
    payload["levels"] = stored_levels
    # Use atomic write with a unique temp filename so concurrent manual or
    # scheduled refreshes never truncate each other's temp file.
    write_json_atomic(path, payload, indent=None)
    return stamp


class ScanRateLimit(Exception):
    def __init__(self, header: str | None) -> None:
        self.delay = 0.0
        if header:
            try:
                self.delay = float(int(header))
            except (ValueError, OverflowError):
                try:
                    self.delay = parsedate_to_datetime(header).timestamp() - time.time()
                except (TypeError, ValueError, OverflowError, OSError):
                    pass


class _ScanGate:
    """Pace scan requests only. Recheck extensions after every wake-up."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.next_start = 0.0
        self.aborted = False
        self.requests = 0
        self.rate_limits = 0

    def defer(self, seconds: float) -> None:
        with self.lock:
            self.rate_limits += 1
            if seconds > 300:
                self.aborted = True
            self.next_start = max(self.next_start, time.monotonic() + seconds)

    def acquire(self) -> bool:
        while True:
            with self.lock:
                if self.aborted:
                    return False
                now = time.monotonic()
                remaining = self.next_start - now
                if remaining <= 0:
                    self.requests += 1
                    self.next_start = now + FETCH_INTERVAL
                    return True
            time.sleep(remaining)


def _valid_page(payload: dict[str, Any], number: int) -> bool:
    if number == 0:
        total = payload.get("total")
        if type(total) is not int or total <= 0:
            return False
    rows = payload.get("data")
    return isinstance(rows, list) and bool(rows) and all(
        isinstance(row, dict) and (is_two_player_row(row) or normalize_snapshot_row(row) is not None)
        for row in rows
    )


def _scan_snapshot_pages(
    fetch_page: Callable[[int], dict[str, Any] | None],
    validate_page: Callable[[dict[str, Any], int], bool],
    normalize_row: Callable[[Any], dict[str, Any] | None],
    *,
    log_prefix: str = "[gddl_store]",
) -> FetchResult | None:
    """Shared paged snapshot scanner with pacing, 429 cooldown, and partial tracking."""
    gate = _ScanGate()

    def fetch_with_retry(number: int) -> dict[str, Any] | None:
        for attempt in range(len(RETRY_DELAYS) + 1):
            if not gate.acquire():
                return None
            try:
                payload = fetch_page(number)
            except ScanRateLimit as exc:
                delay = max(
                    exc.delay, RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
                )
                gate.defer(delay)
                logger.warning(f"{log_prefix} 429 page={number} cooldown={delay:.1f}s")
                continue
            if payload and validate_page(payload, number):
                return payload
            if attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
        return None

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as executor:
        # Fetch page zero first because it provides the total page count, and
        # through the same retry path: one hiccup here used to abandon a scan
        # that would otherwise have taken twenty minutes of fetching anyway.
        first = executor.submit(fetch_with_retry, 0).result()
        if not first or not first.get("data"):
            logger.warning(f"{log_prefix} first page was empty or invalid; abandoning scan")
            return None
        total = int(first.get("total") or 0)
        pages = max(1, -(-total // PAGE_SIZE))
        seen: dict[int, dict[str, Any]] = {}
        failed_pages: list[int] = []
        for level in first.get("data") or []:
            row = normalize_row(level)
            if row is not None:
                seen[row["id"]] = row

        for batch_start in range(1, pages, FETCH_WORKERS):
            batch = range(batch_start, min(batch_start + FETCH_WORKERS, pages))
            futures = {
                executor.submit(fetch_with_retry, number): number for number in batch
            }
            for future in as_completed(futures):
                number = futures[future]
                payload = future.result()
                if gate.aborted:
                    logger.warning(f"{log_prefix} Retry-After exceeds scan budget")
                    return None
                if payload is None:
                    logger.warning(
                        f"{log_prefix} page {number} failed after "
                        f"{1 + len(RETRY_DELAYS)} attempts; will retain old records"
                    )
                    failed_pages.append(number)
                    continue
                for level in payload.get("data") or []:
                    row = normalize_row(level)
                    if row is not None:
                        seen[row["id"]] = row
                if number % 50 == 0:
                    logger.info(f"{log_prefix} page {number} fetched")

    logger.info(
        f"{log_prefix} scan pages={pages} attempts={gate.requests} "
        f"rate_limits={gate.rate_limits} failures={len(failed_pages)}"
    )
    if not seen:
        return None
    return FetchResult(
        levels=list(seen.values()),
        failed_pages=failed_pages,
        fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def fetch_all_levels() -> FetchResult | None:
    """Fetch a remote solo snapshot while tolerating failures on non-initial pages.

    Page zero is required because it establishes the total page count. Data
    for failed later pages is merged back by ID during publication.
    """
    from .gddlapi import Gddl

    return _scan_snapshot_pages(
        lambda number: Gddl._searchlevels_online(
            page=number,
            limit=PAGE_SIZE,
            sort="ID",
            sort_direction="asc",
            quiet=True,
            scan=True,
        ),
        _valid_page,
        normalize_snapshot_row,
        log_prefix="[gddl_store]",
    )


def _valid_two_player_page(payload: dict[str, Any], number: int) -> bool:
    if number == 0:
        total = payload.get("total")
        if type(total) is not int or total <= 0:
            return False
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows:
        return False
    # Reject solo rows so an ignored query filter can never pollute the snapshot.
    return all(normalize_two_player_api_row(row) is not None for row in rows)


def fetch_two_player_levels() -> FetchResult | None:
    """Fetch the full GDDL v4 two-player snapshot using the shared scan pipeline."""
    from .gddlapi import Gddl

    return _scan_snapshot_pages(
        lambda number: Gddl._search_two_player_online(
            page=number,
            limit=PAGE_SIZE,
            sort="ID",
            sort_direction="asc",
            scan=True,
        ),
        _valid_two_player_page,
        normalize_two_player_api_row,
        log_prefix="[gddl_store] 2P",
    )


def fetch_two_player_ids() -> tuple[list[int], str] | None:
    """Compatibility helper returning sorted 2P ids only when all pages succeed."""
    result = fetch_two_player_levels()
    if result is None or result.failed_pages:
        return None
    ids = sorted({row["id"] for row in result.levels if _valid_id(row)})
    if not ids:
        return None
    return ids, result.fetched_at


def _publish_snapshot(
    result: FetchResult | None,
    path: Path,
    *,
    normalizer: Callable[[Any], dict[str, Any] | None],
    log_prefix: str,
    legacy_old_count: Callable[[dict[str, Any]], int] | None = None,
    extra_fields_builder: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], str] | None:
    """Validate, merge partial failures, and atomically persist a snapshot."""
    if result is None:
        return None
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    old = previous.get("levels") if isinstance(previous, dict) else None
    old_rows_count = (
        sum(normalizer(row) is not None for row in old)
        if isinstance(old, list)
        else 0
    )
    old_count = old_rows_count
    if old_count == 0 and isinstance(previous, dict) and legacy_old_count is not None:
        old_count = legacy_old_count(previous)
    # Partial publication requires mergeable prior full rows, not just legacy IDs.
    if (
        not result.levels
        or (result.failed_pages and not old_rows_count)
        or len(result.levels) * 2 < old_count
    ):
        logger.warning(
            f"{log_prefix} unsafe snapshot rejected: fresh={len(result.levels)} old={old_count}"
        )
        return None
    levels_to_save, retained_count = _merge_old_data_for_failed_pages(
        result.levels,
        result.failed_pages,
        path,
        old_levels=old,
        normalizer=normalizer,
    )
    streak = 0
    if result.failed_pages:
        prior = previous.get("partialRuns", 0) if isinstance(previous, dict) else 0
        streak = 1 + (prior if type(prior) is int and prior > 0 else 0)
    extra_fields = (
        extra_fields_builder(levels_to_save) if extra_fields_builder is not None else None
    )
    try:
        stamp = _save(
            levels_to_save,
            result.failed_pages,
            path,
            partial_runs=streak,
            extra_fields=extra_fields,
        )
    except OSError as exc:
        logger.warning(f"{log_prefix} snapshot write failed: {exc}")
        return None
    if result.failed_pages:
        summary = (
            f"{log_prefix} partial snapshot published: failed_pages={result.failed_pages}, "
            f"reused_old_levels={retained_count}, partial_runs={streak}"
        )
        if len(result.failed_pages) >= PARTIAL_ERROR_THRESHOLD or streak >= 3:
            logger.error(summary)
        else:
            logger.warning(summary)
    return levels_to_save, stamp


def refresh_two_player_ids(
    path: Path | None = None, reload_after: bool = True
) -> bool:
    """Refresh the GDDL two-player full snapshot atomically via the shared pipeline."""
    if path is None:
        path = TWO_PLAYER_DATA_FILE
    result = fetch_two_player_levels()
    published = _publish_snapshot(
        result,
        path,
        normalizer=normalize_two_player_snapshot_row,
        log_prefix="[gddl_store] 2P",
        legacy_old_count=lambda prev: len(_parse_two_player_id_list(prev.get("levelIds"))),
        extra_fields_builder=lambda rows: {
            "levelIds": sorted({row["id"] for row in rows if _valid_id(row)})
        },
    )
    if published is None:
        return False
    levels_to_save, stamp = published
    if reload_after:
        _rebuild_two_player_indexes(levels_to_save, stamp, normalized=True)
    return True


def refresh(path: Path | None = None, reload_after: bool = True) -> bool:
    update_sidecar = path is None
    if path is None:
        path = DATA_FILE
    result = fetch_all_levels()
    published = _publish_snapshot(
        result,
        path,
        normalizer=normalize_snapshot_row,
        log_prefix="[gddl_store]",
    )
    if published is None:
        return False
    levels_to_save, stamp = published
    if reload_after:
        _rebuild_indexes(levels_to_save, stamp)
    if update_sidecar:
        try:
            if not refresh_two_player_ids(reload_after=reload_after):
                logger.warning(
                    "[gddl_store] 2P snapshot refresh failed; keeping previous snapshot"
                )
        except Exception:
            logger.exception(
                "[gddl_store] 2P snapshot refresh raised; keeping previous snapshot"
            )
    return True


reload()
