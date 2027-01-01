"""Offline view models for two-in-one *gdprogress (single-level & 7-day digest).

Pure computation with no Pillow, NoneBot, or network I/O. Reuses profile_model
classification, unified Plat ranking, and profile_activity A1-A5 rules.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from ...gdlevelsearch.api import official_levels
from . import profile_activity, profile_model

_BEIJING_TZ = timezone(timedelta(hours=8))
_LENGTH_LABELS: dict[int, str] = {
    0: "Tiny",
    1: "Short",
    2: "Medium",
    3: "Long",
    4: "XL",
    5: "Plat",
}
_ORIGIN_LABELS: dict[str, str] = {
    "normal": "Normal",
    "daily": "Daily",
    "weekly": "Weekly",
    "gauntlet": "Gauntlet",
    "event": "Event",
}
_ORIGIN_ORDER: dict[str, int] = {
    "normal": 0,
    "daily": 1,
    "weekly": 2,
    "gauntlet": 3,
    "event": 4,
}
_MACRO_SPECS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("Stars", ("stars",), "star"),
    ("Moons", ("moons",), "moon"),
    ("Demons", ("demons",), "demon"),
    ("Diamonds", ("diamonds",), "diamond.png"),
    ("Secret Coins", ("secretCoins", "secret_coins"), "secret_coin.png"),
    ("User Coins", ("userCoins", "user_coins"), "user_coin.png"),
)
MAX_RECENT_CLEARS = 6
MAX_WEEKLY_FOCUS_CARDS = 4


@dataclass(frozen=True)
class ProgressionStep:
    index: int  # 1-based milestone index
    percent: int  # cumulative PB percentage (1..100)
    delta: int  # Zero denotes an unknown prior PB.
    is_recent: bool = False
    achieved_date: str | None = None  # MM-DD in UTC+8 from live pb_events when known


@dataclass(frozen=True)
class LevelSourceSummary:
    origin: str  # "normal" | "daily" | "weekly" | "gauntlet" | "event"
    label: str
    detail: str
    completed: bool


@dataclass(frozen=True)
class SingleLevelProgressModel:
    username: str
    source_kind: str  # "service" | "local"
    profile_mode: str  # "merged" | "single" | "local"
    icons: Mapping[str, Any]
    namespace: str
    level_id: int
    original_key: str
    display_name: str
    author: str | None
    mode: str  # "classic" | "plat" | "unknown"
    length_label: str | None
    demon_difficulty: str | None
    stars: int | None
    is_unrated: bool
    primary_badge: str | None
    secondary_badge: str | None
    completed: bool
    excluded: bool
    normal_pb: int | None
    show_pb_bar: bool
    status_label: str  # "Cleared" | "In Progress" | "Excluded" | "Played"
    total_attempts: int | None
    attempts_is_lower_bound: bool
    seven_day_attempts: int | None
    seven_day_lower_bound: bool
    seven_day_pb_before: int | None
    seven_day_pb_best: int | None
    seven_day_pb_raised: bool
    milestones: tuple[ProgressionStep, ...]
    show_progression: bool
    active_sources: tuple[LevelSourceSummary, ...]
    show_sources: bool
    face_index: int | None = None
    completed_date_label: str | None = None
    collected_coins: int | None = None
    total_coins: int = 0
    coin_kind: str = "verified"  # "secret" | "verified" | "unverified"
    progression_source: str = "k88"  # "k88" | "events" | "k88+events"
    is_full_fluke: bool = False


@dataclass(frozen=True)
class MacroGainItem:
    label: str
    value: int
    icon_kind: str
    is_lower_bound: bool = False


@dataclass(frozen=True)
class RecentClearItem:
    namespace: str
    level_id: int
    display_name: str
    mode: str  # "classic" | "plat" | "unknown"
    demon_difficulty: str | None
    stars: int | None
    rank_badge: str | None
    observed_date: str | None  # MM-DD in UTC+8 if known
    face_index: int | None = None


@dataclass(frozen=True)
class WeeklyProgressModel:
    username: str
    source_kind: str
    profile_mode: str
    icons: Mapping[str, Any]
    gate: profile_model.HistoryGateStatus
    window_label: str | None  # e.g. "12-22 ~ 12-29 · 7 Days"
    coverage_gaps: tuple[str, ...]
    wins_status: str  # "shown" | "partial_confirmed" | "confirmed_zero" | "insufficient_evidence" | "hidden_gate" | "unavailable"
    macro_gains: tuple[MacroGainItem, ...]
    recent_clears: tuple[RecentClearItem, ...]
    total_clears: int
    focus: profile_model.Last7DaysSection
    has_content: bool


def _format_beijing_mmdd(raw_iso: Any) -> str | None:
    ms = profile_activity.parse_utc_ms(raw_iso)
    if ms is None:
        return None
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(_BEIJING_TZ)
    return dt.strftime("%m-%d")


def _format_beijing_ymd(raw_iso: Any) -> str | None:
    ms = profile_activity.parse_utc_ms(raw_iso)
    if ms is None:
        return None
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(_BEIJING_TZ)
    return dt.strftime("%Y-%m-%d")


def _format_completion_date(item: Mapping[str, Any] | None) -> str | None:
    """Format strictly observed completion date/bounds from /v1/bot/progress (no estimates)."""
    if not isinstance(item, Mapping):
        return None
    exact = _format_beijing_ymd(item.get("completedAt"))
    if exact is not None:
        return exact
    lo = _format_beijing_ymd(item.get("lowerAt"))
    hi = _format_beijing_ymd(item.get("upperAt"))
    if lo is None or hi is None:
        return None
    if lo == hi:
        return lo
    if lo[:4] == hi[:4]:
        return f"{lo[5:]} ~ {hi[5:]}"
    return f"{lo} ~ {hi}"


def _build_event_milestones(
    events: Sequence[Mapping[str, Any]] | None,
    *,
    mode: str,
    effective_pb: int | None,
    is_restricted: bool,
    seven_day_pb_before: int | None,
) -> tuple[ProgressionStep, ...]:
    """Reconstruct monotonic PB progression steps from real /v1/bot/progress events."""
    if not events:
        return ()
    if is_restricted and effective_pb is None:
        return ()
    cap = effective_pb if (is_restricted and effective_pb is not None) else 100
    steps: list[ProgressionStep] = []
    running = 0
    for row in events:
        if not isinstance(row, Mapping):
            continue
        after = profile_model._extract_int_field(row.get("after"), minimum=1, maximum=100)
        if after is None or after > cap or after <= running:
            continue
        before = profile_model._extract_int_field(row.get("before"), maximum=99)
        if before is not None and before >= after:
            continue
        # A partial event history can start at an existing PB or skip records.
        if before is not None and before > running:
            steps.append(
                ProgressionStep(
                    index=len(steps) + 1,
                    percent=before,
                    delta=0,
                    is_recent=seven_day_pb_before is not None and before > seven_day_pb_before,
                )
            )
            running = before
        # Only an explicit zero proves a first-event 0-to-100 clear.
        delta = after - running if running or before == 0 else 0
        running = after
        is_recent = seven_day_pb_before is not None and running > seven_day_pb_before
        steps.append(
            ProgressionStep(
                index=len(steps) + 1,
                percent=running,
                delta=delta,
                is_recent=is_recent,
                achieved_date=_format_beijing_mmdd(row.get("achievedAt")),
            )
        )
        if running >= cap:
            break
    if mode == "plat" and not any(1 <= s.percent <= 99 for s in steps):
        return ()
    return tuple(steps)


def _attach_event_dates(
    steps: tuple[ProgressionStep, ...],
    events: Sequence[Mapping[str, Any]] | None,
    *,
    cap: int,
) -> tuple[tuple[ProgressionStep, ...], bool]:
    """Attach observed achievedAt MM-DD dates from pb_events onto matching k88 steps."""
    if not steps or not events:
        return steps, False
    date_by_pct: dict[int, str] = {}
    for row in events:
        if not isinstance(row, Mapping):
            continue
        after = profile_model._extract_int_field(row.get("after"), minimum=1, maximum=cap)
        if after is None or after in date_by_pct:
            continue
        mmdd = _format_beijing_mmdd(row.get("achievedAt"))
        if mmdd is not None:
            date_by_pct[after] = mmdd
    if not date_by_pct:
        return steps, False
    matched = False
    enriched: list[ProgressionStep] = []
    for step in steps:
        dt = date_by_pct.get(step.percent)
        if dt is not None:
            matched = True
            enriched.append(replace(step, achieved_date=dt))
        else:
            enriched.append(step)
    return tuple(enriched), matched


def _level_badges(
    *,
    namespace: str,
    level_id: int,
    classified: profile_model.ClassifiedLevel,
    catalog: profile_model.CatalogSnapshot,
    stars: int | None = None,
) -> tuple[str | None, str | None]:
    """Return (primary_badge, secondary_badge) using real sources only."""
    if namespace == "official":
        gddl_id = profile_model._OFFICIAL_TO_GDDL_ID.get(level_id)
        row = catalog.gddl.get(gddl_id) if gddl_id is not None else None
        if row and row.rating is not None:
            return f"GDDL T{row.rating:.2f}", "Official"
        return "Official", None

    if correction := catalog.corrections.get(level_id):
        unit = "Star" if correction.stars == 1 else "Stars"
        return f"{correction.stars} {unit}", None

    if classified.is_unrated:
        if classified.mode == "plat":
            _, plat = catalog.plat_rank(level_id)
            if plat is not None and plat.tpl is not None:
                return f"TPL #{plat.tpl}", "Unrated"
            if plat is not None and plat.tier:
                return plat.tier, "Unrated"
        return "Unrated", None

    variant = catalog.variant(level_id, classified.mode)
    prefix = f"{variant} · " if variant else ""

    if classified.mode == "classic":
        aredl = catalog.classic_rank(level_id)
        aredl_pos = aredl.position if aredl and aredl.status == "MainList" else None
        tier = classified.gddl_rating
        if aredl_pos is not None:
            primary = f"{prefix}AREDL #{aredl_pos}"
            secondary = f"GDDL T{tier:.2f}" if tier is not None else None
            return primary, secondary
        if tier is not None:
            return f"{prefix}GDDL T{tier:.2f}", None
        if classified.demon_difficulty:
            return f"{prefix}{classified.demon_difficulty} Demon", None
        if stars is not None and stars > 0:
            unit = "Star" if stars == 1 else "Stars"
            return f"{stars} {unit}", None
        return (variant or None), None

    if classified.mode == "plat":
        arepl, plat = catalog.plat_rank(level_id)
        arepl_pos = arepl.position if arepl and arepl.status == "MainList" else None
        if arepl_pos is not None:
            secondary = plat.tier if plat and plat.tier else None
            return f"{prefix}AREPL #{arepl_pos}", secondary
        if plat is not None and plat.pemonlist is not None:
            secondary = plat.tier or None
            return f"{prefix}Pemon #{plat.pemonlist}", secondary
        if plat is not None and plat.tier:
            return f"{prefix}{plat.tier}", None
        if variant == "2P":
            return "2P", None
        if classified.demon_difficulty:
            return f"{classified.demon_difficulty} Demon", None
        if stars is not None and stars > 0:
            return f"{stars} Moons", None
        return None, None

    if classified.demon_difficulty:
        return f"{classified.demon_difficulty} Demon", None
    return None, None


def _build_milestones(
    deltas: tuple[int, ...] | None,
    *,
    mode: str,
    effective_pb: int | None,
    is_restricted: bool,
    seven_day_pb_before: int | None,
) -> tuple[ProgressionStep, ...]:
    """Reconstruct cumulative k88 New Best steps without leaking excluded/lowered PB."""
    if not deltas:
        return ()
    if is_restricted and effective_pb is None:
        return ()

    cap = effective_pb if (is_restricted and effective_pb is not None) else 100
    steps: list[ProgressionStep] = []
    running = 0
    for raw_delta in deltas:
        if raw_delta <= 0:
            continue
        next_pct = min(100, running + raw_delta)
        if next_pct > cap:
            break
        actual_delta = next_pct - running
        if actual_delta <= 0:
            continue
        running = next_pct
        is_recent = (
            seven_day_pb_before is not None and running > seven_day_pb_before
        )
        steps.append(
            ProgressionStep(
                index=len(steps) + 1,
                percent=running,
                delta=actual_delta,
                is_recent=is_recent,
            )
        )
        if running >= cap:
            break

    if mode == "plat" and not any(1 <= s.percent <= 99 for s in steps):
        return ()
    return tuple(steps)


def _extract_single_level_7d(
    *,
    level: profile_model.NormalizedLevel,
    account: profile_model.NormalizedAccountInput,
    activity_view: Mapping[str, Any] | None,
    effective_pb: int | None,
) -> tuple[int | None, bool, int | None, int | None, bool]:
    """Extract 7-day attempts and PB breakthrough for one level when eligible."""
    if activity_view is None:
        return None, False, None, None, False
    gate = profile_activity.evaluate_history_gate(
        source_kind=account.source_kind,
        activity_view=activity_view,
    )
    if not gate.eligible:
        return None, False, None, None, False
    raw_items = activity_view.get("activity")
    if not isinstance(raw_items, list):
        return None, False, None, None, False

    matching = [
        item
        for item in raw_items
        if isinstance(item, Mapping)
        and item.get("namespace") == level.namespace
        and profile_model._positive_int(item.get("id")) == level.level_id
    ]
    if not matching:
        return None, False, None, None, False

    attempt_rows = [
        row
        for row in matching
        if isinstance(row.get("attempts"), list) and len(row.get("attempts") or ()) > 0
    ]
    att_7d: int | None = None
    att_lower = False
    if attempt_rows:
        multi = len(attempt_rows) > 1
        reliable: list[tuple[int, tuple[str, ...], Mapping[str, Any]]] = []
        for row in attempt_rows:
            delta, flags, _ = profile_activity._extract_reliable_attempt_delta(row)
            if delta is not None:
                reliable.append((delta, flags, row))
        if reliable:
            reliable.sort(
                key=lambda item: (
                    -item[0],
                    0 if item[2].get("source") == "normal" else 1,
                    str(item[2].get("source") or ""),
                )
            )
            att_7d, chosen_flags, _ = reliable[0]
            att_lower = multi or bool(
                set(chosen_flags) & profile_activity._ALLOWED_LOWER_BOUND_FLAGS
            )

    normal_row = next((r for r in matching if r.get("source") == "normal"), None)
    pb_before: int | None = None
    pb_best: int | None = None
    pb_raised = False
    if normal_row is not None and isinstance(normal_row.get("normal"), Mapping):
        raw_before = profile_model._extract_int_field(
            normal_row["normal"].get("before"), minimum=0, maximum=100
        )
        raw_best = profile_model._extract_int_field(
            normal_row["normal"].get("best"), minimum=0, maximum=100
        )
        raw_raised = normal_row["normal"].get("raised") is True
        # Respect A1 effective PB: suppress breakthrough when excluded or lowered.
        if (
            raw_raised
            and raw_best is not None
            and effective_pb is not None
            and raw_best == effective_pb
            and (raw_before is None or raw_before < raw_best)
        ):
            pb_before = raw_before
            pb_best = raw_best
            pb_raised = True

    return att_7d, att_lower, pb_before, pb_best, pb_raised


def _summarize_sources(
    level: profile_model.NormalizedLevel,
    *,
    mode: str,
) -> tuple[tuple[LevelSourceSummary, ...], bool]:
    """Build active source summaries; auto-fold when only Normal exists."""
    grouped: dict[str, list[profile_model.NormalizedSource]] = {}
    for src in level.sources.values():
        grouped.setdefault(src.origin, []).append(src)

    summaries: list[LevelSourceSummary] = []
    for origin in sorted(grouped, key=lambda o: _ORIGIN_ORDER.get(o, 99)):
        rows = grouped[origin]
        label = _ORIGIN_LABELS.get(origin, origin.title())
        any_completed = any(r.completed for r in rows) and not level.excluded
        # Pick highest non-null attempts within the same origin without summing across origins.
        attempts_vals = [r.attempts for r in rows if r.attempts is not None and r.attempts > 0]
        att = max(attempts_vals) if attempts_vals else None

        if origin == "normal":
            pct = level.normal_percent
        else:
            pct_vals = [r.normal_percent for r in rows if r.normal_percent is not None]
            pct = max(pct_vals) if pct_vals else None
            if level.excluded and pct == 100:
                pct = None

        parts: list[str] = []
        if any_completed:
            parts.append("Cleared")
        elif pct is not None and (mode != "plat" or 1 <= pct <= 99):
            parts.append(f"{pct}%")
        if att is not None:
            parts.append(f"{att:,} Att")
        detail = " · ".join(parts) if parts else "Recorded"
        summaries.append(
            LevelSourceSummary(
                origin=origin,
                label=label,
                detail=detail,
                completed=any_completed,
            )
        )

    show_sources = len(summaries) > 1 or (
        len(summaries) == 1 and summaries[0].origin != "normal"
    )
    return tuple(summaries), show_sources


def build_single_level_progress(
    account: profile_model.NormalizedAccountInput,
    level: profile_model.NormalizedLevel,
    catalog: profile_model.CatalogSnapshot,
    *,
    author: str | None = None,
    activity_view: Mapping[str, Any] | None = None,
    completion_item: Mapping[str, Any] | None = None,
    pb_events: Sequence[Mapping[str, Any]] | None = None,
    total_coins: int | None = None,
    coin_kind: str | None = None,
    icons_override: Mapping[str, Any] | None = None,
) -> SingleLevelProgressModel:
    """Build the single-level *gdprogress view model (no Practice PB)."""
    if account.solo_levels and catalog.solo_levels != account.solo_levels:
        catalog = profile_model.replace(catalog, solo_levels=account.solo_levels)

    classified = profile_model.classify_record(level, catalog)
    name = level.level_name or catalog.lookup_name(level.namespace, level.level_id)
    display_name = name or (
        f"Official #{level.level_id}"
        if level.namespace == "official"
        else f"Level #{level.level_id}"
    )

    official_meta = (
        official_levels.get_official_meta(level.level_id)
        if level.namespace == "official"
        else None
    )
    correction = catalog.corrections.get(level.level_id) if level.namespace == "online" else None
    if official_meta is not None:
        resolved_stars: int | None = official_meta.stars
    elif correction:
        resolved_stars = correction.stars
    elif classified.category == "demon":
        resolved_stars = 10
    else:
        resolved_stars = level.stars
    resolved_demon_diff = None if correction else classified.demon_difficulty
    resolved_face = official_levels.resolve_level_face_index(
        namespace=level.namespace,
        level_id=level.level_id,
        demon_difficulty=resolved_demon_diff,
        stars=resolved_stars,
        explicit_face=correction.face if correction else None,
        is_unrated=classified.is_unrated,
    )
    primary_badge, secondary_badge = _level_badges(
        namespace=level.namespace,
        level_id=level.level_id,
        classified=classified,
        catalog=catalog,
        stars=resolved_stars,
    )

    effective_pb = level.normal_percent
    if effective_pb is None and not level.excluded and level.sources.get("normal") is None:
        other_pcts = [
            src.normal_percent
            for src in level.sources.values()
            if src.normal_percent is not None
        ]
        if other_pcts:
            effective_pb = max(other_pcts)
    if level.completed and effective_pb is None and classified.mode == "classic":
        effective_pb = 100

    # A5: Plat shows PB bar only for non-0, non-100 progress (e.g. autoscrollers).
    if classified.mode == "plat":
        show_pb_bar = effective_pb is not None and 1 <= effective_pb <= 99
    else:
        show_pb_bar = effective_pb is not None

    if level.completed:
        status_label = "Cleared"
    elif level.excluded:
        status_label = "Excluded"
    elif show_pb_bar:
        status_label = "In Progress"
    else:
        status_label = "Played"

    # Attempts: take normal source when sole source, or max single-source lower bound
    # when multiple sources have attempts (never blindly sum across sources).
    source_attempts = [
        src.attempts
        for src in level.sources.values()
        if src.attempts is not None and src.attempts > 0
    ]
    if not source_attempts:
        total_attempts = None
        attempts_is_lower_bound = False
    elif len(source_attempts) == 1:
        total_attempts = source_attempts[0]
        attempts_is_lower_bound = False
    else:
        total_attempts = max(source_attempts)
        attempts_is_lower_bound = True

    att_7d, att_7d_lower, pb_before, pb_best, pb_raised = _extract_single_level_7d(
        level=level,
        account=account,
        activity_view=activity_view,
        effective_pb=effective_pb,
    )
    if classified.mode == "plat" and not show_pb_bar:
        pb_before, pb_best, pb_raised = None, None, False

    # k88 New Best progression from normal source (fallback to sole source if any).
    normal_src = level.sources.get("normal")
    raw_deltas = normal_src.progress_deltas if normal_src is not None else None
    if raw_deltas is None and len(level.sources) == 1:
        only_src = next(iter(level.sources.values()))
        raw_deltas = only_src.progress_deltas

    is_restricted = level.excluded or level.original_key in account.normal_corrections
    milestones = _build_milestones(
        raw_deltas,
        mode=classified.mode,
        effective_pb=effective_pb,
        is_restricted=is_restricted,
        seven_day_pb_before=pb_before if pb_raised else None,
    )
    progression_source = "k88"
    if pb_events and not (is_restricted and effective_pb is None):
        cap = effective_pb if (is_restricted and effective_pb is not None) else 100
        if not milestones:
            event_steps = _build_event_milestones(
                pb_events,
                mode=classified.mode,
                effective_pb=effective_pb,
                is_restricted=is_restricted,
                seven_day_pb_before=pb_before if pb_raised else None,
            )
            if event_steps:
                milestones = event_steps
                progression_source = "events"
        else:
            milestones, matched_dates = _attach_event_dates(
                milestones, pb_events, cap=cap
            )
            if matched_dates:
                progression_source = "k88+events"

    is_full_fluke = bool(
        classified.mode == "classic"
        and level.completed
        and not is_restricted
        and len(milestones) == 1
        and milestones[0].percent == 100
        and milestones[0].delta == 100
    )
    show_progression = len(milestones) >= 2 or (
        len(milestones) == 1 and milestones[0].percent < 100
    )

    completed_date_label = (
        _format_completion_date(completion_item)
        if level.completed and not level.excluded
        else None
    )
    if official_meta is not None:
        resolved_total_coins = official_meta.coins
        resolved_coin_kind = official_meta.coin_kind
    elif isinstance(total_coins, int) and not isinstance(total_coins, bool):
        resolved_total_coins = max(0, min(3, total_coins))
        resolved_coin_kind = coin_kind if coin_kind in ("secret", "verified", "unverified") else "verified"
    else:
        resolved_total_coins = 0
        resolved_coin_kind = "verified"
    resolved_collected_coins = None if level.excluded else level.collected_coins
    resolved_author = author or (official_meta.author if official_meta is not None else None)

    active_sources, show_sources = _summarize_sources(level, mode=classified.mode)
    length_label = _LENGTH_LABELS.get(level.length) if level.length is not None else (
        "Plat" if classified.mode == "plat" else None
    )

    resolved_icons = dict(icons_override) if icons_override else dict(account.icons)

    return SingleLevelProgressModel(
        username=account.username or "GD Player",
        source_kind=account.source_kind,
        profile_mode=account.profile_mode,
        icons=resolved_icons,
        namespace=level.namespace,
        level_id=level.level_id,
        original_key=level.original_key,
        display_name=display_name,
        author=resolved_author,
        mode=classified.mode,
        length_label=length_label,
        demon_difficulty=resolved_demon_diff,
        face_index=resolved_face,
        stars=resolved_stars,
        is_unrated=classified.is_unrated,
        primary_badge=primary_badge,
        secondary_badge=secondary_badge,
        completed=level.completed,
        excluded=level.excluded,
        normal_pb=effective_pb,
        show_pb_bar=show_pb_bar,
        status_label=status_label,
        total_attempts=total_attempts,
        attempts_is_lower_bound=attempts_is_lower_bound,
        seven_day_attempts=att_7d,
        seven_day_lower_bound=att_7d_lower,
        seven_day_pb_before=pb_before,
        seven_day_pb_best=pb_best,
        seven_day_pb_raised=pb_raised,
        milestones=milestones,
        show_progression=show_progression,
        active_sources=active_sources,
        show_sources=show_sources,
        completed_date_label=completed_date_label,
        collected_coins=resolved_collected_coins,
        total_coins=resolved_total_coins,
        coin_kind=resolved_coin_kind,
        progression_source=progression_source,
        is_full_fluke=is_full_fluke,
    )


def _extract_macro_gains(activity_view: Mapping[str, Any] | None) -> tuple[MacroGainItem, ...]:
    if not isinstance(activity_view, Mapping):
        return ()
    macro = activity_view.get("macro")
    if not isinstance(macro, Mapping):
        return ()
    fields = macro.get("fields")
    if not isinstance(fields, Mapping):
        return ()

    gains: list[MacroGainItem] = []
    for label, candidate_keys, icon_kind in _MACRO_SPECS:
        row = next(
            (fields[k] for k in candidate_keys if isinstance(fields.get(k), Mapping)),
            None,
        )
        if row is None:
            continue
        flags = set(row.get("flags") or ())
        prefer_inside = bool(flags & {"membership_changed", "straddles_start", "missing_base"})
        display_delta = profile_model._non_negative_int(row.get("displayDelta"))
        inside_delta = profile_model._non_negative_int(row.get("insideDelta"))
        if prefer_inside:
            val = inside_delta
            is_lower = val is not None and val > 0
        elif display_delta is not None:
            val = display_delta
            is_lower = False
        else:
            val = inside_delta
            is_lower = val is not None and val > 0 and bool(flags)
        if val is not None and val > 0:
            gains.append(
                MacroGainItem(
                    label=label,
                    value=val,
                    icon_kind=icon_kind,
                    is_lower_bound=is_lower,
                )
            )
    return tuple(gains)


def _extract_recent_clears(
    *,
    gate: profile_model.HistoryGateStatus,
    activity_view: Mapping[str, Any] | None,
    account: profile_model.NormalizedAccountInput,
    classified_levels: Mapping[str, profile_model.ClassifiedLevel],
    catalog: profile_model.CatalogSnapshot,
) -> tuple[tuple[RecentClearItem, ...], int, int]:
    """Extract strict play_report clears for the weekly digest."""
    if not gate.eligible or not isinstance(activity_view, Mapping):
        return (), 0, 0
    raw_wins = activity_view.get("wins")
    if not isinstance(raw_wins, list):
        return (), 0, 0

    seen: set[str] = set()
    ignored_non_strict = 0
    rows: list[tuple[tuple[int, int, int], RecentClearItem]] = []

    for item in raw_wins:
        if not isinstance(item, Mapping):
            continue
        if item.get("evidence") != "play_report":
            ignored_non_strict += 1
            continue
        namespace = item.get("namespace")
        level_id = profile_model._positive_int(item.get("id"))
        if namespace != "online" or level_id is None:
            continue
        original_key = f"online:{level_id}"
        if original_key in account.excluded or original_key in seen:
            continue
        seen.add(original_key)

        classified = classified_levels.get(original_key)
        if classified is None:
            conflicts = set(item.get("conflicts") or ())
            classified = profile_model.classify_level(
                "online",
                level_id,
                stars=profile_model._extract_int_field(item.get("stars"), minimum=0, maximum=255),
                length=profile_model._extract_int_field(item.get("length"), minimum=0, maximum=5),
                stars_conflict="stars" in conflicts,
                mode_conflict="length" in conflicts,
                catalog=catalog,
            )

        win_stars = profile_model._extract_int_field(
            item.get("stars"), minimum=0, maximum=255
        )
        correction = catalog.corrections.get(level_id)
        if correction:
            win_stars = correction.stars
        elif classified.category == "demon":
            win_stars = 10
        elif win_stars is None:
            acc_lv = account.levels.get(original_key)
            if acc_lv is not None and acc_lv.stars is not None:
                win_stars = acc_lv.stars

        record = account.levels.get(original_key)
        name = (record and record.level_name) or catalog.lookup_name("online", level_id) or f"Level #{level_id}"
        primary_badge, _ = _level_badges(
            namespace="online",
            level_id=level_id,
            classified=classified,
            catalog=catalog,
            stars=win_stars,
        )
        observed_ms = profile_activity.parse_utc_ms(item.get("firstObserved"))
        observed_date = _format_beijing_mmdd(item.get("firstObserved"))
        is_demon_priority = 0 if classified.category == "demon" else 1
        sort_key = (is_demon_priority, -(observed_ms or 0), level_id)
        rows.append(
            (
                sort_key,
                RecentClearItem(
                    namespace="online",
                    level_id=level_id,
                    display_name=name,
                    mode=classified.mode,
                    demon_difficulty=None if correction else classified.demon_difficulty,
                    face_index=official_levels.resolve_level_face_index(
                        namespace="online",
                        level_id=level_id,
                        demon_difficulty=None if correction else classified.demon_difficulty,
                        stars=win_stars,
                        explicit_face=correction.face if correction else None,
                        is_unrated=classified.is_unrated,
                    ),
                    stars=win_stars,
                    rank_badge=primary_badge,
                    observed_date=observed_date,
                ),
            )
        )

    rows.sort(key=lambda pair: pair[0])
    total = len(rows)
    return tuple(item for _, item in rows[:MAX_RECENT_CLEARS]), total, ignored_non_strict


def build_weekly_progress(
    account: profile_model.NormalizedAccountInput,
    catalog: profile_model.CatalogSnapshot,
    *,
    activity_view: Mapping[str, Any] | None,
    activity_degraded_reason: str | None = None,
) -> WeeklyProgressModel:
    """Build the no-arg 7-day *gdprogress digest (no k146 daily panel)."""
    if account.solo_levels and catalog.solo_levels != account.solo_levels:
        catalog = profile_model.replace(catalog, solo_levels=account.solo_levels)

    classified_levels: dict[str, profile_model.ClassifiedLevel] = {}
    for original_key, level in account.levels.items():
        classified_levels[original_key] = profile_model.classify_record(level, catalog)

    gate = profile_activity.evaluate_history_gate(
        source_kind=account.source_kind,
        activity_view=activity_view,
        activity_degraded_reason=activity_degraded_reason,
    )
    gaps = profile_activity.coverage_evidence_gaps(activity_view) if gate.eligible else ()

    window_label: str | None = None
    if gate.eligible and isinstance(activity_view, Mapping):
        win = activity_view.get("window")
        start_str = _format_beijing_mmdd(win.get("start")) if isinstance(win, Mapping) else None
        end_str = _format_beijing_mmdd(activity_view.get("asOf"))
        if start_str and end_str:
            window_label = f"{start_str} ~ {end_str} · 7 Days"
        else:
            window_label = "Last 7 Days"

    macro_gains = _extract_macro_gains(activity_view) if gate.eligible else ()
    recent_clears, total_clears, ignored_non_strict = _extract_recent_clears(
        gate=gate,
        activity_view=activity_view,
        account=account,
        classified_levels=classified_levels,
        catalog=catalog,
    )
    focus = profile_activity.compute_focus(
        gate,
        activity_view,
        account,
        classified_levels,
        catalog,
        max_cards=MAX_WEEKLY_FOCUS_CARDS,
    )

    if not gate.eligible:
        wins_status = (
            "hidden_gate"
            if gate.status
            in ("warming_up_8d", "awaiting_first_baseline", "missing_timestamps", "clock_skew")
            else "unavailable"
        )
    elif total_clears > 0:
        wins_status = "partial_confirmed" if gaps else "shown"
    elif gaps or ignored_non_strict > 0:
        wins_status = "insufficient_evidence"
    else:
        wins_status = "confirmed_zero"

    has_content = gate.eligible and bool(macro_gains or recent_clears or focus.cards)

    return WeeklyProgressModel(
        username=account.username or "GD Player",
        source_kind=account.source_kind,
        profile_mode=account.profile_mode,
        icons=dict(account.icons),
        gate=gate,
        window_label=window_label,
        coverage_gaps=gaps,
        wins_status=wins_status,
        macro_gains=macro_gains,
        recent_clears=recent_clears,
        total_clears=total_clears,
        focus=focus,
        has_content=has_content,
    )
