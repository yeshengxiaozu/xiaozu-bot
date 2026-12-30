"""Incremental Boomlings Awarded Demon (type=11, diff=-2) fetcher.

Fetches both Classic and Platformer Demons in a single stream, refreshes recent
difficulty changes across overlap pages, supports bounded catch-up/resume, and
retains entries until downstream indexes (GDDL / rated_plat) take over.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

from ...api import boomlings, gddl_store, rated_plat, recent_demons
from ...api.demon_totals import DIFFICULTIES
from ...api.difficulty import face_index
from .demon_totals import DEMON_CODES

try:
    from ..paths import DATA_DIR, staged
except ImportError:
    from updater.paths import DATA_DIR, staged

PAGE_DELAY = 1.0
OVERLAP_PAGES = 3
REGULAR_MAX_PAGES = 10
BACKFILL_MAX_PAGES = 30
RETENTION_SECONDS = 30 * 86400

_CODE_TO_DIFFICULTY = dict(zip(DEMON_CODES, DIFFICULTIES, strict=True))


def _iso_to_ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _load_existing() -> tuple[dict[int, dict], dict]:
    path = DATA_DIR / recent_demons.FILE
    if not path.exists():
        return {}, {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        parsed, raw_meta = recent_demons.parse(raw)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        logger.warning(f"[recent_demons] Ignoring unreadable previous snapshot: {exc}")
        return {}, {}
    rows = {
        lid: {
            "id": lid,
            "name": entry.name,
            "creator_name": entry.creator_name,
            "creator_id": entry.creator_id,
            "account_id": entry.account_id,
            "mode": entry.mode,
            "stars": entry.stars,
            "face": entry.face,
            "difficulty": entry.difficulty,
            "first_seen_at": entry.first_seen_at,
            "last_verified_at": entry.last_verified_at,
        }
        for lid, entry in parsed.items()
    }
    return rows, raw_meta


def _downstream_covers(row: dict) -> bool:
    """Return True only when downstream already carries the same classification."""
    lid = row["id"]
    diff = row["difficulty"]
    if row["mode"] == "plat":
        plat_entry = rated_plat.by_id.get(lid)
        return plat_entry is not None and plat_entry.difficulty == diff
    gddl_row = gddl_store.get_by_id(lid)
    if not isinstance(gddl_row, dict):
        return False
    return gddl_row.get("difficulty") == diff and gddl_row.get("rating") is not None


def _validate_and_extract(page, page_idx: int, now_iso: str) -> list[dict]:
    size = boomlings.GD_PAGE_SIZE
    expected_offset = page_idx * size
    if page.total <= 0 or page.offset != expected_offset:
        raise ValueError(
            f"Invalid Awarded Demon page header: page={page_idx} total={page.total} offset={page.offset}"
        )
    expected_len = min(size, max(0, page.total - expected_offset))
    if len(page.levels) != expected_len:
        raise ValueError(
            f"Invalid Awarded Demon page size: page={page_idx} got={len(page.levels)} expected={expected_len}"
        )
    extracted: list[dict] = []
    for level in page.levels:
        diff = _CODE_TO_DIFFICULTY.get(level.demon_difficulty)
        if (
            not isinstance(level.level_id, int)
            or level.level_id <= 0
            or not isinstance(level.level_name, str)
            or not level.level_name.strip()
            or level.stars != 10
            or not level.is_demon
            or diff is None
            or level.length not in range(6)
        ):
            raise ValueError(f"Invalid Awarded Demon row: id={level.level_id}")
        mode = "plat" if level.length == 5 else "classic"
        extracted.append(
            {
                "id": level.level_id,
                "name": level.level_name.strip(),
                "creator_name": level.creator_name or "",
                "creator_id": level.player_id,
                "account_id": level.creator_account_id,
                "mode": mode,
                "stars": 10,
                "face": face_index(level),
                "difficulty": diff,
                "first_seen_at": now_iso,
                "last_verified_at": now_iso,
            }
        )
    return extracted


def fetch(*, now: float | None = None) -> dict:
    """Fetch Awarded Demon pages, merge with previous snapshot, and stage output."""
    now_ts = time.time() if now is None else now
    now_iso = (
        datetime.fromtimestamp(now_ts, timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

    prev_rows, prev_meta = _load_existing()
    prev_ids = set(prev_rows)
    is_backfill = not prev_rows
    prev_caught_up = bool(prev_meta.get("caught_up", True)) if prev_meta else True
    prev_resume = prev_meta.get("resume_page") if isinstance(prev_meta.get("resume_page"), int) else 0

    merged = dict(prev_rows)
    seen_this_run: set[int] = set()
    requests_made = 0
    reported_total = 0
    reached_end = False

    def scan_page(page_idx: int) -> tuple[int, bool]:
        nonlocal requests_made, reported_total, reached_end
        if requests_made > 0:
            time.sleep(PAGE_DELAY)
        page = boomlings.awarded_demon_page(page=page_idx)
        requests_made += 1
        if not page.levels and page.total == 0:
            raise ValueError("Empty Awarded Demon response")
        reported_total = page.total
        rows = _validate_and_extract(page, page_idx, now_iso)
        unseen_count = 0
        for row in rows:
            lid = row["id"]
            if lid not in prev_ids and lid not in seen_this_run:
                unseen_count += 1
            seen_this_run.add(lid)
            old = merged.get(lid)
            if old is not None:
                row["first_seen_at"] = old["first_seen_at"]
                if row["creator_id"] == old["creator_id"]:
                    row["creator_name"] = row["creator_name"] or old["creator_name"]
                    if row["account_id"] is None:
                        row["account_id"] = old["account_id"]
            merged[lid] = row
        end_reached = (page_idx + 1) * boomlings.GD_PAGE_SIZE >= page.total or not rows
        if end_reached:
            reached_end = True
        return unseen_count, end_reached

    # Always scan the overlap window from page 0 to catch new rates and recent
    # difficulty changes without stopping at the first already-known ID.
    last_page = -1
    last_unseen = 0
    for idx in range(OVERLAP_PAGES):
        last_page = idx
        last_unseen, ended = scan_page(idx)
        if ended:
            break

    caught_up = True
    resume_page = 0

    if not reached_end:
        if is_backfill:
            while last_page + 1 < BACKFILL_MAX_PAGES:
                last_page += 1
                _, ended = scan_page(last_page)
                if ended:
                    break
            caught_up = True
            resume_page = 0
        else:
            # First chase any contiguous burst of new items beyond OVERLAP_PAGES.
            burst_cap = REGULAR_MAX_PAGES
            while last_unseen > 0 and last_page + 1 < burst_cap:
                last_page += 1
                last_unseen, ended = scan_page(last_page)
                if ended:
                    break
            if not reached_end and last_unseen > 0 and last_page + 1 >= burst_cap:
                caught_up = False
                resume_page = last_page + 1
            elif not reached_end and not prev_caught_up and prev_resume > last_page:
                # Resume an earlier capped catch-up scan bounded by REGULAR_MAX_PAGES.
                start = prev_resume
                cap = min(start + REGULAR_MAX_PAGES - requests_made, BACKFILL_MAX_PAGES)
                cur_page = start
                resume_unseen = 1
                while cur_page < cap:
                    resume_unseen, ended = scan_page(cur_page)
                    cur_page += 1
                    if ended or resume_unseen == 0:
                        break
                if not reached_end and resume_unseen > 0 and cur_page < BACKFILL_MAX_PAGES:
                    caught_up = False
                    resume_page = cur_page

    # Prune only entries past the retention window whose exact classification is
    # already owned by downstream (rated_plat for Plat, GDDL w/ rating for Classic).
    kept_rows: list[dict] = []
    for lid in sorted(merged):
        row = merged[lid]
        if lid in seen_this_run:
            kept_rows.append(row)
            continue
        age = now_ts - _iso_to_ts(row["last_verified_at"])
        if age < RETENTION_SECONDS or not _downstream_covers(row):
            kept_rows.append(row)

    payload = {
        "meta": {
            "fetched_at": now_iso,
            "total": reported_total,
            "pages_scanned": requests_made,
            "caught_up": caught_up,
            "resume_page": resume_page,
            "coverage_pages": max(last_page + 1, requests_made),
        },
        "levels": kept_rows,
    }
    recent_demons.parse(payload)
    write_json_atomic(staged(recent_demons.FILE), payload)
    return payload["meta"]
