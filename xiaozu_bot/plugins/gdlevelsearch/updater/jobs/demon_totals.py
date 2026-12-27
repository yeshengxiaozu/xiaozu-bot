"""Refresh all ten first-page totals as one independent publication."""

import time
from datetime import datetime, timezone

from xiaozu_bot.utils.json_storage import write_json_atomic

from ...api import boomlings
from ...api.demon_totals import DIFFICULTIES, FILE

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged

PAGE_DELAY = 1.0
# Boomlings field 43 uses different IDs from the 1..5 search filter.
DEMON_CODES = (3, 4, 0, 5, 6)


def fetch() -> None:
    result = {"meta": {"as_of": datetime.now(timezone.utc).date().isoformat()}}
    for mode in ("classic", "plat"):
        counts = {}
        plat = mode == "plat"
        for index, (name, code) in enumerate(zip(DIFFICULTIES, DEMON_CODES, strict=True), 1):
            if plat or index > 1:
                time.sleep(PAGE_DELAY)
            page = boomlings.rated_demon_page(index, platformer=plat)
            if (
                page.total_is_capped or page.total <= 0 or page.offset != 0
                or len(page.levels) != min(page.total, boomlings.GD_PAGE_SIZE)
                or any(
                    level.stars != 10 or level.demon_difficulty != code
                    or level.length not in ((5,) if plat else range(5))
                    for level in page.levels
                )
            ):
                raise ValueError(f"Invalid Demon totals page: {mode} {name}")
            counts[name] = page.total
        result[mode] = counts
    write_json_atomic(staged(FILE), result)
