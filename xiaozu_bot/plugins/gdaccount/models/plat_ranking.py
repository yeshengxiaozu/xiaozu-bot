"""Full-catalog unified Platformer Demon ranking engine.

Computes a deterministic, player-independent ordering snapshot from the offline
AREPL MainList, Pemonlist, and Platinfo Tier catalogs:

1. Preserve AREPL MainList internal order and insert Pemonlist-only levels
   between shared anchors using bucket placement (never modifying A's order).
2. Calibrate genuine normal Platinfo Tiers onto the merged coordinate axis via
   grouped medians + weighted isotonic regression (PAVA), linear interpolation
   for missing interior tiers, and ordered extrapolation beyond boundary tiers.
3. Map official Demon difficulties onto reference tiers (Easy=1, Medium=2,
   Hard=3, Insane=4.5, Extreme=Tier 6 easy-end threshold) when neither list
   rank nor genuine Platinfo Tier exists.
4. Keep real community ranks, real tiers, internal comparison coordinates,
   approximation flags, and play mode strictly separated.
"""

from __future__ import annotations

import statistics
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

OFFICIAL_PLAT_REF_TIERS: dict[str, float] = {
    "Easy": 1.0,
    "Medium": 2.0,
    "Hard": 3.0,
    "Insane": 4.5,
    "Extreme": 6.0,
}

# Tie-break priority when two candidates share the same internal position:
# real community list -> genuine Platinfo tier -> official difficulty estimate.
EVIDENCE_PRIORITY_LIST = 0
EVIDENCE_PRIORITY_TIER = 1
EVIDENCE_PRIORITY_OFFICIAL = 2


@dataclass(frozen=True)
class PlatRankingSummary:
    arepl_main_count: int
    pemon_count: int
    common_count: int
    inversion_count: int
    merged_count: int
    tier_sample_counts: dict[int, int]
    merge_mode: str  # "merged" | "arepl_only" | "pemon_only" | "empty" | "no_overlap_fallback" | "no_overlap_arepl_only"
    degraded_reason: str | None = None


@dataclass(frozen=True)
class PlatRankingIndex:
    """Immutable full-catalog Plat ranking snapshot."""

    merged_positions: Mapping[int, float]  # level_id -> 1-based internal merged rank
    tier_positions: Mapping[int, float]  # sampled integer tier -> isotonic merged position
    sampled_tiers: tuple[int, ...]  # ascending integer tiers with calibration samples
    official_extreme_pos: float | None  # Tier 6 easy-end threshold on merged axis
    has_tier_mapping: bool
    summary: PlatRankingSummary

    def map_tier(self, tier_value: float) -> float | None:
        """Map any real or reference tier (>0) onto the internal merged axis.

        Smaller return values represent harder levels.
        """
        if not self.has_tier_mapping or not self.sampled_tiers:
            return None

        tiers = self.sampled_tiers
        pos = self.tier_positions

        int_key = int(tier_value)
        if float(int_key) == tier_value and int_key in pos:
            return pos[int_key]

        low_t, high_t = tiers[0], tiers[-1]
        if tier_value > high_t:
            # Extrapolate strictly outside the hard boundary (e.g. future Tier 14+)
            # without ever clamping back to the current max tier.
            if len(tiers) >= 2:
                prev_t = tiers[-2]
                step = max(1.0, (pos[prev_t] - pos[high_t]) / (high_t - prev_t))
            else:
                step = 1.0
            top_boundary = min(1.0, pos[high_t])
            return top_boundary - step * (tier_value - high_t)

        if tier_value < low_t:
            if len(tiers) >= 2:
                next_t = tiers[1]
                step = max(1.0, (pos[low_t] - pos[next_t]) / (next_t - low_t))
            else:
                step = 1.0
            bottom_boundary = max(float(len(self.merged_positions)), pos[low_t])
            return bottom_boundary + step * (low_t - tier_value)

        # Interior linear interpolation between adjacent sampled tiers.
        for idx in range(len(tiers) - 1):
            t_lo = tiers[idx]
            t_hi = tiers[idx + 1]
            if t_lo <= tier_value <= t_hi:
                if t_lo == tier_value:
                    return pos[t_lo]
                if t_hi == tier_value:
                    return pos[t_hi]
                ratio = (tier_value - t_lo) / (t_hi - t_lo)
                return pos[t_lo] + (pos[t_hi] - pos[t_lo]) * ratio
        return None  # pragma: no cover - covered by boundary checks above

    def map_official_difficulty(self, difficulty: str | None) -> float | None:
        """Map an official Demon difficulty onto the internal merged axis."""
        if not difficulty or difficulty not in OFFICIAL_PLAT_REF_TIERS:
            return None
        if difficulty == "Extreme":
            if self.official_extreme_pos is not None:
                return self.official_extreme_pos
            return self.map_tier(6.0)
        return self.map_tier(OFFICIAL_PLAT_REF_TIERS[difficulty])


def _weighted_non_increasing_pava(
    values: list[float], weights: list[int]
) -> list[float]:
    """Pool Adjacent Violators Algorithm for non-increasing weighted sequences.

    Higher tier index corresponds to harder difficulty, so position values must
    be non-increasing as tier increases.
    """
    # Each block stores [start_idx, end_idx, weighted_sum, total_weight].
    blocks: list[list[float]] = []
    for idx, (val, weight) in enumerate(zip(values, weights, strict=True)):
        w = max(1, int(weight))
        blocks.append([float(idx), float(idx), val * w, float(w)])
        while len(blocks) >= 2:
            prev_avg = blocks[-2][2] / blocks[-2][3]
            curr_avg = blocks[-1][2] / blocks[-1][3]
            if prev_avg < curr_avg:
                curr = blocks.pop()
                blocks[-1][1] = curr[1]
                blocks[-1][2] += curr[2]
                blocks[-1][3] += curr[3]
            else:
                break

    fitted = [0.0] * len(values)
    for block in blocks:
        avg = block[2] / block[3]
        for idx in range(int(block[0]), int(block[1]) + 1):
            fitted[idx] = avg
    return fitted


def _count_common_inversions(a_ids: list[int], p_ids: list[int], common: set[int]) -> int:
    """Count pairwise order inversions among common entries between A and P."""
    if len(common) < 2:
        return 0
    a_rank = {lid: idx for idx, lid in enumerate(a_ids) if lid in common}
    p_common = [a_rank[lid] for lid in p_ids if lid in common]
    inversions = 0
    for i, left in enumerate(p_common):
        for right in p_common[i + 1 :]:
            if left > right:
                inversions += 1
    return inversions


def _merge_arepl_and_pemonlist(
    a_ids: list[int],
    p_ids: list[int],
) -> tuple[list[int], str, int, int]:
    """Deterministically merge AREPL MainList (A) and Pemonlist (P).

    Returns (merged_ids, merge_mode, common_count, inversion_count).
    """
    if not a_ids and not p_ids:
        return [], "empty", 0, 0
    if a_ids and not p_ids:
        return list(a_ids), "arepl_only", 0, 0
    if p_ids and not a_ids:
        return list(p_ids), "pemon_only", 0, 0

    common = set(a_ids) & set(p_ids)
    if not common:
        return list(a_ids), "no_overlap_arepl_only", 0, 0

    inversions = _count_common_inversions(a_ids, p_ids, common)

    # Step 1: Partition A into common anchors and A-only gaps between them.
    anchors: list[int] = []
    a_gaps: list[list[int]] = [[]]
    for lid in a_ids:
        if lid in common:
            anchors.append(lid)
            a_gaps.append([])
        else:
            a_gaps[-1].append(lid)

    # Step 2: Bucket P-only entries by how many common anchors precede them in P.
    p_buckets: list[list[int]] = [[] for _ in range(len(anchors) + 1)]
    seen_common = 0
    for lid in p_ids:
        if lid in common:
            seen_common += 1
        else:
            p_buckets[seen_common].append(lid)

    # Step 3 & 4: Emit A anchors in A's exact order; in each gap emit A-only
    # items first and then P-only items in P's original order.
    merged: list[int] = []
    merged.extend(a_gaps[0])
    merged.extend(p_buckets[0])
    for idx, anchor in enumerate(anchors, start=1):
        merged.append(anchor)
        merged.extend(a_gaps[idx])
        merged.extend(p_buckets[idx])

    return merged, "merged", len(common), inversions


def build_plat_ranking_index(
    *,
    arepl: Mapping[int, Any],
    platinfo: Mapping[int, Any],
    plat_two_player_ids: frozenset[int],
    parse_tier_fn: Any,
    fallback: PlatRankingIndex | None = None,
) -> PlatRankingIndex:
    """Build a full-catalog Plat ranking index from offline chart snapshots."""
    # Extract AREPL MainList only (ignore Legacy entries).
    arepl_pairs: list[tuple[int, int]] = []
    for level_id, entry in arepl.items():
        if not isinstance(level_id, int) or level_id <= 0:
            continue
        if getattr(entry, "status", None) != "MainList":
            continue
        pos = getattr(entry, "position", None)
        if isinstance(pos, int) and not isinstance(pos, bool) and pos > 0:
            arepl_pairs.append((pos, level_id))
    arepl_pairs.sort(key=lambda pair: (pair[0], pair[1]))
    a_ids = [lid for _, lid in arepl_pairs]

    # Extract normal Pemonlist entries from platinfo.
    pemon_pairs: list[tuple[int, int]] = []
    for level_id, entry in platinfo.items():
        if not isinstance(level_id, int) or level_id <= 0:
            continue
        pos = getattr(entry, "pemonlist", None)
        if isinstance(pos, int) and not isinstance(pos, bool) and pos > 0:
            pemon_pairs.append((pos, level_id))
    pemon_pairs.sort(key=lambda pair: (pair[0], pair[1]))
    p_ids = [lid for _, lid in pemon_pairs]

    merged_ids, merge_mode, common_count, inversions = _merge_arepl_and_pemonlist(
        a_ids, p_ids
    )

    if merge_mode == "no_overlap_arepl_only":
        if fallback is not None and fallback.summary.merge_mode == "merged":
            return PlatRankingIndex(
                merged_positions=fallback.merged_positions,
                tier_positions=fallback.tier_positions,
                sampled_tiers=fallback.sampled_tiers,
                official_extreme_pos=fallback.official_extreme_pos,
                has_tier_mapping=fallback.has_tier_mapping,
                summary=PlatRankingSummary(
                    arepl_main_count=len(a_ids),
                    pemon_count=len(p_ids),
                    common_count=0,
                    inversion_count=0,
                    merged_count=len(fallback.merged_positions),
                    tier_sample_counts=dict(fallback.summary.tier_sample_counts),
                    merge_mode="no_overlap_fallback",
                    degraded_reason="no_list_overlap_reused_previous",
                ),
            )
        degraded_reason: str | None = "no_list_overlap"
    else:
        degraded_reason = None

    merged_positions: dict[int, float] = {
        lid: float(idx) for idx, lid in enumerate(merged_ids, start=1)
    }

    # Collect calibration samples: levels with both a merged position and a
    # genuine normal Platinfo Tier, excluding 2P allowlist entries.
    tier_samples: dict[int, list[float]] = {}
    for lid, pos in merged_positions.items():
        if lid in plat_two_player_ids:
            continue
        plat_entry = platinfo.get(lid)
        if plat_entry is None:
            continue
        tier_num = parse_tier_fn(getattr(plat_entry, "tier", None))
        if isinstance(tier_num, int) and tier_num > 0:
            tier_samples.setdefault(tier_num, []).append(pos)

    if not tier_samples:
        if fallback is not None and fallback.has_tier_mapping:
            return PlatRankingIndex(
                merged_positions=merged_positions,
                tier_positions=fallback.tier_positions,
                sampled_tiers=fallback.sampled_tiers,
                official_extreme_pos=fallback.official_extreme_pos,
                has_tier_mapping=True,
                summary=PlatRankingSummary(
                    arepl_main_count=len(a_ids),
                    pemon_count=len(p_ids),
                    common_count=common_count,
                    inversion_count=inversions,
                    merged_count=len(merged_positions),
                    tier_sample_counts=dict(fallback.summary.tier_sample_counts),
                    merge_mode=merge_mode,
                    degraded_reason=degraded_reason or "reused_previous_tier_mapping",
                ),
            )
        return PlatRankingIndex(
            merged_positions=merged_positions,
            tier_positions={},
            sampled_tiers=(),
            official_extreme_pos=None,
            has_tier_mapping=False,
            summary=PlatRankingSummary(
                arepl_main_count=len(a_ids),
                pemon_count=len(p_ids),
                common_count=common_count,
                inversion_count=inversions,
                merged_count=len(merged_positions),
                tier_sample_counts={},
                merge_mode=merge_mode,
                degraded_reason=degraded_reason or "no_tier_calibration_samples",
            ),
        )

    sampled_tiers = tuple(sorted(tier_samples))
    medians = [float(statistics.median(tier_samples[t])) for t in sampled_tiers]
    weights = [len(tier_samples[t]) for t in sampled_tiers]
    fitted = _weighted_non_increasing_pava(medians, weights)
    tier_positions = dict(zip(sampled_tiers, fitted, strict=True))

    # Official Extreme threshold: easiest (largest merged position) Tier 6
    # sample so unranked official Extremes never jump ahead of median Tier 6.
    official_extreme_pos: float | None = None
    if 6 in tier_samples:
        official_extreme_pos = max(*tier_samples[6], tier_positions[6])

    return PlatRankingIndex(
        merged_positions=merged_positions,
        tier_positions=tier_positions,
        sampled_tiers=sampled_tiers,
        official_extreme_pos=official_extreme_pos,
        has_tier_mapping=True,
        summary=PlatRankingSummary(
            arepl_main_count=len(a_ids),
            pemon_count=len(p_ids),
            common_count=common_count,
            inversion_count=inversions,
            merged_count=len(merged_positions),
            tier_sample_counts={t: len(tier_samples[t]) for t in sampled_tiers},
            merge_mode=merge_mode,
            degraded_reason=degraded_reason,
        ),
    )


_last_valid_lock = threading.Lock()
_last_valid_index: PlatRankingIndex | None = None


def build_cached_local_ranking_index(
    *,
    arepl: Mapping[int, Any],
    platinfo: Mapping[int, Any],
    plat_two_player_ids: frozenset[int],
    parse_tier_fn: Any,
) -> PlatRankingIndex:
    """Build index for live local catalog, keeping the last valid merged snapshot as fallback."""
    global _last_valid_index
    with _last_valid_lock:
        previous = _last_valid_index
    index = build_plat_ranking_index(
        arepl=arepl,
        platinfo=platinfo,
        plat_two_player_ids=plat_two_player_ids,
        parse_tier_fn=parse_tier_fn,
        fallback=previous,
    )
    if index.summary.merge_mode == "merged" and index.has_tier_mapping:
        with _last_valid_lock:
            _last_valid_index = index
    return index
