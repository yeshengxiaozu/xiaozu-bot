"""Experimental activity calculations. Static rendering never requests history."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from .profile_model import (
    _DEMON_DIFFICULTY_SET,
    _MAIN_DEMON_IDS,
    DEMON_DIFFICULTIES,
    EXPECTED_ACTIVITY_WINDOW,
    NON_DEMON_BUCKETS,
    CatalogSnapshot,
    ClassifiedLevel,
    FocusLevelCard,
    HistoryGateStatus,
    Last7DaysSection,
    NormalizedAccountInput,
    _extract_int_field,
    _non_negative_int,
    _normal_clear,
    _positive_int,
    classify_level,
)

HISTORY_GATE_HOURS = 192
HISTORY_GATE_MS = HISTORY_GATE_HOURS * 3_600_000
FOCUS_MIN_ATTEMPTS = 100
FOCUS_MIN_SHARE_PCT = 20
FOCUS_MAX_CARDS = 2
_ALLOWED_LOWER_BOUND_FLAGS = frozenset({"missing_base", "straddles_start"})
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_utc_ms(value: Any) -> int | None:
    """Parse an aware UTC ISO 8601 timestamp into integer epoch milliseconds."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    dt_utc = dt.astimezone(timezone.utc)
    return (dt_utc - _EPOCH) // timedelta(milliseconds=1)


def format_utc_ms(ms: int) -> str:
    """Format integer epoch milliseconds as UTC ISO 8601 with 'Z' suffix."""
    return (
        (_EPOCH + timedelta(milliseconds=ms))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


# 7-Day History Gate, Strict Wins, and Attempts Focus
# ---------------------------------------------------------------------------


def evaluate_history_gate(
    *,
    source_kind: str,
    activity_view: Mapping[str, Any] | None,
    activity_degraded_reason: str | None = None,
) -> HistoryGateStatus:
    """Enforce the 8-day (192h) historyAvailableAt -> asOf gate."""
    if source_kind == "local":
        return HistoryGateStatus(
            eligible=False,
            status="local_profile",
            reason="local_profile",
            window_kind=None,
            as_of=None,
            first_baseline_at=None,
            history_available_at=None,
            last_disk_at=None,
            enabled_at=None,
            unlock_at=None,
            elapsed_seconds=None,
            remaining_seconds=None,
        )
    if activity_view is None:
        return HistoryGateStatus(
            eligible=False,
            status="activity_unavailable",
            reason=activity_degraded_reason or "activity_unavailable",
            window_kind=None,
            as_of=None,
            first_baseline_at=None,
            history_available_at=None,
            last_disk_at=None,
            enabled_at=None,
            unlock_at=None,
            elapsed_seconds=None,
            remaining_seconds=None,
        )

    window = activity_view.get("window")
    window_kind = window.get("kind") if isinstance(window, Mapping) else None
    coverage = activity_view.get("coverage")
    cov = coverage if isinstance(coverage, Mapping) else {}

    as_of_raw = activity_view.get("asOf")
    as_of_str = as_of_raw if isinstance(as_of_raw, str) else None
    first_baseline = cov.get("firstBaselineAt") if isinstance(cov.get("firstBaselineAt"), str) else None
    history_avail_present = "historyAvailableAt" in cov
    history_avail = (
        cov.get("historyAvailableAt")
        if isinstance(cov.get("historyAvailableAt"), str)
        else None
    )
    last_disk = cov.get("lastDiskAt") if isinstance(cov.get("lastDiskAt"), str) else None
    enabled_at = cov.get("enabledAt") if isinstance(cov.get("enabledAt"), str) else None

    if window_kind != EXPECTED_ACTIVITY_WINDOW:
        return HistoryGateStatus(
            eligible=False,
            status="unsupported_window",
            reason="unsupported_window_kind",
            window_kind=window_kind if isinstance(window_kind, str) else None,
            as_of=as_of_str,
            first_baseline_at=first_baseline,
            history_available_at=history_avail,
            last_disk_at=last_disk,
            enabled_at=enabled_at,
            unlock_at=None,
            elapsed_seconds=None,
            remaining_seconds=None,
        )

    as_of_ms = parse_utc_ms(as_of_str)
    if as_of_ms is None:
        return HistoryGateStatus(
            eligible=False,
            status="missing_timestamps",
            reason="missing_as_of",
            window_kind=window_kind,
            as_of=as_of_str,
            first_baseline_at=first_baseline,
            history_available_at=history_avail,
            last_disk_at=last_disk,
            enabled_at=enabled_at,
            unlock_at=None,
            elapsed_seconds=None,
            remaining_seconds=None,
        )

    if not history_avail_present:
        # Server v6 or older without v7 historyAvailableAt field.
        return HistoryGateStatus(
            eligible=False,
            status="missing_timestamps",
            reason="missing_history_available_at",
            window_kind=window_kind,
            as_of=as_of_str,
            first_baseline_at=first_baseline,
            history_available_at=None,
            last_disk_at=last_disk,
            enabled_at=enabled_at,
            unlock_at=None,
            elapsed_seconds=None,
            remaining_seconds=None,
        )

    if cov.get("historyAvailableAt") is None:
        return HistoryGateStatus(
            eligible=False,
            status="awaiting_first_baseline",
            reason="awaiting_first_baseline",
            window_kind=window_kind,
            as_of=as_of_str,
            first_baseline_at=first_baseline,
            history_available_at=None,
            last_disk_at=last_disk,
            enabled_at=enabled_at,
            unlock_at=None,
            elapsed_seconds=None,
            remaining_seconds=None,
        )

    avail_ms = parse_utc_ms(history_avail)
    if avail_ms is None:
        return HistoryGateStatus(
            eligible=False,
            status="missing_timestamps",
            reason="invalid_history_available_at",
            window_kind=window_kind,
            as_of=as_of_str,
            first_baseline_at=first_baseline,
            history_available_at=history_avail,
            last_disk_at=last_disk,
            enabled_at=enabled_at,
            unlock_at=None,
            elapsed_seconds=None,
            remaining_seconds=None,
        )

    unlock_ms = avail_ms + HISTORY_GATE_MS
    unlock_str = format_utc_ms(unlock_ms)
    elapsed_ms = as_of_ms - avail_ms

    if elapsed_ms < 0:
        return HistoryGateStatus(
            eligible=False,
            status="clock_skew",
            reason="as_of_before_history_available",
            window_kind=window_kind,
            as_of=as_of_str,
            first_baseline_at=first_baseline,
            history_available_at=history_avail,
            last_disk_at=last_disk,
            enabled_at=enabled_at,
            unlock_at=unlock_str,
            elapsed_seconds=0,
            remaining_seconds=(unlock_ms - as_of_ms + 999) // 1000,
        )

    if elapsed_ms < HISTORY_GATE_MS:
        remaining_ms = unlock_ms - as_of_ms
        return HistoryGateStatus(
            eligible=False,
            status="warming_up_8d",
            reason="warming_up_8d",
            window_kind=window_kind,
            as_of=as_of_str,
            first_baseline_at=first_baseline,
            history_available_at=history_avail,
            last_disk_at=last_disk,
            enabled_at=enabled_at,
            unlock_at=unlock_str,
            elapsed_seconds=elapsed_ms // 1000,
            remaining_seconds=(remaining_ms + 999) // 1000,
        )

    if cov.get("truncated") is True:
        return HistoryGateStatus(
            eligible=False,
            status="truncated",
            reason="truncated",
            window_kind=window_kind,
            as_of=as_of_str,
            first_baseline_at=first_baseline,
            history_available_at=history_avail,
            last_disk_at=last_disk,
            enabled_at=enabled_at,
            unlock_at=unlock_str,
            elapsed_seconds=elapsed_ms // 1000,
            remaining_seconds=0,
        )

    return HistoryGateStatus(
        eligible=True,
        status="open",
        reason=None,
        window_kind=window_kind,
        as_of=as_of_str,
        first_baseline_at=first_baseline,
        history_available_at=history_avail,
        last_disk_at=last_disk,
        enabled_at=enabled_at,
        unlock_at=unlock_str,
        elapsed_seconds=elapsed_ms // 1000,
        remaining_seconds=0,
    )


def compute_wins(
    gate: HistoryGateStatus,
    activity_view: Mapping[str, Any] | None,
    account: NormalizedAccountInput,
    classified_levels: Mapping[str, ClassifiedLevel],
    catalog: CatalogSnapshot,
) -> tuple[
    dict[str, dict[str, int]] | None,
    dict[str, int] | None,
    dict[str, dict[str, int]] | None,
    int,
    str | None,
]:
    """Compute strict play_report 7-day clear deltas using current classification."""
    if not gate.eligible:
        return None, None, None, 0, gate.reason
    if activity_view is None:
        return None, None, None, 0, "activity_unavailable"
    raw_wins = activity_view.get("wins")
    if not isinstance(raw_wins, list):
        return None, None, None, 0, "wins_unavailable"

    demon_deltas = {
        "classic": dict.fromkeys(DEMON_DIFFICULTIES, 0),
        "plat": dict.fromkeys(DEMON_DIFFICULTIES, 0),
    }
    demon_unclassified_deltas = {"classic": 0, "plat": 0}
    non_demon_deltas = {
        "classic": dict.fromkeys(NON_DEMON_BUCKETS, 0),
        "plat": dict.fromkeys(NON_DEMON_BUCKETS, 0),
    }

    seen_originals: set[str] = set()
    ignored_non_strict = 0

    for item in raw_wins:
        if not isinstance(item, Mapping):
            continue
        if item.get("evidence") != "play_report":
            ignored_non_strict += 1
            continue
        namespace = item.get("namespace")
        level_id = _positive_int(item.get("id"))
        if namespace == "official" and level_id in _MAIN_DEMON_IDS:
            key = f"official:{level_id}"
            if key not in account.excluded and key not in seen_originals:
                seen_originals.add(key)
                demon_deltas["classic"]["Easy"] += 1
            continue
        if namespace != "online" or level_id is None:
            continue
        original_key = f"online:{level_id}"
        if original_key in account.excluded or original_key in seen_originals:
            continue
        classified = classified_levels.get(original_key)
        if classified is None:
            # Activity response can observe a clear right after query snapshot.
            conflicts = set(item.get("conflicts") or ())
            classified = classify_level(
                "online",
                level_id,
                stars=_extract_int_field(item.get("stars"), minimum=0, maximum=255),
                length=_extract_int_field(item.get("length"), minimum=0, maximum=5),
                stars_conflict="stars" in conflicts,
                mode_conflict="length" in conflicts,
                catalog=catalog,
            )

        if classified.mode not in ("classic", "plat"):
            continue
        if classified.category == "demon":
            if item.get("source") not in (None, "normal"):
                continue
            level = account.levels.get(original_key)
            if level and level.completed and not _normal_clear(level):
                continue
            if classified.demon_difficulty in _DEMON_DIFFICULTY_SET:
                demon_deltas[classified.mode][classified.demon_difficulty] += 1
            else:
                demon_unclassified_deltas[classified.mode] += 1
        elif classified.category == "non_demon" and classified.non_demon_bucket:
            non_demon_deltas[classified.mode][classified.non_demon_bucket] += 1
        seen_originals.add(original_key)

    return demon_deltas, demon_unclassified_deltas, non_demon_deltas, ignored_non_strict, None


def coverage_evidence_gaps(activity_view: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Return sorted window-level coverage gap reasons when observation is incomplete."""
    if not isinstance(activity_view, Mapping):
        return ("activity_unavailable",)
    cov = activity_view.get("coverage")
    if not isinstance(cov, Mapping):
        return ("coverage_unavailable",)
    gaps: list[str] = []
    raw_flags = cov.get("flags")
    if isinstance(raw_flags, (list, tuple, set)):
        gaps.extend(flag.strip() for flag in raw_flags if isinstance(flag, str) and flag.strip())
    state = cov.get("state")
    if isinstance(state, str) and state != "observed" and not gaps:
        gaps.append(f"coverage_{state}")
    omitted = _non_negative_int(cov.get("omittedRows")) or 0
    if omitted > 0:
        gaps.append("omitted_rows")
    return tuple(sorted(set(gaps)))


def _extract_reliable_attempt_delta(
    item: Mapping[str, Any],
) -> tuple[int | None, tuple[str, ...], str | None]:
    """Validate one activity source row against ACTIVITY_API.md safety rules.

    Returns (inside_delta, attempt_flags, rejection_reason).
    """
    item_flags = set(item.get("flags") or ())
    attempts = item.get("attempts")
    if not isinstance(attempts, list) or len(attempts) == 0:
        return None, (), "no_attempts"
    if "overlap" in item_flags or len(attempts) > 1:
        return None, (), "overlap"
    entry = attempts[0]
    if not isinstance(entry, Mapping):
        return None, (), "unreliable"
    delta = entry.get("insideDelta")
    if isinstance(delta, bool) or not isinstance(delta, int) or delta <= 0:
        return None, (), "unreliable"
    entry_flags = tuple(
        sorted(str(f) for f in (entry.get("flags") or ()) if isinstance(f, str))
    )
    if set(entry_flags) - _ALLOWED_LOWER_BOUND_FLAGS:
        return None, (), "unreliable"
    return delta, entry_flags, None


def compute_focus(
    gate: HistoryGateStatus,
    activity_view: Mapping[str, Any] | None,
    account: NormalizedAccountInput,
    classified_levels: Mapping[str, ClassifiedLevel],
    catalog: CatalogSnapshot,
    *,
    max_cards: int = FOCUS_MAX_CARDS,
) -> Last7DaysSection:
    if not gate.eligible:
        status = "truncated" if gate.status == "truncated" else "hidden_gate"
        if gate.status in ("local_profile", "activity_unavailable"):
            status = "unavailable"
        return Last7DaysSection(
            visible=False,
            status=status,
            hidden_reason=gate.reason,
            coverage_mode="unavailable",
            share_available=False,
            comparable_subtotal=None,
            cards=(),
            layout="hidden",
        )

    if activity_view is None:
        return Last7DaysSection(
            visible=False,
            status="unavailable",
            hidden_reason="activity_unavailable",
            coverage_mode="unavailable",
            share_available=False,
            comparable_subtotal=None,
            cards=(),
            layout="hidden",
        )

    cov = activity_view.get("coverage")
    cov_flags = set(cov.get("flags") or ()) if isinstance(cov, Mapping) else set()
    gaps = coverage_evidence_gaps(activity_view)
    ac = activity_view.get("attemptCoverage")
    raw_items = activity_view.get("activity")

    if not isinstance(ac, Mapping) or not isinstance(raw_items, list):
        return Last7DaysSection(
            visible=False,
            status="unavailable",
            hidden_reason="attempt_coverage_unavailable",
            coverage_mode="unavailable",
            share_available=False,
            comparable_subtotal=None,
            cards=(),
            layout="hidden",
        )

    if "bulk_barrier" in cov_flags or ac.get("comparableSubtotal") is None:
        return Last7DaysSection(
            visible=False,
            status="unavailable",
            hidden_reason="bulk_barrier",
            coverage_mode="unavailable",
            share_available=False,
            comparable_subtotal=None,
            cards=(),
            layout="hidden",
        )

    subtotal = _non_negative_int(ac.get("comparableSubtotal"))
    comparable_keys = _non_negative_int(ac.get("comparableKeys")) or 0
    unknown_keys = _non_negative_int(ac.get("unknownKeys")) or 0
    overlap_keys = _non_negative_int(ac.get("overlapKeys")) or 0
    complete_flag = ac.get("complete") is True

    # Complete coverage guarantees exact denominator and share computation.
    is_complete = (
        complete_flag
        and not gaps
        and unknown_keys == 0
        and overlap_keys == 0
        and subtotal is not None
        and subtotal > 0
    )

    if comparable_keys <= 0 or subtotal is None or subtotal <= 0:
        empty_status = (
            "confirmed_empty"
            if not gaps and complete_flag and overlap_keys == 0 and unknown_keys == 0
            else "insufficient_evidence"
        )
        return Last7DaysSection(
            visible=False,
            status=empty_status,
            hidden_reason="no_comparable_attempts",
            coverage_mode="complete" if is_complete else "partial",
            share_available=False,
            comparable_subtotal=subtotal,
            cards=(),
            layout="hidden",
        )

    coverage_mode = "complete" if is_complete else "partial"

    # Group activity rows by original level (namespace, id) to avoid blind cross-source summation.
    grouped: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        namespace = item.get("namespace")
        level_id = _positive_int(item.get("id"))
        if namespace not in ("online", "official") or level_id is None:
            continue
        grouped.setdefault((namespace, level_id), []).append(item)

    level_groups: list[
        tuple[str, int, list[Mapping[str, Any]], list[Mapping[str, Any]]]
    ] = []
    any_multi_source = False
    for (namespace, level_id), group in grouped.items():
        # Filter to rows that actually contain attempt evidence.
        attempt_rows = [
            row
            for row in group
            if isinstance(row.get("attempts"), list) and len(row.get("attempts") or ()) > 0
        ]
        if not attempt_rows:
            continue
        if len(attempt_rows) > 1:
            any_multi_source = True
        level_groups.append((namespace, level_id, group, attempt_rows))

    # Disable exact share whenever any original level spans multiple attempt
    # sources because server comparableSubtotal sums sources while we do not.
    share_available = is_complete and not any_multi_source

    rejected_overlap = 0
    rejected_unreliable = 0
    rejected_ambiguous = 0
    below_threshold = 0
    candidates: list[FocusLevelCard] = []

    for namespace, level_id, group, attempt_rows in level_groups:
        multi_source = len(attempt_rows) > 1
        if multi_source:
            # Never sum across sources; take the largest reliable single-source
            # delta as a lower bound (prefer normal on ties).
            reliable_rows: list[tuple[int, tuple[str, ...], Mapping[str, Any]]] = []
            saw_overlap = False
            for row in attempt_rows:
                row_delta, row_flags, row_reject = _extract_reliable_attempt_delta(row)
                if row_delta is not None:
                    reliable_rows.append((row_delta, row_flags, row))
                elif row_reject == "overlap":
                    saw_overlap = True
            if not reliable_rows:
                if saw_overlap:
                    rejected_overlap += 1
                else:
                    rejected_unreliable += 1
                continue
            reliable_rows.sort(
                key=lambda item: (
                    -item[0],
                    0 if item[2].get("source") == "normal" else 1,
                    str(item[2].get("source") or ""),
                    item[2].get("slot") if isinstance(item[2].get("slot"), int) else -1,
                )
            )
            delta, attempt_flags, chosen = reliable_rows[0]
        else:
            chosen = attempt_rows[0]
            delta, attempt_flags, reject = _extract_reliable_attempt_delta(chosen)
            if delta is None:
                if reject == "overlap":
                    rejected_overlap += 1
                elif reject == "unreliable":
                    rejected_unreliable += 1
                continue

        if delta < FOCUS_MIN_ATTEMPTS:
            below_threshold += 1
            continue

        # Always enforce the 20% internal filter against confirmed subtotal so
        # partial coverage or lower-bound deltas never loosen admission.
        if 100 * delta < FOCUS_MIN_SHARE_PCT * subtotal:
            below_threshold += 1
            continue

        share: float | None = (delta / subtotal) if share_available else None

        original_key = f"{namespace}:{level_id}"
        classified = classified_levels.get(original_key)
        if classified is not None:
            mode = classified.mode
        else:
            conflicts = set(chosen.get("conflicts") or ())
            classified = classify_level(
                namespace,
                level_id,
                stars=_extract_int_field(chosen.get("stars"), minimum=0, maximum=255),
                length=_extract_int_field(chosen.get("length"), minimum=0, maximum=5),
                stars_conflict="stars" in conflicts,
                mode_conflict="length" in conflicts,
                catalog=catalog,
            )
            mode = classified.mode

        # Resolve effective Normal PB so excluded or corrected levels never leak
        # raw activity normal.best (such as an excluded 100%).
        normal_row = next((r for r in group if r.get("source") == "normal"), None)
        raw_pb: int | None = None
        raw_before: int | None = None
        pb_raised: bool | None = None
        if normal_row is not None and isinstance(normal_row.get("normal"), Mapping):
            raw_pb = _extract_int_field(
                normal_row["normal"].get("best"), minimum=0, maximum=100
            )
            raw_before = _extract_int_field(
                normal_row["normal"].get("before"), minimum=0, maximum=100
            )
            raw_raised = normal_row["normal"].get("raised")
            pb_raised = raw_raised if isinstance(raw_raised, bool) else None

        account_level = account.levels.get(original_key)
        is_excluded = original_key in account.excluded or (
            account_level is not None and account_level.excluded
        )
        pb_before = raw_before
        if account_level is not None and (
            is_excluded
            or "normal" in account_level.sources
            or account_level.normal_percent is not None
        ):
            normal_pb = account_level.normal_percent
            if raw_pb is not None and normal_pb != raw_pb:
                pb_raised = None
                pb_before = None
        elif is_excluded and raw_pb == 100:
            normal_pb = None
            pb_raised = None
            pb_before = None
        else:
            normal_pb = raw_pb

        # Plat shows PB bar only for non-0, non-100 progress (e.g. autoscrollers);
        # 0 and 100 revert to original Plat semantics (no percentage bar).
        if mode == "plat":
            show_pb_bar = normal_pb is not None and 1 <= normal_pb <= 99
        else:
            show_pb_bar = normal_pb is not None
        is_lower_bound = multi_source or bool(
            set(attempt_flags) & _ALLOWED_LOWER_BOUND_FLAGS
        )
        name = catalog.lookup_name(namespace, level_id)

        candidates.append(
            FocusLevelCard(
                namespace=namespace,
                level_id=level_id,
                name=name,
                display_name=name or f"Level #{level_id}",
                name_missing=name is None,
                mode=mode,
                source=str(chosen.get("source") or "normal"),
                attempts_delta=delta,
                delta_kind="lower_bound" if is_lower_bound else "exact",
                is_lower_bound=is_lower_bound,
                attempt_flags=attempt_flags,
                share=share,
                normal_pb=normal_pb,
                show_pb_bar=show_pb_bar,
                pb_raised=pb_raised,
                multi_source_not_summed=multi_source,
                pb_before=pb_before if pb_raised is True else None,
            )
        )

    candidates.sort(key=lambda c: (-c.attempts_delta, c.level_id))
    selected_cards = tuple(candidates[: max(1, max_cards)])

    if not selected_cards:
        return Last7DaysSection(
            visible=False,
            status="confirmed_empty" if is_complete else "insufficient_evidence",
            hidden_reason="no_focus_levels",
            coverage_mode=coverage_mode,
            share_available=share_available,
            comparable_subtotal=subtotal,
            cards=(),
            layout="hidden",
            rejected_overlap_levels=rejected_overlap,
            rejected_unreliable_levels=rejected_unreliable,
            rejected_ambiguous_multi_source=rejected_ambiguous,
            below_threshold_levels=below_threshold,
        )

    layout = "dual_row" if len(selected_cards) >= 2 else "single_full"
    return Last7DaysSection(
        visible=True,
        status="shown",
        hidden_reason=None,
        coverage_mode=coverage_mode,
        share_available=share_available,
        comparable_subtotal=subtotal,
        cards=selected_cards,
        layout=layout,
        rejected_overlap_levels=rejected_overlap,
        rejected_unreliable_levels=rejected_unreliable,
        rejected_ambiguous_multi_source=rejected_ambiguous,
        below_threshold_levels=below_threshold,
    )
