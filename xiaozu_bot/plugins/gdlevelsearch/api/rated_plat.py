"""Complete Boomlings Rated Platformer Demon catalog."""

import json
from collections import Counter
from typing import NamedTuple

from nonebot import logger

from ..paths import DATA_DIR
from .demon_totals import DIFFICULTIES
from .platapi import _plat_id

FILE = "rated_plat.json"


class RatedPlat(NamedTuple):
    name: str
    difficulty: str


by_id: dict[int, RatedPlat] = {}


def parse(data: dict) -> dict[int, RatedPlat]:
    counts = data["counts"]
    if not isinstance(counts, dict) or set(counts) != set(DIFFICULTIES) or any(
        type(n) is not int or n <= 0 for n in counts.values()
    ):
        raise ValueError("Invalid Plat counts")
    result = {}
    for row in data["levels"]:
        level_id = _plat_id(row["id"])
        name, difficulty = row["name"], row["difficulty"]
        if (
            level_id is None or level_id < 0 or level_id in result
            or not isinstance(name, str) or not name or difficulty not in DIFFICULTIES
        ):
            raise ValueError(f"Invalid or duplicate Rated Plat level: {level_id}")
        result[level_id] = RatedPlat(name, difficulty)
    if Counter(entry.difficulty for entry in result.values()) != counts:
        raise ValueError("Incomplete Rated Plat snapshot")
    return result


def reload() -> None:
    global by_id
    try:
        by_id = parse(json.loads((DATA_DIR / FILE).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return
    except (ValueError, KeyError, TypeError, OSError) as exc:
        logger.warning(f"[rated_plat] Keeping previous catalog: {exc}")


reload()
