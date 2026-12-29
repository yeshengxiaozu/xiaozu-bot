"""Stage all five difficulty groups only after validating every page."""

import json
import time
from datetime import datetime, timezone

from xiaozu_bot.utils.json_storage import write_json_atomic

from ...api import boomlings, rated_plat
from ...api.demon_totals import DIFFICULTIES
from .demon_totals import DEMON_CODES

try:
    from ..paths import DATA_DIR, staged
except ImportError:
    from updater.paths import DATA_DIR, staged

PAGE_DELAY = 1.0
WEEKLY_INTERVAL_SECONDS = 7 * 86400


def is_due(now: float | None = None) -> bool:
    """Return True when rated_plat.json is missing, unreadable, or older than 7 days."""
    path = DATA_DIR / rated_plat.FILE
    if not path.exists():
        return True
    now_ts = time.time() if now is None else now
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        rated_plat.parse(raw)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return True
    stamp = raw.get("fetched_at")
    if isinstance(stamp, str) and stamp:
        try:
            last_ts = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except ValueError:
            last_ts = path.stat().st_mtime
    else:
        last_ts = path.stat().st_mtime
    return (now_ts - last_ts) >= WEEKLY_INTERVAL_SECONDS


def fetch() -> None:
    counts = {}
    levels = []
    size = boomlings.GD_PAGE_SIZE
    for index, (name, code) in enumerate(zip(DIFFICULTIES, DEMON_CODES, strict=True), 1):
        offset = 0
        while True:
            if levels:
                time.sleep(PAGE_DELAY)
            page = boomlings.rated_demon_page(index, platformer=True, page=offset // size)
            total = counts.setdefault(name, page.total)
            if (
                page.total_is_capped or total <= 0 or page.total != total
                or page.offset != offset or len(page.levels) != min(size, total - offset)
                or any(
                    level.length != 5 or level.stars != 10 or not level.is_demon
                    or level.demon_difficulty != code for level in page.levels
                )
            ):
                raise ValueError(f"Invalid Rated Plat page: {name} offset={offset}")
            levels.extend(
                {"id": level.level_id, "name": level.level_name, "difficulty": name}
                for level in page.levels
            )
            offset += len(page.levels)
            if offset == total:
                break
    fetched_at = (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    payload = {"fetched_at": fetched_at, "counts": counts, "levels": levels}
    rated_plat.parse(payload)
    write_json_atomic(staged(rated_plat.FILE), payload)
