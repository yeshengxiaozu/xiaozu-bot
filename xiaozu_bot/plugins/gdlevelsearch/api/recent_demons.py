"""Incremental Boomlings Awarded Demon index across Classic and Platformer."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from typing import NamedTuple

from nonebot import logger

from ..paths import DATA_DIR
from .demon_totals import DIFFICULTIES
from .platapi import _plat_id

FILE = "recent_demons.json"
VALID_MODES = frozenset({"classic", "plat"})


class RecentDemon(NamedTuple):
    name: str
    mode: str
    stars: int
    face: int
    difficulty: str
    first_seen_at: str
    last_verified_at: str
    creator_name: str = ""
    creator_id: int | None = None
    account_id: int | None = None


by_id: dict[int, RecentDemon] = {}
by_name: dict[str, list[tuple[int, RecentDemon]]] = {}
meta: dict = {}

# Reload runs on updater worker threads while searches read the name index.
_lock = threading.RLock()


def _build_name_index(
    catalog: dict[int, RecentDemon],
) -> dict[str, list[tuple[int, RecentDemon]]]:
    index: dict[str, list[tuple[int, RecentDemon]]] = {}
    for level_id, entry in catalog.items():
        key = entry.name.strip().lower()
        if key:
            index.setdefault(key, []).append((level_id, entry))
    return index


def _valid_iso(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def parse(data: dict) -> tuple[dict[int, RecentDemon], dict]:
    if not isinstance(data, dict):
        raise TypeError("Invalid recent_demons root")
    raw_meta = data.get("meta")
    if not isinstance(raw_meta, dict) or not _valid_iso(raw_meta.get("fetched_at")):
        raise ValueError("Invalid recent_demons meta")
    raw_levels = data.get("levels")
    if not isinstance(raw_levels, list):
        raise TypeError("Invalid recent_demons levels")
    result: dict[int, RecentDemon] = {}
    for row in raw_levels:
        if not isinstance(row, dict):
            raise TypeError("Invalid recent_demons row")
        level_id = _plat_id(row.get("id"))
        name = row.get("name")
        mode = row.get("mode")
        stars = row.get("stars")
        face = row.get("face")
        difficulty = row.get("difficulty")
        first_seen_at = row.get("first_seen_at")
        last_verified_at = row.get("last_verified_at")
        if (
            level_id is None
            or level_id < 0
            or level_id in result
            or not isinstance(name, str)
            or not name.strip()
            or mode not in VALID_MODES
            or type(stars) is not int
            or stars != 10
            or type(face) is not int
            or not (10 <= face <= 15)
            or difficulty not in DIFFICULTIES
            or not _valid_iso(first_seen_at)
            or not _valid_iso(last_verified_at)
        ):
            raise ValueError(f"Invalid or duplicate recent demon: {level_id}")
        result[level_id] = RecentDemon(
            name=name.strip(),
            mode=mode,
            stars=stars,
            face=face,
            difficulty=difficulty,
            first_seen_at=first_seen_at,
            last_verified_at=last_verified_at,
            creator_name=row.get("creator_name") or "",
            creator_id=row.get("creator_id"),
            account_id=row.get("account_id"),
        )
    return result, dict(raw_meta)


def reload() -> None:
    global by_id, by_name, meta
    try:
        parsed, parsed_meta = parse(
            json.loads((DATA_DIR / FILE).read_text(encoding="utf-8"))
        )
    except FileNotFoundError:
        return
    except (ValueError, KeyError, TypeError, OSError) as exc:
        logger.warning(f"[recent_demons] Keeping previous catalog: {exc}")
        return
    fresh_by_name = _build_name_index(parsed)
    with _lock:
        by_id = parsed
        by_name = fresh_by_name
        meta = parsed_meta


class RecentDemons:
    """Facade used by ``services/search.py`` (mirrors Ratedplus / UnratedLevels)."""

    @staticmethod
    def getlevelbyname(name: str) -> list[tuple[int, RecentDemon]]:
        """Return recent demons whose name matches exactly, ignoring case."""
        key = (name or "").strip().lower()
        if not key:
            return []
        with _lock:
            return list(by_name.get(key, ()))


reload()
