"""One template for the four Sheets leaderboards (nlw / ids / lw / hds).

The four jobs started life as copies of the same file: read a fixed set of
columns, walk the rows, let section headers set the tier of the rows below, and
normalise a few names. Everything that actually differs is declarative --
column letters, which rows open or close a section, two rename maps, couple of
literal fixes -- so it lives in a :class:`SheetSpec` and the loop exists once.

Two things are deliberately *not* shared: the worksheet names and the output
file name stay in each job, because that is what a reader greps for.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from nonebot import logger

from .googlesheetapi import SheetAPI, column_to_index, index_to_column

VALUES = "values"
NOTE = "note"
HYPERLINK = "hyperlink"


@dataclass(frozen=True)
class Column:
    """One worksheet column: its letter and which reader it needs."""

    letter: str
    kind: str = VALUES


@dataclass(frozen=True)
class Layout:
    """Column layout of a single worksheet."""

    columns: Mapping[str, Column]
    # Logical names this worksheet has no column for (the platformer sheets use
    # D for checkpoints instead of lengths, and lw's pending sheet has no video
    # column). They are still filled with [None] * len(levels) so every row has
    # the same shape; downstream JSON depends on that.
    empty: tuple[str, ...] = ()


@dataclass(frozen=True)
class HeaderRule:
    """How a row announces a new tier section."""

    prefix: str = ""
    suffix: str = ""
    # Rows that *are* the tier name, e.g. lw's "Low End" range headers. Checked
    # before prefix/suffix so a table can mix both styles.
    bare: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SheetSpec:
    """Everything that differs between the four leaderboards."""

    sheet_id: str
    label: str
    layouts: Mapping[str, Layout]
    # (worksheet name, layout name, output bucket) in fetch order. Repeated
    # buckets are concatenated, which is how nlw's two pending sheets merge.
    sheets: tuple[tuple[str, str, str], ...]
    header: HeaderRule = HeaderRule()
    # Tiers whose rows are dropped without ending the table.
    skip_tiers: frozenset[str] = frozenset()
    # Tiers that end the table once they appear (a "not enough levels" footer
    # is written into the tier slot).
    break_tiers: frozenset[str] = frozenset()
    # Stored tier name -> tier actually emitted. Applied per row and sticks, so
    # a whole rerated section keeps the rewritten label until the next header.
    tier_remap: Mapping[str, str] = field(default_factory=dict)
    # Row text -> tier it opens, for markers *inside* a section (hds writes
    # "Demoted" / "Promoted" rows in its Graveyard section).
    section_markers: Mapping[str, str] = field(default_factory=dict)
    # Rows to drop outright (nlw's "1 week = 12-14-2026" labels).
    skip_patterns: tuple[re.Pattern[str], ...] = ()
    skip_names: frozenset[str] = frozenset()
    # Name prefixes that end the table ("Can't find an extreme you like?").
    break_name_prefixes: tuple[str, ...] = ()
    name_map: Mapping[str, str] = field(default_factory=dict)
    creator_map: Mapping[str, str] = field(default_factory=dict)
    # Prefixes stripped from a level name (nlw's monthlies tag).
    strip_name_prefixes: tuple[str, ...] = ()
    with_enjoyment: bool = False
    with_checkpoints: bool = False
    # Literal cell -> replacement, applied before trimming (hds: "∞" -> "INF",
    # a run of "<" -> "NERVE CONTROL").
    checkpoint_fixes: Mapping[str, str] = field(default_factory=dict)
    skillset_fixes: Mapping[str, str] = field(default_factory=dict)


def _cell(column: list, index: int) -> Any:
    return column[index] if index < len(column) else ""


def _layout_span(layout: Layout) -> tuple[str, str]:
    indices = [column_to_index(col.letter) for col in layout.columns.values()]
    return index_to_column(min(indices)), index_to_column(max(indices))


def _merge_span(
    first: tuple[str, str], second: tuple[str, str]
) -> tuple[str, str]:
    lo = min(column_to_index(first[0]), column_to_index(second[0]))
    hi = max(column_to_index(first[1]), column_to_index(second[1]))
    return index_to_column(lo), index_to_column(hi)


def _columns_from_grid(grid: Mapping[str, Any], layout: Layout) -> dict[str, Any]:
    col_spec = {
        name: (column.letter, column.kind)
        for name, column in layout.columns.items()
    }
    columns = SheetAPI.extract_grid_columns(grid, col_spec)
    size = len(columns.get("levels") or [])
    for name in layout.empty:
        columns[name] = [None] * size
    return columns


def fetch_cells(
    service: Any, spec: SheetSpec, layout_name: str, sheet_name: str
) -> dict[str, Any]:
    """Read every column and hidden-row metadata for one worksheet in 1 call."""
    layout = spec.layouts[layout_name]
    grids = SheetAPI.get_sheets_grid(
        service,
        spec.sheet_id,
        {sheet_name: _layout_span(layout)},
        include_hyperlinks=any(
            col.kind == HYPERLINK for col in layout.columns.values()
        ),
        include_notes=any(col.kind == NOTE for col in layout.columns.values()),
    )
    return _columns_from_grid(grids[sheet_name], layout)


def _header_tier(text: str, rule: HeaderRule) -> str | None:
    if text in rule.bare:
        return text
    if rule.prefix and text.startswith(rule.prefix):
        rest = text[len(rule.prefix) :]
        if rule.suffix and rest.endswith(rule.suffix):
            rest = rest[: -len(rule.suffix)]
        return rest.strip()
    return None


def build_level_list(columns: Mapping[str, Any], spec: SheetSpec) -> list[dict[str, Any]]:
    """Walk the cells and emit one record per level row.

    Empty name cells are spacers, not the end of the table: breaking there used
    to hide every level below the first gap, and publish()'s 50% floor cannot
    notice a table that lost 40% of its rows. Only the configured sentinels end
    the table. Rows listed in ``hidden_rows`` are skipped before header or
    sentinel parsing so staff-hidden rows never leak phantom entries or alter
    section state.
    """
    levels = columns.get("levels") or []
    creators = columns.get("creators") or []
    lengths = columns.get("lengths") or []
    checkpoints = columns.get("checkpoints") or []
    skillsets = columns.get("skillsets") or []
    enjoyments = columns.get("enjoyments") or []
    descriptions = columns.get("descriptions") or []
    videos = columns.get("videos") or []
    hidden_rows = frozenset(columns.get("hidden_rows") or ())

    level_objs: list[dict[str, Any]] = []
    last_tier: str | None = None

    for index in range(len(levels)):
        if index in hidden_rows:
            continue
        raw = _cell(levels, index)
        text = str(raw).strip() if raw is not None else ""
        if not text:
            continue

        if any(pattern.match(text) for pattern in spec.skip_patterns):
            continue

        header = _header_tier(text, spec.header)
        if header is not None:
            last_tier = header
            continue

        marker = spec.section_markers.get(text)
        if marker is not None:
            last_tier = marker
            continue

        if not last_tier or last_tier in spec.skip_tiers:
            continue
        if last_tier in spec.break_tiers:
            break
        last_tier = spec.tier_remap.get(last_tier, last_tier)

        name = spec.name_map.get(text, text).strip()
        if name in spec.skip_names:
            continue
        if name.startswith(spec.break_name_prefixes):
            break
        for prefix in spec.strip_name_prefixes:
            if name.startswith(prefix):
                name = name.removeprefix(prefix)

        creator_raw = _cell(creators, index)
        creator = spec.creator_map.get(creator_raw, creator_raw)

        checkpoint: str | None = None
        if spec.with_checkpoints:
            raw_checkpoint = _cell(checkpoints, index)
            if raw_checkpoint:
                fixed = spec.checkpoint_fixes.get(raw_checkpoint, raw_checkpoint)
                checkpoint = fixed.strip() or None

        enjoyment_value: float | None = None
        if spec.with_enjoyment:
            raw_enjoyment = _cell(enjoyments, index)
            if raw_enjoyment:
                with contextlib.suppress(ValueError):
                    enjoyment_value = float(raw_enjoyment)

        raw_skillset = _cell(skillsets, index)
        skillset = spec.skillset_fixes.get(raw_skillset, raw_skillset)

        entry: dict[str, Any] = {
            "sheetIndex": index,
            "tier": last_tier,
            "name": name,
            "creator": creator,
            "length": _cell(lengths, index),
            "skillset": skillset.strip(),
            "description": _cell(descriptions, index).strip(),
            "video": videos[index] if index < len(videos) else None,
        }
        if spec.with_enjoyment:
            entry["enjoyment"] = enjoyment_value
        if spec.with_checkpoints:
            entry["checkpoints"] = checkpoint
        level_objs.append(entry)

    return level_objs


def fetch_all_levels(spec: SheetSpec) -> dict[str, list[dict[str, Any]]]:
    """Fetch every worksheet of a spec in one Sheets API call and group by bucket."""
    service = SheetAPI.get_service()
    logger.info(f"[{spec.label}] Fetching {spec.label} levels...")
    sheet_ranges: dict[str, tuple[str, str]] = {}
    include_hyperlinks = False
    include_notes = False
    for sheet_name, layout_name, _bucket in spec.sheets:
        layout = spec.layouts[layout_name]
        span = _layout_span(layout)
        sheet_ranges[sheet_name] = (
            _merge_span(sheet_ranges[sheet_name], span)
            if sheet_name in sheet_ranges
            else span
        )
        if any(col.kind == HYPERLINK for col in layout.columns.values()):
            include_hyperlinks = True
        if any(col.kind == NOTE for col in layout.columns.values()):
            include_notes = True

    grids = SheetAPI.get_sheets_grid(
        service,
        spec.sheet_id,
        sheet_ranges,
        include_hyperlinks=include_hyperlinks,
        include_notes=include_notes,
    )
    buckets: dict[str, list[dict[str, Any]]] = {}
    for sheet_name, layout_name, bucket in spec.sheets:
        columns = _columns_from_grid(grids[sheet_name], spec.layouts[layout_name])
        rows = build_level_list(columns, spec)
        buckets.setdefault(bucket, []).extend(rows)
    return buckets
