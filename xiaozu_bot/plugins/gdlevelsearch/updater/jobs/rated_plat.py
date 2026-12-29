"""Stage all five difficulty groups only after validating every page."""

import time

from xiaozu_bot.utils.json_storage import write_json_atomic

from ...api import boomlings, rated_plat
from ...api.demon_totals import DIFFICULTIES
from .demon_totals import DEMON_CODES

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged

PAGE_DELAY = 1.0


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
    payload = {"counts": counts, "levels": levels}
    rated_plat.parse(payload)
    write_json_atomic(staged(rated_plat.FILE), payload)
