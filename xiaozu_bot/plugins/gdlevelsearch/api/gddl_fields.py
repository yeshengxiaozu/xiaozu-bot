"""Normalize GDDL responses to the shared game-ID snapshot schema."""

from __future__ import annotations

from typing import Any

# Length numbers match the renderer and the platformer filter.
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
# Rarity ints 1..4 map to featured_1..featured_4 assets in resources/.
RARITY_VALUES = {
    "star": 0,
    "feature": 1,
    "featured": 1,
    "epic": 2,
    "legendary": 3,
    "mythic": 4,
}


def normalize_length(value: Any) -> Any:
    """Map v4 length strings ("xl", "platformer") to the internal ints 1..6."""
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
    """Map v4 lowercase difficulty names to the internal TitleCase spelling."""
    if isinstance(value, str):
        return DIFFICULTY_VALUES.get(value.strip().lower(), value)
    return value


def normalize_rarity(value: Any) -> Any:
    """Map v4 rarity names to the internal ints used to pick featured icons."""
    if isinstance(value, str):
        return RARITY_VALUES.get(value.strip().lower(), 0)
    return value


def is_two_player_row(row: Any) -> bool:
    """True for a v4 row that describes the two-player version of a level."""
    return isinstance(row, dict) and row.get("mode") == "two_player"


def _normalize_row_fields(row: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a GDDL level row to the shared game-ID snapshot shape."""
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


def normalize_snapshot_row(row: Any) -> dict[str, Any] | None:
    """Return one solo GDDL row in the shared shape used by gddl_levels.json.

    v4 rows carry ``levelId`` (the in-game id), a UUID ``id`` and a ``mode``.
    The snapshot file is read by a separate project that keys rows by ``id``,
    so rows are stored as ``id`` = in-game id with the established field spellings and
    two-player duplicates dropped. Returns None when a row has no usable id.
    """
    if not isinstance(row, dict) or is_two_player_row(row):
        return None
    return _normalize_row_fields(row)


def normalize_two_player_api_row(row: Any) -> dict[str, Any] | None:
    """Normalize one online GDDL v4 two-player row, rejecting solo rows."""
    if not is_two_player_row(row):
        return None
    try:
        api_level_id(row)
    except (KeyError, ValueError):
        return None
    return _normalize_row_fields(row)


def normalize_two_player_snapshot_row(row: Any) -> dict[str, Any] | None:
    """Normalize one persisted two-player sidecar row, rejecting explicit solo rows."""
    if not isinstance(row, dict):
        return None
    if "mode" in row and not is_two_player_row(row):
        return None
    return _normalize_row_fields(row)


def api_level_id(row: dict[str, Any]) -> int:
    """The API id is a UUID. Only levelId may identify a game level."""
    value = row["levelId"]
    if type(value) is not int or value < 0:
        raise ValueError("Invalid game level ID")
    return value


def normalize_api_rows(rows: Any, *, keep_tombstones: bool = False) -> list[dict[str, Any]]:
    """Reject malformed pages instead of silently losing snapshot entries."""
    if not isinstance(rows, list):
        raise TypeError("Expected a levels array")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("Expected a level object")
        if is_two_player_row(row):
            continue
        if not api_level_id(row) and not keep_tombstones:
            continue
        normalized = normalize_snapshot_row(row)
        if normalized is None:
            raise ValueError("Invalid GDDL search row")
        result.append(normalized)
    return result
