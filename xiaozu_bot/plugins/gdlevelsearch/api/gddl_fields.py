"""Translation between GDDL API v3/v4 payloads and the shapes the bot uses.

GDDL API 4.0.0 (v4) changes several things at once:

- every DTO switches from PascalCase to camelCase;
- the in-game level id is renamed from ``id`` to ``levelId`` while ``id``
  becomes an internal UUID string; a new ``mode`` field is added;
- two-player levels are split into separate rows (``mode="two_player"``) and
  the ``twoPlayerRating`` family is removed from the solo payload;
- ``length`` / ``difficulty`` / ``rarity`` become string enums instead of
  ints / capitalised strings.

Downstream code (render, search, commands) and the local snapshot
``gddl_levels.json`` both expect the v3 shapes, so all normalisation lives
here. This module must not import any other plugin module: ``gddl_store``
uses it during its own import-time ``reload()``.
"""

from __future__ import annotations

from typing import Any

# v4 string enum -> the values v3 used internally.
LENGTH_VALUES = {
    "tiny": 1,
    "short": 2,
    "medium": 3,
    "long": 4,
    "xl": 5,
    "platformer": 6,
}
DIFFICULTY_VALUES = {
    "official": "Official",
    "easy": "Easy",
    "medium": "Medium",
    "hard": "Hard",
    "insane": "Insane",
    "extreme": "Extreme",
}
# v3 rarity ints 1..4 map to featured_1..featured_4 assets in resources/.
RARITY_VALUES = {
    "star": 0,
    "feature": 1,
    "featured": 1,
    "epic": 2,
    "legendary": 3,
    "mythic": 4,
}


def normalize_length(value: Any) -> Any:
    """Map v4 length strings ("xl", "platformer") to the v3 ints 1..6."""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in LENGTH_VALUES:
            return LENGTH_VALUES[key]
        try:
            return int(key)
        except ValueError:
            return 0
    return value


def normalize_difficulty(value: Any) -> Any:
    """Map v4 lowercase difficulty names to the v3 TitleCase spelling."""
    if isinstance(value, str):
        return DIFFICULTY_VALUES.get(value.strip().lower(), value)
    return value


def normalize_rarity(value: Any) -> Any:
    """Map v4 rarity names to the v3 ints used to pick featured icons."""
    if isinstance(value, str):
        return RARITY_VALUES.get(value.strip().lower(), 0)
    return value


def is_two_player_row(row: Any) -> bool:
    """True for a v4 row that describes the two-player version of a level."""
    return isinstance(row, dict) and row.get("mode") == "two_player"


def normalize_snapshot_row(row: Any) -> dict[str, Any] | None:
    """Return one GDDL search row in the v3 shape used by gddl_levels.json.

    v4 rows carry ``levelId`` (the in-game id), a UUID ``id`` and a ``mode``.
    The snapshot file is read by a separate project that keys rows by ``id``,
    so rows are stored as ``id`` = in-game id with the v3 field spellings and
    two-player duplicates dropped. Returns None when a row has no usable id.
    """
    if not isinstance(row, dict) or is_two_player_row(row):
        return None
    raw_id = row["levelId"] if "levelId" in row else row.get("id")
    if isinstance(raw_id, bool):
        return None
    try:
        level_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    out = dict(row)
    out["id"] = level_id
    out.pop("levelId", None)
    out.pop("mode", None)
    out.pop("isInPack", None)
    out.pop("isComplete", None)
    if "difficulty" in out:
        out["difficulty"] = normalize_difficulty(out["difficulty"])
    if "rarity" in out:
        out["rarity"] = normalize_rarity(out["rarity"])
    return out
