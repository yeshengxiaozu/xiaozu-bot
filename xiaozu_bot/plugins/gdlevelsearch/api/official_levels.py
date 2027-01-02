"""Unified official Geometry Dash level metadata and difficulty/cover mapping.

Single source of truth shared by gdlevelsearch (thumbnail, gdapi) and gdaccount
(read_model, profile_model, progress_model, b50, config_command, renderers) so
official level names, difficulties, face icons, coins, and thumbnails never
drift across features.
"""

from __future__ import annotations

from dataclasses import dataclass

# Matches gdlevelsearch/render/theme.py DEMON_DIFFICULTY without importing Pillow.
DEMON_FACE_OFFSET: dict[str, int] = {
    "Official": 0,
    "Easy": 1,
    "Medium": 2,
    "Hard": 3,
    "Insane": 4,
    "Extreme": 5,
}

ONLINE_STAR_FACE_INDEX: dict[int, int] = {
    1: 1,  # Auto
    2: 2,  # Easy
    3: 3,  # Normal
    4: 4,  # Hard
    5: 4,  # Hard
    6: 6,  # Harder
    7: 6,  # Harder
    8: 8,  # Insane
    9: 8,  # Insane
    10: 10,  # Demon
}

# Pure-ASCII labels for diffIcon_0..15 (never use Unicode star glyphs that may
# render as tofu on macOS PingFang).
FACE_LABELS: dict[int, str] = {
    0: "Unrated",
    1: "Auto",
    2: "Easy",
    3: "Normal",
    4: "Hard",
    5: "Hard",
    6: "Harder",
    7: "Harder",
    8: "Insane",
    9: "Insane",
    10: "Demon",
    11: "Easy",
    12: "Medium",
    13: "Hard",
    14: "Insane",
    15: "Extreme",
}


@dataclass(frozen=True)
class OfficialLevelMeta:
    level_id: int
    name: str
    mode: str  # "classic" | "plat"
    stars: int  # Stars for classic, Moons for plat
    difficulty: str  # "Easy" | "Normal" | "Hard" | "Harder" | "Insane" | "Demon"
    face_index: int  # diffIcon index: 2, 3, 4, 6, 8, 10
    is_demon: bool = False
    coins: int = 3
    coin_kind: str = "secret"
    author: str = "RobTop"
    gddl_slot: int | None = None
    thumb_id: str | None = None


_OFFICIAL_ENTRIES: tuple[OfficialLevelMeta, ...] = (
    # Main Classic Levels (1..22) — official rewards do not follow online star tiers.
    OfficialLevelMeta(1, "Stereo Madness", "classic", 1, "Easy", 2, thumb_id="1"),
    OfficialLevelMeta(2, "Back on Track", "classic", 2, "Easy", 2, thumb_id="2"),
    OfficialLevelMeta(3, "Polargeist", "classic", 3, "Normal", 3, thumb_id="3"),
    OfficialLevelMeta(4, "Dry Out", "classic", 4, "Normal", 3, thumb_id="4"),
    OfficialLevelMeta(5, "Base After Base", "classic", 5, "Hard", 4, thumb_id="5"),
    OfficialLevelMeta(6, "Can't Let Go", "classic", 6, "Hard", 4, thumb_id="6"),
    OfficialLevelMeta(7, "Jumper", "classic", 7, "Harder", 6, thumb_id="7"),
    OfficialLevelMeta(8, "Time Machine", "classic", 8, "Harder", 6, thumb_id="8"),
    OfficialLevelMeta(9, "Cycles", "classic", 9, "Harder", 6, thumb_id="9"),
    OfficialLevelMeta(10, "xStep", "classic", 10, "Insane", 8, thumb_id="10"),
    OfficialLevelMeta(11, "Clutterfunk", "classic", 11, "Insane", 8, thumb_id="11"),
    OfficialLevelMeta(12, "Theory of Everything", "classic", 12, "Insane", 8, thumb_id="12"),
    OfficialLevelMeta(13, "Electroman Adventures", "classic", 10, "Insane", 8, thumb_id="13"),
    OfficialLevelMeta(14, "Clubstep", "classic", 14, "Demon", 10, is_demon=True, gddl_slot=1, thumb_id="14"),
    OfficialLevelMeta(15, "Electrodynamix", "classic", 12, "Insane", 8, thumb_id="15"),
    OfficialLevelMeta(16, "Hexagon Force", "classic", 12, "Insane", 8, thumb_id="16"),
    OfficialLevelMeta(17, "Blast Processing", "classic", 10, "Harder", 6, thumb_id="17"),
    OfficialLevelMeta(18, "Theory of Everything 2", "classic", 14, "Demon", 10, is_demon=True, gddl_slot=2, thumb_id="18"),
    OfficialLevelMeta(19, "Geometrical Dominator", "classic", 10, "Harder", 6, thumb_id="19"),
    OfficialLevelMeta(20, "Deadlocked", "classic", 15, "Demon", 10, is_demon=True, gddl_slot=3, thumb_id="20"),
    OfficialLevelMeta(21, "Fingerdash", "classic", 12, "Insane", 8, thumb_id="21"),
    OfficialLevelMeta(22, "Dash", "classic", 12, "Insane", 8, thumb_id="22"),
    # The Tower Platformer Official Levels (5001..5004)
    OfficialLevelMeta(5001, "The Tower", "plat", 5, "Normal", 3, thumb_id="5001"),
    OfficialLevelMeta(5002, "The Sewers", "plat", 6, "Hard", 4, thumb_id="5002"),
    OfficialLevelMeta(5003, "The Cellar", "plat", 7, "Harder", 6, thumb_id="5003"),
    OfficialLevelMeta(5004, "The Secret Hollow", "plat", 7, "Harder", 6, thumb_id="5004"),
)

OFFICIAL_LEVEL_META: dict[int, OfficialLevelMeta] = {
    item.level_id: item for item in _OFFICIAL_ENTRIES
}
OFFICIAL_MAIN_LEVEL_NAMES: dict[int, str] = {
    item.level_id: item.name for item in _OFFICIAL_ENTRIES
}
GDDL_SLOT_TO_OFFICIAL_ID: dict[int, int] = {
    item.gddl_slot: item.level_id
    for item in _OFFICIAL_ENTRIES
    if item.gddl_slot is not None
}
OFFICIAL_ID_TO_GDDL_SLOT: dict[int, int] = {
    item.level_id: item.gddl_slot
    for item in _OFFICIAL_ENTRIES
    if item.gddl_slot is not None
}
OFFICIAL_DEMON_IDS: frozenset[int] = frozenset(
    item.level_id for item in _OFFICIAL_ENTRIES if item.is_demon
)


def get_official_meta(level_id: int) -> OfficialLevelMeta | None:
    """Return static metadata for an official GD level id (1..22, 5001..5004)."""
    if type(level_id) is not int:
        return None
    return OFFICIAL_LEVEL_META.get(level_id)


def official_thumbnail_id(level_id: int) -> str | None:
    """Return the levelthumbs.prevter.me id for an official level, if supported."""
    meta = get_official_meta(level_id)
    return meta.thumb_id if meta is not None else None


def cover_key(namespace: str, level_id: int) -> tuple[str, int] | int:
    """Canonical dictionary key for fetched cover bytes across all renderers."""
    return ("official", level_id) if namespace == "official" else level_id


def resolve_level_face_index(
    *,
    namespace: str,
    level_id: int,
    demon_difficulty: str | None = None,
    stars: int | None = None,
    explicit_face: int | None = None,
    is_unrated: bool = False,
) -> int:
    """Resolve the canonical diffIcon index (0..15) for official or online levels."""
    if explicit_face is not None:
        return explicit_face
    if namespace == "official":
        meta = get_official_meta(level_id)
        if meta is None:
            return 0
        if meta.is_demon and demon_difficulty in DEMON_FACE_OFFSET:
            return 10 + DEMON_FACE_OFFSET[demon_difficulty]
        return meta.face_index
    if demon_difficulty in DEMON_FACE_OFFSET:
        return 10 + DEMON_FACE_OFFSET[demon_difficulty]
    if is_unrated:
        return 0
    if stars in ONLINE_STAR_FACE_INDEX:
        return ONLINE_STAR_FACE_INDEX[stars]
    return 0


def resolve_difficulty_label(
    *,
    namespace: str,
    level_id: int,
    demon_difficulty: str | None = None,
    stars: int | None = None,
    is_unrated: bool = False,
    face_index: int | None = None,
) -> str:
    """Return a clean ASCII difficulty badge label (never Unicode star glyphs)."""
    if demon_difficulty:
        return demon_difficulty
    if namespace == "official":
        meta = get_official_meta(level_id)
        return meta.difficulty if meta is not None else "Official"
    if is_unrated:
        return "Unrated"
    idx = (
        face_index
        if face_index is not None
        else resolve_level_face_index(
            namespace=namespace,
            level_id=level_id,
            demon_difficulty=demon_difficulty,
            stars=stars,
            is_unrated=is_unrated,
        )
    )
    return FACE_LABELS.get(idx, "Level")
