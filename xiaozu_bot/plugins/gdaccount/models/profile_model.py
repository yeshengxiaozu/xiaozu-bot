"""Pure offline normalization and statistical model for *gdprofile.

This module is decoupled from Pillow rendering, NoneBot message handling, and
network I/O. Given a normalized account view (synced query or local import),
an optional rolling168h activity payload, an offline local chart catalog, and
optional external Demon denominators, it computes the complete profile view
model ready for the rendering layer.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any

from ...gdlevelsearch.api.official_levels import (
    OFFICIAL_DEMON_IDS as _MAIN_DEMON_IDS,
)
from ...gdlevelsearch.api.official_levels import (
    OFFICIAL_ID_TO_GDDL_SLOT as _OFFICIAL_TO_GDDL_ID,
)
from ...gdlevelsearch.api.official_levels import (
    OFFICIAL_MAIN_LEVEL_NAMES,
    get_official_meta,
    resolve_level_face_index,
)
from . import plat_ranking, read_model

if TYPE_CHECKING:
    from ...gdlevelsearch.api.difficulty import RatingCorrection
    from ...gdlevelsearch.api.rated_plat import RatedPlat
    from ...gdlevelsearch.api.recent_demons import RecentDemon

DEMON_DIFFICULTIES: tuple[str, ...] = (
    "Easy",
    "Medium",
    "Hard",
    "Insane",
    "Extreme",
)
_OFFICIAL_DEMON_RANK: dict[str, int] = {
    "Extreme": 0,
    "Insane": 1,
    "Hard": 2,
    "Medium": 3,
    "Easy": 4,
}
NON_DEMON_BUCKETS: tuple[str, ...] = (
    "auto",
    "easy",
    "normal",
    "hard",
    "harder",
    "insane",
)
_DEMON_DIFFICULTY_SET = frozenset(DEMON_DIFFICULTIES)
_STARS_TO_NON_DEMON: dict[int, str] = {
    1: "auto",
    2: "easy",
    3: "normal",
    4: "hard",
    5: "hard",
    6: "harder",
    7: "harder",
    8: "insane",
    9: "insane",
}

# Official level metadata (names, faces, demon ids, GDDL slots) is imported
# from gdlevelsearch.api.official_levels as the single source of truth.

# Threshold constants from docs/PROFILE.md and ACTIVITY_API.md.
EXPECTED_ACTIVITY_WINDOW = "rolling168h"
MODE_SHARE_THRESHOLD_PCT = 20
MODE_COMPLETION_THRESHOLD_PCT = 50
COLLECTION_THRESHOLD_PCT = 30
COLLECTION_MAX_UNCLASSIFIED_PCT = 20
COMPACT_DEMON_TOTAL_LIMIT = 5
NON_DEMON_DELTA_MIN_TOTAL = 25
TOP_LIMIT = 5
TIER_ROWS_PER_COL = 5
DEFAULT_MAX_GDDL_TIER = 39
DEFAULT_DISPLAY_MODE = "auto"
VALID_DISPLAY_MODES: frozenset[str] = frozenset({"auto", "classic", "plat", "both"})

# Manually curated Platformer 2P IDs. Plat defaults to not 2P: GDDL 2P sidecar
# membership and derived "(2P)" variants share IDs with solo plat entries.
PLAT_TWO_PLAYER_IDS: frozenset[int] = frozenset(
    {
        114697399,  # Ambidexter
        151848388,  # Tethered
        99076862,  # Ice Climbers
        115368094,  # ENTANGLEMENT
        # did plat really have any other real 2-player levels lol
    }
)

_ORIGINAL_KEY_RE = re.compile(r"^(official|online):([1-9][0-9]*)$")
_PLAT_TIER_NUM_RE = re.compile(r"^\s*([1-9][0-9]*)\b")
# Provisional ranking policy notes exposed for downstream callers and review.
PROVISIONAL_RANKING_POLICIES: tuple[str, ...] = (
    "two_player_defaults_to_duo_until_solo_declared",
    "classic_top_unlisted_extreme_uses_gddl_tier_then_level_id",
)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit() and len(text) <= 12:
            number = int(text)
            return number if number > 0 else None
    return None


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    return None


def _finite_positive_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) and num > 0 else None


def parse_original_key(key: Any) -> tuple[str, int] | None:
    """Parse 'official:<id>' or 'online:<id>' with a positive integer ID."""
    if not isinstance(key, str):
        return None
    sep = key.find(":")
    if sep <= 0:
        return None
    ns = key[:sep]
    if ns not in {"online", "official"}:
        return None
    rest = key[sep + 1 :]
    if not rest or rest[0] == "0" or not (rest.isascii() and rest.isdigit()):
        return None
    return ns, int(rest)


def gddl_tier_bucket(rating: float | None) -> int | None:
    """Round a positive finite GDDL decimal rating half-up to an integer tier."""
    value = _finite_positive_float(rating)
    if value is None:
        return None
    return max(1, math.floor(value + 0.5))


def log_bar_width(count: int, max_count: int, bar_width: int) -> int:
    """Compute the Plan C logarithmic tier bar width in pixels."""
    if max_count <= 0 or count <= 0 or bar_width <= 0:
        return 0
    return round(bar_width * math.log1p(2 * count) / math.log1p(2 * max_count))


def parse_plat_tier_number(tier_label: str | None) -> int | None:
    """Extract leading integer tier from Platinfo labels such as '9 - CRUEL'."""
    if not isinstance(tier_label, str):
        return None
    match = _PLAT_TIER_NUM_RE.match(tier_label)
    if not match:
        return None
    return int(match.group(1))


# ---------------------------------------------------------------------------
# Offline Catalog & External Denominator Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GddlEntry:
    level_id: int
    name: str | None = None
    difficulty: str | None = None
    rating: float | None = None


@dataclass(frozen=True)
class AredlEntry:
    level_id: int
    name: str | None = None
    position: int | None = None
    status: str | None = None
    two_player: bool = False


@dataclass(frozen=True)
class PlatCatalogEntry:
    level_id: int
    name: str | None = None
    tier: str | None = None
    pemonlist: int | None = None
    tpl: int | None = None


@dataclass(frozen=True)
class CatalogSnapshot:
    """Immutable offline chart snapshot injected into the pure stats engine."""

    gddl: Mapping[int, GddlEntry] = field(default_factory=dict)
    aredl_solo: Mapping[int, AredlEntry] = field(default_factory=dict)
    aredl_two_player: Mapping[int, AredlEntry] = field(default_factory=dict)
    arepl: Mapping[int, AredlEntry] = field(default_factory=dict)
    platinfo: Mapping[int, PlatCatalogEntry] = field(default_factory=dict)
    unrated_names: Mapping[int, str] = field(default_factory=dict)
    gddl_two_player_ids: frozenset[int] = frozenset()
    gddl_fetched_at: str | None = None
    extra_name_lookup: Callable[[int], str | None] | None = None

    other_two_player_ids: frozenset[int] = frozenset()
    plat_two_player_ids: frozenset[int] = PLAT_TWO_PLAYER_IDS

    gddl_two_player: Mapping[int, GddlEntry] = field(default_factory=dict)
    solo_levels: frozenset[str] = frozenset()
    plat_ranking_index: plat_ranking.PlatRankingIndex | None = None

    rated_plat: Mapping[int, RatedPlat] = field(default_factory=dict)
    recent_demons: Mapping[int, RecentDemon] = field(default_factory=dict)

    profile_names: Mapping[int, str] = field(default_factory=dict)
    corrections: Mapping[int, RatingCorrection] = field(default_factory=dict)

    def get_plat_ranking(self) -> plat_ranking.PlatRankingIndex:
        if self.plat_ranking_index is not None:
            return self.plat_ranking_index
        return plat_ranking.build_plat_ranking_index(
            arepl=self.arepl,
            platinfo=self.platinfo,
            plat_two_player_ids=self.plat_two_player_ids,
            parse_tier_fn=parse_plat_tier_number,
        )

    def variant(self, level_id, mode):
        if mode not in ("classic", "plat") or not self.has_two_player(level_id, mode):
            return None
        return "Solo" if f"online:{level_id}" in self.solo_levels else "2P"

    def classic_rank(self, level_id):
        table = self.aredl_two_player if self.variant(level_id, "classic") == "2P" else self.aredl_solo
        return table.get(level_id)

    def plat_rank(self, level_id):
        if self.variant(level_id, "plat") == "2P":
            tier = PlatCatalogEntry(level_id, "Ambidexter (2P)", "5 - TOUGH") if level_id == 114697399 else None
            return None, tier
        return self.arepl.get(level_id), self.platinfo.get(level_id)

    def has_two_player(self, level_id: int, mode: str = "classic") -> bool:
        if mode == "plat":
            return level_id in self.plat_two_player_ids
        return (
            level_id in self.gddl_two_player_ids
            or level_id in self.aredl_two_player
            or level_id in self.gddl_two_player
        )

    @property
    def gddl_available(self) -> bool:
        return bool(self.gddl)

    def lookup_name(self, namespace: str, level_id: int) -> str | None:
        if namespace == "official":
            return OFFICIAL_MAIN_LEVEL_NAMES.get(level_id)
        if level_id in self.profile_names:
            return self.profile_names[level_id]
        if level_id in self.corrections:
            return self.corrections[level_id].name
        if level_id in self.recent_demons:
            return self.recent_demons[level_id].name
        if level_id in self.rated_plat:
            return self.rated_plat[level_id].name
        row = self.gddl.get(level_id) or self.gddl_two_player.get(level_id)
        if row and row.name:
            return row.name
        for table in (self.aredl_solo, self.aredl_two_player, self.arepl):
            entry = table.get(level_id)
            if entry and entry.name:
                return entry.name
        plat = self.platinfo.get(level_id)
        if plat and plat.name:
            return plat.name
        unrated_name = self.unrated_names.get(level_id)
        if unrated_name:
            return unrated_name
        if self.extra_name_lookup is not None:
            try:
                found = self.extra_name_lookup(level_id)
                if isinstance(found, str) and found.strip():
                    return found.strip()
            except Exception:
                return None
        return None


_catalog_cache_lock = __import__("threading").Lock()
_catalog_cache: dict[tuple[Any, ...], tuple[float, CatalogSnapshot]] = {}
_CATALOG_CACHE_TTL_SECONDS = 60.0


def _dict_anchor(mapping: Mapping[Any, Any]) -> tuple[int, int, int]:
    """Capture container identity, length, and first-value identity to detect in-place clear()+update()."""
    n = len(mapping)
    first_val_id = id(next(iter(mapping.values()))) if n else 0
    return id(mapping), n, first_val_id


def load_local_catalog(*, include_level_cache: bool = False) -> CatalogSnapshot:
    """Snapshot the in-memory gdlevelsearch charts without touching the network."""
    import time

    from ...gdlevelsearch.api import (
        aredlapi,
        cache,
        gddl_store,
        platapi,
        rated_plat,
        recent_demons,
        unratedlevels,
    )
    from ...gdlevelsearch.api.difficulty import CORRECTIONS

    now = time.monotonic()
    with gddl_store._lock, aredlapi._lock, unratedlevels._lock:
        gddl_len = len(gddl_store.by_id)
        cache_key = None
        if gddl_len >= 200:
            arepl_list = aredlapi.arepllevels
            cache_key = (
                include_level_cache,
                gddl_store.fetched_at,
                gddl_store.two_player_fetched_at,
                _dict_anchor(gddl_store.by_id),
                _dict_anchor(gddl_store.two_player_by_id),
                id(gddl_store._two_player_ids), len(gddl_store._two_player_ids),
                _dict_anchor(aredlapi.aredl_solo_dict),
                _dict_anchor(aredlapi.aredl_two_player_dict),
                id(arepl_list), len(arepl_list), id(arepl_list[0]) if arepl_list else 0,
                _dict_anchor(platapi.platdata_by_id),
                _dict_anchor(unratedlevels.by_id),
                _dict_anchor(rated_plat.by_id),
                _dict_anchor(recent_demons.by_id),
                _dict_anchor(CORRECTIONS),
            )
            with _catalog_cache_lock:
                hit = _catalog_cache.get(cache_key)
                if hit is not None and (now - hit[0]) < _CATALOG_CACHE_TTL_SECONDS:
                    return hit[1]

        gddl_rows: dict[int, GddlEntry] = {}
        for level_id, row in gddl_store.by_id.items():
            if not isinstance(level_id, int) or level_id <= 0:
                continue
            diff = row.get("difficulty")
            raw_name = row.get("name")
            gddl_rows[level_id] = GddlEntry(
                level_id=level_id,
                name=str(raw_name).strip() if raw_name else None,
                difficulty=diff if diff in _DEMON_DIFFICULTY_SET else None,
                rating=_finite_positive_float(row.get("rating")),
            )
        duo_rows = {
            i: GddlEntry(i, row.get("name"), row.get("difficulty"), _finite_positive_float(row.get("rating")))
            for i, row in gddl_store.two_player_by_id.items()
        }
        two_player_ids = frozenset(gddl_store._two_player_ids)
        gddl_stamp = gddl_store.fetched_at

        aredl_solo: dict[int, AredlEntry] = {}
        for level_id, entry in aredlapi.aredl_solo_dict.items():
            if isinstance(level_id, int) and level_id > 0:
                aredl_solo[level_id] = AredlEntry(
                    level_id=level_id,
                    name=entry.name or None,
                    position=_positive_int(entry.position),
                    status=entry.status,
                    two_player=False,
                )
        aredl_two_player: dict[int, AredlEntry] = {}
        for level_id, entry in aredlapi.aredl_two_player_dict.items():
            if isinstance(level_id, int) and level_id > 0:
                aredl_two_player[level_id] = AredlEntry(
                    level_id=level_id,
                    name=entry.name or None,
                    position=_positive_int(entry.position),
                    status=entry.status,
                    two_player=True,
                )
        arepl: dict[int, AredlEntry] = {}
        for entry in aredlapi.arepllevels:
            level_id = _positive_int(entry.level_id)
            if level_id is None:
                continue
            existing = arepl.get(level_id)
            candidate = AredlEntry(
                level_id=level_id,
                name=entry.name or None,
                position=_positive_int(entry.position),
                status=entry.status,
                two_player=bool(entry.two_player),
            )
            if existing is None or (existing.two_player and not candidate.two_player):
                arepl[level_id] = candidate

        unrated_names = {
            level_id: entry.name
            for level_id, entry in unratedlevels.by_id.items()
            if isinstance(level_id, int) and level_id > 0 and entry.name
        }

    plat_rows: dict[int, PlatCatalogEntry] = {}
    for raw_id, entry in list(platapi.platdata_by_id.items()):
        if not entry.is_main:
            continue
        level_id = _positive_int(raw_id)
        if level_id is None:
            continue
        plat_rows[level_id] = PlatCatalogEntry(
            level_id=level_id,
            name=entry.name or None,
            tier=entry.tier or None,
            pemonlist=_positive_int(entry.pemonlist),
            tpl=_positive_int(entry.tpl),
        )

    def _disk_name(level_id: int) -> str | None:
        cached = cache.read_json("levels", str(level_id))
        if not isinstance(cached, dict):
            return None
        name = cached.get("level_name")
        return name.strip() if isinstance(name, str) and name.strip() else None

    ranking_index = plat_ranking.build_cached_local_ranking_index(
        arepl=arepl,
        platinfo=plat_rows,
        plat_two_player_ids=PLAT_TWO_PLAYER_IDS,
        parse_tier_fn=parse_plat_tier_number,
    )

    snapshot = CatalogSnapshot(
        gddl=gddl_rows,
        aredl_solo=aredl_solo,
        aredl_two_player=aredl_two_player,
        arepl=arepl,
        platinfo=plat_rows,
        unrated_names=unrated_names,
        gddl_two_player_ids=two_player_ids,
        gddl_two_player=duo_rows,
        gddl_fetched_at=gddl_stamp,
        extra_name_lookup=_disk_name if include_level_cache else None,
        plat_ranking_index=ranking_index,
        rated_plat=rated_plat.by_id,
        recent_demons=recent_demons.by_id,
        corrections=CORRECTIONS,
    )
    if cache_key is not None:
        with _catalog_cache_lock:
            if len(_catalog_cache) > 8:
                _catalog_cache.clear()
            _catalog_cache[cache_key] = (now, snapshot)
    return snapshot


@dataclass(frozen=True)
class DemonDenominators:
    """External Rated Demon counts per mode and sub-difficulty (from Boomlings)."""

    classic: Mapping[str, int | None] = field(default_factory=dict)
    plat: Mapping[str, int | None] = field(default_factory=dict)
    as_of: str | None = None

    def get(self, mode: str, difficulty: str) -> int | None:
        table = self.classic if mode == "classic" else self.plat if mode == "plat" else None
        if table is None:
            return None
        return _positive_int(table.get(difficulty))

    def mode_total(self, mode: str) -> int | None:
        """Return total denominator only when all 5 sub-difficulties are valid."""
        values = [self.get(mode, diff) for diff in DEMON_DIFFICULTIES]
        if any(v is None for v in values):
            return None
        return sum(v for v in values if v is not None)


# ---------------------------------------------------------------------------
# Normalized Intermediate Records
# ---------------------------------------------------------------------------


from functools import lru_cache


@lru_cache(maxsize=4096)
def _parse_progress_deltas_str(raw: str) -> tuple[int, ...] | None:
    text = raw.strip()
    if not text or len(text) > 512:
        return None
    if text.endswith(","):
        text = text.rstrip(",")
    if not text:
        return None
    parts = text.split(",")
    parsed: list[int] = []
    for part in parts:
        token = part.strip()
        if not (0 < len(token) <= 3 and token.isascii() and token.isdigit()):
            return None
        num = int(token)
        if num > 100:
            return None
        parsed.append(num)
    return tuple(parsed) if parsed else None


def _parse_progress_deltas(raw: Any) -> tuple[int, ...] | None:
    """Parse GD k88 new-best progress deltas from list/tuple or comma string."""
    if raw is None:
        return None
    if type(raw) is str:
        return _parse_progress_deltas_str(raw)
    if isinstance(raw, (list, tuple)):
        parsed = []
        for item in raw:
            num = _extract_int_field(item, minimum=0, maximum=100)
            if num is None:
                return None
            parsed.append(num)
        return tuple(parsed) if parsed else None
    return None


@dataclass(frozen=True)
class NormalizedSource:
    source_key: str  # "normal", "gauntlet", "daily:123", "weekly:100001", "event:200001"
    origin: str  # "normal", "gauntlet", "daily", "weekly", "event"
    slot: int | None
    completed: bool
    normal_percent: int | None
    practice_percent: int | None
    attempts: int | None
    stars: int | None
    length: int | None
    demon_difficulty: str | None = None
    progress_deltas: tuple[int, ...] | None = None
    collected_coins: int | None = None


@dataclass(frozen=True)
class NormalizedLevel:
    original_key: str  # "official:14" or "online:12345"
    namespace: str  # "official" | "online"
    level_id: int
    completed: bool
    excluded: bool
    sources: dict[str, NormalizedSource]
    normal_percent: int | None
    practice_percent: int | None
    stars: int | None
    length: int | None
    stars_conflict: bool
    length_conflict: bool
    mode_conflict: bool
    demon_difficulty: str | None = None
    level_name: str | None = None
    collected_coins: int | None = None


@dataclass(frozen=True)
class NormalizedAccountInput:
    source_kind: str  # "service" | "local"
    profile_mode: str  # "merged" | "single" | "local"
    username: str
    stats: dict[str, int | None]
    icons: dict[str, Any]
    levels: dict[str, NormalizedLevel]
    excluded: frozenset[str]
    manual_hardest: str | None
    unresolved_slots: tuple[int, ...] = ()
    account_id: int | None = None
    player_id: int | None = None
    imported_at: int | None = None
    normal_corrections: dict[str, int] = field(default_factory=dict)
    solo_levels: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ClassifiedLevel:
    namespace: str
    level_id: int
    mode: str  # "classic" | "plat" | "unknown"
    mode_source: str  # "profile_length" | "aredl" | "arepl" | "platinfo" | "rated_plat" | "gddl_tier_fallback" | "official" | "conflict" | "unknown"
    category: str  # "demon" | "non_demon" | "unrated" | "official" | "conflict" | "unknown"
    demon_difficulty: str | None  # "Easy".."Extreme" or None (unclassified demon)
    non_demon_bucket: str | None  # "auto".."insane" or None
    gddl_rating: float | None
    gddl_tier: int | None
    is_unrated: bool
    conflict_reasons: tuple[str, ...] = ()
    historical_demon: bool = False


# ---------------------------------------------------------------------------
# Output View Models for Rendering Layer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HeaderModel:
    username: str
    source_kind: str  # "service" | "local" | "online"
    profile_mode: str  # "merged" | "single" | "local" | "online"
    stars: int | None
    moons: int | None
    demons: int | None
    stats: dict[str, int | None]
    icons: dict[str, Any]
    account_id: int | None = None
    global_rank: int | None = None
    followers: int | None = None
    creator_points: int | None = None
    mod_level: int | None = None


@dataclass(frozen=True)
class TopEntry:
    position: int  # Personal 1-based rank (1 = Hardest, 2..5 = Top 2..5)
    namespace: str
    level_id: int
    name: str | None
    display_name: str
    name_missing: bool
    mode: str  # "classic" | "plat"
    is_manual: bool
    is_unrated: bool
    rank_source: str  # "aredl" | "gddl" | "arepl" | "pemonlist" | "platinfo_tier" | "official_difficulty" | "two_player_unranked" | "plat_unranked" | "tpl" | "manual_unranked"
    rank_value: float | None
    rank_display: str | None
    gddl_tier: float | None = None
    demon_difficulty: str | None = None
    is_approximate_order: bool = False
    sort_basis: str = ""
    internal_position: float | None = None
    play_mode: str | None = None
    face_index: int | None = None


@dataclass(frozen=True)
class ModeTopSection:
    mode: str  # "classic" | "plat"
    visible: bool
    expanded_reason: str | None
    hidden_reason: str | None
    compact: bool
    demon_count: int
    total_denominator: int | None
    completion_ratio: float | None
    hardest: TopEntry | None
    entries: tuple[TopEntry, ...]
    unranked_demon_count: int
    manual_hardest_applied: bool


@dataclass(frozen=True)
class DisplayPreferences:
    """Bot-local *gdprofile Top/Hardest display settings for one archive."""

    mode: str = DEFAULT_DISPLAY_MODE
    classic_hardest: str | None = None
    plat_hardest: str | None = None
    classic_hardest_name: str | None = None
    plat_hardest_name: str | None = None
    classic_hardest_face: int | None = None
    plat_hardest_face: int | None = None


@dataclass(frozen=True)
class TopOverviewSection:
    layout: str  # "dual" | "classic_only" | "plat_only" | "undetermined"
    compact: bool
    classic: ModeTopSection
    plat: ModeTopSection
    classic_demons: int
    plat_demons: int
    display_mode: str = DEFAULT_DISPLAY_MODE
    manual_hardest_ignored_reason: str | None = None
    excluded_manual_hardest: tuple[tuple[str, str], ...] = ()
    provisional_policies: tuple[str, ...] = PROVISIONAL_RANKING_POLICIES


@dataclass(frozen=True)
class EntryCountItem:
    key: str  # "weekly" | "daily" | "gauntlet" | "event"
    count: int | None
    resolved_count: int
    unresolved_count: int
    verifiable: bool
    visible: bool
    reason: str | None = None


@dataclass(frozen=True)
class DemonSplitRow:
    mode: str  # "classic" | "plat"
    counts: dict[str, int]  # Easy..Extreme
    unclassified: int
    classified_total: int
    all: int
    deltas: dict[str, int] | None  # Easy..Extreme (None when 7d ineligible/unknown)
    unclassified_delta: int | None
    all_delta: int | None


@dataclass(frozen=True)
class DemonSplitSection:
    visible: bool
    classic: DemonSplitRow
    plat: DemonSplitRow
    unknown_mode_demons: int
    weekly: EntryCountItem
    daily: EntryCountItem
    gauntlet: EntryCountItem
    event: EntryCountItem
    delta_status: str  # "shown" | "partial_confirmed" | "confirmed_zero" | "insufficient_evidence" | "hidden_gate" | "unavailable"
    delta_visible: bool
    delta_reason: str | None = None


@dataclass(frozen=True)
class NonDemonSplitRow:
    mode: str  # "classic" | "plat"
    counts: dict[str, int]  # auto..insane
    all: int
    deltas: dict[str, int] | None  # auto..insane
    all_delta: int | None


@dataclass(frozen=True)
class NonDemonSplitSection:
    visible: bool
    hidden_reason: str | None
    metadata_complete: bool
    classic: NonDemonSplitRow
    plat: NonDemonSplitRow
    unknown_mode_non_demons: int
    daily: EntryCountItem
    gauntlet: EntryCountItem
    event: EntryCountItem
    delta_status: str  # "shown" | "partial_confirmed" | "below_threshold" | "confirmed_zero" | "insufficient_evidence" | "hidden_gate" | "unavailable"
    delta_visible: bool
    delta_total: int | None
    delta_threshold: int = NON_DEMON_DELTA_MIN_TOTAL
    delta_reason: str | None = None


@dataclass(frozen=True)
class TierCell:
    tier: int
    count: int
    is_zero: bool


@dataclass(frozen=True)
class GddlTierSplitSection:
    visible: bool
    hidden_reason: str | None
    tiered_total: int
    untiered_classic_demons: int
    max_tier: int
    max_cell_count: int
    column_count: int
    rows_per_column: int
    columns: tuple[tuple[TierCell, ...], ...]


@dataclass(frozen=True)
class CollectionItem:
    mode: str  # "classic" | "plat"
    difficulty: str  # "Easy".."Extreme"
    completed: int
    denominator: int
    ratio: float
    percent: float
    is_complete: bool


@dataclass(frozen=True)
class CollectionSection:
    visible: bool
    hidden_reason: str | None
    denominator_as_of: str | None
    items: tuple[CollectionItem, ...]
    skipped_reasons: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class HistoryGateStatus:
    eligible: bool
    status: str  # "open" | "warming_up_8d" | "awaiting_first_baseline" | "missing_timestamps" | "local_profile" | "activity_unavailable" | "unsupported_window" | "clock_skew" | "truncated"
    reason: str | None
    window_kind: str | None
    as_of: str | None
    first_baseline_at: str | None
    history_available_at: str | None
    last_disk_at: str | None
    enabled_at: str | None
    unlock_at: str | None
    elapsed_seconds: int | None
    remaining_seconds: int | None


@dataclass(frozen=True)
class FocusLevelCard:
    namespace: str
    level_id: int
    name: str | None
    display_name: str
    name_missing: bool
    mode: str  # "classic" | "plat" | "unknown"
    source: str
    attempts_delta: int
    delta_kind: str  # "exact" | "lower_bound"
    is_lower_bound: bool
    attempt_flags: tuple[str, ...]
    share: float | None  # Only set when attemptCoverage.complete == True
    normal_pb: int | None
    show_pb_bar: bool
    pb_raised: bool | None
    multi_source_not_summed: bool = False
    pb_before: int | None = None


@dataclass(frozen=True)
class Last7DaysSection:
    visible: bool
    status: str  # "shown" | "confirmed_empty" | "insufficient_evidence" | "hidden_gate" | "truncated" | "unavailable"
    hidden_reason: str | None
    coverage_mode: str  # "complete" | "partial" | "unavailable"
    share_available: bool
    comparable_subtotal: int | None
    cards: tuple[FocusLevelCard, ...]
    layout: str  # "hidden" | "single_full" | "dual_row"
    rejected_overlap_levels: int = 0
    rejected_unreliable_levels: int = 0
    rejected_ambiguous_multi_source: int = 0
    below_threshold_levels: int = 0


@dataclass(frozen=True)
class DiagnosticsSummary:
    official_completed_count: int
    unrated_completed_count: int
    unknown_level_count: int
    conflict_level_count: int
    unresolved_slots_count: int
    ignored_non_strict_wins: int
    catalog_gddl_available: bool
    catalog_gddl_fetched_at: str | None
    activity_degraded_reason: str | None = None
    degraded_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProfileViewModel:
    header: HeaderModel
    top: TopOverviewSection
    last_7_days: Last7DaysSection
    demon_split: DemonSplitSection
    non_demon_split: NonDemonSplitSection
    gddl_tier_split: GddlTierSplitSection
    collection: CollectionSection
    history_gate: HistoryGateStatus
    seven_day_legend_anchor: str | None  # "last_7_days" | "demon_split" | "non_demon_split" | None
    diagnostics: DiagnosticsSummary
    has_exclusions: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Input Normalization (Synced Query View & Local Import View)
# ---------------------------------------------------------------------------


def _extract_int_field(value: Any, *, minimum: int = 0, maximum: int = 2**53 - 1) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if minimum <= value <= maximum:
        return value
    return None


def _parse_source_key(source_key: str) -> tuple[str, int | None]:
    if ":" in source_key:
        origin, raw_slot = source_key.split(":", 1)
        return origin, _positive_int(raw_slot)
    return source_key, None


_DEMON_DIFF_CODE_MAP: dict[int, str] = {
    0: "Hard",
    3: "Easy",
    4: "Medium",
    5: "Insane",
    6: "Extreme",
}


def _normalize_demon_difficulty(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return _DEMON_DIFF_CODE_MAP.get(value)
    if isinstance(value, str):
        text = value.strip()
        if text in _DEMON_DIFFICULTY_SET:
            return text
        if text.isascii() and text.isdigit():
            return _DEMON_DIFF_CODE_MAP.get(int(text))
    return None


def _merge_source_metadata(
    sources: Mapping[str, NormalizedSource],
) -> tuple[int | None, int | None, bool, bool, bool, str | None]:
    """Merge stars, length, and optional save demon difficulty: normal first."""
    if len(sources) == 1:
        s = next(iter(sources.values()))
        return s.stars, s.length, False, False, False, s.demon_difficulty
    ordered = sorted(sources.values(), key=lambda s: (s.source_key != "normal", s.source_key))
    stars_values = [s.stars for s in ordered if s.stars is not None]
    length_values = [s.length for s in ordered if s.length is not None]
    demon_diffs = [s.demon_difficulty for s in ordered if s.demon_difficulty is not None]

    stars = stars_values[0] if stars_values else None
    length = length_values[0] if length_values else None
    demon_difficulty = demon_diffs[0] if demon_diffs else None

    stars_conflict = len(set(stars_values)) > 1
    length_conflict = len(set(length_values)) > 1
    distinct_modes = {"plat" if v == 5 else "classic" for v in length_values}
    mode_conflict = len(distinct_modes) > 1
    return stars, length, stars_conflict, length_conflict, mode_conflict, demon_difficulty


def _build_normalized_service_level(
    original_key: str,
    namespace: str,
    level_id: int,
    wire_items: list[tuple[str, str, int | None, str]],
    live: Mapping[str, Any],
    history: Mapping[str, Any],
    disk: Mapping[str, Any],
    is_completed: bool,
    is_excluded: bool,
    correction: Mapping[str, Any] | None,
) -> NormalizedLevel:
    empty: dict[str, Any] = {}
    normalized_sources: dict[str, NormalizedSource] = {}
    best_name: str | None = None
    best_name_source: str | None = None
    practice_peak: int | None = None

    for source_key, origin, slot, wire_key in wire_items:
        row = live.get(wire_key) or empty
        best = history.get(wire_key) or empty
        drow = disk.get(wire_key) or empty

        bn = best.get("normal")
        raw_n = bn if bn is not None else row.get("normal")
        npct = raw_n if type(raw_n) is int and 0 <= raw_n <= 100 else None

        bp = best.get("practice")
        raw_p = bp if bp is not None else row.get("practice")
        ppct = raw_p if type(raw_p) is int and 0 <= raw_p <= 100 else None
        if ppct is not None and (practice_peak is None or ppct > practice_peak):
            practice_peak = ppct

        raw_att = row.get("attempts")
        att = raw_att if type(raw_att) is int and raw_att >= 0 else None

        stars = None
        for container in (best, row, drow):
            if container:
                sv = container.get("stars")
                if type(sv) is int and 0 <= sv <= 255:
                    stars = sv
                    break

        length = None
        for container in (best, row, drow):
            if container:
                lv = container.get("length")
                if type(lv) is int and 0 <= lv <= 5:
                    length = lv
                    break

        demon_diff = None
        for container in (best, row, drow):
            if container:
                dv = container.get("demonDifficulty")
                if dv is None:
                    dv = container.get("demon_difficulty")
                if dv is not None:
                    demon_diff = _normalize_demon_difficulty(dv)
                    if demon_diff is not None:
                        break

        raw_k88 = row.get("k88")
        progress_deltas = _parse_progress_deltas(raw_k88) if raw_k88 is not None else None
        if progress_deltas is None and drow:
            dk88 = drow.get("k88")
            if dk88 is not None:
                progress_deltas = _parse_progress_deltas(dk88)

        src_coins = _extract_int_field(row.get("collectedCoins"), minimum=0, maximum=3)
        if src_coins is None and drow:
            src_coins = _extract_int_field(drow.get("collectedCoins"), minimum=0, maximum=3)

        if namespace == "online":
            lname = read_model.clean_level_name(best.get("levelName"))
            if lname is None and row:
                lname = read_model.clean_level_name(row.get("levelName"))
            if lname is None and drow:
                lname = read_model.clean_level_name(drow.get("levelName"))
            if lname is not None and (
                best_name is None or source_key == "normal"
                or (best_name_source != "normal" and source_key < best_name_source)
            ):
                best_name = lname
                best_name_source = source_key

        normalized_sources[source_key] = NormalizedSource(
            source_key=source_key,
            origin=origin,
            slot=slot,
            completed=is_completed and bool(best.get("won")),
            normal_percent=npct,
            practice_percent=ppct,
            attempts=att,
            stars=stars,
            length=length,
            demon_difficulty=demon_diff,
            progress_deltas=progress_deltas,
            collected_coins=src_coins,
        )

    normal_src = normalized_sources.get("normal")
    rec_normal = normal_src.normal_percent if normal_src is not None else None
    rec_practice = practice_peak
    if correction:
        cn = correction.get("normal")
        if not is_completed and cn is not None:
            rec_normal = _extract_int_field(cn, minimum=0, maximum=100)
        elif is_excluded and rec_normal == 100:
            rec_normal = None
        cp = correction.get("practice")
        if cp is not None:
            rec_practice = _extract_int_field(cp, minimum=0, maximum=100)
    elif is_excluded and rec_normal == 100:
        rec_normal = None

    stars, length, stars_conflict, length_conflict, mode_conflict, demon_diff = (
        _merge_source_metadata(normalized_sources)
    )
    coin_vals = [
        src.collected_coins
        for src in normalized_sources.values()
        if src.collected_coins is not None
    ]
    level_coins = None if is_excluded else (max(coin_vals) if coin_vals else None)
    return NormalizedLevel(
        original_key=original_key,
        namespace=namespace,
        level_id=level_id,
        completed=is_completed and not is_excluded,
        excluded=is_excluded,
        sources=normalized_sources,
        level_name=best_name if namespace == "online" else None,
        normal_percent=rec_normal,
        practice_percent=rec_practice,
        stars=stars,
        length=length,
        stars_conflict=stars_conflict,
        length_conflict=length_conflict,
        mode_conflict=mode_conflict,
        demon_difficulty=demon_diff,
        collected_coins=level_coins,
    )


def normalize_service_query(
    query_view: Mapping[str, Any], expected_profile: str
) -> NormalizedAccountInput:
    """Normalize a raw /v1/bot/query response in a single pass."""
    read_model._check_view(query_view, expected_profile)
    current = query_view["current"] or {}
    display = query_view.get("display", current)
    live = current.get("levels", {})
    history = query_view["history"]
    disk = (query_view["disk"] or {}).get("levels", {})
    excluded_raw = query_view["excluded"]
    excluded_set = set(excluded_raw)
    completed_set = set(query_view["completed"]) - excluded_set
    corrections = query_view.get("corrections") or {}

    excluded = frozenset(k for k in excluded_raw if parse_original_key(k) is not None)
    if isinstance(display, Mapping) and "device" in display:
        profile_mode = "single" if display.get("device") else "merged"
    else:
        profile_mode = "single" if query_view.get("active") else "merged"

    grouped: dict[str, tuple[str, int, list[tuple[str, str, int | None, str]]]] = {}
    for wire_key in live.keys() | history.keys() | disk.keys():
        original, source_key = read_model._source(wire_key)
        entry = grouped.get(original)
        if entry is None:
            sep = original.find(":")
            ns = original[:sep]
            lid = int(original[sep + 1 :])
            entry = (ns, lid, [])
            grouped[original] = entry
        if ":" in source_key:
            origin, raw_slot = source_key.split(":", 1)
            slot: int | None = int(raw_slot)
        else:
            origin = source_key
            slot = None
        entry[2].append((source_key, origin, slot, wire_key))

    levels: dict[str, NormalizedLevel] = {}
    for original_key, (ns, lid, wire_items) in grouped.items():
        levels[original_key] = _build_normalized_service_level(
            original_key,
            ns,
            lid,
            wire_items,
            live,
            history,
            disk,
            original_key in completed_set,
            original_key in excluded_set,
            corrections.get(original_key),
        )

    raw_stats = display.get("stats") or {}
    stats = {
        str(k): _non_negative_int(v)
        for k, v in raw_stats.items()
        if isinstance(k, str)
    }
    icons = read_model.normalize_icons(display.get("icons") or {})
    unresolved = tuple(
        slot
        for raw_slot in (current.get("unresolvedSlots") or ())
        if (slot := _positive_int(raw_slot)) is not None
    )
    manual_hardest = query_view.get("manualHardest")
    if parse_original_key(manual_hardest) is None:
        manual_hardest = None

    solo_levels = frozenset(
        k for k in completed_set if (corrections.get(k) or {}).get("solo")
    )
    normal_corrections = {
        key: row["normal"]
        for key, row in corrections.items()
        if row.get("normal") is not None and parse_original_key(key) is not None
    }
    return NormalizedAccountInput(
        source_kind="service",
        profile_mode=profile_mode,
        username=str(query_view.get("username") or ""),
        stats=stats,
        icons=icons,
        levels=levels,
        excluded=excluded,
        manual_hardest=manual_hardest,
        unresolved_slots=unresolved,
        solo_levels=solo_levels,
        normal_corrections=normal_corrections,
    )


def patch_service_account(
    previous: NormalizedAccountInput,
    previous_view: Mapping[str, Any],
    updated_view: Mapping[str, Any],
    patch: Mapping[str, Any],
    expected_profile: str,
) -> NormalizedAccountInput:
    """Incrementally update NormalizedAccountInput after read_model.apply_changes."""
    read_model._check_view(updated_view, expected_profile)
    if patch.get("cursor") == previous_view.get("cursor"):
        return previous

    current = updated_view["current"] or {}
    display = updated_view.get("display", current)
    live = current.get("levels", {})
    history = updated_view["history"]
    disk = (updated_view["disk"] or {}).get("levels", {})
    excluded_raw = updated_view["excluded"]
    excluded_set = set(excluded_raw)
    completed_set = set(updated_view["completed"]) - excluded_set
    prev_corrections = previous_view.get("corrections") or {}
    corrections = updated_view.get("corrections") or {}

    excluded = frozenset(k for k in excluded_raw if parse_original_key(k) is not None)
    if isinstance(display, Mapping) and "device" in display:
        profile_mode = "single" if display.get("device") else "merged"
    else:
        profile_mode = "single" if updated_view.get("active") else "merged"

    touched_originals: set[str] = set()
    for wk in (patch.get("history") or ()):
        orig, _ = read_model._source(wk)
        touched_originals.add(orig)
    p_cur = patch.get("current")
    if isinstance(p_cur, Mapping):
        for wk in (p_cur.get("levels") or ()):
            orig, _ = read_model._source(wk)
            touched_originals.add(orig)
    p_disk = patch.get("disk")
    if isinstance(p_disk, Mapping):
        for wk in (p_disk.get("levels") or ()):
            orig, _ = read_model._source(wk)
            touched_originals.add(orig)
    for orig in (patch.get("completed") or ()):
        if parse_original_key(orig) is not None:
            touched_originals.add(orig)
    touched_originals.update(previous.excluded ^ excluded)
    # Cover any added, modified, or removed normal/practice/solo correction.
    for k in prev_corrections.keys() | corrections.keys():
        if prev_corrections.get(k) != corrections.get(k) and parse_original_key(k) is not None:
            touched_originals.add(k)

    levels = dict(previous.levels)
    if touched_originals:
        wire_by_orig: dict[str, set[str]] = {orig: set() for orig in touched_originals}
        for orig in touched_originals:
            prev_lv = previous.levels.get(orig)
            if prev_lv is not None:
                for src in prev_lv.sources.values():
                    wire_by_orig[orig].add(f"{orig}:{src.origin}:{src.slot or 0}")
        for container in (
            patch.get("history") or (),
            (p_cur.get("levels") if isinstance(p_cur, Mapping) else None) or (),
            (p_disk.get("levels") if isinstance(p_disk, Mapping) else None) or (),
        ):
            for wk in container:
                orig, _ = read_model._source(wk)
                if orig in wire_by_orig:
                    wire_by_orig[orig].add(wk)

        for orig, wkeys in wire_by_orig.items():
            present = [wk for wk in wkeys if wk in live or wk in history or wk in disk]
            if not present:
                levels.pop(orig, None)
                continue
            parsed = parse_original_key(orig)
            if parsed is None:
                continue
            ns, lid = parsed
            wire_items: list[tuple[str, str, int | None, str]] = []
            for wk in present:
                _, source_key = read_model._source(wk)
                if ":" in source_key:
                    origin, raw_slot = source_key.split(":", 1)
                    slot: int | None = int(raw_slot)
                else:
                    origin = source_key
                    slot = None
                wire_items.append((source_key, origin, slot, wk))
            levels[orig] = _build_normalized_service_level(
                orig,
                ns,
                lid,
                wire_items,
                live,
                history,
                disk,
                orig in completed_set,
                orig in excluded_set,
                corrections.get(orig),
            )

    raw_stats = display.get("stats") or {}
    stats = {
        str(k): _non_negative_int(v)
        for k, v in raw_stats.items()
        if isinstance(k, str)
    }
    icons = read_model.normalize_icons(display.get("icons") or {})
    unresolved = tuple(
        slot
        for raw_slot in (current.get("unresolvedSlots") or ())
        if (slot := _positive_int(raw_slot)) is not None
    )
    manual_hardest = updated_view.get("manualHardest")
    if parse_original_key(manual_hardest) is None:
        manual_hardest = None

    solo_levels = frozenset(
        k for k in completed_set if (corrections.get(k) or {}).get("solo")
    )
    normal_corrections = {
        key: row["normal"]
        for key, row in corrections.items()
        if row.get("normal") is not None and parse_original_key(key) is not None
    }
    return NormalizedAccountInput(
        source_kind="service",
        profile_mode=profile_mode,
        username=str(updated_view.get("username") or ""),
        stats=stats,
        icons=icons,
        levels=levels,
        excluded=excluded,
        manual_hardest=manual_hardest,
        unresolved_slots=unresolved,
        solo_levels=solo_levels,
        normal_corrections=normal_corrections,
    )


def normalize_local_profile(
    local_profile: Mapping[str, Any],
    *,
    corrections: Mapping[str, Mapping[str, Any]] | None = None,
) -> NormalizedAccountInput:
    """Normalize a local imported profile from AccountStore (state.json)."""
    account = local_profile.get("account") or {}
    snapshot = local_profile.get("snapshot") or {}
    raw_stats = local_profile.get("stats") or {}
    raw_levels = local_profile.get("levels") or {}
    corr_map = corrections if isinstance(corrections, Mapping) else {}

    levels: dict[str, NormalizedLevel] = {}
    excluded_keys: set[str] = set()
    normal_corrections: dict[str, int] = {}
    solo_levels: set[str] = set()
    for original_key, rec in raw_levels.items():
        parsed = parse_original_key(original_key)
        if parsed is None or not isinstance(rec, Mapping):
            continue
        namespace, level_id = parsed
        corr = corr_map.get(original_key)
        raw_completed = bool(rec.get("completed"))
        raw_normal = _extract_int_field(
            rec.get("normal_percent"), minimum=0, maximum=100
        )
        is_completed, is_excluded, effective_normal, is_solo = (
            read_model.local_correction_effect(raw_completed, raw_normal, corr)
        )
        if is_excluded:
            excluded_keys.add(original_key)
        if isinstance(corr, Mapping):
            cn = corr.get("normal")
            if type(cn) is int and 0 <= cn <= 99:
                normal_corrections[original_key] = cn
        if is_solo:
            solo_levels.add(original_key)
        normalized_sources: dict[str, NormalizedSource] = {}
        for source_key, row in (rec.get("sources") or {}).items():
            if not isinstance(row, Mapping):
                continue
            origin, slot = _parse_source_key(source_key)
            stars = _extract_int_field(row.get("stars"), minimum=0, maximum=255)
            length = _extract_int_field(row.get("length"), minimum=0, maximum=5)
            demon_diff = _normalize_demon_difficulty(row.get("demon_difficulty"))
            normalized_sources[source_key] = NormalizedSource(
                source_key=source_key,
                origin=origin,
                slot=slot,
                completed=bool(row.get("completed")) and not is_excluded,
                normal_percent=_extract_int_field(
                    row.get("normal_percent"), minimum=0, maximum=100
                ),
                practice_percent=_extract_int_field(
                    row.get("practice_percent"), minimum=0, maximum=100
                ),
                attempts=_non_negative_int(row.get("attempts")),
                stars=stars,
                length=length,
                demon_difficulty=demon_diff,
                progress_deltas=_parse_progress_deltas(
                    row.get("progress_deltas") or row.get("k88")
                ),
                collected_coins=_extract_int_field(
                    row.get("coins"), minimum=0, maximum=3
                ),
            )

        stars, length, stars_conflict, length_conflict, mode_conflict, demon_diff = (
            _merge_source_metadata(normalized_sources)
        )
        if demon_diff is None:
            demon_diff = _normalize_demon_difficulty(rec.get("demon_difficulty"))
        local_coins = _extract_int_field(rec.get("coins"), minimum=0, maximum=3)
        if local_coins is None:
            src_coin_vals = [
                src.collected_coins
                for src in normalized_sources.values()
                if src.collected_coins is not None
            ]
            local_coins = max(src_coin_vals) if src_coin_vals else None
        levels[original_key] = NormalizedLevel(
            original_key=original_key,
            namespace=namespace,
            level_id=level_id,
            completed=is_completed,
            excluded=is_excluded,
            sources=normalized_sources,
            level_name=read_model.original_name(rec) if namespace == "online" else None,
            normal_percent=effective_normal,
            practice_percent=_extract_int_field(
                rec.get("practice_percent"), minimum=0, maximum=100
            ),
            stars=stars,
            length=length,
            stars_conflict=stars_conflict,
            length_conflict=length_conflict,
            mode_conflict=mode_conflict,
            demon_difficulty=demon_diff,
            collected_coins=None if is_excluded else local_coins,
        )

    stats = {
        str(k): _non_negative_int(v)
        for k, v in raw_stats.items()
        if isinstance(k, str)
    }
    return NormalizedAccountInput(
        source_kind="local",
        profile_mode="local",
        username=str(account.get("username") or ""),
        stats=stats,
        icons=dict(local_profile.get("icons") or {}),
        levels=levels,
        excluded=frozenset(excluded_keys),
        manual_hardest=None,
        unresolved_slots=(),
        account_id=_positive_int(account.get("account_id")),
        player_id=_positive_int(account.get("player_id")),
        imported_at=_non_negative_int(snapshot.get("imported_at")),
        normal_corrections=normal_corrections,
        solo_levels=frozenset(solo_levels),
    )


# ---------------------------------------------------------------------------
# Classification Engine (Mode + Demon / Non-Demon / Unrated / Unknown)
# ---------------------------------------------------------------------------


def _infer_mode_without_length(
    level_id: int, catalog: CatalogSnapshot
) -> tuple[str, str]:
    """Infer mode conservatively when profile length is absent.

    Never guesses Plat from an empty GDDL rating or Classic from Platinfo miss.
    """
    in_aredl = level_id in catalog.aredl_solo or level_id in catalog.aredl_two_player
    in_arepl = level_id in catalog.arepl
    in_platinfo = level_id in catalog.platinfo

    in_rated_plat = level_id in catalog.rated_plat
    recent = catalog.recent_demons.get(level_id)
    if recent is not None:
        if (recent.mode == "plat" and in_aredl) or (
            recent.mode == "classic" and (in_arepl or in_platinfo or in_rated_plat)
        ):
            return "unknown", "conflict"
        return recent.mode, "recent_demons"
    if in_aredl and (in_arepl or in_platinfo or in_rated_plat):
        return "unknown", "conflict"
    if in_aredl:
        return "classic", "aredl"
    if in_arepl:
        return "plat", "arepl"
    if in_platinfo:
        return "plat", "platinfo"

    if in_rated_plat:
        return "plat", "rated_plat"

    # GDDL only assigns numeric Tier 1..39 to Classic Demons; allow this
    # fallback strictly when length is absent (e.g. local imports).
    gddl_row = catalog.gddl.get(level_id) or catalog.gddl_two_player.get(level_id)
    if gddl_row is not None and gddl_row.rating is not None:
        return "classic", "gddl_tier_fallback"
    return "unknown", "unknown"


def _resolve_demon_difficulty(
    level_id: int,
    mode: str,
    catalog: CatalogSnapshot,
    *,
    save_fallback: str | None = None,
) -> str | None:
    """Resolve Demon sub-difficulty: trusted online charts first, save only fills gaps."""
    if catalog.variant(level_id, mode):
        if mode == "plat":
            return save_fallback
        row = (catalog.gddl_two_player if catalog.variant(level_id, mode) == "2P" else catalog.gddl).get(level_id)
        if row and row.difficulty in _DEMON_DIFFICULTY_SET:
            return row.difficulty
        return "Extreme" if catalog.classic_rank(level_id) else None
    recent = catalog.recent_demons.get(level_id)
    if recent is not None and recent.mode == mode and recent.difficulty in _DEMON_DIFFICULTY_SET:
        return recent.difficulty
    if mode == "plat" and level_id in catalog.rated_plat:
        return catalog.rated_plat[level_id].difficulty
    gddl_row = catalog.gddl.get(level_id)
    if gddl_row is not None and gddl_row.difficulty in _DEMON_DIFFICULTY_SET:
        return gddl_row.difficulty
    if mode == "classic" and (
        level_id in catalog.aredl_solo or level_id in catalog.aredl_two_player
    ):
        return "Extreme"
    if mode == "plat" and level_id in catalog.arepl:
        return "Extreme"
    if save_fallback in _DEMON_DIFFICULTY_SET:
        return save_fallback
    return None


def classify_record(level: NormalizedLevel, catalog: CatalogSnapshot) -> ClassifiedLevel:
    # A stale rating on an unfinished source cannot establish a historical clear.
    historical = None
    if level.namespace == "online" and level.level_id in catalog.corrections:
        historical = any(s.completed and s.stars == 10 for s in level.sources.values())
    return classify_level(
        level.namespace, level.level_id, stars=level.stars, length=level.length,
        stars_conflict=level.stars_conflict, mode_conflict=level.mode_conflict,
        catalog=catalog, save_demon_difficulty=level.demon_difficulty,
        completed_as_demon=historical,
    )


def classify_level(
    namespace: str,
    level_id: int,
    *,
    stars: int | None,
    length: int | None,
    stars_conflict: bool,
    mode_conflict: bool,
    catalog: CatalogSnapshot,
    save_demon_difficulty: str | None = None,
    completed_as_demon: bool | None = None,
) -> ClassifiedLevel:
    """Classify one deduplicated level using current metadata and local snapshots."""
    if namespace == "official":
        meta = get_official_meta(level_id)
        return ClassifiedLevel(
            namespace="official",
            level_id=level_id,
            mode=meta.mode if meta is not None else "classic",
            mode_source="official",
            category="official",
            demon_difficulty=None,
            non_demon_bucket=None,
            gddl_rating=None,
            gddl_tier=None,
            is_unrated=False,
        )

    correction = catalog.corrections.get(level_id)
    if correction is not None:
        historical = stars == 10 if completed_as_demon is None else completed_as_demon
        return ClassifiedLevel(
            namespace=namespace, level_id=level_id, mode=correction.mode, mode_source="correction",
            category="demon" if historical else "non_demon",
            demon_difficulty=correction.former_demon if historical else None,
            non_demon_bucket=None if historical else _STARS_TO_NON_DEMON[correction.face],
            gddl_rating=None, gddl_tier=None, is_unrated=False, historical_demon=historical,
        )

    conflicts: list[str] = []
    recent = catalog.recent_demons.get(level_id)
    if recent is not None:
        mode, mode_source = recent.mode, "recent_demons"
    elif level_id in catalog.rated_plat:
        mode, mode_source = "plat", "rated_plat"
    elif mode_conflict:
        mode, mode_source = "unknown", "conflict"
        conflicts.append("mode_conflict")
    elif length is not None:
        if length == 5:
            mode, mode_source = "plat", "profile_length"
        elif 0 <= length <= 4:
            mode, mode_source = "classic", "profile_length"
        else:
            mode, mode_source = "unknown", "unknown"
    else:
        mode, mode_source = _infer_mode_without_length(level_id, catalog)
        if mode_source == "conflict":
            conflicts.append("catalog_mode_conflict")

    gddl_row = catalog.gddl.get(level_id)
    if catalog.variant(level_id, mode) == "2P":
        gddl_row = catalog.gddl_two_player.get(level_id) if mode == "classic" else None
    gddl_rating = gddl_row.rating if (gddl_row and mode == "classic") else None
    gddl_tier = gddl_tier_bucket(gddl_rating) if gddl_rating is not None else None

    # GDDL slots 1..3 refer to official levels, never to online clears.
    if (
        recent is not None
        or level_id in catalog.rated_plat
        or (
            level_id not in read_model.OFFICIAL
            and gddl_row
            and gddl_row.difficulty in _DEMON_DIFFICULTY_SET
        )
    ):
        stars, stars_conflict = 10, False

    if stars_conflict:
        conflicts.append("stars_conflict")
        return ClassifiedLevel(
            namespace=namespace,
            level_id=level_id,
            mode=mode,
            mode_source=mode_source,
            category="conflict",
            demon_difficulty=None,
            non_demon_bucket=None,
            gddl_rating=gddl_rating,
            gddl_tier=gddl_tier,
            is_unrated=False,
            conflict_reasons=tuple(conflicts),
        )

    if stars is not None:
        if stars == 0:
            return ClassifiedLevel(
                namespace=namespace,
                level_id=level_id,
                mode=mode,
                mode_source=mode_source,
                category="unrated",
                demon_difficulty=None,
                non_demon_bucket=None,
                gddl_rating=None,
                gddl_tier=None,
                is_unrated=True,
                conflict_reasons=tuple(conflicts),
            )
        if 1 <= stars <= 9:
            return ClassifiedLevel(
                namespace=namespace,
                level_id=level_id,
                mode=mode,
                mode_source=mode_source,
                category="non_demon",
                demon_difficulty=None,
                non_demon_bucket=_STARS_TO_NON_DEMON[stars],
                gddl_rating=None,
                gddl_tier=None,
                is_unrated=False,
                conflict_reasons=tuple(conflicts),
            )
        if stars == 10:
            demon_diff = _resolve_demon_difficulty(
                level_id, mode, catalog, save_fallback=save_demon_difficulty
            )
            return ClassifiedLevel(
                namespace=namespace,
                level_id=level_id,
                mode=mode,
                mode_source=mode_source,
                category="demon",
                demon_difficulty=demon_diff,
                non_demon_bucket=None,
                gddl_rating=gddl_rating,
                gddl_tier=gddl_tier,
                is_unrated=False,
                conflict_reasons=tuple(conflicts),
            )
        return ClassifiedLevel(
            namespace=namespace,
            level_id=level_id,
            mode=mode,
            mode_source=mode_source,
            category="unknown",
            demon_difficulty=None,
            non_demon_bucket=None,
            gddl_rating=None,
            gddl_tier=None,
            is_unrated=False,
            conflict_reasons=tuple(conflicts),
        )

    # stars is None (local import or pre-v0.7.0 snapshot): only Rated Demon
    # charts prove Rated Demon status. TPL alone never proves Rated.
    plat_row = catalog.platinfo.get(level_id)
    confirmed_rated_demon = (
        recent is not None
        or gddl_row is not None
        or level_id in catalog.aredl_solo
        or level_id in catalog.aredl_two_player
        or level_id in catalog.arepl
        or (mode == "plat" and level_id in catalog.rated_plat)
        or (plat_row is not None and plat_row.pemonlist is not None)
    )
    if confirmed_rated_demon:
        demon_diff = _resolve_demon_difficulty(
            level_id, mode, catalog, save_fallback=save_demon_difficulty
        )
        return ClassifiedLevel(
            namespace=namespace,
            level_id=level_id,
            mode=mode,
            mode_source=mode_source,
            category="demon",
            demon_difficulty=demon_diff,
            non_demon_bucket=None,
            gddl_rating=gddl_rating,
            gddl_tier=gddl_tier,
            is_unrated=False,
            conflict_reasons=tuple(conflicts),
        )

    return ClassifiedLevel(
        namespace=namespace,
        level_id=level_id,
        mode=mode,
        mode_source=mode_source,
        category="unknown",
        demon_difficulty=None,
        non_demon_bucket=None,
        gddl_rating=None,
        gddl_tier=None,
        is_unrated=False,
        conflict_reasons=tuple(conflicts),
    )


# ---------------------------------------------------------------------------
# Ranking Policies (Encapsulated & Isolated for Provisional Rules)
# ---------------------------------------------------------------------------


def _build_top_entry(
    *,
    position: int,
    namespace: str,
    level_id: int,
    mode: str,
    is_manual: bool,
    is_unrated: bool,
    rank_source: str,
    rank_value: float | None,
    rank_display: str | None,
    gddl_tier: float | None,
    demon_difficulty: str | None,
    is_approximate_order: bool,
    sort_basis: str,
    catalog: CatalogSnapshot,
    internal_position: float | None = None,
) -> TopEntry:
    name = catalog.lookup_name(namespace, level_id)
    variant = catalog.variant(level_id, mode) if namespace == "online" else None
    if variant:
        rank_display = f"{variant} · {rank_display}" if rank_display else variant
    return TopEntry(
        position=position,
        namespace=namespace,
        level_id=level_id,
        name=name,
        display_name=name or f"Level #{level_id}",
        name_missing=name is None,
        mode=mode,
        is_manual=is_manual,
        is_unrated=is_unrated,
        rank_source=rank_source,
        rank_value=rank_value,
        rank_display=rank_display,
        gddl_tier=gddl_tier,
        demon_difficulty=demon_difficulty,
        is_approximate_order=is_approximate_order,
        sort_basis=sort_basis,
        internal_position=internal_position,
        play_mode=variant,
    )


def rank_classic_candidates(
    classic_demons: list[ClassifiedLevel], catalog: CatalogSnapshot
) -> tuple[list[tuple[tuple[Any, ...], dict[str, Any]]], int]:
    """Rank Classic Rated Demon candidates.

    Order:
    1. AREDL MainList selected variant rank ascending.
    2. Extreme Demons without AREDL MainList rank, by GDDL decimal tier desc.
    3. Extreme Demons without GDDL rating, by official difficulty fallback.
    4. Other Demons with GDDL rating, by GDDL decimal tier desc.
    5. Other Demons without GDDL rating, by official difficulty Insane..Easy.
    Tie-break: original level_id ascending. Duo 2P without 2P ratings stay unranked.
    """
    ranked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    unranked = 0
    for item in classic_demons:
        level_id = item.level_id
        variant = catalog.variant(level_id, "classic") if item.namespace == "online" else None
        solo = catalog.classic_rank(level_id)
        solo_pos = solo.position if solo and solo.status == "MainList" else None
        tier = item.gddl_rating

        if solo_pos is not None:
            ranked.append(
                (
                    (0, solo_pos, level_id),
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "aredl",
                        "rank_value": solo_pos,
                        "rank_display": f"AREDL #{solo_pos}",
                        "gddl_tier": tier,
                        "demon_difficulty": item.demon_difficulty,
                        "is_approximate_order": False,
                        "sort_basis": f"aredl_rank:{solo_pos}",
                    },
                )
            )
        elif tier is not None:
            group = 1 if item.demon_difficulty == "Extreme" else 3
            ranked.append(
                (
                    (group, -tier, level_id),
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "gddl",
                        "rank_value": tier,
                        "rank_display": f"GDDL T{tier:.2f}",
                        "gddl_tier": tier,
                        "demon_difficulty": item.demon_difficulty,
                        "is_approximate_order": False,
                        "sort_basis": f"gddl_tier:{tier:.4f}",
                    },
                )
            )
        elif variant != "2P" and item.demon_difficulty in _OFFICIAL_DEMON_RANK:
            # Never fabricate a GDDL Rating/Tier; place Extreme fallback right
            # after GDDL-rated Extremes and Insane..Easy after GDDL-rated clears.
            unranked += 1
            diff = item.demon_difficulty
            group = 2 if diff == "Extreme" else 4
            ranked.append(
                (
                    (group, _OFFICIAL_DEMON_RANK[diff], level_id),
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "official_difficulty",
                        "rank_value": None,
                        "rank_display": f"{diff} Demon",
                        "gddl_tier": None,
                        "demon_difficulty": diff,
                        "is_approximate_order": True,
                        "sort_basis": f"official_difficulty:{diff.lower()}",
                    },
                )
            )
        else:
            unranked += 1
    ranked.sort(key=lambda pair: pair[0])
    return ranked, unranked


def rank_plat_candidates(
    plat_demons: list[ClassifiedLevel], catalog: CatalogSnapshot
) -> tuple[list[tuple[tuple[Any, ...], dict[str, Any]]], int]:
    """Rank Platformer Rated Demon candidates on a unified full-catalog axis.

    Every confirmed Rated Plat Demon enters the candidate pool. Source priority
    selects which evidence a level uses (AREPL MainList -> Pemonlist -> genuine
    Platinfo Tier -> official Demon difficulty -> unordered tail) rather than
    acting as a hard global bucket key.
    """
    ranking = catalog.get_plat_ranking()
    ranked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    unranked = 0

    for item in plat_demons:
        level_id = item.level_id
        variant = catalog.variant(level_id, "plat") if item.namespace == "online" else None
        arepl, plat = catalog.plat_rank(level_id)
        arepl_pos = arepl.position if arepl and arepl.status == "MainList" else None
        pemon_pos = plat.pemonlist if plat is not None else None
        tier_label = plat.tier if plat is not None else None
        tier_num = parse_plat_tier_number(tier_label)

        if arepl_pos is not None:
            internal_pos = ranking.merged_positions.get(level_id, float(arepl_pos))
            sort_key: tuple[Any, ...] = (
                0,
                internal_pos,
                plat_ranking.EVIDENCE_PRIORITY_LIST,
                level_id,
            )
            ranked.append(
                (
                    sort_key,
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "arepl",
                        "rank_value": arepl_pos,
                        "rank_display": f"AREPL #{arepl_pos}",
                        "gddl_tier": None,
                        "demon_difficulty": item.demon_difficulty,
                        "is_approximate_order": False,
                        "sort_basis": f"arepl_rank:{arepl_pos}",
                        "internal_position": internal_pos,
                    },
                )
            )
        elif pemon_pos is not None and level_id in ranking.merged_positions:
            internal_pos = ranking.merged_positions[level_id]
            sort_key = (
                0,
                internal_pos,
                plat_ranking.EVIDENCE_PRIORITY_LIST,
                level_id,
            )
            ranked.append(
                (
                    sort_key,
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "pemonlist",
                        "rank_value": pemon_pos,
                        "rank_display": f"Pemon #{pemon_pos}",
                        "gddl_tier": None,
                        "demon_difficulty": item.demon_difficulty,
                        "is_approximate_order": False,
                        "sort_basis": f"pemonlist_rank:{pemon_pos}",
                        "internal_position": internal_pos,
                    },
                )
            )
        elif tier_num is not None:
            internal_pos_opt = ranking.map_tier(float(tier_num))
            if internal_pos_opt is not None:
                sort_key = (
                    0,
                    internal_pos_opt,
                    plat_ranking.EVIDENCE_PRIORITY_TIER,
                    level_id,
                )
            else:
                # Cold-start degradation without calibration samples: order by tier descending.
                sort_key = (
                    1,
                    -float(tier_num),
                    plat_ranking.EVIDENCE_PRIORITY_TIER,
                    level_id,
                )
            ranked.append(
                (
                    sort_key,
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "platinfo_tier",
                        "rank_value": tier_num,
                        "rank_display": tier_label,
                        "gddl_tier": None,
                        "demon_difficulty": item.demon_difficulty,
                        "is_approximate_order": True,
                        "sort_basis": f"platinfo_tier:{tier_num}",
                        "internal_position": internal_pos_opt,
                    },
                )
            )
        elif variant == "2P":
            # Duo 2P without Duo-specific data stays in the unordered tail and
            # never borrows Solo rankings or Solo official difficulty.
            unranked += 1
            ranked.append(
                (
                    (2, 0, level_id),
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "two_player_unranked",
                        "rank_value": None,
                        "rank_display": None,
                        "gddl_tier": None,
                        "demon_difficulty": item.demon_difficulty,
                        "is_approximate_order": True,
                        "sort_basis": "two_player_unranked",
                        "internal_position": None,
                    },
                )
            )
        elif item.demon_difficulty in plat_ranking.OFFICIAL_PLAT_REF_TIERS:
            unranked += 1
            diff = item.demon_difficulty
            internal_pos_opt = ranking.map_official_difficulty(diff)
            if internal_pos_opt is not None:
                sort_key = (
                    0,
                    internal_pos_opt,
                    plat_ranking.EVIDENCE_PRIORITY_OFFICIAL,
                    level_id,
                )
            else:
                ref_tier = plat_ranking.OFFICIAL_PLAT_REF_TIERS[diff]
                sort_key = (
                    1,
                    -ref_tier,
                    plat_ranking.EVIDENCE_PRIORITY_OFFICIAL,
                    level_id,
                )
            ranked.append(
                (
                    sort_key,
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "official_difficulty",
                        "rank_value": None,
                        "rank_display": f"{diff} Demon",
                        "gddl_tier": None,
                        "demon_difficulty": diff,
                        "is_approximate_order": True,
                        "sort_basis": f"official_difficulty:{diff.lower()}",
                        "internal_position": internal_pos_opt,
                    },
                )
            )
        else:
            # Unknown official difficulty without community data: never guess Easy;
            # place deterministically in the unordered tail after known difficulties.
            unranked += 1
            ranked.append(
                (
                    (2, 1, level_id),
                    {
                        "namespace": item.namespace,
                        "level_id": level_id,
                        "rank_source": "plat_unranked",
                        "rank_value": None,
                        "rank_display": None,
                        "gddl_tier": None,
                        "demon_difficulty": None,
                        "is_approximate_order": True,
                        "sort_basis": "plat_unranked",
                        "internal_position": None,
                    },
                )
            )

    ranked.sort(key=lambda pair: pair[0])
    return ranked, unranked


def _manual_hardest_entry(
    level: NormalizedLevel,
    classified: ClassifiedLevel,
    mode: str,
    catalog: CatalogSnapshot,
) -> TopEntry:
    """Build the pinned #1 entry for a validated manualHardest."""
    level_id = level.level_id
    is_unrated = classified.is_unrated
    if level.namespace == "official":
        gddl_id = _OFFICIAL_TO_GDDL_ID.get(level_id)
        gddl_row = catalog.gddl.get(gddl_id) if gddl_id is not None else None
        tier = gddl_row.rating if gddl_row else None
        return _build_top_entry(
            position=1,
            namespace=level.namespace,
            level_id=level_id,
            mode="classic",
            is_manual=True,
            is_unrated=False,
            rank_source="gddl" if tier is not None else "manual_unranked",
            rank_value=tier,
            rank_display=f"GDDL T{tier:.2f}" if tier is not None else "Official",
            gddl_tier=tier,
            demon_difficulty=gddl_row.difficulty if gddl_row else None,
            is_approximate_order=False,
            sort_basis="manual_hardest",
            catalog=catalog,
        )

    if mode == "classic":
        if is_unrated:
            return _build_top_entry(
                position=1,
                namespace=level.namespace,
                level_id=level_id,
                mode="classic",
                is_manual=True,
                is_unrated=True,
                rank_source="manual_unranked",
                rank_value=None,
                rank_display="Unrated",
                gddl_tier=None,
                demon_difficulty=None,
                is_approximate_order=False,
                sort_basis="manual_hardest_unrated",
                catalog=catalog,
            )
        variant = catalog.variant(level_id, "classic") if level.namespace == "online" else None
        solo = catalog.classic_rank(level_id)
        solo_pos = solo.position if solo and solo.status == "MainList" else None
        tier = classified.gddl_rating
        if solo_pos is not None:
            source, val, label = "aredl", solo_pos, f"AREDL #{solo_pos}"
        elif tier is not None:
            source, val, label = "gddl", tier, f"GDDL T{tier:.2f}"
        elif variant != "2P" and classified.demon_difficulty:
            source, val, label = "official_difficulty", None, f"{classified.demon_difficulty} Demon"
        else:
            source, val, label = "manual_unranked", None, None
        return _build_top_entry(
            position=1,
            namespace=level.namespace,
            level_id=level_id,
            mode="classic",
            is_manual=True,
            is_unrated=False,
            rank_source=source,
            rank_value=val,
            rank_display=label,
            gddl_tier=tier,
            demon_difficulty=classified.demon_difficulty,
            is_approximate_order=source == "official_difficulty",
            sort_basis="manual_hardest",
            catalog=catalog,
        )

    # Plat manual hardest: allow TPL rank display even for Unrated levels, and
    # fall back to official Demon difficulty (never fake Tier) when unranked.
    variant = catalog.variant(level_id, "plat") if level.namespace == "online" else None
    arepl, plat = catalog.plat_rank(level_id)
    arepl_pos = arepl.position if arepl and arepl.status == "MainList" else None
    if not is_unrated and arepl_pos is not None:
        source, val, label = "arepl", arepl_pos, f"AREPL #{arepl_pos}"
    elif not is_unrated and plat is not None and plat.pemonlist is not None:
        source, val, label = "pemonlist", plat.pemonlist, f"Pemon #{plat.pemonlist}"
    elif plat is not None and plat.tpl is not None:
        source = "tpl"
        val = plat.tpl
        label = f"TPL #{plat.tpl} · Unrated" if is_unrated else f"TPL #{plat.tpl}"
    elif plat is not None and plat.tier:
        source = "platinfo_tier"
        val = parse_plat_tier_number(plat.tier)
        label = f"{plat.tier} · Unrated" if is_unrated else plat.tier
    elif not is_unrated and variant != "2P" and classified.demon_difficulty:
        source = "official_difficulty"
        val = None
        label = f"{classified.demon_difficulty} Demon"
    else:
        source = "manual_unranked"
        val = None
        label = "Unrated" if is_unrated else None

    return _build_top_entry(
        position=1,
        namespace=level.namespace,
        level_id=level_id,
        mode="plat",
        is_manual=True,
        is_unrated=is_unrated,
        rank_source=source,
        rank_value=val,
        rank_display=label,
        gddl_tier=None,
        demon_difficulty=None if is_unrated else classified.demon_difficulty,
        is_approximate_order=source in ("platinfo_tier", "official_difficulty"),
        sort_basis="manual_hardest_unrated" if is_unrated else "manual_hardest",
        catalog=catalog,
    )


def _assemble_mode_top(
    mode: str,
    ranked_rows: list[tuple[tuple[Any, ...], dict[str, Any]]],
    unranked_count: int,
    manual_entry: TopEntry | None,
    catalog: CatalogSnapshot,
) -> tuple[tuple[TopEntry, ...], bool]:
    entries: list[TopEntry] = []
    seen_ids: set[tuple[str, int]] = set()
    if manual_entry is not None:
        entries.append(manual_entry)
        seen_ids.add((manual_entry.namespace, manual_entry.level_id))

    for _, meta in ranked_rows:
        if len(entries) >= TOP_LIMIT:
            break
        identity = (meta["namespace"], meta["level_id"])
        if identity in seen_ids:
            continue
        seen_ids.add(identity)
        entries.append(
            _build_top_entry(
                position=len(entries) + 1,
                namespace=meta["namespace"],
                level_id=meta["level_id"],
                mode=mode,
                is_manual=False,
                is_unrated=False,
                rank_source=meta["rank_source"],
                rank_value=meta["rank_value"],
                rank_display=meta["rank_display"],
                gddl_tier=meta["gddl_tier"],
                demon_difficulty=meta["demon_difficulty"],
                is_approximate_order=meta["is_approximate_order"],
                sort_basis=meta["sort_basis"],
                catalog=catalog,
                internal_position=meta.get("internal_position"),
            )
        )
    return tuple(entries), manual_entry is not None


def _evaluate_mode_expansion(
    mode: str,
    count: int,
    total_demons: int,
    mode_denominator: int | None,
    has_candidates: bool,
    has_manual: bool,
    display_mode: str = DEFAULT_DISPLAY_MODE,
) -> tuple[bool, str | None, str | None, float | None]:
    completion_ratio: float | None = None
    reliable_denom = mode_denominator is not None and mode_denominator > 0 and count <= mode_denominator
    if reliable_denom and mode_denominator is not None:
        completion_ratio = count / mode_denominator

    if display_mode == "classic":
        if mode != "classic":
            return False, None, "display_mode_classic", completion_ratio
        if not has_candidates:
            return False, None, "no_candidates", completion_ratio
        return True, "display_mode_classic", None, completion_ratio
    if display_mode == "plat":
        if mode != "plat":
            return False, None, "display_mode_plat", completion_ratio
        if not has_candidates:
            return False, None, "no_candidates", completion_ratio
        return True, "display_mode_plat", None, completion_ratio
    if display_mode == "both":
        if not has_candidates:
            return False, None, "no_candidates", completion_ratio
        return True, "display_mode_both", None, completion_ratio

    if not has_candidates:
        return False, None, "no_candidates", completion_ratio
    if has_manual:
        return True, "manual_hardest", None, completion_ratio
    if total_demons > 0 and 100 * count >= MODE_SHARE_THRESHOLD_PCT * total_demons:
        return True, "share_gte_20pct", None, completion_ratio
    if (
        reliable_denom
        and mode_denominator is not None
        and 100 * count >= MODE_COMPLETION_THRESHOLD_PCT * mode_denominator
    ):
        return True, "completion_gte_50pct", None, completion_ratio
    return False, None, "below_expansion_threshold", completion_ratio


# ---------------------------------------------------------------------------
# GDDL Tier Split & Collection
# ---------------------------------------------------------------------------


def _build_gddl_tier_split(
    classic_demons: list[ClassifiedLevel],
) -> GddlTierSplitSection:
    counts_by_tier: dict[int, int] = {}
    untiered = 0
    for item in classic_demons:
        if item.gddl_tier is None:
            untiered += 1
        else:
            counts_by_tier[item.gddl_tier] = counts_by_tier.get(item.gddl_tier, 0) + 1

    tiered_total = sum(counts_by_tier.values())
    if tiered_total == 0:
        return GddlTierSplitSection(
            visible=False,
            hidden_reason="no_tiered_classic_demons",
            tiered_total=0,
            untiered_classic_demons=untiered,
            max_tier=0,
            max_cell_count=0,
            column_count=0,
            rows_per_column=TIER_ROWS_PER_COL,
            columns=(),
        )

    max_tier = max(counts_by_tier)
    max_cell_count = max(counts_by_tier.values())
    col_count = (max_tier + TIER_ROWS_PER_COL - 1) // TIER_ROWS_PER_COL
    upper_bound = max(DEFAULT_MAX_GDDL_TIER, max_tier)
    columns: list[tuple[TierCell, ...]] = []
    for col_idx in range(col_count):
        start_tier = col_idx * TIER_ROWS_PER_COL + 1
        end_tier = min(start_tier + TIER_ROWS_PER_COL - 1, upper_bound)
        cells = tuple(
            TierCell(
                tier=t,
                count=counts_by_tier.get(t, 0),
                is_zero=counts_by_tier.get(t, 0) == 0,
            )
            for t in range(start_tier, end_tier + 1)
        )
        columns.append(cells)

    return GddlTierSplitSection(
        visible=True,
        hidden_reason=None,
        tiered_total=tiered_total,
        untiered_classic_demons=untiered,
        max_tier=max_tier,
        max_cell_count=max_cell_count,
        column_count=col_count,
        rows_per_column=TIER_ROWS_PER_COL,
        columns=tuple(columns),
    )


def _build_collection(
    demon_counts: dict[str, dict[str, int]],
    denominators: DemonDenominators | None,
    *,
    gddl_available: bool,
    incomplete_modes: set[str],
) -> CollectionSection:
    if denominators is None:
        return CollectionSection(
            visible=False,
            hidden_reason="missing_denominators",
            denominator_as_of=None,
            items=(),
        )
    if not gddl_available:
        return CollectionSection(
            visible=False,
            hidden_reason="catalog_unavailable",
            denominator_as_of=denominators.as_of,
            items=(),
        )

    items: list[CollectionItem] = []
    skipped: dict[str, str] = {}
    for mode in ("classic", "plat"):
        for diff in DEMON_DIFFICULTIES:
            key = f"{mode}:{diff}"
            denom = denominators.get(mode, diff)
            completed = demon_counts[mode][diff]
            if denom is None or denom <= 0:
                skipped[key] = "missing_denominator"
                continue
            # A stale total must never lower the player's confirmed count.
            denom = max(completed, denom)
            if mode in incomplete_modes:
                skipped[key] = "incomplete_numerator"
                continue
            if 100 * completed < COLLECTION_THRESHOLD_PCT * denom:
                continue
            ratio = completed / denom
            items.append(
                CollectionItem(
                    mode=mode,
                    difficulty=diff,
                    completed=completed,
                    denominator=denom,
                    ratio=ratio,
                    percent=ratio * 100.0,
                    is_complete=completed == denom,
                )
            )

    return CollectionSection(
        visible=bool(items),
        hidden_reason=None if items else "no_qualified_tiers",
        denominator_as_of=denominators.as_of,
        items=tuple(items),
        skipped_reasons=skipped,
    )


# ---------------------------------------------------------------------------
# Entry Counts
# ---------------------------------------------------------------------------


# _MAIN_DEMON_IDS is imported from gdlevelsearch.api.official_levels.


def _normal_clear(level: NormalizedLevel) -> bool:
    return any(src.origin == "normal" and src.completed for src in level.sources.values())


def _compute_entry_counts(
    account: NormalizedAccountInput,
    classified_levels: Mapping[str, ClassifiedLevel],
) -> tuple[EntryCountItem, EntryCountItem, EntryCountItem, EntryCountItem, EntryCountItem, EntryCountItem, EntryCountItem]:
    """Compute verifiable entry counts (never added into Split All)."""
    weekly_slots: set[int] = set()
    daily_slots: set[int] = set()
    daily_demon_slots: set[int] = set()
    event_demon_slots: set[int] = set()
    event_non_demon_slots: set[int] = set()
    event_unknown_slots: set[int] = set()

    gauntlet_demon = 0
    gauntlet_non_demon = 0
    gauntlet_unknown = 0

    for original_key, level in account.levels.items():
        if not level.completed or level.excluded or level.namespace != "online":
            continue
        classified = classified_levels[original_key]
        for src in level.sources.values():
            if not src.completed:
                continue
            if src.origin == "weekly" and src.slot is not None:
                weekly_slots.add(src.slot)
            elif src.origin == "daily" and src.slot is not None:
                if classified.category == "demon":
                    daily_demon_slots.add(src.slot)
                else:
                    daily_slots.add(src.slot)
            elif src.origin == "event" and src.slot is not None:
                if classified.category == "demon":
                    event_demon_slots.add(src.slot)
                elif classified.category == "non_demon":
                    event_non_demon_slots.add(src.slot)
                elif classified.category in ("unknown", "conflict"):
                    event_unknown_slots.add(src.slot)
            elif src.origin == "gauntlet":
                if classified.category == "demon":
                    gauntlet_demon += 1
                elif classified.category == "non_demon":
                    gauntlet_non_demon += 1
                elif classified.category in ("unknown", "conflict"):
                    gauntlet_unknown += 1

    unresolved_daily = sum(1 for s in account.unresolved_slots if s < 100_000)
    unresolved_weekly = sum(
        1 for s in account.unresolved_slots if 100_000 <= s < 200_000
    )
    unresolved_event = sum(1 for s in account.unresolved_slots if s >= 200_000)

    weekly_verifiable = unresolved_weekly == 0
    weekly = EntryCountItem(
        key="weekly",
        count=len(weekly_slots) if weekly_verifiable else None,
        resolved_count=len(weekly_slots),
        unresolved_count=unresolved_weekly,
        verifiable=weekly_verifiable,
        visible=weekly_verifiable and len(weekly_slots) > 0,
        reason=None if weekly_verifiable else "unresolved_slots",
    )

    daily_verifiable = unresolved_daily == 0
    demon_daily = EntryCountItem(
        key="daily",
        count=len(daily_demon_slots) if daily_verifiable else None,
        resolved_count=len(daily_demon_slots),
        unresolved_count=unresolved_daily,
        verifiable=daily_verifiable,
        visible=bool(daily_demon_slots),
        reason=None if daily_verifiable else "unresolved_slots",
    )
    daily_slots.difference_update(daily_demon_slots)
    daily = EntryCountItem(
        key="daily",
        count=len(daily_slots) if daily_verifiable else None,
        resolved_count=len(daily_slots),
        unresolved_count=unresolved_daily,
        verifiable=daily_verifiable,
        visible=daily_verifiable and len(daily_slots) > 0,
        reason=None if daily_verifiable else "unresolved_slots",
    )

    gauntlet_verifiable = gauntlet_unknown == 0
    demon_gauntlet = EntryCountItem(
        key="gauntlet",
        count=gauntlet_demon if gauntlet_verifiable else None,
        resolved_count=gauntlet_demon,
        unresolved_count=gauntlet_unknown,
        verifiable=gauntlet_verifiable,
        visible=gauntlet_verifiable and gauntlet_demon > 0,
        reason=None if gauntlet_verifiable else "missing_level_metadata",
    )
    non_demon_gauntlet = EntryCountItem(
        key="gauntlet",
        count=gauntlet_non_demon if gauntlet_verifiable else None,
        resolved_count=gauntlet_non_demon,
        unresolved_count=gauntlet_unknown,
        verifiable=gauntlet_verifiable,
        visible=gauntlet_verifiable and gauntlet_non_demon > 0,
        reason=None if gauntlet_verifiable else "missing_level_metadata",
    )

    event_verifiable = unresolved_event == 0 and len(event_unknown_slots) == 0
    demon_event = EntryCountItem(
        key="event",
        count=len(event_demon_slots) if event_verifiable else None,
        resolved_count=len(event_demon_slots),
        unresolved_count=unresolved_event + len(event_unknown_slots),
        verifiable=event_verifiable,
        visible=bool(event_demon_slots),
        reason=(
            None
            if event_verifiable
            else ("unresolved_slots" if unresolved_event else "missing_level_metadata")
        ),
    )
    non_demon_event = EntryCountItem(
        key="event",
        count=len(event_non_demon_slots) if event_verifiable else None,
        resolved_count=len(event_non_demon_slots),
        unresolved_count=unresolved_event + len(event_unknown_slots),
        verifiable=event_verifiable,
        visible=event_verifiable and len(event_non_demon_slots) > 0,
        reason=(
            None
            if event_verifiable
            else ("unresolved_slots" if unresolved_event else "missing_level_metadata")
        ),
    )
    return weekly, demon_gauntlet, demon_event, demon_daily, daily, non_demon_gauntlet, non_demon_event


# ---------------------------------------------------------------------------
# Main Pure Entrypoint
# ---------------------------------------------------------------------------


def build_profile_model(
    account: NormalizedAccountInput,
    catalog: CatalogSnapshot,
    *,
    denominators: DemonDenominators | None = None,
    activity_view: Mapping[str, Any] | None = None,
    activity_degraded_reason: str | None = None,
    preferences: DisplayPreferences | None = None,
) -> ProfileViewModel:
    """Compute the complete *gdprofile view model from offline inputs."""
    catalog = replace(
        catalog,
        solo_levels=account.solo_levels,
        profile_names={
            level.level_id: level.level_name
            for level in account.levels.values()
            if level.namespace == "online" and level.level_name
        },
    )
    classified_levels: dict[str, ClassifiedLevel] = {}
    for original_key, level in account.levels.items():
        if level.completed and not level.excluded:
            classified_levels[original_key] = classify_record(level, catalog)

    if isinstance(activity_view, Mapping):
        for list_key in ("wins", "activity"):
            items = activity_view.get(list_key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, Mapping):
                        ns = item.get("namespace")
                        lid = _positive_int(item.get("id"))
                        if ns in ("online", "official") and lid is not None:
                            okey = f"{ns}:{lid}"
                            if okey not in classified_levels and okey in account.levels:
                                classified_levels[okey] = classify_record(account.levels[okey], catalog)

    demon_counts = {
        "classic": dict.fromkeys(DEMON_DIFFICULTIES, 0),
        "plat": dict.fromkeys(DEMON_DIFFICULTIES, 0),
    }
    collection_counts = {mode: counts.copy() for mode, counts in demon_counts.items()}
    historical_counts = {mode: counts.copy() for mode, counts in demon_counts.items()}
    demon_unclassified = {"classic": 0, "plat": 0}
    collection_unknown = 0
    unknown_mode_demons = 0

    non_demon_counts = {
        "classic": dict.fromkeys(NON_DEMON_BUCKETS, 0),
        "plat": dict.fromkeys(NON_DEMON_BUCKETS, 0),
    }
    unknown_mode_non_demons = 0

    classic_demons: list[ClassifiedLevel] = []
    plat_demons: list[ClassifiedLevel] = []

    official_completed = 0
    unrated_completed = 0
    unknown_completed = 0
    conflict_completed = 0
    completed_online_with_stars = 0
    completed_online_total = 0

    for original_key, level in account.levels.items():
        if not level.completed or level.excluded:
            continue
        classified = classified_levels[original_key]
        if classified.category == "official":
            official_completed += 1
            if level.level_id in _MAIN_DEMON_IDS:
                demon_counts["classic"]["Easy"] += 1
            continue
        completed_online_total += 1
        if level.stars is not None:
            completed_online_with_stars += 1

        if classified.category == "unrated":
            unrated_completed += 1
        elif classified.category == "conflict":
            conflict_completed += 1
        elif classified.category == "unknown":
            unknown_completed += 1
        elif classified.category == "demon":
            if classified.historical_demon and classified.demon_difficulty:
                historical_counts[classified.mode][classified.demon_difficulty] += 1
            # Collection, Top and Tier include unique clears from every origin.
            mode = classified.mode
            diff = classified.demon_difficulty
            if mode in collection_counts:
                (classic_demons if mode == "classic" else plat_demons).append(classified)
                if diff in _DEMON_DIFFICULTY_SET:
                    collection_counts[mode][diff] += 1
            else:
                collection_unknown += 1
            if not _normal_clear(level):
                continue
            if mode not in demon_counts:
                unknown_mode_demons += 1
            elif diff in _DEMON_DIFFICULTY_SET:
                demon_counts[mode][diff] += 1
            else:
                demon_unclassified[mode] += 1
        elif classified.category == "non_demon":
            if classified.mode in ("classic", "plat") and classified.non_demon_bucket:
                non_demon_counts[classified.mode][classified.non_demon_bucket] += 1
            else:
                unknown_mode_non_demons += 1

    # Bot-local display preferences only; never import or fall back to remote manualHardest.
    prefs = preferences if preferences is not None else DisplayPreferences()
    display_mode = (
        prefs.mode if prefs.mode in VALID_DISPLAY_MODES else DEFAULT_DISPLAY_MODE
    )
    manual_classic: TopEntry | None = None
    manual_plat: TopEntry | None = None
    manual_ignored_reason: str | None = None
    excluded_manual: list[tuple[str, str]] = []
    for side, pinned_key in (
        ("classic", prefs.classic_hardest),
        ("plat", prefs.plat_hardest),
    ):
        if not pinned_key:
            continue
        if parse_original_key(pinned_key) is None:
            manual_ignored_reason = manual_ignored_reason or "invalid_key"
            continue
        m_level = account.levels.get(pinned_key)
        if pinned_key in account.excluded or (m_level is not None and m_level.excluded):
            excluded_manual.append((side, pinned_key))
            manual_ignored_reason = manual_ignored_reason or "excluded"
            continue
        if m_level is None or not m_level.completed:
            manual_ignored_reason = manual_ignored_reason or "not_effectively_completed"
            continue
        m_class = classified_levels[pinned_key]
        # The pin slot records the selected mode. Never change aggregate stats.
        if m_class.mode_source == "unknown" and m_level.length is None:
            m_class = replace(m_class, mode=side)
        if m_class.mode != side:
            reason = (
                "unknown_mode"
                if m_class.mode not in ("classic", "plat")
                else "mode_mismatch"
            )
            manual_ignored_reason = manual_ignored_reason or reason
            continue
        entry = _manual_hardest_entry(m_level, m_class, side, catalog)
        face = getattr(prefs, f"{side}_hardest_face")
        if m_level.namespace == "official":
            face = resolve_level_face_index(
                namespace="official",
                level_id=m_level.level_id,
                demon_difficulty=entry.demon_difficulty,
            )
            if entry.demon_difficulty and m_level.level_id in _MAIN_DEMON_IDS:
                face = None
        elif m_level.level_id in catalog.corrections:
            face = catalog.corrections[m_level.level_id].face
        elif m_class.category == "demon":
            if entry.demon_difficulty or face is None or face < 10:
                face = None
        elif face is None:
            face = m_level.stars if m_level.stars in _STARS_TO_NON_DEMON else 0
        entry = replace(entry, face_index=face)
        saved_name = getattr(prefs, f"{side}_hardest_name")
        if saved_name and not m_level.level_name:
            entry = replace(entry, name=saved_name, display_name=saved_name, name_missing=False)
        if side == "classic":
            manual_classic = entry
        else:
            manual_plat = entry

    # Only this player's denominators include retired completions.
    if denominators and any(sum(counts.values()) for counts in historical_counts.values()):
        base = denominators

        def adjusted(mode: str) -> dict[str, int | None]:
            return {
                diff: value + bonus if (value := base.get(mode, diff)) else None
                for diff, bonus in historical_counts[mode].items()
            }

        denominators = replace(denominators, classic=adjusted("classic"), plat=adjusted("plat"))

    # Top 5 ranking & mode expansion.
    classic_ranked, classic_unranked = rank_classic_candidates(classic_demons, catalog)
    plat_ranked, plat_unranked = rank_plat_candidates(plat_demons, catalog)

    classic_entries, classic_manual_applied = _assemble_mode_top(
        "classic", classic_ranked, classic_unranked, manual_classic, catalog
    )
    plat_entries, plat_manual_applied = _assemble_mode_top(
        "plat", plat_ranked, plat_unranked, manual_plat, catalog
    )

    c_count = len(classic_demons)
    p_count = len(plat_demons)
    total_demons = c_count + p_count
    classic_denom_total = denominators.mode_total("classic") if denominators else None
    plat_denom_total = denominators.mode_total("plat") if denominators else None

    classic_vis, classic_exp, classic_hid, classic_ratio = _evaluate_mode_expansion(
        "classic",
        c_count,
        total_demons,
        classic_denom_total,
        bool(classic_entries),
        classic_manual_applied,
        display_mode=display_mode,
    )
    plat_vis, plat_exp, plat_hid, plat_ratio = _evaluate_mode_expansion(
        "plat",
        p_count,
        total_demons,
        plat_denom_total,
        bool(plat_entries),
        plat_manual_applied,
        display_mode=display_mode,
    )

    visible_entry_count = len(classic_entries if classic_vis else ()) + len(
        plat_entries if plat_vis else ()
    )
    compact_mode = (0 < total_demons < COMPACT_DEMON_TOTAL_LIMIT) or (
        total_demons == 0 and visible_entry_count > 0
    )
    if classic_vis and plat_vis:
        top_layout = "dual"
    elif classic_vis:
        top_layout = "classic_only"
    elif plat_vis:
        top_layout = "plat_only"
    else:
        top_layout = "undetermined"

    top_section = TopOverviewSection(
        layout=top_layout,
        compact=compact_mode,
        classic=ModeTopSection(
            mode="classic",
            visible=classic_vis,
            expanded_reason=classic_exp,
            hidden_reason=classic_hid,
            compact=compact_mode,
            demon_count=c_count,
            total_denominator=classic_denom_total,
            completion_ratio=classic_ratio,
            hardest=classic_entries[0] if classic_entries else None,
            entries=classic_entries,
            unranked_demon_count=classic_unranked,
            manual_hardest_applied=classic_manual_applied,
        ),
        plat=ModeTopSection(
            mode="plat",
            visible=plat_vis,
            expanded_reason=plat_exp,
            hidden_reason=plat_hid,
            compact=compact_mode,
            demon_count=p_count,
            total_denominator=plat_denom_total,
            completion_ratio=plat_ratio,
            hardest=plat_entries[0] if plat_entries else None,
            entries=plat_entries,
            unranked_demon_count=plat_unranked,
            manual_hardest_applied=plat_manual_applied,
        ),
        classic_demons=c_count,
        plat_demons=p_count,
        display_mode=display_mode,
        manual_hardest_ignored_reason=manual_ignored_reason,
        excluded_manual_hardest=tuple(excluded_manual),
    )

    # Activity depends on the static classification types above.
    from .profile_activity import (
        compute_focus,
        compute_wins,
        coverage_evidence_gaps,
        evaluate_history_gate,
    )

    gate = evaluate_history_gate(
        source_kind=account.source_kind,
        activity_view=activity_view,
        activity_degraded_reason=activity_degraded_reason,
    )
    activity_gaps = coverage_evidence_gaps(activity_view) if gate.eligible else ()
    (
        demon_deltas,
        demon_unclassified_deltas,
        non_demon_deltas,
        ignored_non_strict_wins,
        wins_reason,
    ) = compute_wins(gate, activity_view, account, classified_levels, catalog)

    last_7_days = compute_focus(
        gate, activity_view, account, classified_levels, catalog
    )

    # Entry counts (Weekly, Daily, Gauntlet, Event).
    (
        weekly_entry,
        demon_gauntlet,
        demon_event,
        demon_daily,
        daily_entry,
        non_demon_gauntlet,
        non_demon_event,
    ) = _compute_entry_counts(account, classified_levels)

    # Demon Split section.
    c_demon_classified = sum(demon_counts["classic"].values())
    p_demon_classified = sum(demon_counts["plat"].values())
    c_demon_all = c_demon_classified + demon_unclassified["classic"]
    p_demon_all = p_demon_classified + demon_unclassified["plat"]

    if demon_deltas is not None and demon_unclassified_deltas is not None:
        c_demon_delta_all = (
            sum(demon_deltas["classic"].values()) + demon_unclassified_deltas["classic"]
        )
        p_demon_delta_all = (
            sum(demon_deltas["plat"].values()) + demon_unclassified_deltas["plat"]
        )
        total_demon_delta = c_demon_delta_all + p_demon_delta_all
        if total_demon_delta > 0:
            demon_delta_visible = True
            demon_delta_status = "partial_confirmed" if activity_gaps else "shown"
            demon_delta_reason = activity_gaps[0] if activity_gaps else None
        elif activity_gaps or ignored_non_strict_wins > 0:
            demon_delta_visible = False
            demon_delta_status = "insufficient_evidence"
            demon_delta_reason = (
                activity_gaps[0] if activity_gaps else "non_strict_wins_only"
            )
        else:
            demon_delta_visible = False
            demon_delta_status = "confirmed_zero"
            demon_delta_reason = "confirmed_zero"
    else:
        c_demon_delta_all = None
        p_demon_delta_all = None
        demon_delta_visible = False
        demon_delta_status = (
            "hidden_gate"
            if gate.status
            in ("warming_up_8d", "awaiting_first_baseline", "missing_timestamps", "clock_skew")
            else "unavailable"
        )
        demon_delta_reason = wins_reason or gate.reason

    demon_split = DemonSplitSection(
        visible=True,
        classic=DemonSplitRow(
            mode="classic",
            counts=demon_counts["classic"],
            unclassified=demon_unclassified["classic"],
            classified_total=c_demon_classified,
            all=c_demon_all,
            deltas=demon_deltas["classic"] if demon_deltas is not None else None,
            unclassified_delta=(
                demon_unclassified_deltas["classic"]
                if demon_unclassified_deltas is not None
                else None
            ),
            all_delta=c_demon_delta_all,
        ),
        plat=DemonSplitRow(
            mode="plat",
            counts=demon_counts["plat"],
            unclassified=demon_unclassified["plat"],
            classified_total=p_demon_classified,
            all=p_demon_all,
            deltas=demon_deltas["plat"] if demon_deltas is not None else None,
            unclassified_delta=(
                demon_unclassified_deltas["plat"]
                if demon_unclassified_deltas is not None
                else None
            ),
            all_delta=p_demon_delta_all,
        ),
        unknown_mode_demons=unknown_mode_demons,
        weekly=weekly_entry,
        daily=demon_daily,
        gauntlet=demon_gauntlet,
        event=demon_event,
        delta_status=demon_delta_status,
        delta_visible=demon_delta_visible,
        delta_reason=demon_delta_reason,
    )

    # Non-Demon Split section (hide when profile lacks star metadata rather than showing fake zeros).
    c_nondemon_all = sum(non_demon_counts["classic"].values())
    p_nondemon_all = sum(non_demon_counts["plat"].values())
    total_nondemon = c_nondemon_all + p_nondemon_all
    metadata_complete = not (unknown_completed or conflict_completed or unknown_mode_non_demons)
    missing_star_metadata = (
        total_nondemon == 0
        and completed_online_total > 0
        and completed_online_with_stars == 0
    )
    non_demon_visible = not missing_star_metadata
    non_demon_hidden_reason = "missing_level_metadata" if missing_star_metadata else None

    if non_demon_deltas is not None:
        c_nd_delta_all = sum(non_demon_deltas["classic"].values())
        p_nd_delta_all = sum(non_demon_deltas["plat"].values())
        total_nd_delta = c_nd_delta_all + p_nd_delta_all
        if total_nd_delta > NON_DEMON_DELTA_MIN_TOTAL:
            nd_delta_visible = True
            nd_delta_status = "partial_confirmed" if activity_gaps else "shown"
            nd_delta_reason = activity_gaps[0] if activity_gaps else None
        elif total_nd_delta > 0:
            nd_delta_visible = False
            nd_delta_status = "below_threshold"
            nd_delta_reason = "below_threshold"
        elif activity_gaps or ignored_non_strict_wins > 0:
            nd_delta_visible = False
            nd_delta_status = "insufficient_evidence"
            nd_delta_reason = (
                activity_gaps[0] if activity_gaps else "non_strict_wins_only"
            )
        else:
            nd_delta_visible = False
            nd_delta_status = "confirmed_zero"
            nd_delta_reason = "confirmed_zero"
    else:
        c_nd_delta_all = None
        p_nd_delta_all = None
        total_nd_delta = None
        nd_delta_visible = False
        nd_delta_status = (
            "hidden_gate"
            if gate.status
            in ("warming_up_8d", "awaiting_first_baseline", "missing_timestamps", "clock_skew")
            else "unavailable"
        )
        nd_delta_reason = wins_reason or gate.reason

    non_demon_split = NonDemonSplitSection(
        visible=non_demon_visible,
        hidden_reason=non_demon_hidden_reason,
        metadata_complete=metadata_complete,
        classic=NonDemonSplitRow(
            mode="classic",
            counts=non_demon_counts["classic"],
            all=c_nondemon_all,
            deltas=non_demon_deltas["classic"] if non_demon_deltas is not None else None,
            all_delta=c_nd_delta_all,
        ),
        plat=NonDemonSplitRow(
            mode="plat",
            counts=non_demon_counts["plat"],
            all=p_nondemon_all,
            deltas=non_demon_deltas["plat"] if non_demon_deltas is not None else None,
            all_delta=p_nd_delta_all,
        ),
        unknown_mode_non_demons=unknown_mode_non_demons,
        daily=daily_entry,
        gauntlet=non_demon_gauntlet,
        event=non_demon_event,
        delta_status=nd_delta_status,
        delta_visible=nd_delta_visible and non_demon_visible,
        delta_total=total_nd_delta,
        delta_threshold=NON_DEMON_DELTA_MIN_TOTAL,
        delta_reason=nd_delta_reason,
    )

    # GDDL Tier Split & Collection.
    # Relax single-clear veto: display confirmed floor counts when unclassified
    # share stays within the upper bound; block only when a mode's missing share
    # is too large to trust.
    gddl_tier_split = _build_gddl_tier_split(classic_demons)
    incomplete_modes: set[str] = set()
    for mode, mode_all in (("classic", len(classic_demons)), ("plat", len(plat_demons))):
        unclassified = mode_all - sum(collection_counts[mode].values())
        if (
            unclassified > 0
            and mode_all > 0
            and 100 * unclassified > COLLECTION_MAX_UNCLASSIFIED_PCT * mode_all
        ):
            incomplete_modes.add(mode)
    total_with_unknown_mode = len(classic_demons) + len(plat_demons) + collection_unknown
    if (
        collection_unknown > 0
        and total_with_unknown_mode > 0
        and 100 * collection_unknown > COLLECTION_MAX_UNCLASSIFIED_PCT * total_with_unknown_mode
    ):
        incomplete_modes.update(("classic", "plat"))
    collection = _build_collection(
        collection_counts, denominators, gddl_available=catalog.gddl_available,
        incomplete_modes=incomplete_modes,
    )

    # Single placement of the green "+7 Days" legend.
    if last_7_days.visible:
        legend_anchor: str | None = "last_7_days"
    elif demon_split.delta_visible:
        legend_anchor = "demon_split"
    elif non_demon_split.delta_visible:
        legend_anchor = "non_demon_split"
    else:
        legend_anchor = None

    degraded_reasons: list[str] = []
    if activity_degraded_reason:
        degraded_reasons.append(activity_degraded_reason)
    if missing_star_metadata:
        degraded_reasons.append("missing_level_metadata")
    if not catalog.gddl_available:
        degraded_reasons.append("gddl_catalog_unavailable")
    if denominators is None:
        degraded_reasons.append("missing_denominators")
    if gate.reason and gate.reason not in degraded_reasons:
        degraded_reasons.append(gate.reason)

    header = HeaderModel(
        username=account.username,
        source_kind=account.source_kind,
        profile_mode=account.profile_mode,
        stars=account.stats.get("stars"),
        moons=account.stats.get("moons"),
        demons=account.stats.get("demons"),
        stats=dict(account.stats),
        icons=dict(account.icons),
        account_id=account.account_id,
    )

    diagnostics = DiagnosticsSummary(
        official_completed_count=official_completed,
        unrated_completed_count=unrated_completed,
        unknown_level_count=unknown_completed,
        conflict_level_count=conflict_completed,
        unresolved_slots_count=len(account.unresolved_slots),
        ignored_non_strict_wins=ignored_non_strict_wins,
        catalog_gddl_available=catalog.gddl_available,
        catalog_gddl_fetched_at=catalog.gddl_fetched_at,
        activity_degraded_reason=activity_degraded_reason,
        degraded_reasons=tuple(degraded_reasons),
    )

    return ProfileViewModel(
        header=header,
        top=top_section,
        last_7_days=last_7_days,
        demon_split=demon_split,
        non_demon_split=non_demon_split,
        gddl_tier_split=gddl_tier_split,
        collection=collection,
        history_gate=gate,
        seven_day_legend_anchor=legend_anchor,
        diagnostics=diagnostics,
        has_exclusions=bool(account.excluded),
    )
