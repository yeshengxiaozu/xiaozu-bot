"""Last complete set of rated Demon totals for both modes."""

import json
from dataclasses import dataclass
from datetime import date

from nonebot import logger

from ..paths import DATA_DIR
from .boomlings import GD_TOTAL_CAP

FILE = "demon_totals.json"
DIFFICULTIES = ("Easy", "Medium", "Hard", "Insane", "Extreme")


@dataclass(frozen=True)
class Snapshot:
    as_of: str
    classic: dict[str, int]
    plat: dict[str, int]


_current: Snapshot | None = None


def snapshot() -> Snapshot | None:
    return _current


def reload() -> None:
    global _current
    try:
        data = json.loads((DATA_DIR / FILE).read_text(encoding="utf-8"))
        stamp = date.fromisoformat(data["meta"]["as_of"])
        for key in ("classic", "plat"):
            counts = data[key]
            if not isinstance(counts, dict) or set(counts) != set(DIFFICULTIES):
                raise ValueError("Incomplete difficulty set")
            if any(type(n) is not int or not 0 < n < GD_TOTAL_CAP for n in counts.values()):
                raise ValueError("Invalid count")
        _current = Snapshot(stamp.isoformat(), data["classic"], data["plat"])
    except FileNotFoundError:
        return
    except (ValueError, KeyError, TypeError, OSError) as exc:
        logger.warning(f"[demon_totals] Keeping previous counts: {exc}")


reload()
