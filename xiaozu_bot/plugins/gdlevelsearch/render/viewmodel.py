"""Data models and pure view-model assembly for level card rendering.

Transforms a ``FetchedData`` bundle from all upstream sources into a
self-contained ``LevelRenderData`` ready for the Pillow renderer in ``draw.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..api.difficulty import face_index
from ..api.gdapi import OFFICIAL_LEVELS
from ..api.gddlapi import GDDLLevel, GDDLSearchEntry
from ..api.platapi import Platapi
from ..paths import RES_DIR
from .theme import (
    DEFAULT_TIER_COLOR,
    DEMON_DIFFICULTY,
    NLW_DESCRIPTION_MAX_CHARS,
    TIER_COLOR_MAP,
    TIER_NAMES,
)

if TYPE_CHECKING:
    from ..api.aredlapi import AREDLLevel
    from ..api.gdapi import GDLevel
    from ..api.nlwapi import Level as NLWLevel
    from ..api.platapi import PlatInfo


@dataclass(slots=True)
class LevelRenderData:
    level_line: str = ""
    creator_line: str = ""
    id_line: str = ""
    personal: int | None = None
    total_coins: int = 0
    coin_kind: str = "verified"  # "secret" | "verified" | "unverified"
    collected_coins: int | None = None
    rank_line: str = ""
    tier_prefix: str = ""
    tier_category_line: str = ""
    tier_color: str = DEFAULT_TIER_COLOR
    skillset_line: str = ""
    song_line1: str = ""
    song_line2: str = ""
    diff_icon_path: Path = field(
        default_factory=lambda: RES_DIR / "diffIcon/diffIcon_0.png"
    )
    # None means "no featured effect". A default of Path() would be ".", which
    # is truthy and makes Image.open(".") raise -- absence, not a file.
    featured_fx_path: Path | None = None
    line1: str = ""
    line2: str = ""
    tier_icon_path: Path = field(default_factory=lambda: RES_DIR / "tiers/tier_0.png")
    skill_icons: list[Path] = field(default_factory=list)
    detail_text: str = ""
    thumb_bytes: bytes | None = None
    derived_suffix: str = ""
    derived_difficulty: str = ""
    title_text: str = "GDDL"
    pusab_font_path: Path = field(default_factory=lambda: RES_DIR / "PUSAB.TTF")
    sans_font_path: Path = field(default_factory=lambda: RES_DIR / "ARIAL.TTF")
    left_bg_path: Path = field(default_factory=lambda: RES_DIR / "left_bg.png")
    right_bg_path: Path = field(default_factory=lambda: RES_DIR / "right_bg.png")


@dataclass(slots=True)
class FetchedData:
    level_id: int
    gdlevel: GDLevel | None = None
    gddl_info: GDDLLevel | GDDLSearchEntry | None = None
    thumb_bytes: bytes | None = None
    aredl_info: AREDLLevel | None = None
    # Solo / 2P entries behind aredl_info. aredl_dict collapses the two into the
    # better placement, so they are looked up separately to draw both ranks.
    aredl_solo_info: AREDLLevel | None = None
    aredl_two_player_info: AREDLLevel | None = None
    nlw_info: NLWLevel | None = None
    plat_info: PlatInfo | None = None
    list_rank: str | None = None
    ratedplus_rank: int | None = None
    nong_song: dict | None = None
    unrated_note: str | None = None


def _aredl_entry_is_ranked(aredl_info: AREDLLevel | None) -> bool:
    """Whether an AREDL entry is a live placement instead of a legacy row.

    Legacy rows stay in the snapshot so lookups keep working, but they sit at
    the tail of the chart with no meaningful rank and must yield to non-extreme
    demon-list placements.
    """
    return aredl_info is not None and getattr(aredl_info, "status", None) != "Legacy"


def _aredl_rank_text(
    primary: AREDLLevel | None,
    solo: AREDLLevel | None,
    two_player: AREDLLevel | None,
) -> str:
    """Format the AREDL line, listing both placements for a 2P level."""
    if primary is None:
        return ""
    if getattr(primary, "status", None) == "Legacy":
        return "AREDL #Legacy"
    if solo is not None and two_player is not None:
        return f"AREDL #{solo.position} / #{two_player.position} (2P)"
    if two_player is not None:
        return f"AREDL #{two_player.position} (2P)"
    ranked = solo or primary
    return f"AREDL #{ranked.position}"


def _truncate_nlw_description(
    text: str, limit: int = NLW_DESCRIPTION_MAX_CHARS
) -> str:
    """Cap an NLW blurb at ``limit`` characters including the ellipsis."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 3]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return cut.rstrip() + "..."


def _tier_label_text(tier: object) -> str:
    """Print a tier name, adding ' Tier' only for actual tier names."""
    text = str(tier or "").strip()
    if not text:
        return ""
    return f"{text} Tier" if text.casefold() in TIER_NAMES else text


def _resolve_basic_info(data: FetchedData) -> tuple[str, str, str]:
    gdlevel = data.gdlevel
    gddl_info = data.gddl_info
    gddl_meta = gddl_info.Meta if isinstance(gddl_info, GDDLLevel) else None
    nlw_info = data.nlw_info
    plat_info = data.plat_info
    aredl_info = data.aredl_info

    level_line = (
        getattr(gdlevel, "level_name", "")
        or getattr(gddl_meta, "Name", "")
        or getattr(nlw_info, "name", "")
        or getattr(plat_info, "name", "")
        or getattr(aredl_info, "name", "")
        or getattr(gddl_info, "Name", "")
        or ""
    )
    creator = (
        getattr(nlw_info, "creator", None)
        or getattr(plat_info, "creator", None)
        or getattr(gdlevel, "creator_name", None)
        or getattr(gddl_info, "PublisherName", None)
    )
    creator_line = f"By {creator}" if creator else ""

    length_text = ""
    if nlw_info and getattr(nlw_info, "length", None):
        length_text = f"({nlw_info.length})"
    elif (
        gddl_info
        and not gddl_info.is_pemon()
        and (seconds := getattr(gddl_meta, "seconds", None)) is not None
    ):
        length_text = f"({int(seconds // 60)}:{int(seconds) % 60:02d})"
    else:
        length = getattr(gdlevel, "length", None)
        if length is None and gddl_meta is not None:
            length = getattr(gddl_meta, "Length", None)
            if length is not None:
                length = int(length) - 1
        if length is not None and length != 5 and 0 <= length < 5:
            length_text = f"({['Tiny', 'Short', 'Medium', 'Long', 'XL'][length]})"

    # Non-GDDL official levels (e.g. The Secret Hollow, id 5004) print the
    # official label instead of the internal id.
    is_non_gddl_official = (
        data.level_id in OFFICIAL_LEVELS and data.level_id not in (1, 2, 3)
    )
    id_label = "官方关" if is_non_gddl_official else f"Level ID: {data.level_id}"
    id_line = " ".join(part for part in (id_label, length_text) if part)
    return level_line, creator_line, id_line


def _resolve_rank_line(data: FetchedData) -> str:
    plat_info = data.plat_info
    aredl_info = data.aredl_info
    rank_parts: list[str] = []
    if plat_info:
        if plat_info.tpl:
            rank_parts.append(f"{plat_info.tpl}(TPL)")
        if plat_info.pemonlist:
            rank_parts.append(f"{plat_info.pemonlist}(Pemonlist)")
        elif aredl_info:
            rank_parts.append(f"{aredl_info.position}(AREDL)")
    elif aredl_info is not None and _aredl_entry_is_ranked(aredl_info):
        aredl_rank = _aredl_rank_text(
            aredl_info, data.aredl_solo_info, data.aredl_two_player_info
        )
        if aredl_rank:
            rank_parts.append(aredl_rank)
        edel = getattr(aredl_info, "edel_enjoyment", None)
        if edel is not None and not getattr(aredl_info, "is_edel_pending", False):
            rank_parts.append(f"EDEL {edel:.1f}")
    elif data.list_rank:
        rank_parts.append(data.list_rank)
    elif aredl_info is not None:
        rank_parts.append("AREDL #Legacy")
    elif data.ratedplus_rank and data.ratedplus_rank <= 150:
        rank_parts.append(f"Rated+ #{data.ratedplus_rank}")
    return " | ".join(rank_parts) if rank_parts else ""


def _resolve_tier_info(data: FetchedData) -> tuple[str, str, str]:
    nlw_info = data.nlw_info
    aredl_info = data.aredl_info
    plat_info = data.plat_info
    tier_prefix = ""
    tier_category_line = ""
    tier_value = ""
    if nlw_info and getattr(nlw_info, "tier", None):
        tier_prefix = f"{nlw_info.source} "
        tier_category_line = _tier_label_text(nlw_info.tier)
        tier_value = str(nlw_info.tier)
    elif aredl_info and getattr(aredl_info, "nlw_tier", None):
        tier_prefix = "NLW "
        tier_category_line = _tier_label_text(aredl_info.nlw_tier)
        tier_value = str(aredl_info.nlw_tier)
    elif plat_info and plat_info.tier:
        tier_prefix = "Plat "
        tier_category_line = str(plat_info.tier)
        tier_value = str(plat_info.tier)
    tier_color = TIER_COLOR_MAP.get(tier_value, "#FFFFFF")
    return tier_prefix, tier_category_line, tier_color


def _resolve_derived_info(plat_info: PlatInfo | None) -> tuple[str, str]:
    if plat_info and plat_info.derived_levels:
        derived_levels = Platapi.getderivedlevels(plat_info)
        if derived_levels:
            derived_level = derived_levels[0]
            suffix = derived_level.name.removeprefix(plat_info.name).strip()
            difficulty = str(derived_level.tier or "")
            return suffix, difficulty
    return "", ""


def _resolve_song_lines(data: FetchedData) -> tuple[str, str]:
    gdlevel = data.gdlevel
    gddl_info = data.gddl_info
    gddl_meta = gddl_info.Meta if isinstance(gddl_info, GDDLLevel) else None
    nong_song = data.nong_song

    if nong_song:
        song_name = nong_song.get("name", "")
        song_artist = nong_song.get("artist", "")
        song_id: object = "NONG"
    else:
        # In-game song wins over GDDL; treat literal "Unknown" as missing so we
        # fall through to GDDL metadata.
        game_name = getattr(gdlevel, "song_name", "") if gdlevel is not None else ""
        if game_name and game_name != "Unknown":
            song_name = game_name
            song_artist = getattr(gdlevel, "song_author", "")
            song_id = getattr(gdlevel, "song_id", "")
        else:
            gddl_song = getattr(gddl_meta, "Song", None)
            song_name = getattr(gddl_song, "Name", "") or ""
            song_artist = getattr(gddl_song, "Author", "") or ""
            song_id = getattr(gddl_song, "ID", "")

    song_name = song_name or "Unknown"
    song_artist = song_artist or "Unknown"
    if song_id in (None, ""):
        song_id = "Unknown"
    return f"Song: {song_name}", f"Artist: {song_artist}  ID: {song_id}"


def _resolve_diff_and_fx(data: FetchedData) -> tuple[Path, Path | None]:
    gdlevel = data.gdlevel
    gddl_info = data.gddl_info
    gddl_meta = gddl_info.Meta if isinstance(gddl_info, GDDLLevel) else None

    diff_icon_path = RES_DIR / "diffIcon/diffIcon_0.png"
    try:
        if gdlevel is not None:
            diff_icon_path = RES_DIR / f"diffIcon/diffIcon_{face_index(gdlevel)}.png"
        elif gddl_meta is not None:
            demon_difficulty = DEMON_DIFFICULTY.get(
                getattr(gddl_meta, "Difficulty", ""), 0
            )
            diff_icon_path = RES_DIR / f"diffIcon/diffIcon_1{demon_difficulty}.png"
        elif isinstance(gddl_info, GDDLSearchEntry):
            demon_difficulty = DEMON_DIFFICULTY.get(
                getattr(gddl_info, "Difficulty", ""), 0
            )
            diff_icon_path = RES_DIR / f"diffIcon/diffIcon_1{demon_difficulty}.png"
    except (IndexError, TypeError, ValueError):
        pass

    rarity = (
        gdlevel.rarity
        if gdlevel is not None
        else gddl_meta.Rarity
        if gddl_meta is not None
        else 0
    )
    featured_fx = RES_DIR / f"diffIcon/featured_{rarity}.png" if rarity else None
    return diff_icon_path, featured_fx


def _resolve_card_info(
    data: FetchedData,
) -> tuple[str, str, str, Path, list[Path]]:
    gdlevel = data.gdlevel
    gddl_info = data.gddl_info
    gddl_meta = gddl_info.Meta if isinstance(gddl_info, GDDLLevel) else None
    plat_info = data.plat_info

    tier_icon_path = RES_DIR / "tiers/tier_0.png"
    is_plat = False
    if gdlevel is not None:
        try:
            is_plat = gdlevel.is_plat()
        except Exception:
            is_plat = False
    if is_plat or (gdlevel is None and gddl_meta is not None and gddl_meta.is_pemon()):
        tier_icon_path = RES_DIR / "moon.png"
    else:
        rating = getattr(gddl_info, "Rating", None)
        default_rating = getattr(gddl_info, "DefaultRating", None)
        if gddl_info and (rating or default_rating) is not None:
            rating_value = int(rating + 0.5) if rating else default_rating
            tier_icon_path = RES_DIR / f"tiers/tier_{rating_value}.png"

    skill_icons: list[Path] = []
    if isinstance(gddl_info, GDDLLevel):
        for tag in (getattr(gddl_info, "Tags", None) or [])[:3]:
            name = tag.get("Name") if isinstance(tag, dict) else None
            if name:
                fname = name.replace(" ", "_").replace("-", "_").lower()
                skill_icons.append(RES_DIR / f"skillsets/skillset_{fname}.png")

    if plat_info:
        title_text = "P.Diff"
        line1 = str(plat_info.tier or "")
        line2 = (
            f"Enjoyment: {plat_info.enjoyment}"
            if plat_info.enjoyment is not None
            else ""
        )
    elif gddl_info:
        title_text = "GDDL"
        rating = getattr(gddl_info, "Rating", None)
        enjoyment = getattr(gddl_info, "Enjoyment", None)
        is_two_player = getattr(gdlevel, "is_two_player", False) or getattr(
            gddl_meta, "IsTwoPlayer", False
        )
        if isinstance(gddl_info, GDDLLevel):
            # Guard with `is not None`: enjoyment 0 is a valid rating.
            two_player_rating = getattr(gddl_info, "TwoPlayerRating", None)
            two_player_enjoyment = getattr(gddl_info, "TwoPlayerEnjoyment", None)
            rating_suffix = (
                f"/{round(two_player_rating, 2)}(2p)"
                if is_two_player and two_player_rating is not None
                else f"({gddl_info.RatingCount})"
                if gddl_info.RatingCount
                else ""
            )
            enj_suffix = (
                f"/{round(two_player_enjoyment, 2)}(2p)"
                if is_two_player and two_player_enjoyment is not None
                else f"({gddl_info.EnjoymentCount})"
                if gddl_info.EnjoymentCount
                else ""
            )
        else:
            rating_suffix = ""
            enj_suffix = ""
        line1 = (
            f"Tier: {round(rating, 2) if rating is not None else 'N/A'}{rating_suffix}"
        )
        line2 = (
            f"Enj: {round(enjoyment, 2) if enjoyment is not None else 'N/A'}"
            f"{enj_suffix}"
        )
    else:
        title_text = "No info"
        line1 = "sorry :("
        line2 = ""

    return title_text, line1, line2, tier_icon_path, skill_icons


def _resolve_sidebar_text(data: FetchedData) -> str:
    gdlevel = data.gdlevel
    gddl_info = data.gddl_info
    gddl_meta = gddl_info.Meta if isinstance(gddl_info, GDDLLevel) else None
    plat_info = data.plat_info
    nlw_info = data.nlw_info
    aredl_info = data.aredl_info

    sections: list[str] = []
    description = (
        getattr(gdlevel, "description", "")
        or getattr(gddl_meta, "Description", "")
    )
    if description:
        sections.append(f"Description: {description}")
    if data.unrated_note:
        sections.append(f"Note: {data.unrated_note}")
    if plat_info and plat_info.tags:
        # Keep as a local list: plat_info is cached inside Platapi.
        chart_tags = [
            tag for tag in plat_info.tags if tag not in {"On TPL", "On Pemonlist"}
        ]
        if chart_tags:
            sections.append(f"Difficulty Chart Tags: {', '.join(chart_tags)}")
    if nlw_info and getattr(nlw_info, "description", None):
        sections.append(
            f"{nlw_info.source} Description: "
            f"{_truncate_nlw_description(nlw_info.description)}"
        )
    if aredl_info and getattr(aredl_info, "description", None):
        sections.append(f"AREDL Description: {aredl_info.description}")
    return "\n\n".join(sections)


def _build_render_data(data: FetchedData) -> LevelRenderData:
    level_line, creator_line, id_line = _resolve_basic_info(data)
    rank_line = _resolve_rank_line(data)
    tier_prefix, tier_category_line, tier_color = _resolve_tier_info(data)
    derived_suffix, derived_difficulty = _resolve_derived_info(data.plat_info)
    skillset = getattr(data.nlw_info, "skillset", None)
    skillset_line = f"Skillset: {skillset}" if skillset else ""
    song_line1, song_line2 = _resolve_song_lines(data)
    diff_icon_path, featured_fx = _resolve_diff_and_fx(data)
    title_text, line1, line2, tier_icon_path, skill_icons = _resolve_card_info(data)
    detail_text = _resolve_sidebar_text(data)

    total_coins = 0
    coin_kind = "verified"
    if data.level_id in (1, 2, 3):
        total_coins = 3
        coin_kind = "secret"
    elif data.gdlevel is not None:
        raw_coins = getattr(data.gdlevel, "coins", 0)
        if isinstance(raw_coins, int) and not isinstance(raw_coins, bool):
            total_coins = max(0, min(3, raw_coins))
        coin_kind = (
            "verified"
            if getattr(data.gdlevel, "verified_coins", False)
            else "unverified"
        )

    return LevelRenderData(
        level_line=level_line,
        creator_line=creator_line,
        id_line=id_line,
        total_coins=total_coins,
        coin_kind=coin_kind,
        rank_line=rank_line,
        tier_category_line=tier_category_line,
        skillset_line=skillset_line,
        song_line1=song_line1,
        song_line2=song_line2,
        diff_icon_path=diff_icon_path,
        featured_fx_path=featured_fx,
        line1=line1,
        line2=line2,
        tier_color=tier_color,
        tier_icon_path=tier_icon_path,
        skill_icons=skill_icons,
        detail_text=detail_text,
        thumb_bytes=data.thumb_bytes,
        derived_suffix=derived_suffix,
        derived_difficulty=derived_difficulty,
        tier_prefix=tier_prefix,
        title_text=title_text,
    )
