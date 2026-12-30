"""Offline unit tests for *gdprofile data fetching and statistical model."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from xiaozu_bot.plugins.gdaccount.models import profile_model as pm
from xiaozu_bot.plugins.gdaccount.services import profile_source as ps
from xiaozu_bot.plugins.gdaccount.services import remote

SAMPLE_DENOMINATORS = pm.DemonDenominators(
    classic={
        "Easy": 2836,
        "Medium": 2582,
        "Hard": 1797,
        "Insane": 1388,
        "Extreme": 1687,
    },
    plat={
        "Easy": 278,
        "Medium": 183,
        "Hard": 167,
        "Insane": 177,
        "Extreme": 212,
    },
    as_of="2026-12-27",
)


def _make_level(
    level_id: int,
    *,
    namespace: str = "online",
    completed: bool = True,
    excluded: bool = False,
    stars: int | None = 10,
    length: int | None = 3,
    source_key: str = "normal",
    normal_percent: int | None = 100,
    practice_percent: int | None = None,
    attempts: int | None = 10,
    extra_sources: dict[str, pm.NormalizedSource] | None = None,
) -> pm.NormalizedLevel:
    origin, slot = pm._parse_source_key(source_key)
    sources = {
        source_key: pm.NormalizedSource(
            source_key=source_key,
            origin=origin,
            slot=slot,
            completed=completed,
            normal_percent=normal_percent,
            practice_percent=practice_percent,
            attempts=attempts,
            stars=stars,
            length=length,
        )
    }
    if extra_sources:
        sources.update(extra_sources)
    m_stars, m_length, s_conf, l_conf, m_conf, m_ddiff = pm._merge_source_metadata(sources)
    return pm.NormalizedLevel(
        original_key=f"{namespace}:{level_id}",
        namespace=namespace,
        level_id=level_id,
        completed=completed and not excluded,
        excluded=excluded,
        sources=sources,
        normal_percent=normal_percent if source_key == "normal" else None,
        practice_percent=practice_percent,
        stars=m_stars,
        length=m_length,
        stars_conflict=s_conf,
        length_conflict=l_conf,
        mode_conflict=m_conf,
        demon_difficulty=m_ddiff,
    )


def _make_account(
    levels: list[pm.NormalizedLevel],
    *,
    source_kind: str = "service",
    profile_mode: str = "merged",
    username: str = "SynthPlayer",
    stats: dict[str, int | None] | None = None,
    icons: dict[str, int | bool] | None = None,
    excluded: frozenset[str] = frozenset(),
    manual_hardest: str | None = None,
    unresolved_slots: tuple[int, ...] = (),
) -> pm.NormalizedAccountInput:
    return pm.NormalizedAccountInput(
        source_kind=source_kind,
        profile_mode=profile_mode,
        username=username,
        stats=stats if stats is not None else {"stars": 500, "moons": 200, "demons": 50},
        icons=icons if icons is not None else {"cube": 1, "ship": 2},
        levels={lv.original_key: lv for lv in levels},
        excluded=excluded,
        manual_hardest=manual_hardest,
        unresolved_slots=unresolved_slots,
    )


def _make_bulk_demons(
    classic_count: int,
    plat_count: int,
    *,
    plat_easy_count: int | None = None,
) -> tuple[pm.NormalizedAccountInput, pm.CatalogSnapshot]:
    """Synthesize classic_count Classic Demons and plat_count Plat Demons."""
    levels: list[pm.NormalizedLevel] = []
    gddl: dict[int, pm.GddlEntry] = {}
    aredl: dict[int, pm.AredlEntry] = {}
    arepl: dict[int, pm.AredlEntry] = {}
    platinfo: dict[int, pm.PlatCatalogEntry] = {}

    for i in range(1, classic_count + 1):
        lid = 100_000 + i
        diff = "Extreme" if i == 1 else "Easy"
        rating = 24.5 if i == 1 else 2.2
        levels.append(_make_level(lid, stars=10, length=3))
        gddl[lid] = pm.GddlEntry(lid, f"Classic-{i}", diff, rating)
        if i == 1:
            aredl[lid] = pm.AredlEntry(lid, f"Classic-{i}", position=500, status="MainList")

    easy_target = plat_count if plat_easy_count is None else plat_easy_count
    for i in range(1, plat_count + 1):
        lid = 500_000 + i
        if i == 1 and plat_easy_count is None:
            diff = "Extreme"
        elif i <= easy_target:
            diff = "Easy"
        else:
            diff = "Medium"
        levels.append(_make_level(lid, stars=10, length=5))
        gddl[lid] = pm.GddlEntry(lid, f"Plat-{i}", diff, None)
        if i == 1 and diff == "Extreme":
            arepl[lid] = pm.AredlEntry(lid, f"Plat-{i}", position=120, status="MainList")
        elif i <= 5:
            platinfo[lid] = pm.PlatCatalogEntry(lid, f"Plat-{i}", "5 - TOUGH", pemonlist=100 + i)

    return _make_account(levels), pm.CatalogSnapshot(
        gddl=gddl, aredl_solo=aredl, arepl=arepl, platinfo=platinfo
    )


def _activity_payload(
    *,
    profile: str = "p1",
    window_kind: str = "rolling168h",
    as_of: str = "2027-01-04T08:30:00.000Z",
    history_available_at: str | None = "2026-12-27T08:30:00.000Z",
    include_history_field: bool = True,
    first_baseline_at: str | None = "2026-12-27T08:30:00.000Z",
    last_disk_at: str | None = "2027-01-04T08:00:00.000Z",
    coverage_flags: list[str] | None = None,
    truncated: bool = False,
    wins: list[dict] | None = None,
    activity: list[dict] | None = None,
    attempt_coverage: dict | None = None,
) -> dict:
    cov: dict = {
        "enabledAt": "2026-12-27T00:25:15.000Z",
        "state": "partial" if (coverage_flags or truncated) else "observed",
        "flags": list(coverage_flags or []),
        "truncated": truncated,
        "omittedRows": 0,
    }
    if include_history_field:
        cov["firstBaselineAt"] = first_baseline_at
        cov["historyAvailableAt"] = history_available_at
        cov["lastDiskAt"] = last_disk_at
    return {
        "schemaVersion": 1,
        "profile": profile,
        "activityVersion": 1,
        "cursor": "cur-1",
        "asOf": as_of,
        "window": {
            "kind": window_kind,
            "start": "2026-12-28T08:30:00.000Z",
            "startInclusive": False,
            "endInclusive": True,
            "dayZone": "+08:00",
            "basis": "server_observed",
        },
        "coverage": cov,
        "macro": None,
        "wins": None if truncated else ([] if wins is None else wins),
        "activity": None if truncated else ([] if activity is None else activity),
        "attemptCoverage": None
        if truncated
        else (
            {
                "candidateKeys": 0,
                "comparableKeys": 0,
                "unknownKeys": 0,
                "overlapKeys": 0,
                "comparableSubtotal": 0,
                "complete": False,
            }
            if attempt_coverage is None
            else attempt_coverage
        ),
    }


# ---------------------------------------------------------------------------
# 1. Mode Expansion Matrix & Collection Thresholds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("classic_n", "plat_n", "use_denom", "expected_layout"),
    [
        (145, 133, True, "dual"),
        (494, 699, True, "dual"),
        (2076, 60, True, "classic_only"),
        (1695, 126, True, "classic_only"),
        (1930, 228, True, "classic_only"),
        (111, 521, True, "plat_only"),
        (13, 254, True, "plat_only"),
        (7623, 445, True, "classic_only"),
        (6661, 691, True, "dual"),
        (3991, 943, True, "dual"),
        (80, 20, True, "dual"),
        (80, 20, False, "dual"),
        (81, 19, True, "classic_only"),
        (81, 19, False, "classic_only"),
        (1000, 3, True, "classic_only"),
        (0, 0, True, "undetermined"),
    ],
)
def test_mode_expansion_matrix(classic_n, plat_n, use_denom, expected_layout):
    account, catalog = _make_bulk_demons(classic_n, plat_n)
    model = pm.build_profile_model(
        account,
        catalog,
        denominators=SAMPLE_DENOMINATORS if use_denom else None,
    )
    assert model.top.layout == expected_layout
    assert model.demon_split.classic.all == classic_n
    assert model.demon_split.plat.all == plat_n
    if expected_layout == "classic_only" and plat_n > 0:
        assert model.top.classic.visible
        assert not model.top.plat.visible
    if (classic_n, plat_n) in ((6661, 691), (3991, 943)):
        assert model.top.plat.expanded_reason == "completion_gte_50pct"


def test_compact_small_sample_and_non_demon_only_empty_profile():
    # Total C+P = 3 (< 5) uses compact mode without padding empty slots.
    account, catalog = _make_bulk_demons(2, 1)
    model = pm.build_profile_model(account, catalog)
    assert model.top.compact is True
    assert model.top.layout == "dual"
    assert len(model.top.classic.entries) == 2
    assert len(model.top.plat.entries) == 1

    # Non-demons only: skips Demon ratio, does not fabricate Demon Top.
    nd_levels = [_make_level(100 + i, stars=5, length=2) for i in range(10)]
    nd_model = pm.build_profile_model(_make_account(nd_levels), pm.CatalogSnapshot())
    assert nd_model.top.layout == "undetermined"
    assert nd_model.non_demon_split.visible is True
    assert nd_model.non_demon_split.classic.counts["hard"] == 10
    assert nd_model.non_demon_split.classic.all == 10
    assert nd_model.gddl_tier_split.visible is False
    assert nd_model.collection.visible is False


def test_collection_thresholds_and_guards():
    # 83/278 (< 30%) hidden; 84/278 (>= 30%) shown even if Plat Top is collapsed.
    acc_83, cat_83 = _make_bulk_demons(1000, 83, plat_easy_count=83)
    m_83 = pm.build_profile_model(acc_83, cat_83, denominators=SAMPLE_DENOMINATORS)
    assert m_83.top.layout == "classic_only"
    assert all(i.mode != "plat" for i in m_83.collection.items)

    acc_84, cat_84 = _make_bulk_demons(1000, 84, plat_easy_count=84)
    m_84 = pm.build_profile_model(acc_84, cat_84, denominators=SAMPLE_DENOMINATORS)
    assert m_84.top.layout == "classic_only"
    assert m_84.collection.visible is True
    plat_easy = [i for i in m_84.collection.items if i.mode == "plat" and i.difficulty == "Easy"]
    assert len(plat_easy) == 1
    assert plat_easy[0].completed == 84
    assert plat_easy[0].denominator == 278

    # Missing denominators hides Collection completely.
    m_no_denom = pm.build_profile_model(acc_84, cat_84, denominators=None)
    assert m_no_denom.collection.visible is False
    assert m_no_denom.collection.hidden_reason == "missing_denominators"

    # The display floor must not alter the upstream snapshot.
    acc_over, cat_over = _make_bulk_demons(0, 279, plat_easy_count=279)
    m_over = pm.build_profile_model(acc_over, cat_over, denominators=SAMPLE_DENOMINATORS)
    item, = m_over.collection.items
    assert (item.completed, item.denominator, item.percent) == (279, 279, 100)
    assert item.is_complete and SAMPLE_DENOMINATORS.plat["Easy"] == 278


# ---------------------------------------------------------------------------
# 2. Deduplication, Entry Counts, Classification, Conflicts & Top Ranking
# ---------------------------------------------------------------------------


def test_deduplication_entry_counts_exclusions_and_official():
    # Same online demon cleared in normal + weekly + gauntlet -> counted ONCE in splits.
    dup_level = _make_level(
        2001,
        stars=10,
        length=3,
        extra_sources={
            "weekly:100005": pm.NormalizedSource(
                "weekly:100005", "weekly", 100005, True, 100, None, 40, 10, 3
            ),
            "gauntlet": pm.NormalizedSource(
                "gauntlet", "gauntlet", None, True, 100, None, 20, 10, 3
            ),
        },
    )
    # Non-demon cleared in daily + gauntlet -> counted ONCE in Non-Demon Split.
    nd_level = _make_level(
        2002,
        stars=7,
        length=2,
        source_key="daily:120",
        extra_sources={
            "gauntlet": pm.NormalizedSource(
                "gauntlet", "gauntlet", None, True, 100, None, 5, 7, 2
            ),
        },
    )
    # Practice 100% only -> NOT completed.
    practice_only = _make_level(
        2003, completed=False, stars=10, length=3, normal_percent=80, practice_percent=100
    )
    # Excluded level -> NOT counted anywhere.
    excluded_level = _make_level(2004, completed=True, excluded=True, stars=10, length=3)
    # Official demon -> tracked in diagnostics, never in online splits.
    official_demon = _make_level(14, namespace="official", stars=14, length=3)
    # Unrated online level (stars=0) -> not in Demon or Non-Demon splits.
    unrated_level = _make_level(2005, stars=0, length=3)

    account = _make_account(
        [dup_level, nd_level, practice_only, excluded_level, official_demon, unrated_level],
        excluded=frozenset({"online:2004"}),
    )
    catalog = pm.CatalogSnapshot(
        gddl={
            2001: pm.GddlEntry(2001, "DupDemon", "Medium", 7.4),
            2003: pm.GddlEntry(2003, "PracticeOnly", "Hard", 12.1),
            2004: pm.GddlEntry(2004, "Excluded", "Extreme", 30.0),
        }
    )
    model = pm.build_profile_model(account, catalog)
    assert model.demon_split.classic.all == 2
    assert model.demon_split.classic.counts["Easy"] == 1
    assert model.demon_split.classic.counts["Medium"] == 1
    assert model.demon_split.weekly.verifiable and model.demon_split.weekly.count == 1
    assert model.demon_split.gauntlet.verifiable and model.demon_split.gauntlet.count == 1
    assert model.non_demon_split.classic.all == 1
    assert model.non_demon_split.classic.counts["harder"] == 1
    assert model.non_demon_split.daily.verifiable and model.non_demon_split.daily.count == 1
    assert model.non_demon_split.gauntlet.verifiable and model.non_demon_split.gauntlet.count == 1
    assert model.diagnostics.official_completed_count == 1
    assert model.diagnostics.unrated_completed_count == 1

    # Unresolved daily/weekly slots mark those entry counts unverifiable.
    account_unresolved = _make_account(
        [dup_level, nd_level], unresolved_slots=(50, 100099)
    )
    m_unres = pm.build_profile_model(account_unresolved, catalog)
    assert not m_unres.demon_split.weekly.verifiable
    assert m_unres.demon_split.weekly.count is None
    assert not m_unres.demon_split.weekly.visible
    assert not m_unres.non_demon_split.daily.verifiable
    assert m_unres.non_demon_split.daily.reason == "unresolved_slots"


def test_missing_metadata_conflicts_and_no_false_inferences():
    # Known 10-star Classic Demon not yet in GDDL -> unclassified demon, NOT non-demon.
    new_demon = _make_level(3001, stars=10, length=3)
    # Missing length + GDDL rating=None + not in Platinfo -> mode stays unknown!
    ambig_demon = _make_level(3002, stars=10, length=None)
    # TPL-only entry with missing stars -> mode plat, category unknown (TPL != Rated).
    tpl_only = _make_level(3003, stars=None, length=None)
    # Conflicting stars across sources (10 vs 9) -> conflict bucket.
    stars_conflict = _make_level(
        3004,
        stars=10,
        length=3,
        extra_sources={
            "daily:99": pm.NormalizedSource(
                "daily:99", "daily", 99, True, 100, None, 10, 9, 3
            )
        },
    )
    # Conflicting length mode across sources (3 vs 5) -> mode unknown.
    mode_conflict = _make_level(
        3005,
        stars=10,
        length=3,
        extra_sources={
            "gauntlet": pm.NormalizedSource(
                "gauntlet", "gauntlet", None, True, 100, None, 10, 10, 5
            )
        },
    )

    catalog = pm.CatalogSnapshot(
        gddl={
            3002: pm.GddlEntry(3002, "NoRatingYet", "Easy", None),
            3005: pm.GddlEntry(3005, "ModeConf", "Hard", 11.2),
        },
        platinfo={
            3003: pm.PlatCatalogEntry(3003, "TplUnrated", "11 - DEADLY", pemonlist=None, tpl=18),
        },
    )
    model = pm.build_profile_model(
        _make_account([new_demon, ambig_demon, tpl_only, stars_conflict, mode_conflict]),
        catalog,
    )
    assert model.demon_split.classic.unclassified == 1
    assert model.demon_split.classic.all == 1
    assert model.non_demon_split.classic.all == 0
    assert model.demon_split.unknown_mode_demons == 2  # 3002 + 3005
    assert model.diagnostics.conflict_level_count == 1  # 3004
    assert model.diagnostics.unknown_level_count == 1  # 3003 (TPL does not prove Rated)


def test_top_ranking_manual_hardest_and_unrated_tpl():
    # Classic candidates: AREDL #50, AREDL #12, unlisted Extreme T26.4, Insane T18.2, Unrated manual.
    # Plat candidates: AREPL #8, Pemon #30, Platinfo Tier 9 (two ties), Unrated TPL #15.
    levels = [
        _make_level(10, stars=10, length=3),
        _make_level(11, stars=10, length=3),
        _make_level(12, stars=10, length=3),
        _make_level(13, stars=10, length=3),
        _make_level(14, stars=0, length=3),  # Unrated Classic
        _make_level(20, stars=10, length=5),
        _make_level(21, stars=10, length=5),
        _make_level(22, stars=10, length=5),
        _make_level(23, stars=10, length=5),
        _make_level(24, stars=0, length=5),  # Unrated Plat on TPL
    ]
    catalog = pm.CatalogSnapshot(
        gddl={
            10: pm.GddlEntry(10, "Aredl50", "Extreme", 27.0),
            11: pm.GddlEntry(11, "Aredl12", "Extreme", 34.5),
            12: pm.GddlEntry(12, "UnlistedEx", "Extreme", 26.4),
            13: pm.GddlEntry(13, "Insane18", "Insane", 18.2),
            20: pm.GddlEntry(20, "Arepl8", "Extreme", None),
            21: pm.GddlEntry(21, "Pemon30", "Insane", None),
            22: pm.GddlEntry(22, "Tier9A", "Hard", None),
            23: pm.GddlEntry(23, "Tier9B", "Hard", None),
        },
        aredl_solo={
            10: pm.AredlEntry(10, "Aredl50", position=50, status="MainList"),
            11: pm.AredlEntry(11, "Aredl12", position=12, status="MainList"),
        },
        arepl={
            20: pm.AredlEntry(20, "Arepl8", position=8, status="MainList"),
        },
        platinfo={
            21: pm.PlatCatalogEntry(21, "Pemon30", "10 - INSANE", pemonlist=30, tpl=40),
            22: pm.PlatCatalogEntry(22, "Tier9A", "9 - CRUEL", pemonlist=None, tpl=None),
            23: pm.PlatCatalogEntry(23, "Tier9B", "9 - CRUEL", pemonlist=None, tpl=None),
            24: pm.PlatCatalogEntry(24, "UnratedTpl", "12 - EXTREME", pemonlist=None, tpl=15),
        },
        unrated_names={14: "My Unrated Challenge"},
    )

    # Pin rated Classic #3 (id=12) via Bot preferences -> deduplicated from slots #2..#4.
    m1 = pm.build_profile_model(
        _make_account(levels),
        catalog,
        preferences=pm.DisplayPreferences(classic_hardest="online:12"),
    )
    assert [e.level_id for e in m1.top.classic.entries] == [12, 11, 10, 13]
    assert m1.top.classic.entries[0].is_manual is True
    assert [e.level_id for e in m1.top.plat.entries] == [20, 21, 22, 23]
    assert m1.top.plat.entries[2].rank_source == "platinfo_tier"
    assert m1.top.plat.entries[2].is_approximate_order is True
    assert m1.top.plat.entries[2].rank_display == "9 - CRUEL"

    # Pin Unrated Plat TPL #15 (id=24) -> shown as #1 Unrated with TPL badge, not counted in Rated P.
    m2 = pm.build_profile_model(
        _make_account(levels),
        catalog,
        preferences=pm.DisplayPreferences(plat_hardest="online:24"),
    )
    assert m2.top.plat.hardest is not None
    assert m2.top.plat.hardest.level_id == 24
    assert m2.top.plat.hardest.is_manual is True
    assert m2.top.plat.hardest.is_unrated is True
    assert m2.top.plat.hardest.rank_display == "TPL #15 · Unrated"
    assert m2.demon_split.plat.all == 4  # Unrated 24 excluded from Rated count!


def test_plat_ranking_really_fun_sorting_and_manual_exclusion_recompute():
    """Section 8 original issue: unranked official Hard Demon becomes auto Hardest,
    beats Tier 1 Easy, shows 'Hard Demon' (no fake Tier 3), and recomputes across
    manual pin / restore / exclude / unexclude."""
    rfs_id = 138530778
    tier1_easy_id = 900001
    anchor_t1 = 900011
    anchor_t3 = 900013
    anchor_t6 = 900016

    catalog = pm.CatalogSnapshot(
        gddl={
            rfs_id: pm.GddlEntry(rfs_id, "Really Fun Sorting", "Hard", None),
            tier1_easy_id: pm.GddlEntry(tier1_easy_id, "Tier1Easy", "Easy", None),
            anchor_t1: pm.GddlEntry(anchor_t1, "AnchorT1", "Easy", None),
            anchor_t3: pm.GddlEntry(anchor_t3, "AnchorT3", "Hard", None),
            anchor_t6: pm.GddlEntry(anchor_t6, "AnchorT6", "Extreme", None),
        },
        arepl={
            anchor_t6: pm.AredlEntry(anchor_t6, "AnchorT6", position=1, status="MainList"),
        },
        platinfo={
            anchor_t6: pm.PlatCatalogEntry(anchor_t6, "AnchorT6", "6 - CHALLENGING", pemonlist=1),
            anchor_t3: pm.PlatCatalogEntry(anchor_t3, "AnchorT3", "3 - MODERATE", pemonlist=20),
            anchor_t1: pm.PlatCatalogEntry(anchor_t1, "AnchorT1", "1 - BEGINNER", pemonlist=50),
            tier1_easy_id: pm.PlatCatalogEntry(tier1_easy_id, "Tier1Easy", "1 - BEGINNER"),
        },
    )

    # 1) Only cleared Really Fun Sorting -> auto Plat Hardest with "Hard Demon".
    only_rfs = _make_account([_make_level(rfs_id, stars=10, length=5)])
    m_solo = pm.build_profile_model(only_rfs, catalog)
    assert m_solo.top.plat.visible is True
    assert m_solo.top.plat.hardest is not None
    assert m_solo.top.plat.hardest.level_id == rfs_id
    assert m_solo.top.plat.hardest.rank_source == "official_difficulty"
    assert m_solo.top.plat.hardest.rank_display == "Hard Demon"
    assert m_solo.top.plat.hardest.is_approximate_order is True

    # 2) Cleared both Really Fun Sorting (Hard) and Tier 1 Easy -> RFS ranks first.
    both_acc = _make_account(
        [
            _make_level(rfs_id, stars=10, length=5),
            _make_level(tier1_easy_id, stars=10, length=5),
        ]
    )
    m_both = pm.build_profile_model(both_acc, catalog)
    assert [e.level_id for e in m_both.top.plat.entries] == [rfs_id, tier1_easy_id]
    assert m_both.top.plat.entries[0].rank_display == "Hard Demon"
    assert m_both.top.plat.entries[1].rank_display == "1 - BEGINNER"

    # 3) Pin Tier 1 Easy manually, then restore auto, then exclude/unexclude RFS.
    m_pinned = pm.build_profile_model(
        both_acc, catalog, preferences=pm.DisplayPreferences(plat_hardest=f"online:{tier1_easy_id}")
    )
    assert [e.level_id for e in m_pinned.top.plat.entries] == [tier1_easy_id, rfs_id]
    m_pin_rfs = pm.build_profile_model(
        both_acc, catalog, preferences=pm.DisplayPreferences(plat_hardest=f"online:{rfs_id}")
    )
    assert m_pin_rfs.top.plat.hardest is not None
    assert m_pin_rfs.top.plat.hardest.rank_display == "Hard Demon"

    excluded_rfs = _make_account(
        [
            _make_level(rfs_id, stars=10, length=5, excluded=True),
            _make_level(tier1_easy_id, stars=10, length=5),
        ],
        excluded=frozenset({f"online:{rfs_id}"}),
    )
    m_excl = pm.build_profile_model(excluded_rfs, catalog)
    assert [e.level_id for e in m_excl.top.plat.entries] == [tier1_easy_id]


def test_plat_ranking_dual_list_merge_order_conflicts_and_degradation():
    """Section 8 merge order: Nextphase sandwiched between Creepy Needle & Withering Gallery,
    Robot King inversion resolved by AREPL, A-only ahead of P-only in gaps/head/tail,
    Legacy ignored, no-overlap fallback, and single-list availability."""
    from xiaozu_bot.plugins.gdaccount.models import plat_ranking as pr

    # IDs for deterministic merge scenarios:
    # A (MainList): HeadA(1), RobotKing(2), Mammoth(3), Intersummisse(4),
    #               CreepyNeedle(5), GapA(6), Withering(7), Walk(8), Deternary(9)
    # Plus LegacyA(10, status="Legacy") which must be ignored.
    # P (Pemonlist): HeadP(1), Mammoth(2) [inverted vs A], RobotKing(3), Intersummisse(4),
    #                CreepyNeedle(5), Nextphase(6), P2(7), Withering(8), Walk(9), PemonTail(10)
    arepl = {
        1: pm.AredlEntry(1, "HeadA", 1, "MainList"),
        2: pm.AredlEntry(2, "RobotKing", 2, "MainList"),
        3: pm.AredlEntry(3, "Mammoth", 3, "MainList"),
        4: pm.AredlEntry(4, "Intersummisse", 4, "MainList"),
        5: pm.AredlEntry(5, "CreepyNeedle", 5, "MainList"),
        6: pm.AredlEntry(6, "GapA", 6, "MainList"),
        7: pm.AredlEntry(7, "Withering", 7, "MainList"),
        8: pm.AredlEntry(8, "Walk", 8, "MainList"),
        9: pm.AredlEntry(9, "DETERNARY", 9, "MainList"),
        10: pm.AredlEntry(10, "LegacyOnly", 1, "Legacy"),
    }
    platinfo = {
        11: pm.PlatCatalogEntry(11, "HeadP", "13 - TERRIFYING", pemonlist=1),
        3: pm.PlatCatalogEntry(3, "Mammoth", "6 - CHALLENGING", pemonlist=2),
        2: pm.PlatCatalogEntry(2, "RobotKing", "6 - CHALLENGING", pemonlist=3),
        4: pm.PlatCatalogEntry(4, "Intersummisse", "6 - CHALLENGING", pemonlist=4),
        5: pm.PlatCatalogEntry(5, "CreepyNeedle", "6 - CHALLENGING", pemonlist=5),
        12: pm.PlatCatalogEntry(12, "Nextphase", "6 - CHALLENGING", pemonlist=6),
        13: pm.PlatCatalogEntry(13, "P2", "6 - CHALLENGING", pemonlist=7),
        7: pm.PlatCatalogEntry(7, "Withering", "6 - CHALLENGING", pemonlist=8),
        8: pm.PlatCatalogEntry(8, "Walk", "6 - CHALLENGING", pemonlist=9),
        14: pm.PlatCatalogEntry(14, "PemonTail", "5 - TOUGH", pemonlist=10),
    }

    idx = pr.build_plat_ranking_index(
        arepl=arepl,
        platinfo=platinfo,
        plat_two_player_ids=frozenset(),
        parse_tier_fn=pm.parse_plat_tier_number,
    )
    ordered = [lid for lid, _ in sorted(idx.merged_positions.items(), key=lambda kv: kv[1])]
    # Head: HeadA before HeadP; RobotKing->Mammoth->Intersummisse follows A;
    # Gap between CreepyNeedle and Withering: GapA then Nextphase then P2;
    # Tail after Walk: DETERNARY then PemonTail; LegacyOnly(10) excluded.
    assert ordered == [1, 11, 2, 3, 4, 5, 6, 12, 13, 7, 8, 9, 14]
    assert 10 not in idx.merged_positions
    assert idx.summary.merge_mode == "merged"
    assert idx.summary.common_count == 6
    assert idx.summary.inversion_count == 1

    # Single list available: AREPL only and Pemonlist only.
    idx_a = pr.build_plat_ranking_index(
        arepl=arepl,
        platinfo={},
        plat_two_player_ids=frozenset(),
        parse_tier_fn=pm.parse_plat_tier_number,
    )
    assert idx_a.summary.merge_mode == "arepl_only"
    assert [lid for lid, _ in sorted(idx_a.merged_positions.items(), key=lambda kv: kv[1])] == [
        1, 2, 3, 4, 5, 6, 7, 8, 9
    ]

    idx_p = pr.build_plat_ranking_index(
        arepl={},
        platinfo=platinfo,
        plat_two_player_ids=frozenset(),
        parse_tier_fn=pm.parse_plat_tier_number,
    )
    assert idx_p.summary.merge_mode == "pemon_only"
    assert [lid for lid, _ in sorted(idx_p.merged_positions.items(), key=lambda kv: kv[1])] == [
        11, 3, 2, 4, 5, 12, 13, 7, 8, 14
    ]

    # Disjoint lists: reuses previous valid merged snapshot when available;
    # otherwise falls back to A-only with degraded_reason and P-only uses Tier.
    disjoint_arepl = {101: pm.AredlEntry(101, "A1", 1, "MainList")}
    disjoint_plat = {202: pm.PlatCatalogEntry(202, "P1", "5 - TOUGH", pemonlist=1)}
    idx_reuse = pr.build_plat_ranking_index(
        arepl=disjoint_arepl,
        platinfo=disjoint_plat,
        plat_two_player_ids=frozenset(),
        parse_tier_fn=pm.parse_plat_tier_number,
        fallback=idx,
    )
    assert idx_reuse.summary.merge_mode == "no_overlap_fallback"
    assert idx_reuse.merged_positions == idx.merged_positions

    idx_no_fb = pr.build_plat_ranking_index(
        arepl=disjoint_arepl,
        platinfo=disjoint_plat,
        plat_two_player_ids=frozenset(),
        parse_tier_fn=pm.parse_plat_tier_number,
    )
    assert idx_no_fb.summary.merge_mode == "no_overlap_arepl_only"
    assert idx_no_fb.summary.degraded_reason == "no_list_overlap"
    assert set(idx_no_fb.merged_positions) == {101}


def test_plat_ranking_calibration_boundaries_pava_and_player_invariance():
    """Section 8 estimation boundaries: Tier 4.5 midpoint, official Extreme Tier 6 easy-end,
    Tier > 13 extrapolation, PAVA inversion fix, missing interior tier interpolation,
    single-tier, cold-start, tie-breaking, and player-pool invariance."""
    from xiaozu_bot.plugins.gdaccount.models import plat_ranking as pr

    # Build a synthetic full catalog with sampled tiers 1, 2, 4, 5, 6, 13 (missing tier 3)
    # and a deliberate small inversion between tier 4 and tier 5 medians to verify PAVA.
    arepl = {
        1: pm.AredlEntry(1, "T13_A", 1, "MainList"),
        2: pm.AredlEntry(2, "T13_B", 2, "MainList"),
        3: pm.AredlEntry(3, "T6_A", 3, "MainList"),
        4: pm.AredlEntry(4, "T6_B", 4, "MainList"),
        5: pm.AredlEntry(5, "T6_C", 5, "MainList"),
    }
    platinfo = {
        1: pm.PlatCatalogEntry(1, "T13_A", "13 - TERRIFYING", pemonlist=1),
        2: pm.PlatCatalogEntry(2, "T13_B", "13 - TERRIFYING", pemonlist=2),
        3: pm.PlatCatalogEntry(3, "T6_A", "6 - CHALLENGING", pemonlist=3),
        4: pm.PlatCatalogEntry(4, "T6_B", "6 - CHALLENGING", pemonlist=4),
        5: pm.PlatCatalogEntry(5, "T6_C", "6 - CHALLENGING", pemonlist=5),
        # Pemon-only anchors below AREPL:
        6: pm.PlatCatalogEntry(6, "T5_A", "5 - TOUGH", pemonlist=6),
        7: pm.PlatCatalogEntry(7, "T4_A", "4 - INTERMEDIATE", pemonlist=10),
        8: pm.PlatCatalogEntry(8, "T2_A", "2 - EASY", pemonlist=20),
        9: pm.PlatCatalogEntry(9, "T1_A", "1 - BEGINNER", pemonlist=30),
        # Unranked levels with real Tiers (including Tier 14 & Tier 15 and conflicting official diff):
        50: pm.PlatCatalogEntry(50, "FutureT14", "14 - BEYOND"),
        51: pm.PlatCatalogEntry(51, "FutureT15", "15 - MYTHIC"),
        52: pm.PlatCatalogEntry(52, "ConflictRealT6", "6 - CHALLENGING"),
        53: pm.PlatCatalogEntry(53, "RealT3", "3 - MODERATE"),
    }
    gddl = {
        50: pm.GddlEntry(50, "FutureT14", "Extreme", None),
        51: pm.GddlEntry(51, "FutureT15", "Extreme", None),
        52: pm.GddlEntry(52, "ConflictRealT6", "Easy", None),  # official Easy vs real Tier 6!
        53: pm.GddlEntry(53, "RealT3", "Hard", None),
        60: pm.GddlEntry(60, "OfficialExtreme", "Extreme", None),
        61: pm.GddlEntry(61, "OfficialInsane", "Insane", None),
        62: pm.GddlEntry(62, "OfficialHard", "Hard", None),
        63: pm.GddlEntry(63, "OfficialUnknown", None, None),
    }
    catalog = pm.CatalogSnapshot(gddl=gddl, arepl=arepl, platinfo=platinfo)
    idx = catalog.get_plat_ranking()

    # Tier 15 < Tier 14 < AREPL #1 (1.0) < Tier 13 median (1.5)
    pos_15 = idx.map_tier(15.0)
    pos_14 = idx.map_tier(14.0)
    assert pos_15 is not None and pos_14 is not None
    assert pos_15 < pos_14 < 1.0 < idx.tier_positions[13]

    # Missing interior Tier 3 interpolated between Tier 2 and Tier 4; Tier 4.5 midpoint of 4 & 5.
    pos_3 = idx.map_tier(3.0)
    pos_45 = idx.map_official_difficulty("Insane")
    assert pos_3 == pytest.approx((idx.tier_positions[2] + idx.tier_positions[4]) / 2)
    assert pos_45 == pytest.approx((idx.tier_positions[4] + idx.tier_positions[5]) / 2)

    # Official Extreme sits at Tier 6 easy-end (max sample pos = 5.0), strictly after
    # real Tier 6 median (4.0) and after real AREPL #5 (pos = 5.0, higher evidence priority).
    assert idx.official_extreme_pos == 5.0
    assert idx.map_official_difficulty("Extreme") == 5.0

    # Tie-break & real Tier not clipped by official Easy:
    # 51 (T15) -> 50 (T14) -> 52 (real T6 @ 4.0 despite official Easy) -> 5 (AREPL #5 @ 5.0) -> 60 (Official Extreme @ 5.0)
    levels_a = [_make_level(i, stars=10, length=5) for i in (50, 51, 52, 5, 60)]
    m_a = pm.build_profile_model(_make_account(levels_a), catalog)
    assert [e.level_id for e in m_a.top.plat.entries] == [51, 50, 52, 5, 60]
    assert m_a.top.plat.entries[4].rank_display == "Extreme Demon"

    # Real Tier 3 ties Official Hard (ref 3.0) on position -> real Tier wins by evidence priority.
    levels_tie = [_make_level(i, stars=10, length=5) for i in (53, 62, 61, 63)]
    m_tie = pm.build_profile_model(_make_account(levels_tie), catalog)
    assert [e.level_id for e in m_tie.top.plat.entries] == [61, 53, 62, 63]
    assert m_tie.top.plat.entries[3].rank_source == "plat_unranked"
    assert m_tie.top.plat.entries[3].rank_display is None

    # Player invariance: adding unrelated clears never changes relative order of 61 vs 53.
    levels_extra = levels_tie + [_make_level(i, stars=10, length=5) for i in (8, 9)]
    m_extra = pm.build_profile_model(_make_account(levels_extra), catalog)
    ids_extra = [e.level_id for e in m_extra.top.plat.entries]
    assert ids_extra.index(61) < ids_extra.index(53) < ids_extra.index(62)

    # PAVA weighted monotonicity: inverted medians (tier 2 easier pos 5 vs tier 3 harder pos 15)
    # must collapse to non-increasing positions.
    pava_arepl = {i: pm.AredlEntry(i, f"L{i}", i, "MainList") for i in range(1, 5)}
    pava_plat = {
        1: pm.PlatCatalogEntry(1, "L1", "2 - EASY", pemonlist=1),
        2: pm.PlatCatalogEntry(2, "L2", "3 - MODERATE", pemonlist=2),
        3: pm.PlatCatalogEntry(3, "L3", "3 - MODERATE", pemonlist=3),
        4: pm.PlatCatalogEntry(4, "L4", "3 - MODERATE", pemonlist=4),
    }
    pava_idx = pr.build_plat_ranking_index(
        arepl=pava_arepl,
        platinfo=pava_plat,
        plat_two_player_ids=frozenset(),
        parse_tier_fn=pm.parse_plat_tier_number,
    )
    assert pava_idx.tier_positions[2] >= pava_idx.tier_positions[3]

    # Single sampled tier & cold-start (no calibration samples).
    single_idx = pr.build_plat_ranking_index(
        arepl={1: pm.AredlEntry(1, "S1", 1, "MainList")},
        platinfo={1: pm.PlatCatalogEntry(1, "S1", "5 - TOUGH", pemonlist=1)},
        plat_two_player_ids=frozenset(),
        parse_tier_fn=pm.parse_plat_tier_number,
    )
    assert single_idx.map_tier(6.0) < single_idx.map_tier(5.0) < single_idx.map_tier(4.0)

    cold_catalog = pm.CatalogSnapshot(
        gddl={
            70: pm.GddlEntry(70, "ColdHard", "Hard", None),
            71: pm.GddlEntry(71, "ColdEasy", "Easy", None),
            72: pm.GddlEntry(72, "ColdTier5", "Insane", None),
        },
        platinfo={72: pm.PlatCatalogEntry(72, "ColdTier5", "5 - TOUGH")},
    )
    m_cold = pm.build_profile_model(
        _make_account([_make_level(i, stars=10, length=5) for i in (70, 71, 72)]),
        cold_catalog,
    )
    assert [e.level_id for e in m_cold.top.plat.entries] == [72, 70, 71]


def test_plat_ranking_four_easy_demons_and_two_player_mode_switching():
    """Section 2.3 & 8: Four Easy Demon regressions and Duo <-> Solo switching without borrowing."""
    # Ambidexter (114697399): Duo -> Tier 5, Solo -> AREPL #31.
    # Ice Climbers (99076862): Duo -> unordered tail "2P", Solo -> AREPL #40.
    # 4 Easy Demons: Maethrillian (Pemon #517), Third Axis (Pemon #516),
    # Mountain Roof (official Easy), Zafield (official Easy).
    catalog = pm.CatalogSnapshot(
        gddl={
            114697399: pm.GddlEntry(114697399, "Ambidexter", "Extreme", None),
            99076862: pm.GddlEntry(99076862, "Ice Climbers", "Extreme", None),
            98222333: pm.GddlEntry(98222333, "Maethrillian", "Easy", None),
            100890827: pm.GddlEntry(100890827, "Third Axis", "Easy", None),
            106440422: pm.GddlEntry(106440422, "Mountain Roof", "Easy", None),
            130436879: pm.GddlEntry(130436879, "Zafield", "Easy", None),
            500: pm.GddlEntry(500, "AnchorT6", "Extreme", None),
            501: pm.GddlEntry(501, "AnchorT5", "Insane", None),
            502: pm.GddlEntry(502, "AnchorT1", "Easy", None),
        },
        arepl={
            114697399: pm.AredlEntry(114697399, "Ambidexter", 31, "MainList"),
            99076862: pm.AredlEntry(99076862, "Ice Climbers", 40, "MainList"),
            500: pm.AredlEntry(500, "AnchorT6", 100, "MainList"),
        },
        platinfo={
            114697399: pm.PlatCatalogEntry(114697399, "Ambidexter", "9 - CRUEL", pemonlist=31),
            99076862: pm.PlatCatalogEntry(99076862, "Ice Climbers", "8 - FORMIDABLE", pemonlist=40),
            500: pm.PlatCatalogEntry(500, "AnchorT6", "6 - CHALLENGING", pemonlist=100),
            501: pm.PlatCatalogEntry(501, "AnchorT5", "5 - TOUGH", pemonlist=250),
            502: pm.PlatCatalogEntry(502, "AnchorT1", "1 - BEGINNER", pemonlist=500),
            100890827: pm.PlatCatalogEntry(100890827, "Third Axis", None, pemonlist=516),
            98222333: pm.PlatCatalogEntry(98222333, "Maethrillian", None, pemonlist=517),
        },
    )

    # 1) Four Easy Demons use exact expected sources (never challenge Tiers).
    four_acc = _make_account(
        [_make_level(i, stars=10, length=5) for i in (98222333, 100890827, 106440422, 130436879)]
    )
    m_four = pm.build_profile_model(four_acc, catalog)
    by_id = {e.level_id: e for e in m_four.top.plat.entries}
    assert by_id[100890827].rank_source == "pemonlist"
    assert by_id[100890827].rank_display == "Pemon #516"
    assert by_id[98222333].rank_source == "pemonlist"
    assert by_id[98222333].rank_display == "Pemon #517"
    assert by_id[106440422].rank_source == "official_difficulty"
    assert by_id[106440422].rank_display == "Easy Demon"
    assert by_id[130436879].rank_source == "official_difficulty"
    assert by_id[130436879].rank_display == "Easy Demon"

    # 2) Default Duo -> Ambidexter uses Duo Tier 5 (behind AnchorT6 AREPL #100),
    # Ice Climbers enters unordered tail as "2P" (behind official Easy).
    duo_acc = _make_account(
        [_make_level(i, stars=10, length=5) for i in (500, 114697399, 106440422, 99076862)]
    )
    m_duo = pm.build_profile_model(duo_acc, catalog)
    assert [e.level_id for e in m_duo.top.plat.entries] == [500, 114697399, 106440422, 99076862]
    assert m_duo.top.plat.entries[1].rank_display == "2P · 5 - TOUGH"
    assert m_duo.top.plat.entries[3].rank_display == "2P"
    assert m_duo.top.plat.entries[3].rank_source == "two_player_unranked"

    # 3) Declare Solo on both -> Ambidexter (#31) and Ice Climbers (#40) jump ahead of AnchorT6 (#100).
    solo_acc = pm.replace(
        duo_acc, solo_levels=frozenset({"online:114697399", "online:99076862"})
    )
    m_solo = pm.build_profile_model(solo_acc, catalog)
    assert [e.level_id for e in m_solo.top.plat.entries] == [114697399, 99076862, 500, 106440422]
    assert m_solo.top.plat.entries[0].rank_display == "Solo · AREPL #31"
    assert m_solo.top.plat.entries[1].rank_display == "Solo · AREPL #40"

    # 4) Revoking Solo returns to exact Duo result.
    m_revoked = pm.build_profile_model(duo_acc, catalog)
    assert [e.level_id for e in m_revoked.top.plat.entries] == [500, 114697399, 106440422, 99076862]


# ---------------------------------------------------------------------------
# 3. GDDL Tier Split & Plan C Log Bar Formula
# ---------------------------------------------------------------------------


def test_gddl_tier_split_columns_and_log_bar_widths():
    # Check exact pixel targets from docs/PROFILE.md (8 columns, M=1054, W=103).
    samples = [0, 1, 3, 10, 100, 500, 1000, 1054]
    widths = [pm.log_bar_width(n, 1054, 103) for n in samples]
    assert widths == [0, 15, 26, 41, 71, 93, 102, 103]

    # T1, T3, T25 -> 5 columns (1..25), trailing empty columns 6..8 trimmed, zero middle cells kept.
    levels = [
        _make_level(1, stars=10, length=3),
        _make_level(2, stars=10, length=3),
        _make_level(3, stars=10, length=3),
        _make_level(4, stars=10, length=3),  # Untiered Classic Demon
        _make_level(5, stars=10, length=5),  # Plat Demon (never enters GDDL Tier Split)
    ]
    catalog = pm.CatalogSnapshot(
        gddl={
            1: pm.GddlEntry(1, "L1", "Easy", 1.2),
            2: pm.GddlEntry(2, "L2", "Easy", 2.8),
            3: pm.GddlEntry(3, "L3", "Extreme", 24.6),
            4: pm.GddlEntry(4, "L4", "Hard", None),
            5: pm.GddlEntry(5, "P5", "Easy", 5.0),
        }
    )
    model = pm.build_profile_model(_make_account(levels), catalog)
    ts = model.gddl_tier_split
    assert ts.visible is True
    assert ts.tiered_total == 3
    assert ts.untiered_classic_demons == 1
    assert ts.max_tier == 25
    assert ts.column_count == 5
    assert len(ts.columns[-1]) == 5
    assert ts.columns[0][1].tier == 2 and ts.columns[0][1].is_zero is True

    # Max tier 39 -> 8 columns, last column has 4 tiers (T36..T39).
    lv39 = [_make_level(99, stars=10, length=3)]
    cat39 = pm.CatalogSnapshot(gddl={99: pm.GddlEntry(99, "Top1", "Extreme", 39.0)})
    ts39 = pm.build_profile_model(_make_account(lv39), cat39).gddl_tier_split
    assert ts39.column_count == 8
    assert [c.tier for c in ts39.columns[-1]] == [36, 37, 38, 39]


# ---------------------------------------------------------------------------
# 4. 8-Day (192h) Gate Boundaries & v6/v7 Compatibility
# ---------------------------------------------------------------------------


def test_eight_day_gate_exact_boundaries_and_v6_fallback():
    account, catalog = _make_bulk_demons(10, 0)

    # 191h 59m 59.999s -> blocked, static profile still works!
    before_gate = _activity_payload(
        history_available_at="2026-12-27T08:30:00.000Z",
        as_of="2027-01-04T08:29:59.999Z",
    )
    m_before = pm.build_profile_model(account, catalog, activity_view=before_gate)
    assert m_before.history_gate.eligible is False
    assert m_before.history_gate.status == "warming_up_8d"
    assert m_before.history_gate.remaining_seconds == 1
    assert m_before.last_7_days.visible is False
    assert m_before.demon_split.classic.deltas is None
    assert m_before.demon_split.classic.all == 10

    # Exact 192h 00m 00.000s -> open!
    at_gate = _activity_payload(
        history_available_at="2026-12-27T08:30:00.000Z",
        as_of="2027-01-04T08:30:00.000Z",
    )
    m_at = pm.build_profile_model(account, catalog, activity_view=at_gate)
    assert m_at.history_gate.eligible is True
    assert m_at.history_gate.status == "open"
    assert m_at.history_gate.remaining_seconds == 0
    assert m_at.demon_split.delta_status == "confirmed_zero"

    # Server v6 (no historyAvailableAt field at all) -> hidden, static works!
    v6_payload = _activity_payload(include_history_field=False)
    m_v6 = pm.build_profile_model(account, catalog, activity_view=v6_payload)
    assert m_v6.history_gate.eligible is False
    assert m_v6.history_gate.reason == "missing_history_available_at"
    assert m_v6.demon_split.classic.all == 10

    # Server v7 with historyAvailableAt=None (no valid disk baseline yet).
    v7_null = _activity_payload(history_available_at=None, first_baseline_at=None)
    m_null = pm.build_profile_model(account, catalog, activity_view=v7_null)
    assert m_null.history_gate.status == "awaiting_first_baseline"

    # Wrong window kind (rolling252h) -> never displayed as Last 7 Days.
    w252 = _activity_payload(window_kind="rolling252h")
    m_252 = pm.build_profile_model(account, catalog, activity_view=w252)
    assert m_252.history_gate.status == "unsupported_window"

    # Truncated payload -> 7d modules hidden cleanly.
    trunc = _activity_payload(truncated=True)
    m_trunc = pm.build_profile_model(account, catalog, activity_view=trunc)
    assert m_trunc.history_gate.status == "truncated"
    assert m_trunc.last_7_days.visible is False


# ---------------------------------------------------------------------------
# 5. 7-Day Strict New Clears (+7 Days) & Legend Placement
# ---------------------------------------------------------------------------


def test_7d_strict_wins_reclassification_and_non_demon_threshold():
    levels = [
        _make_level(101, stars=10, length=3),
        _make_level(102, stars=10, length=3),
        _make_level(103, stars=10, length=3),
        _make_level(104, stars=10, length=3, excluded=True),
        *[_make_level(1000 + i, stars=4, length=2) for i in range(26)],
    ]
    catalog = pm.CatalogSnapshot(
        gddl={
            # Simulate difficulty change: 101 is now Easy Demon in current GDDL.
            101: pm.GddlEntry(101, "Reclassified", "Easy", 3.1),
            102: pm.GddlEntry(102, "SnapOnly", "Medium", 6.2),
            103: pm.GddlEntry(103, "Corrob", "Hard", 11.4),
            104: pm.GddlEntry(104, "ExcludedWin", "Extreme", 29.0),
        }
    )
    account = _make_account(levels, excluded=frozenset({"online:104"}))

    # 25 non-demons -> hidden; duplicate win on 101 -> counted once; snapshot_only/corroborated ignored.
    wins_25 = [
        {"namespace": "online", "id": 101, "source": "normal", "evidence": "play_report", "stars": 10, "length": 3},
        {"namespace": "online", "id": 101, "source": "daily", "evidence": "play_report", "stars": 10, "length": 3},
        {"namespace": "online", "id": 102, "source": "normal", "evidence": "snapshot_only", "stars": 10, "length": 3},
        {"namespace": "online", "id": 103, "source": "normal", "evidence": "corroborated", "stars": 10, "length": 3},
        {"namespace": "online", "id": 104, "source": "normal", "evidence": "play_report", "stars": 10, "length": 3},
        *[
            {"namespace": "online", "id": 1000 + i, "source": "normal", "evidence": "play_report", "stars": 4, "length": 2}
            for i in range(25)
        ],
    ]
    m25 = pm.build_profile_model(
        account, catalog, activity_view=_activity_payload(wins=wins_25)
    )
    assert m25.demon_split.delta_visible is True
    assert m25.demon_split.classic.deltas == {"Easy": 1, "Medium": 0, "Hard": 0, "Insane": 0, "Extreme": 0}
    assert m25.demon_split.classic.all_delta == 1
    assert m25.diagnostics.ignored_non_strict_wins == 2
    assert m25.non_demon_split.delta_total == 25
    assert m25.non_demon_split.delta_visible is False
    assert m25.non_demon_split.delta_status == "below_threshold"
    # Last 7 Days is hidden, so legend attaches to Demon Split!
    assert m25.seven_day_legend_anchor == "demon_split"

    # 26 non-demons -> shown!
    wins_26 = [
        *wins_25,
        {"namespace": "online", "id": 1025, "source": "normal", "evidence": "play_report", "stars": 4, "length": 2},
    ]
    m26 = pm.build_profile_model(
        account, catalog, activity_view=_activity_payload(wins=wins_26)
    )
    assert m26.non_demon_split.delta_total == 26
    assert m26.non_demon_split.delta_visible is True
    assert m26.non_demon_split.classic.deltas["hard"] == 26


# ---------------------------------------------------------------------------
# 6. 7-Day Attempts Focus (Complete, Partial, No PB, Overlap, Rollback, Cross-Source)
# ---------------------------------------------------------------------------


def test_7d_attempts_complete_coverage_and_no_pb():
    levels = [
        _make_level(401, completed=False, stars=10, length=3, normal_percent=53),
        _make_level(402, completed=False, stars=10, length=5, normal_percent=None),
    ]
    catalog = pm.CatalogSnapshot(
        gddl={
            401: pm.GddlEntry(401, "Diamond Disco", "Extreme", 24.0),
            402: pm.GddlEntry(402, "Plat Grind", "Extreme", None),
        }
    )
    act = _activity_payload(
        activity=[
            {
                "namespace": "online",
                "id": 401,
                "source": "normal",
                "slot": None,
                "stars": 10,
                "length": 3,
                "normal": {"before": 53, "best": 53, "raised": False},
                "practice": {"before": 100, "best": 100, "raised": False},
                "attempts": [{"device": "d1", "insideDelta": 1826, "flags": []}],
                "flags": [],
            },
            {
                "namespace": "online",
                "id": 402,
                "source": "normal",
                "slot": None,
                "stars": 10,
                "length": 5,
                "normal": {"before": None, "best": None, "raised": None},
                "practice": {"before": None, "best": None, "raised": None},
                "attempts": [{"device": "d1", "insideDelta": 745, "flags": []}],
                "flags": [],
            },
        ],
        attempt_coverage={
            "candidateKeys": 3,
            "comparableKeys": 3,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 3000,
            "complete": True,
        },
    )
    model = pm.build_profile_model(_make_account(levels), catalog, activity_view=act)
    l7 = model.last_7_days
    assert l7.visible is True
    assert l7.layout == "dual_row"
    assert l7.coverage_mode == "complete"
    assert l7.share_available is True
    assert [c.level_id for c in l7.cards] == [401, 402]
    assert l7.cards[0].attempts_delta == 1826
    assert l7.cards[0].pb_raised is False
    assert l7.cards[0].normal_pb == 53 and l7.cards[0].show_pb_bar is True
    assert l7.cards[0].share == pytest.approx(1826 / 3000)
    assert l7.cards[1].mode == "plat"
    assert l7.cards[1].normal_pb is None and l7.cards[1].show_pb_bar is False
    assert model.seven_day_legend_anchor == "last_7_days"

    # Dispersed: 30 levels x 100 attempts each (3.3% < 20%) -> hidden.
    dispersed_items = [
        {
            "namespace": "online",
            "id": 600 + i,
            "source": "normal",
            "slot": None,
            "stars": 10,
            "length": 3,
            "normal": {"before": 20, "best": 20, "raised": False},
            "attempts": [{"device": "d1", "insideDelta": 100, "flags": []}],
            "flags": [],
        }
        for i in range(30)
    ]
    m_disp = pm.build_profile_model(
        _make_account([]),
        catalog,
        activity_view=_activity_payload(
            activity=dispersed_items,
            attempt_coverage={
                "candidateKeys": 30,
                "comparableKeys": 30,
                "unknownKeys": 0,
                "overlapKeys": 0,
                "comparableSubtotal": 3000,
                "complete": True,
            },
        ),
    )
    assert m_disp.last_7_days.visible is False
    assert m_disp.last_7_days.status == "confirmed_empty"
    assert m_disp.last_7_days.below_threshold_levels == 30


def test_7d_attempts_partial_overlap_rollback_bulk_barrier_and_cross_source():
    catalog = pm.CatalogSnapshot(
        gddl={
            701: pm.GddlEntry(701, "ExactPartial", "Extreme", 25.0),
            702: pm.GddlEntry(702, "LowerBoundPartial", "Extreme", 26.0),
            703: pm.GddlEntry(703, "CrossDeviceOverlap", "Extreme", 27.0),
            704: pm.GddlEntry(704, "RollbackReset", "Extreme", 28.0),
            705: pm.GddlEntry(705, "CrossSourceLevel", "Insane", 17.0),
            706: pm.GddlEntry(706, "AmbiguousNonNormal", "Hard", 12.0),
        }
    )
    act = _activity_payload(
        coverage_flags=["missing_base", "overlap", "reset"],
        activity=[
            # Exact insideDelta in partial coverage -> kept without share.
            {
                "namespace": "online",
                "id": 701,
                "source": "normal",
                "slot": None,
                "stars": 10,
                "length": 3,
                "normal": {"before": 40, "best": 40, "raised": False},
                "attempts": [{"device": "d1", "insideDelta": 900, "flags": []}],
                "flags": [],
            },
            # Lower-bound insideDelta (straddles_start) -> kept with is_lower_bound=True, no share.
            {
                "namespace": "online",
                "id": 702,
                "source": "normal",
                "slot": None,
                "stars": 10,
                "length": 3,
                "normal": {"before": 10, "best": 25, "raised": True},
                "attempts": [{"device": "d1", "insideDelta": 1500, "flags": ["straddles_start"]}],
                "flags": [],
            },
            # Multi-device overlap -> MUST be rejected (never summed or picked).
            {
                "namespace": "online",
                "id": 703,
                "source": "normal",
                "slot": None,
                "stars": 10,
                "length": 3,
                "attempts": [
                    {"device": "d1", "insideDelta": 2000, "flags": []},
                    {"device": "d2", "insideDelta": 1800, "flags": []},
                ],
                "flags": ["overlap"],
            },
            # Rollback / reset -> insideDelta is None -> rejected.
            {
                "namespace": "online",
                "id": 704,
                "source": "normal",
                "slot": None,
                "stars": 10,
                "length": 3,
                "attempts": [{"device": "d1", "insideDelta": None, "flags": ["reset"]}],
                "flags": ["reset"],
            },
            # Same original level across normal + weekly -> NEVER sum (600 + 500 != 1100); only normal (600).
            {
                "namespace": "online",
                "id": 705,
                "source": "normal",
                "slot": None,
                "stars": 10,
                "length": 3,
                "attempts": [{"device": "d1", "insideDelta": 600, "flags": []}],
                "flags": [],
            },
            {
                "namespace": "online",
                "id": 705,
                "source": "weekly",
                "slot": 100010,
                "stars": 10,
                "length": 3,
                "attempts": [{"device": "d1", "insideDelta": 500, "flags": []}],
                "flags": [],
            },
            # Two non-normal sources without normal -> rejected as ambiguous.
            {
                "namespace": "online",
                "id": 706,
                "source": "weekly",
                "slot": 100011,
                "stars": 10,
                "length": 3,
                "attempts": [{"device": "d1", "insideDelta": 3000, "flags": []}],
                "flags": [],
            },
            {
                "namespace": "online",
                "id": 706,
                "source": "gauntlet",
                "slot": None,
                "stars": 10,
                "length": 3,
                "attempts": [{"device": "d1", "insideDelta": 2000, "flags": []}],
                "flags": [],
            },
        ],
        attempt_coverage={
            "candidateKeys": 8,
            "comparableKeys": 5,
            "unknownKeys": 1,
            "overlapKeys": 2,
            "comparableSubtotal": 8500,
            "complete": False,
        },
    )
    m = pm.build_profile_model(_make_account([]), catalog, activity_view=act)
    l7 = m.last_7_days
    assert l7.visible is True
    assert l7.coverage_mode == "partial"
    assert l7.share_available is False
    # Under A2+A3: 706 picks max single source (weekly 3000 >= 20% of 8500) as
    # lower_bound without summing 3000+2000; 702 (1500), 701 (900), 705 (600)
    # are all < 20% of 8500 so partial coverage does not admit them.
    assert [c.level_id for c in l7.cards] == [706]
    assert l7.cards[0].attempts_delta == 3000
    assert l7.cards[0].source == "weekly"
    assert l7.cards[0].is_lower_bound is True and l7.cards[0].delta_kind == "lower_bound"
    assert l7.cards[0].multi_source_not_summed is True
    assert l7.cards[0].share is None
    assert l7.rejected_overlap_levels == 1
    assert l7.rejected_unreliable_levels == 1
    assert l7.rejected_ambiguous_multi_source == 0
    assert l7.below_threshold_levels == 3

    # Verify exact (701) and straddles_start lower-bound (702) cards are admitted
    # under partial coverage once they meet the 20% subtotal floor, with share=None.
    act_partial_pass = _activity_payload(
        coverage_flags=["missing_base"],
        activity=[item for item in act["activity"] if item["id"] in (701, 702)],
        attempt_coverage={
            "candidateKeys": 3,
            "comparableKeys": 2,
            "unknownKeys": 1,
            "overlapKeys": 0,
            "comparableSubtotal": 2400,
            "complete": False,
        },
    )
    m_partial = pm.build_profile_model(_make_account([]), catalog, activity_view=act_partial_pass)
    assert [c.level_id for c in m_partial.last_7_days.cards] == [702, 701]
    assert m_partial.last_7_days.cards[0].is_lower_bound is True
    assert m_partial.last_7_days.cards[0].share is None
    assert m_partial.last_7_days.cards[1].is_lower_bound is False
    assert m_partial.last_7_days.cards[1].share is None

    # Verify cross-source 705 is NOT summed when it ranks in top 2, and marks lower_bound.
    act_705 = _activity_payload(
        coverage_flags=["missing_base"],
        activity=[item for item in act["activity"] if item["id"] == 705],
        attempt_coverage={
            "candidateKeys": 2,
            "comparableKeys": 2,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 1100,
            "complete": False,
        },
    )
    m_705 = pm.build_profile_model(_make_account([]), catalog, activity_view=act_705)
    assert len(m_705.last_7_days.cards) == 1
    assert m_705.last_7_days.cards[0].attempts_delta == 600
    assert m_705.last_7_days.cards[0].is_lower_bound is True
    assert m_705.last_7_days.cards[0].multi_source_not_summed is True
    assert m_705.last_7_days.share_available is False

    # bulk_barrier hides Last 7 Days entirely.
    act_bulk = _activity_payload(
        coverage_flags=["bulk_barrier"],
        activity=act["activity"][:1],
        attempt_coverage={
            "candidateKeys": 1,
            "comparableKeys": 1,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": None,
            "complete": False,
        },
    )
    m_bulk = pm.build_profile_model(_make_account([]), catalog, activity_view=act_bulk)
    assert m_bulk.last_7_days.visible is False
    assert m_bulk.last_7_days.hidden_reason == "bulk_barrier"


def test_7d_a1_excluded_focus_keeps_card_and_uses_effective_pb():
    # A1: Exclusion suppresses 7d win deltas but retains real focus activity
    # and full denominator, while using effective/corrected PB instead of raw 100%.
    levels = [
        _make_level(801, completed=True, excluded=True, stars=10, length=3, normal_percent=None),
        _make_level(802, completed=True, excluded=True, stars=10, length=3, normal_percent=67),
    ]
    catalog = pm.CatalogSnapshot(
        gddl={
            801: pm.GddlEntry(801, "ExcludedRaw100", "Extreme", 25.0),
            802: pm.GddlEntry(802, "ExcludedCorrected67", "Extreme", 26.0),
        }
    )
    account = _make_account(levels, excluded=frozenset({"online:801", "online:802"}))
    act = _activity_payload(
        wins=[
            {"namespace": "online", "id": 801, "source": "normal", "evidence": "play_report", "stars": 10, "length": 3},
            {"namespace": "online", "id": 802, "source": "normal", "evidence": "play_report", "stars": 10, "length": 3},
        ],
        activity=[
            {
                "namespace": "online",
                "id": 801,
                "source": "normal",
                "stars": 10,
                "length": 3,
                "normal": {"before": 50, "best": 100, "raised": True},
                "attempts": [{"device": "d1", "insideDelta": 300, "flags": []}],
                "flags": [],
            },
            {
                "namespace": "online",
                "id": 802,
                "source": "normal",
                "stars": 10,
                "length": 3,
                "normal": {"before": 40, "best": 100, "raised": True},
                "attempts": [{"device": "d1", "insideDelta": 250, "flags": []}],
                "flags": [],
            },
        ],
        attempt_coverage={
            "candidateKeys": 2,
            "comparableKeys": 2,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 550,
            "complete": True,
        },
    )
    model = pm.build_profile_model(account, catalog, activity_view=act)
    assert model.demon_split.delta_visible is False
    assert [c.level_id for c in model.last_7_days.cards] == [801, 802]
    assert model.last_7_days.comparable_subtotal == 550
    c801, c802 = model.last_7_days.cards
    assert c801.normal_pb is None and c801.show_pb_bar is False and c801.pb_raised is None
    assert c802.normal_pb == 67 and c802.show_pb_bar is True and c802.pb_raised is None


def test_7d_a2_multi_source_picks_max_lower_bound_and_disables_exact_share():
    # A2 repro: Normal 250 + Daily 1000 on same original level -> pick Daily 1000
    # as lower_bound, never report misleading 20% share.
    catalog = pm.CatalogSnapshot(
        gddl={
            811: pm.GddlEntry(811, "MultiSourceMain", "Insane", 16.0),
            812: pm.GddlEntry(812, "SameWeekOther", "Hard", 11.0),
        }
    )
    act = _activity_payload(
        activity=[
            {
                "namespace": "online",
                "id": 811,
                "source": "normal",
                "stars": 10,
                "length": 3,
                "normal": {"before": 40, "best": 55, "raised": True},
                "attempts": [{"device": "d1", "insideDelta": 250, "flags": []}],
                "flags": [],
            },
            {
                "namespace": "online",
                "id": 811,
                "source": "daily",
                "slot": 2001,
                "stars": 10,
                "length": 3,
                "attempts": [{"device": "d1", "insideDelta": 1000, "flags": []}],
                "flags": [],
            },
            {
                "namespace": "online",
                "id": 812,
                "source": "normal",
                "stars": 10,
                "length": 3,
                "normal": {"before": 10, "best": 30, "raised": True},
                "attempts": [{"device": "d1", "insideDelta": 400, "flags": []}],
                "flags": [],
            },
        ],
        attempt_coverage={
            "candidateKeys": 3,
            "comparableKeys": 3,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 1650,
            "complete": True,
        },
    )
    model = pm.build_profile_model(_make_account([]), catalog, activity_view=act)
    l7 = model.last_7_days
    assert l7.visible is True
    assert l7.share_available is False
    assert [c.level_id for c in l7.cards] == [811, 812]
    assert l7.cards[0].attempts_delta == 1000
    assert l7.cards[0].source == "daily"
    assert l7.cards[0].is_lower_bound is True
    assert l7.cards[0].multi_source_not_summed is True
    assert l7.cards[0].share is None
    assert l7.cards[1].is_lower_bound is False
    assert l7.cards[1].share is None

    # Exact tie across normal + daily prefers normal while staying lower_bound.
    act_tie = _activity_payload(
        activity=[
            {
                "namespace": "online",
                "id": 811,
                "source": "daily",
                "slot": 2001,
                "stars": 10,
                "length": 3,
                "attempts": [{"device": "d1", "insideDelta": 500, "flags": []}],
                "flags": [],
            },
            {
                "namespace": "online",
                "id": 811,
                "source": "normal",
                "stars": 10,
                "length": 3,
                "attempts": [{"device": "d1", "insideDelta": 500, "flags": []}],
                "flags": [],
            },
        ],
        attempt_coverage={
            "candidateKeys": 2,
            "comparableKeys": 2,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 1000,
            "complete": True,
        },
    )
    m_tie = pm.build_profile_model(_make_account([]), catalog, activity_view=act_tie)
    assert len(m_tie.last_7_days.cards) == 1
    assert m_tie.last_7_days.cards[0].source == "normal"
    assert m_tie.last_7_days.cards[0].is_lower_bound is True
    assert m_tie.last_7_days.share_available is False


def test_7d_a3_partial_coverage_never_loosens_share_filter():
    # A3 repro: 30 levels x 100 attempts + 1 missing_attempts row must still
    # produce 0 cards, and lower-bound rows below 20% of subtotal are rejected.
    dispersed_items = [
        {
            "namespace": "online",
            "id": 8200 + i,
            "source": "normal",
            "stars": 10,
            "length": 3,
            "attempts": [{"device": "d1", "insideDelta": 100, "flags": []}],
            "flags": [],
        }
        for i in range(30)
    ]
    dispersed_items.append(
        {
            "namespace": "online",
            "id": 8299,
            "source": "normal",
            "stars": 10,
            "length": 3,
            "attempts": [],
            "flags": ["missing_attempts"],
        }
    )
    dispersed_items.append(
        {
            "namespace": "online",
            "id": 8298,
            "source": "normal",
            "stars": 10,
            "length": 3,
            "attempts": [{"device": "d1", "insideDelta": 150, "flags": ["straddles_start"]}],
            "flags": [],
        }
    )
    act = _activity_payload(
        coverage_flags=["missing_base"],
        activity=dispersed_items,
        attempt_coverage={
            "candidateKeys": 32,
            "comparableKeys": 31,
            "unknownKeys": 1,
            "overlapKeys": 0,
            "comparableSubtotal": 3150,
            "complete": False,
        },
    )
    model = pm.build_profile_model(_make_account([]), pm.CatalogSnapshot(), activity_view=act)
    assert model.last_7_days.visible is False
    assert model.last_7_days.status == "insufficient_evidence"
    assert model.last_7_days.below_threshold_levels == 31


def test_7d_a4_four_state_coverage_and_no_disk_sample():
    account, catalog = _make_bulk_demons(5, 0)

    # 8d reached + no_disk_sample + empty wins -> insufficient_evidence (not confirmed_zero).
    act_no_disk = _activity_payload(
        coverage_flags=["no_disk_sample"],
        wins=[],
        activity=[],
        attempt_coverage={
            "candidateKeys": 0,
            "comparableKeys": 0,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 0,
            "complete": False,
        },
    )
    m_no_disk = pm.build_profile_model(account, catalog, activity_view=act_no_disk)
    assert m_no_disk.history_gate.eligible is True
    assert m_no_disk.demon_split.delta_visible is False
    assert m_no_disk.demon_split.delta_status == "insufficient_evidence"
    assert m_no_disk.demon_split.delta_reason == "no_disk_sample"
    assert m_no_disk.non_demon_split.delta_status == "insufficient_evidence"
    assert m_no_disk.last_7_days.status == "insufficient_evidence"

    # 8d reached + no_disk_sample + 1 strict play_report win -> partial_confirmed & visible.
    act_partial_win = _activity_payload(
        coverage_flags=["no_disk_sample"],
        wins=[
            {
                "namespace": "online",
                "id": 100001,
                "source": "normal",
                "evidence": "play_report",
                "stars": 10,
                "length": 3,
            }
        ],
    )
    m_partial_win = pm.build_profile_model(account, catalog, activity_view=act_partial_win)
    assert m_partial_win.demon_split.delta_visible is True
    assert m_partial_win.demon_split.delta_status == "partial_confirmed"
    assert m_partial_win.demon_split.delta_reason == "no_disk_sample"
    assert m_partial_win.non_demon_split.delta_status == "insufficient_evidence"

    # 8d reached + clean coverage + only snapshot_only win -> insufficient_evidence.
    act_non_strict = _activity_payload(
        wins=[
            {
                "namespace": "online",
                "id": 100001,
                "source": "normal",
                "evidence": "snapshot_only",
                "stars": 10,
                "length": 3,
            }
        ],
    )
    m_non_strict = pm.build_profile_model(account, catalog, activity_view=act_non_strict)
    assert m_non_strict.demon_split.delta_visible is False
    assert m_non_strict.demon_split.delta_status == "insufficient_evidence"
    assert m_non_strict.demon_split.delta_reason == "non_strict_wins_only"

    # 8d reached + clean coverage + 0 wins + complete empty attempts -> confirmed_zero / confirmed_empty.
    act_clean_zero = _activity_payload(
        wins=[],
        activity=[],
        attempt_coverage={
            "candidateKeys": 0,
            "comparableKeys": 0,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 0,
            "complete": True,
        },
    )
    m_clean = pm.build_profile_model(account, catalog, activity_view=act_clean_zero)
    assert m_clean.demon_split.delta_status == "confirmed_zero"
    assert m_clean.non_demon_split.delta_status == "confirmed_zero"
    assert m_clean.last_7_days.status == "confirmed_empty"


def test_7d_a5_plat_pb_bar_only_for_non_zero_non_hundred():
    # A5: Plat hides PB bar for None/0/100 (100 reverts to original cleared semantics)
    # and renders PB bar for 1..99 (e.g. autoscrollers); Classic stays unchanged.
    levels = [
        _make_level(851, completed=False, stars=10, length=5, normal_percent=0),
        _make_level(852, completed=False, stars=10, length=5, normal_percent=67),
        _make_level(853, completed=True, stars=10, length=5, normal_percent=100),
        _make_level(854, completed=True, stars=10, length=3, normal_percent=100),
    ]
    catalog = pm.CatalogSnapshot(
        gddl={
            851: pm.GddlEntry(851, "PlatZero", "Extreme", None),
            852: pm.GddlEntry(852, "PlatAutoscroller", "Extreme", None),
            853: pm.GddlEntry(853, "PlatCleared", "Extreme", None),
            854: pm.GddlEntry(854, "ClassicCleared", "Extreme", 25.0),
        }
    )

    def _run_pair(lid_a: int, lid_b: int, pb_a: int, pb_b: int, len_a: int, len_b: int):
        act = _activity_payload(
            activity=[
                {
                    "namespace": "online",
                    "id": lid_a,
                    "source": "normal",
                    "stars": 10,
                    "length": len_a,
                    "normal": {"before": 0, "best": pb_a, "raised": pb_a > 0},
                    "attempts": [{"device": "d1", "insideDelta": 400, "flags": []}],
                    "flags": [],
                },
                {
                    "namespace": "online",
                    "id": lid_b,
                    "source": "normal",
                    "stars": 10,
                    "length": len_b,
                    "normal": {"before": 0, "best": pb_b, "raised": pb_b > 0},
                    "attempts": [{"device": "d1", "insideDelta": 300, "flags": []}],
                    "flags": [],
                },
            ],
            attempt_coverage={
                "candidateKeys": 2,
                "comparableKeys": 2,
                "unknownKeys": 0,
                "overlapKeys": 0,
                "comparableSubtotal": 700,
                "complete": True,
            },
        )
        return pm.build_profile_model(_make_account(levels), catalog, activity_view=act).last_7_days.cards

    c_zero, c_mid = _run_pair(851, 852, 0, 67, 5, 5)
    assert c_zero.level_id == 851 and c_zero.normal_pb == 0 and c_zero.show_pb_bar is False
    assert c_mid.level_id == 852 and c_mid.normal_pb == 67 and c_mid.show_pb_bar is True

    c_plat_100, c_classic_100 = _run_pair(853, 854, 100, 100, 5, 3)
    assert c_plat_100.level_id == 853 and c_plat_100.normal_pb == 100 and c_plat_100.show_pb_bar is False
    assert c_classic_100.level_id == 854 and c_classic_100.normal_pb == 100 and c_classic_100.show_pb_bar is True


# ---------------------------------------------------------------------------
# 7. Local Import Static Display (Never Forges 7-Day History)
# ---------------------------------------------------------------------------


def test_local_import_static_profile_no_fake_7d_and_missing_stars_degradation():
    local_save = {
        "account": {"account_id": 42, "player_id": 99, "username": "LocalUser"},
        "snapshot": {"source": "file", "imported_at": 1700000000},
        "stats": {"stars": 3000, "moons": 500, "demons": 50},
        "levels": {
            "online:9001": {
                "completed": True,
                "normal_percent": 100,
                "practice_percent": 100,
                "sources": {
                    "normal": {"completed": True, "attempts": 500, "normal_percent": 100, "practice_percent": 100}
                },
            },
            "online:9002": {
                "completed": True,
                "normal_percent": 100,
                "practice_percent": None,
                "sources": {
                    "normal": {"completed": True, "attempts": 30, "normal_percent": 100, "practice_percent": None}
                },
            },
            "online:9003": {
                "completed": True,
                "normal_percent": 100,
                "practice_percent": None,
                "sources": {
                    "gauntlet": {"completed": True, "attempts": 15, "normal_percent": 100, "practice_percent": None}
                },
            },
        },
    }
    catalog = pm.CatalogSnapshot(
        gddl={
            9001: pm.GddlEntry(9001, "LocalExtreme", "Extreme", 28.4),
            9002: pm.GddlEntry(9002, "LocalPlat", "Extreme", None),
        },
        aredl_solo={9001: pm.AredlEntry(9001, "LocalExtreme", position=250, status="MainList")},
        arepl={9002: pm.AredlEntry(9002, "LocalPlat", position=50, status="MainList")},
    )
    account = pm.normalize_local_profile(local_save)
    model = pm.build_profile_model(account, catalog)
    assert model.header.source_kind == "local"
    assert model.header.username == "LocalUser"
    assert model.history_gate.status == "local_profile"
    assert model.history_gate.eligible is False
    assert model.last_7_days.visible is False
    assert model.demon_split.classic.all == 1
    assert model.demon_split.plat.all == 1
    assert model.gddl_tier_split.tiered_total == 1
    # Local saves lack k26 stars, so Non-Demon Split hides rather than showing fake zeros.
    assert model.non_demon_split.visible is False
    assert model.non_demon_split.hidden_reason == "missing_level_metadata"
    assert not model.non_demon_split.gauntlet.verifiable


# ---------------------------------------------------------------------------
# 8. Data Fetching Layer (Sequential Query->Activity, Changes, 409, 503, 401/404, Selection)
# ---------------------------------------------------------------------------


def _sample_query_view(profile: str = "p1", cursor: str = "c1", stars: int = 100) -> dict:
    return {
        "schemaVersion": 1,
        "profile": profile,
        "cursor": cursor,
        "username": "SyncedUser",
        "active": "d1",
        "devices": [],
        "display": {"device": None, "stats": {"stars": stars, "moons": 20, "demons": 1}, "icons": {"cube": 5}},
        "current": {
            "levels": {
                "online:501:normal:0": {"normal": 100, "attempts": 250, "stars": 10, "length": 3}
            },
            "unresolvedSlots": [],
        },
        "disk": {"levels": {}},
        "history": {
            "online:501:normal:0": {"normal": 100, "won": 1, "stars": 10, "length": 3}
        },
        "completed": ["online:501"],
        "excluded": [],
        "manualHardest": None,
    }


def test_profile_source_sequential_fetch_changes_409_503_and_auth_eviction():
    cache = ps.QueryViewCache(max_entries=4)
    calls: list[tuple[str, dict]] = []

    def requester(owner, action, *, timeout=10.0, **fields):
        calls.append((action, fields))
        if action == "query":
            return _sample_query_view(cursor="c1", stars=100)
        if action == "changes":
            if fields["since"] == "c1":
                return {
                    "schemaVersion": 1,
                    "profile": "p1",
                    "cursor": "c2",
                    "since": "c1",
                    "active": "d1",
                    "devices": [],
                    "display": {"device": None, "stats": {"stars": 110, "moons": 20, "demons": 1}, "icons": {"cube": 5}},
                    "current": None,
                    "disk": None,
                    "history": {},
                    "completed": {},
                    "username": "SyncedUser",
                    "excluded": [],
                    "manualHardest": None,
                }
            raise ps.FullRefreshRequiredError("409")
        if action == "activity":
            cursor = "c2" if calls[-2][0] == "changes" else "c1"
            return dict(_activity_payload(profile="p1"), cursor=cursor)
        raise AssertionError(f"Unexpected action {action}")

    # First call: full /v1/bot/query followed sequentially by /v1/bot/activity.
    b1 = ps.fetch_service_profile("u1", "p1", include_activity=True, requester=requester, cache=cache, env_url="http://local")
    assert [c[0] for c in calls] == ["query", "activity"]
    assert b1.account.stats["stars"] == 100
    assert b1.used_incremental_changes is False

    # Second call: uses incremental /v1/bot/changes with since="c1", then /v1/bot/activity.
    calls.clear()
    b2 = ps.fetch_service_profile("u1", "p1", include_activity=True, requester=requester, cache=cache, env_url="http://local")
    assert [c[0] for c in calls] == ["changes", "activity"]
    assert b2.used_incremental_changes is True
    assert b2.account.stats["stars"] == 110

    # Third call: /v1/bot/changes returns 409 -> falls back to full /v1/bot/query.
    calls.clear()
    b3 = ps.fetch_service_profile("u1", "p1", include_activity=True, requester=requester, cache=cache, env_url="http://local")
    assert [c[0] for c in calls] == ["changes", "query", "activity"]
    assert b3.refreshed_after_409 is True

    # 503 on /v1/bot/activity degrades gracefully to static card.
    def busy_requester(owner, action, *, timeout=10.0, **fields):
        if action == "activity":
            raise ps.ServiceBusyError("busy", retry_after=2)
        return requester(owner, action, timeout=timeout, **fields)

    b_busy = ps.fetch_service_profile("u1", "p1", include_activity=True, requester=busy_requester, cache=cache, env_url="http://local")
    assert b_busy.activity_view is None
    assert b_busy.activity_degraded_reason == "activity_busy"
    assert b_busy.account.stats["stars"] == 110

    # 401/404 MUST evict cache and raise (never return stale data).
    def missing_activity(owner, action, *, timeout=10.0, **fields):
        if action == "activity":
            raise remote.Missing("gone")
        return requester(owner, action, timeout=timeout, **fields)

    with pytest.raises(remote.Missing):
        ps.fetch_service_profile("u1", "p1", include_activity=True, requester=missing_activity, cache=cache, env_url="http://local")
    assert cache.get("http://local", "u1", "p1") is None


def test_profile_source_selection_switch_and_local_fallback(monkeypatch):
    # Switching active profile mid-flight must discard stale response.
    with pytest.raises(ps.SelectionChangedError):
        ps.fetch_service_profile(
            "u1",
            "p1",
            requester=lambda owner, action, **kw: _sample_query_view() if action == "query" else _activity_payload(),
            cache=ps.QueryViewCache(),
            env_url="http://local",
            verify_selection=lambda: "p2",
        )

    # Lightweight /v1/bot/summary timestamp helper (v7 & v6).
    ts_v7 = ps.fetch_summary_timestamps(
        "u1",
        "p1",
        requester=lambda owner, action, **kw: {
            "schemaVersion": 1,
            "profile": "p1",
            "firstBaselineAt": "2026-12-27T08:30:00.000Z",
            "historyAvailableAt": "2026-12-27T08:30:00.000Z",
            "lastDiskAt": "2026-12-28T10:00:00.000Z",
        },
    )
    assert ts_v7["historyAvailableAt"] == "2026-12-27T08:30:00.000Z"

    ts_v6 = ps.fetch_summary_timestamps(
        "u1", "p1", requester=lambda owner, action, **kw: {"schemaVersion": 1, "profile": "p1"}
    )
    assert ts_v6 == {"firstBaselineAt": None, "historyAvailableAt": None, "lastDiskAt": None}

    # Local fallback via load_profile_view_model when no remote profile is selected.
    monkeypatch.setattr(
        ps.remote,
        "selected",
        SimpleNamespace(read_only=False, lookup=lambda owner: None),
    )
    monkeypatch.setattr(
        ps.store,
        "profiles",
        SimpleNamespace(
            read_only=False,
            lookup=lambda owner: {
                "account": {"account_id": 7, "player_id": 8, "username": "OfflineHero"},
                "snapshot": {"source": "file", "imported_at": 1700000000},
                "stats": {"stars": 120, "moons": 10, "demons": 1},
                "levels": {},
            },
        ),
    )
    model = ps.load_profile_view_model("u1", catalog=pm.CatalogSnapshot())
    assert model is not None
    assert model.header.username == "OfflineHero"
    assert model.header.source_kind == "local"
    assert model.history_gate.status == "local_profile"


def test_service_request_status_codes_and_auth(monkeypatch):
    monkeypatch.setenv("GD_PROFILE_URL", remote.LOCAL_URL)
    monkeypatch.setenv("GD_BOT_TOKEN", "a" * 32)
    captured = {}

    class FakeClient:
        status = 200
        body = {"ok": True}
        headers = {}

        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return SimpleNamespace(
                status_code=self.status,
                headers=self.headers,
                json=lambda: self.body,
            )

    monkeypatch.setattr(ps.httpx, "Client", FakeClient)

    res = ps.service_request("qq:bot:1", "query", profile="p1")
    assert res == {"ok": True}
    assert captured["url"] == f"{remote.LOCAL_URL}/v1/bot/query"
    assert captured["headers"]["Accept-Encoding"] == "gzip"
    assert captured["client_kwargs"]["trust_env"] is False

    FakeClient.status = 401
    with pytest.raises(ps.ServiceAuthError):
        ps.service_request("qq:bot:1", "query", profile="p1")

    FakeClient.status = 404
    with pytest.raises(remote.Missing):
        ps.service_request("qq:bot:1", "query", profile="p1")

    FakeClient.status = 409
    with pytest.raises(ps.FullRefreshRequiredError):
        ps.service_request("qq:bot:1", "changes", profile="p1", since="c1")

    FakeClient.status = 503
    FakeClient.headers = {"Retry-After": "2"}
    with pytest.raises(ps.ServiceBusyError) as exc_info:
        ps.service_request("qq:bot:1", "activity", profile="p1")
    assert exc_info.value.retry_after == 2


def test_load_local_catalog_and_to_dict_serializable():
    catalog = pm.load_local_catalog(include_level_cache=False)
    account, synth_cat = _make_bulk_demons(5, 2)
    model = pm.build_profile_model(
        account, synth_cat, denominators=SAMPLE_DENOMINATORS
    )
    payload = model.to_dict()
    assert payload["header"]["username"] == "SynthPlayer"
    assert payload["top"]["layout"] == "dual"
    assert isinstance(catalog.gddl, dict)
    assert catalog.plat_two_player_ids == pm.PLAT_TWO_PLAYER_IDS


def test_variant_defaults_to_duo_without_borrowing_solo():
    levels = [_make_level(i, length=5 if i >= 30 else 3) for i in (10, 11, 12, 30, 31)]
    catalog = pm.CatalogSnapshot(
        gddl={i: pm.GddlEntry(i, str(i), "Insane", 20.0) for i in (10, 11, 12)},
        aredl_solo={i: pm.AredlEntry(i, str(i), 3, "MainList") for i in (10, 11, 12)},
        aredl_two_player={10: pm.AredlEntry(10, "10", 200, "MainList", True)},
        gddl_two_player_ids=frozenset({11, 31}),
        arepl={30: pm.AredlEntry(30, "YOU", 151, "MainList", True)},
        platinfo={i: pm.PlatCatalogEntry(i, str(i), pemonlist=3) for i in (30, 31)},
        other_two_player_ids=frozenset({31}),
        plat_two_player_ids=frozenset(),
    )
    model = pm.build_profile_model(_make_account(levels), catalog)
    assert [e.level_id for e in model.top.classic.entries] == [12, 10]
    assert model.top.classic.hardest.demon_difficulty == "Insane"
    assert model.demon_split.classic.counts["Insane"] == 1
    assert model.demon_split.plat.all == 2
    assert [e.level_id for e in model.top.plat.entries] == [30, 31]
    pinned = pm.build_profile_model(
        _make_account(levels),
        catalog,
        preferences=pm.DisplayPreferences(classic_hardest="online:10"),
    )
    entry = pinned.top.classic.hardest
    assert entry.is_manual and entry.rank_value == 200 and entry.gddl_tier is None


def test_plat_two_player_uses_manual_allowlist():
    levels = [_make_level(i, stars=10, length=5) for i in (30, 31, 32)]
    catalog = pm.CatalogSnapshot(
        arepl={
            30: pm.AredlEntry(30, "YOU", 151, "MainList", True),
            31: pm.AredlEntry(31, "P31", 50, "MainList", False),
        },
        platinfo={
            30: pm.PlatCatalogEntry(30, "P30", pemonlist=30),
            31: pm.PlatCatalogEntry(31, "P31", pemonlist=31),
            32: pm.PlatCatalogEntry(32, "P32", tier="9 - CRUEL"),
        },
        gddl_two_player_ids=frozenset({31, 32}),
        other_two_player_ids=frozenset({32}),
        plat_two_player_ids=frozenset({30}),
    )
    model = pm.build_profile_model(_make_account(levels), catalog)
    # 30 (default Duo without Duo data) enters the unordered tail without borrowing Solo rank.
    assert [e.level_id for e in model.top.plat.entries] == [31, 32, 30]
    assert model.top.plat.entries[2].rank_source == "two_player_unranked"
    assert model.top.plat.entries[2].rank_display == "2P"
    assert model.top.plat.entries[2].rank_value is None
    assert model.top.plat.unranked_demon_count == 1

    pinned_31 = pm.build_profile_model(
        _make_account(levels),
        catalog,
        preferences=pm.DisplayPreferences(plat_hardest="online:31"),
    )
    assert pinned_31.top.plat.hardest.rank_display == "AREPL #50"

    pinned_30 = pm.build_profile_model(
        _make_account(levels),
        catalog,
        preferences=pm.DisplayPreferences(plat_hardest="online:30"),
    )
    manual = pinned_30.top.plat.hardest
    assert manual.is_manual and manual.rank_display == "2P"
    assert manual.rank_value is None and manual.gddl_tier is None


@pytest.fixture(autouse=True)
def _isolate_query_cache(monkeypatch, tmp_path):
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command
    from xiaozu_bot.plugins.gdaccount.storage import config_store

    monkeypatch.setattr(
        command,
        "_query_cache",
        ps.QueryViewCache(max_entries=4, persist_dir=None),
    )
    monkeypatch.setattr(
        config_store,
        "prefs_store",
        config_store.PreferenceStore(tmp_path / "profile_prefs.json"),
    )


def test_incomplete_numerators_and_conflicts():
    # A small number of unclassified demons no longer vetoes the whole mode.
    account, catalog = _make_bulk_demons(0, 84, plat_easy_count=84)
    account.levels["online:99999"] = _make_level(99999, length=5)
    view = pm.build_profile_model(account, catalog, denominators=SAMPLE_DENOMINATORS)
    assert view.demon_split.plat.unclassified == 1
    assert view.collection.visible is True
    assert any(i.mode == "plat" and i.difficulty == "Easy" and i.completed == 84 for i in view.collection.items)

    # Exceeding the upper bound (>20% unclassified) still blocks the mode.
    for idx in range(25):
        lid = 99000 + idx
        account.levels[f"online:{lid}"] = _make_level(lid, length=5)
    view_high = pm.build_profile_model(account, catalog, denominators=SAMPLE_DENOMINATORS)
    assert view_high.demon_split.plat.unclassified == 26
    assert not view_high.collection.visible
    assert view_high.collection.skipped_reasons["plat:Easy"] == "incomplete_numerator"

    # Legacy local non-demon unknowns (stars=None) do not block Demon Collection.
    legacy_acc, legacy_cat = _make_bulk_demons(0, 84, plat_easy_count=84)
    for idx in range(50):
        lid = 88000 + idx
        legacy_acc.levels[f"online:{lid}"] = _make_level(lid, stars=None, length=None)
    legacy_view = pm.build_profile_model(legacy_acc, legacy_cat, denominators=SAMPLE_DENOMINATORS)
    assert legacy_view.collection.visible is True

    daily = _make_level(22, source_key="daily:1")
    conflict = _make_level(22, stars=6, extra_sources=daily.sources)
    view = pm.build_profile_model(_make_account([conflict]), catalog)
    assert not view.non_demon_split.metadata_complete


@pytest.mark.parametrize("cursor", ["next", "newer"])
def test_activity_catch_up_is_bounded(cursor):
    calls = []

    def request(owner, action, **kwargs):
        calls.append(action)
        if action == "activity":
            return dict(_activity_payload(), cursor="next")
        return _sample_query_view(cursor="old" if len(calls) == 1 else cursor)

    result = ps.fetch_service_profile("u", "p1", include_activity=True, requester=request)
    assert calls == ["query", "activity", "query"]
    assert (result.activity_view is not None) == (cursor == "next")
    if cursor == "newer":
        assert result.activity_degraded_reason == "cursor_mismatch"


def test_default_profile_skips_activity():
    actions = []

    def request(owner, action, **kwargs):
        actions.append(action)
        return _sample_query_view()

    bundle = ps.fetch_service_profile("user", "p1", requester=request)
    assert actions == ["query"]
    assert bundle.activity_view is None


def test_mac_cjk_font_without_pingfang(monkeypatch):
    from pathlib import Path

    from PIL import ImageFont

    from xiaozu_bot.plugins.gdaccount.render import b50_render, profile_render

    available = "/System/Library/Fonts/STHeiti Medium.ttc"
    monkeypatch.setattr(Path, "is_file", lambda path: path.as_posix() == available)
    monkeypatch.setattr(ImageFont, "truetype", lambda path, size: (path, size))
    for loader in (profile_render._font, b50_render.font):
        assert loader.__wrapped__(24, False, True) == (available, 24)
        assert loader.__wrapped__(24, True, False)[0].endswith("PUSAB.TTF")


def test_static_profile_render_layouts():
    from io import BytesIO

    from PIL import Image

    from xiaozu_bot.plugins.gdaccount.render import profile_render

    header = {"username": "LongName" * 15, "stats": {"stars": 123456, "moons": 23456, "demons": 10123}}
    empty = pm.build_profile_model(_make_account([], **header), pm.CatalogSnapshot())
    classic, charts = _make_bulk_demons(100, 0)
    single = pm.build_profile_model(classic, charts)
    combined, charts = _make_bulk_demons(100, 84, plat_easy_count=84)
    dual = pm.build_profile_model(combined, charts)
    full = pm.build_profile_model(combined, charts, denominators=SAMPLE_DENOMINATORS)
    heights = []
    for view in (empty, single, dual, full):
        data = profile_render.render(view, {100001: b"corrupt"})
        with Image.open(BytesIO(data)) as img:
            img.load()
            assert img.width == 1440
            assert img.mode == "RGB"
            heights.append(img.height)
    assert heights[0] < heights[1] < heights[2] < heights[3]
    assert profile_render._star().mode == "RGBA"


def test_activity_render_is_opt_in_and_preserves_static_layout(monkeypatch):
    from io import BytesIO

    from PIL import Image

    from xiaozu_bot.plugins.gdaccount.render import profile_render as render

    account, catalog = _make_bulk_demons(10, 0)
    baseline = render.render(pm.build_profile_model(account, catalog))
    wins = [{"namespace": "online", "id": 100001, "evidence": "play_report"}]
    labels = []
    original = render._label

    def track(draw, x, y, text, *args, **kwargs):
        labels.append(str(text))
        return original(draw, x, y, text, *args, **kwargs)

    monkeypatch.setattr(render, "_label", track)
    rows = [
        {"namespace": "online", "id": 999, "source": "normal", "length": 5,
         "attempts": [{"insideDelta": 1200, "flags": ["missing_base"]}]},
        {"namespace": "online", "id": 998, "source": "normal", "length": 3,
         "normal": {"best": 53}, "attempts": [{"insideDelta": 745, "flags": []}]},
    ]
    for count in range(3):
        act = _activity_payload(
            wins=wins, activity=rows[:count], coverage_flags=["missing_base"],
            attempt_coverage={"complete": False, "comparableKeys": count, "comparableSubtotal": 1945},
        )
        view = pm.build_profile_model(account, catalog, activity_view=act)
        assert render.render(view) == baseline
        labels.clear()
        png = render.render(view, {999: b"invalid"}, show_activity=True)
        assert labels.count("+ 7 Days") == 1
        assert "+1" in labels and "+0" not in labels
        assert ("≥1,200 Att" in labels) == (count > 0)
        assert ("+745 Att" in labels) == (count == 2)
        assert [x for x in labels if x.startswith("PB ")] == (["PB 53%"] if count == 2 else [])
        with Image.open(BytesIO(png)) as result, Image.open(BytesIO(baseline)) as static:
            assert result.height - static.height == (render.ACTIVITY_HEIGHT + render.GAP if count else 0)
        act["asOf"] = "2027-01-04T08:29:59.000Z"
        early = pm.build_profile_model(account, catalog, activity_view=act)
        assert render.render(early, show_activity=True) == baseline


async def test_homepage_command_static_and_selection_guard(monkeypatch, stub_httpx):
    from xiaozu_bot.plugins import gdaccount
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command

    monkeypatch.setenv("GD_PROFILE_URL", remote.LOCAL_URL)
    monkeypatch.setenv("GD_BOT_TOKEN", "t" * 32)
    monkeypatch.setattr(remote, "selected", SimpleNamespace(read_only=False, lookup=lambda owner: "p1"))
    monkeypatch.setattr(command.gdapi, "get_user_by_name", lambda name: None)
    monkeypatch.setattr(gdaccount, "owner", lambda bot, event: "synthetic")
    stub_httpx.post("/v1/bot/query", json=_sample_query_view(cursor="c1"))
    stub_httpx.post(
        "/v1/bot/changes",
        json={
            "schemaVersion": 1,
            "profile": "p1",
            "cursor": "c1",
            "since": "c1",
            "active": "d1",
            "devices": [],
            "current": None,
            "disk": None,
            "history": {},
            "completed": {},
            "username": "SyncedUser",
            "excluded": [],
        },
    )
    sent = []

    async def send(bot, event, image):
        sent.append(image)

    async def covers(entries):
        return {}

    monkeypatch.setattr(gdaccount, "send_image", send)
    monkeypatch.setattr(command.b50, "covers", covers)
    await gdaccount.handle_gdprofile("bot", "group", "")
    assert len(sent) == 1 and sent[0].startswith(b"\xff\xd8\xff")
    # First request pulls full query only; no post-render /v1/bot/summary RPC.
    assert [r.url.path for r in stub_httpx.requests] == ["/v1/bot/query"]

    # Second request reuses process-level QueryViewCache via /v1/bot/changes.
    assert (await command.generate("synthetic")).startswith(b"\xff\xd8\xff")
    assert [r.url.path for r in stub_httpx.requests] == ["/v1/bot/query", "/v1/bot/changes"]

    # Same-profile device switch (version bump) during cover fetch cancels send.
    async def bump_device(entries):
        remote.bump_selection_version("synthetic")
        return {}

    monkeypatch.setattr(command.b50, "covers", bump_device)
    assert isinstance(await command.generate("synthetic"), str)

    # Switching active profile mid-flight also cancels send.
    async def switch(entries):
        remote.selected.lookup = lambda owner: "other"
        return {}

    monkeypatch.setattr(command.b50, "covers", switch)
    assert isinstance(await command.generate("synthetic"), str)


async def test_homepage_local_or_missing(monkeypatch):
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command

    monkeypatch.setattr(remote, "selected", SimpleNamespace(read_only=False, lookup=lambda owner: None))
    monkeypatch.setattr(command.gdapi, "get_user_by_name", lambda name: None)
    profiles = {}
    monkeypatch.setattr(ps.store, "profiles", SimpleNamespace(read_only=False, lookup=profiles.get))
    assert isinstance(await command.generate("synthetic"), str)
    profiles["synthetic"] = {"account": {"username": "demo"}, "levels": {}, "stats": {}}
    assert (await command.generate("synthetic")).startswith(b"\xff\xd8\xff")


async def test_complete_save_icons_preserved_and_incomplete_falls_back(monkeypatch):
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command
    from xiaozu_bot.plugins.gdlevelsearch.render.icons import FORMS

    user = SimpleNamespace(
        user_name="DEMO",
        account_id=12,
        stars=100,
        moons=10,
        demons_count=5,
        color=0,
        color2=15,
        color3=7,
        acc_glow=True,
        acc_icon=18,
    )
    monkeypatch.setattr(command.gdapi, "get_user_by_name", lambda name: user)

    full_wire_icons = {form.key: idx + 1 for idx, form in enumerate(FORMS)}
    full_wire_icons.update(color=19, color2=12, color3=51, glow=True)
    complete_header = pm.HeaderModel(
        username="demo",
        source_kind="service",
        profile_mode="merged",
        stars=100,
        moons=10,
        demons=5,
        stats={"stars": 100, "moons": 10, "demons": 5},
        icons=full_wire_icons,
        account_id=12,
    )
    assert command._has_complete_icons(complete_header.icons)
    kept = command._apply_online_header(complete_header, user)
    assert kept.icons["color1"] == 19
    assert kept.icons["color2"] == 12
    assert kept.icons["glowColor"] == 51
    assert kept.icons["cube"] == 1
    assert "color1" not in full_wire_icons

    # Incomplete save icons fall back to online avatar when available.
    partial_header = pm.HeaderModel(
        username="demo",
        source_kind="service",
        profile_mode="merged",
        stars=100,
        moons=10,
        demons=5,
        stats={"stars": 100, "moons": 10, "demons": 5},
        icons={"cube": 2, "color": 50, "color2": 25},
        account_id=12,
    )
    assert not command._has_complete_icons(partial_header.icons)
    icons = await command._avatar(partial_header)
    assert (icons["cube"], icons["color1"], icons["color2"]) == (18, 0, 15)
    assert icons["glow"] and icons["glowColor"] == 7
    assert partial_header.icons["color"] == 50

    user.account_id = 13
    assert not await command._avatar(partial_header)
    user.account_id = 12
    user.user_name = "DemoTwo"
    assert not await command._avatar(partial_header)
    monkeypatch.setattr(command.gdapi, "get_user_by_name", lambda name: None)
    assert not await command._avatar(partial_header)


async def test_online_non_demon_split_fallback_in_profile_command(monkeypatch):
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command

    monkeypatch.setattr(remote, "selected", SimpleNamespace(read_only=False, lookup=lambda owner: None))
    local_profile = {
        "account": {"username": "demo", "account_id": 12},
        "levels": {
            "online:12345": {
                "completed": True,
                "sources": {"normal": {"completed": True}},
            }
        },
        "stats": {"stars": 500, "moons": 50, "demons": 10},
    }
    monkeypatch.setattr(
        ps.store, "profiles", SimpleNamespace(read_only=False, lookup=lambda owner: local_profile)
    )
    calls = []

    def fake_user(name):
        calls.append(name)
        return SimpleNamespace(
            user_name="DEMO",
            account_id=12,
            color=0,
            color2=15,
            color3=7,
            acc_glow=True,
            acc_icon=18,
            classic_levels=[1, 2, 3, 4, 5, 6, 7, 8],
            platformer_levels=[9, 10, 11, 12, 13, 14],
        )

    captured = {}

    def fake_render(model, images):
        captured["model"] = model
        return b"\x89PNG"

    monkeypatch.setattr(command.gdapi, "get_user_by_name", fake_user)
    monkeypatch.setattr(command.profile_render, "render", fake_render)

    assert await command.generate("synthetic") == b"\x89PNG"
    assert calls == ["demo"]
    nd = captured["model"].non_demon_split
    assert nd.visible and nd.metadata_complete and nd.hidden_reason is None
    assert nd.classic.counts == {
        "auto": 1, "easy": 2, "normal": 3, "hard": 4, "harder": 5, "insane": 6,
    }
    assert nd.classic.all == 21
    assert nd.plat.counts == {
        "auto": 9, "easy": 10, "normal": 11, "hard": 12, "harder": 13, "insane": 14,
    }
    assert nd.plat.all == 69
    assert nd.daily.verifiable and nd.daily.visible and nd.daily.count == 7
    assert nd.gauntlet.verifiable and nd.gauntlet.visible and nd.gauntlet.count == 8
    assert not nd.delta_visible

    # Empty platformer list defaults to zeros when classic_levels is valid.
    empty_plat = SimpleNamespace(classic_levels=[1, 0, 0, 0, 0, 0, 0, 0], platformer_levels=[])
    patched = command._apply_online_non_demon(
        pm.build_profile_model(_make_account([_make_level(12345)]), pm.CatalogSnapshot()).non_demon_split,
        empty_plat,
    )
    assert patched.visible and patched.classic.all == 1 and patched.plat.all == 0
    assert not patched.daily.visible and not patched.gauntlet.visible

    # Malformed data leaves the hidden section untouched.
    hidden = pm.build_profile_model(_make_account([_make_level(12345)]), pm.CatalogSnapshot()).non_demon_split
    assert command._apply_online_non_demon(hidden, SimpleNamespace(classic_levels=[1, -2, 3, 4, 5, 6])) is hidden
    assert command._apply_online_non_demon(hidden, SimpleNamespace(classic_levels=[1, 2], platformer_levels=None)) is hidden

    # Existing non-demon split from the original source is preserved.
    local_nd = pm.build_profile_model(
        _make_account([_make_level(100, stars=4, length=3)]), pm.CatalogSnapshot()
    ).non_demon_split
    assert not command._needs_online_non_demon(local_nd)


def test_online_header_and_demon_split_fallbacks_preserve_collection(monkeypatch):
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command

    # Header fallback via account_id when username is missing.
    online = SimpleNamespace(
        user_name="Recovered",
        account_id=77,
        stars=5000,
        moons=300,
        demons_count=120,
        color=1,
        color2=2,
        color3=3,
        acc_glow=False,
        acc_icon=5,
        demons_breakdown=[10, 20, 30, 40, 50, 1, 2, 3, 4, 5, 6, 7],
    )
    monkeypatch.setattr(command.gdapi, "get_user_by_name", lambda name: None)
    monkeypatch.setattr(command.gdapi, "get_user_info", lambda aid: online if aid == 77 else None)

    header = pm.HeaderModel(
        username="游客",
        source_kind="local",
        profile_mode="local",
        stars=None,
        moons=250,
        demons=None,
        stats={"moons": 250},
        icons={},
        account_id=77,
    )
    fetched = command._online_user(header)
    assert fetched is online
    updated_header = command._apply_online_header(header, fetched)
    assert updated_header.username == "Recovered"
    assert updated_header.stars == 5000
    assert updated_header.moons == 250  # Existing non-None value is never overwritten.
    assert updated_header.demons == 120
    assert updated_header.stats["stars"] == 5000
    assert updated_header.stats["moons"] == 250

    # Demon split fallback uses field 55 and does not alter Collection.
    account, catalog = _make_bulk_demons(0, 84, plat_easy_count=84)
    account.levels["online:99999"] = _make_level(99999, length=5)  # Unclassified demon
    model = pm.build_profile_model(account, catalog, denominators=SAMPLE_DENOMINATORS)
    original_collection = model.collection
    patched = command._apply_online_demon(model.demon_split, online)
    assert patched.classic.counts == {
        "Easy": 10, "Medium": 20, "Hard": 30, "Insane": 40, "Extreme": 50,
    }
    assert patched.classic.all == 150 and patched.classic.unclassified == 0
    assert patched.plat.counts == {
        "Easy": 1, "Medium": 2, "Hard": 3, "Insane": 4, "Extreme": 5,
    }
    assert patched.plat.all == 15 and patched.plat.unclassified == 0
    assert patched.weekly.count == 6 and patched.gauntlet.count == 7
    assert not patched.delta_visible
    assert model.collection is original_collection

    # Short/invalid field 55 leaves original Demon Split untouched.
    assert command._apply_online_demon(model.demon_split, SimpleNamespace(demons_breakdown=[1, 2])) is model.demon_split


def _make_import_record(username, account_id, stats, imported_at, completed_ids=()):
    return {
        "account": {"username": username, "account_id": account_id},
        "snapshot": {"imported_at": imported_at},
        "stats": stats,
        "levels": {
            f"online:{lid}": {"completed": True, "sources": {"normal": {"completed": True}}}
            for lid in completed_ids
        },
    }


async def test_target_lookup_latest_selection_and_remote_index(monkeypatch, tmp_path, stub_httpx):
    from xiaozu_bot.plugins import gdaccount
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command
    from xiaozu_bot.plugins.gdaccount.storage import state as acc_state

    store = acc_state.AccountStore(tmp_path)
    sel = remote.Selections(tmp_path / "selection.json")
    idx = remote.RemoteIndex(tmp_path / "remote_index.json")
    monkeypatch.setattr(command, "store", store)
    monkeypatch.setattr(ps, "store", store)
    monkeypatch.setattr(remote, "selected", sel)
    monkeypatch.setattr(remote, "index", idx)
    monkeypatch.setattr(command.gdapi, "get_user_by_name", lambda name: None)
    monkeypatch.setattr(command.gdapi, "get_user_info", lambda aid: None)
    monkeypatch.setattr(command.profile_render, "render", lambda model, images: b"\x89PNG" + model.header.username.encode())
    monkeypatch.setattr(command.b50, "covers", lambda entries: _empty_dict())

    async def _empty_dict():
        return {}

    # 3 different owner IDs imported the same GD account (account_id=42).
    # u1 is dominated by u2 despite newer imported_at; u2 and u3 are mixed -> newer timestamp wins.
    base_stats = {"stars": 100, "moons": 10, "demons": 5, "secret_coins": 3, "user_coins": 4, "diamonds": 50}
    u1_stats = {**base_stats, "stars": 90}  # Strictly behind u2
    u2_stats = {**base_stats, "stars": 100, "moons": 20}
    u3_stats = {**base_stats, "stars": 110, "moons": 15}  # Mixed with u2, older imported_at
    store.profiles.put("qq:bot:101", _make_import_record("Alice", 42, u1_stats, 300, (1,)))
    store.profiles.put("qq:bot:102", _make_import_record("Alice", 42, u2_stats, 200, (1, 2)))
    store.profiles.put("qq:bot:103", _make_import_record("Alice", 42, u3_stats, 100, (1, 2, 3)))

    # By GD username -> u2 wins (dominates u1, newer than mixed u3).
    loaded, failed = command._load_target("qq:bot:999", "alice")
    assert not failed and loaded[0] == "qq:bot:102"
    # GD account_id lookup is removed -> "42" no longer resolves Alice.
    loaded, failed = command._load_target("qq:bot:999", "42")
    assert not failed and loaded is None
    # By QQ user_id (explicitly selects that owner's archive).
    loaded, failed = command._load_target("qq:bot:999", "101")
    assert not failed and loaded[0] == "qq:bot:101"

    # Tied stats + tied timestamp -> more completed levels wins.
    store.profiles.put("qq:bot:201", _make_import_record("Bob", 77, base_stats, 500, (1,)))
    store.profiles.put("qq:bot:202", _make_import_record("Bob", 77, base_stats, 500, (1, 2, 3)))
    loaded, _ = command._load_target("qq:bot:999", "Bob")
    assert loaded[0] == "qq:bot:202"

    # Remote index: first lookup scans summary and indexes it; second lookup skips summary scan and uses /changes.
    pid = "a" * 32
    sel.put("qq:bot:301", pid)
    monkeypatch.setenv("GD_PROFILE_URL", remote.LOCAL_URL)
    monkeypatch.setenv("GD_BOT_TOKEN", "t" * 32)
    remote_view = _sample_query_view(profile=pid, cursor="rc1")
    remote_view["username"] = "RemoteGuy"
    stub_httpx.post(
        "/v1/bot/summary",
        json={
            "schemaVersion": 1,
            "profile": pid,
            "device": None,
            "username": "RemoteGuy",
            "accountId": 888,
            "stats": base_stats,
            "lastDiskAt": "2026-12-27T00:00:00.000Z",
        },
    )
    stub_httpx.post("/v1/bot/query", json=remote_view)
    stub_httpx.post(
        "/v1/bot/changes",
        json={
            "schemaVersion": 1,
            "profile": pid,
            "cursor": "rc1",
            "since": "rc1",
            "active": "d1",
            "devices": [],
            "current": None,
            "disk": None,
            "history": {},
            "completed": {},
            "username": "RemoteGuy",
            "excluded": [],
        },
    )
    result = await command.generate("qq:bot:999", target="RemoteGuy")
    assert result == b"\x89PNGRemoteGuy"
    assert idx.lookup("qq:bot:301")["username"] == "RemoteGuy"
    summary_hits = sum(1 for r in stub_httpx.requests if r.url.path == "/v1/bot/summary")
    assert summary_hits == 1  # Scan only; no post-render _unchanged summary RPC.

    # Second lookup hits local index + QueryViewCache directly (zero summary RPCs!).
    result = await command.generate("qq:bot:999", target="RemoteGuy")
    assert result == b"\x89PNGRemoteGuy"
    summary_hits_after = sum(1 for r in stub_httpx.requests if r.url.path == "/v1/bot/summary")
    assert summary_hits_after == summary_hits
    assert any(r.url.path == "/v1/bot/changes" for r in stub_httpx.requests)

    # Missing user returns clear message.
    missing = await command.generate("qq:bot:999", target="NobodyHere")
    assert isinstance(missing, str) and "未找到" in missing

    # Command arg extraction handles mention segments (ignoring bot self-mention).
    bot = SimpleNamespace(self_id="99999")
    msg = [
        SimpleNamespace(type="at", data={"qq": "99999"}),
        SimpleNamespace(type="at", data={"qq": "101"}),
    ]
    assert gdaccount._extract_profile_target(bot, msg) == ("101", True)
    qq_msg = [SimpleNamespace(type="mention_user", data={"user_id": "102"})]
    assert gdaccount._extract_profile_target(bot, qq_msg) == ("102", True)


def test_local_save_parse_feeds_stars_and_length_into_profile_model():
    import base64
    import gzip

    from xiaozu_bot.plugins.gdaccount.services import save

    def row(level, attempts, progress, extra=""):
        return (
            f"<k>{level}</k><d><k>k1</k><i>{level}</i><k>k18</k><i>{attempts}</i>"
            f"<k>k19</k><i>{progress}</i>{extra}</d>"
        )

    xml = (
        "<plist><dict><k>GJA_001</k><s>SaveMeta</s><k>GJA_003</k><i>789</i>"
        "<k>GS_value</k><d><k>5</k><s>2</s><k>6</k><s>30</s><k>28</k><s>25</s>"
        "<k>8</k><s>0</s><k>12</k><s>0</s><k>13</k><s>0</s></d>"
        "<k>GS_completed</k><d></d>"
        "<k>GLM_03</k><d>"
        # Classic Demon (k26=10, k23=3), even with GDDL rating=None -> classic via length.
        + row(20001, 40, 100, "<k>k26</k><i>10</i><k>k23</k><i>3</i>")
        # Plat Demon (k26=10, k23=5), not in AREPL/Platinfo -> plat via length.
        + row(20002, 25, 100, "<k>k26</k><i>10</i><k>k23</k><i>5</i>")
        # Classic Tiny Easy non-demon (k26=2, k23=0).
        + row(20003, 3, 100, "<k>k26</k><i>2</i><k>k23</k><i>0</i>")
        # Plat Insane non-demon (k26=9, k23=5).
        + row(20004, 12, 100, "<k>k26</k><i>9</i><k>k23</k><i>5</i>")
        # Explicit unrated level (k26=0, k23=2) -> unrated, not unknown.
        + row(20005, 5, 100, "<k>k26</k><i>0</i><k>k23</k><i>2</i>")
        + "</d></dict></plist>"
    )
    raw = base64.urlsafe_b64encode(gzip.compress(xml.encode())).translate(save.XOR)
    parsed = save.parse(raw)
    account = pm.normalize_local_profile(parsed)
    catalog = pm.CatalogSnapshot(
        gddl={
            20001: pm.GddlEntry(20001, "ClassicNoTier", "Hard", None),
            20002: pm.GddlEntry(20002, "PlatNewDemon", "Medium", None),
        }
    )
    model = pm.build_profile_model(account, catalog)
    assert model.demon_split.classic.counts["Hard"] == 1
    assert model.demon_split.classic.all == 1
    assert model.demon_split.plat.counts["Medium"] == 1
    assert model.demon_split.plat.all == 1
    assert model.demon_split.unknown_mode_demons == 0
    assert model.non_demon_split.visible is True
    assert model.non_demon_split.metadata_complete is True
    assert model.non_demon_split.classic.counts["easy"] == 1
    assert model.non_demon_split.classic.all == 1
    assert model.non_demon_split.plat.counts["insane"] == 1
    assert model.non_demon_split.plat.all == 1
    assert model.diagnostics.unrated_completed_count == 1
    assert model.diagnostics.unknown_level_count == 0


async def test_online_only_gdprofile_and_header_bounds(monkeypatch, tmp_path):
    from io import BytesIO

    from PIL import Image

    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command
    from xiaozu_bot.plugins.gdaccount.render import profile_render as render
    from xiaozu_bot.plugins.gdaccount.storage import state as acc_state
    from xiaozu_bot.plugins.gdlevelsearch.api import demon_totals

    store = acc_state.AccountStore(tmp_path)
    sel = remote.Selections(tmp_path / "selection.json")
    monkeypatch.setattr(command, "store", store)
    monkeypatch.setattr(ps, "store", store)
    monkeypatch.setattr(remote, "selected", sel)
    monkeypatch.setattr(
        demon_totals,
        "snapshot",
        lambda: demon_totals.Snapshot(
            as_of="2026-12-27",
            classic=dict(SAMPLE_DENOMINATORS.classic),
            plat=dict(SAMPLE_DENOMINATORS.plat),
        ),
    )

    online_grinder = SimpleNamespace(
        user_name="MrSpaghetti",
        account_id=1711800,
        stars=393377,
        moons=13427,
        demons_count=10066,
        secret_coins=164,
        user_coins=48484,
        diamonds=373260,
        color=12,
        color2=13,
        color3=98,
        acc_glow=1,
        acc_icon=459,
        acc_ship=17,
        acc_ball=117,
        acc_bird=64,
        acc_dart=18,
        acc_robot=30,
        acc_spider=35,
        acc_swing=21,
        acc_jetpack=8,
        global_rank=1,
        follower_count=182807,
        creator_points=112,
        modlevel=1,
        demons_breakdown=[2816, 2561, 1766, 1330, 431, 273, 167, 106, 24, 12, 484, 70],
        classic_levels=[811, 827, 2257, 14007, 19517, 8953, 3675, 183],
        platformer_levels=[25, 65, 122, 489, 468, 215, 0],
    )
    monkeypatch.setattr(
        command.gdapi,
        "get_user_by_name",
        lambda name: online_grinder if name.casefold() == "mrspaghetti" else None,
    )
    monkeypatch.setattr(
        command.gdapi,
        "get_user_info",
        lambda aid: online_grinder if aid == 1711800 else None,
    )

    captured_models = []
    real_render = render.render

    def spy_render(model, images=None, *, show_activity=False):
        captured_models.append(model)
        return real_render(model, images, show_activity=show_activity)

    monkeypatch.setattr(command.profile_render, "render", spy_render)

    # Username lookup falls back to online profile without local/synced data.
    jpg = await command.generate("qq:bot:999", target="mrspaghetti")
    assert jpg.startswith(b"\xff\xd8\xff")
    model = captured_models[-1]
    assert model.header.source_kind == "online"
    assert model.header.username == "MrSpaghetti"
    assert model.header.global_rank == 1
    assert model.header.followers == 182807
    assert model.header.creator_points == 112
    assert model.header.mod_level == 1
    assert render._subtitle_items(model.header) == [
        ("rank.png", "#1"),
        ("secret_coin.png", "164"),
        ("user_coin.png", "48,484"),
        ("diamond.png", "373,260"),
        ("followers.png", "182,807"),
        ("creator_points.png", "112"),
    ]
    assert model.demon_split.visible and model.demon_split.classic.all == 8904
    assert model.demon_split.plat.all == 582
    assert model.non_demon_split.visible and model.non_demon_split.classic.all == 46372
    assert model.collection.visible and len(model.collection.items) == 7

    # Rendered online card omits empty Hardest panel (shorter than local empty top).
    with Image.open(BytesIO(jpg)) as online_img:
        online_img.load()
        assert online_img.width == 1440
        local_equiv = replace_header_source(model, "local")
        with Image.open(BytesIO(real_render(local_equiv))) as local_img:
            local_img.load()
            assert local_img.height - online_img.height == 80 + render.GAP

    # Pure digits no longer fall back to get_user_info(account_id).
    id_miss = await command.generate("qq:bot:999", target="1711800")
    assert isinstance(id_miss, str) and "未找到" in id_miss

    # @mention never falls back to public GD username search.
    mention_miss = await command.generate("qq:bot:999", target="MrSpaghetti", is_mention=True)
    assert isinstance(mention_miss, str) and "未找到" in mention_miss

    # Missing breakdowns hide Demon Split / Non-Demons instead of showing fake zeros.
    sparse_user = SimpleNamespace(
        user_name="SparseUser",
        account_id=42,
        stars=10,
        moons=0,
        demons_count=1,
        color=0,
        color2=3,
        color3=None,
        acc_glow=0,
        acc_icon=1,
        demons_breakdown=None,
        classic_levels=None,
        platformer_levels=None,
    )
    sparse_model = command._build_online_model(sparse_user)
    assert not sparse_model.demon_split.visible
    assert not sparse_model.non_demon_split.visible
    assert not sparse_model.collection.visible
    assert real_render(sparse_model).startswith(b"\xff\xd8\xff")

    # GDAPIBlocked surfaces the friendly 1005 message.
    def blocked(_):
        raise command.gdapi.GDAPIBlocked("1005")

    monkeypatch.setattr(command.gdapi, "get_user_by_name", blocked)
    blocked_msg = await command.generate("qq:bot:999", target="BlockedPlayer")
    assert isinstance(blocked_msg, str) and "1005" in blocked_msg

    # Extreme stats + max-length username never overlap past stat icon boundary.
    labels = []
    orig_label = render._label

    def track_label(draw, x, y, text, size, width, *args, **kwargs):
        labels.append((x, text, width))
        return orig_label(draw, x, y, text, size, width, *args, **kwargs)

    monkeypatch.setattr(render, "_label", track_label)
    extreme = pm.HeaderModel(
        username="W" * 15,
        source_kind="online",
        profile_mode="online",
        stars=999_999_999,
        moons=99_999_999,
        demons=99_999_999,
        stats={},
        icons={},
        mod_level=3,
    )
    canvas = Image.new("RGB", (render.WIDTH, 200), render.BG)
    render._header(canvas, render.ImageDraw.Draw(canvas), extreme, 120)
    name_call = next(item for item in labels if item[1] == "W" * 15)
    min_stat_x = min(item[0] - item[2] for item in labels if item[1] != "W" * 15)
    assert name_call[0] + name_call[2] < min_stat_x

    # Mod badges 1/2/3 all load cleanly; invalid modlevel is dropped.
    for level in (1, 2, 3):
        assert render._local_icon(f"mod_{level}.png").mode == "RGBA"
    zero_header = pm.HeaderModel(
        username="NoMod",
        source_kind="online",
        profile_mode="online",
        stars=10,
        moons=0,
        demons=0,
        stats={"secret_coins": 0, "user_coins": 0, "diamonds": 0},
        icons={},
        global_rank=0,
        followers=0,
        creator_points=0,
    )
    assert render._subtitle_items(zero_header) == [
        ("secret_coin.png", "0"),
        ("user_coin.png", "0"),
        ("diamond.png", "0"),
    ]
    bad_mod = command._apply_online_header(
        zero_header, SimpleNamespace(color=None, color2=None, modlevel=99)
    )
    assert bad_mod.mod_level is None


def replace_header_source(model, source_kind):
    from dataclasses import replace

    return replace(model, header=replace(model.header, source_kind=source_kind))


def test_query_view_cache_disk_persistence_and_503_retry(monkeypatch, tmp_path):
    sleeps = []
    monkeypatch.setattr(ps, "_sleep", sleeps.append)

    cache1 = ps.QueryViewCache(max_entries=2, persist_dir=tmp_path, max_disk_entries=2)
    view = _sample_query_view(cursor="disk-c1", stars=555)
    cache1.put("http://local", "u1", "p1", view)

    # Fresh cache instance reloads persisted snapshot from gzip disk store.
    cache2 = ps.QueryViewCache(max_entries=2, persist_dir=tmp_path, max_disk_entries=2)
    reloaded = cache2.get("http://local", "u1", "p1")
    assert reloaded is not None and reloaded["cursor"] == "disk-c1"
    # Isolated by env_url.
    assert cache2.get("http://remote", "u1", "p1") is None

    # Evict removes both RAM and disk copy.
    cache2.evict("http://local", "u1", "p1")
    assert cache2.get("http://local", "u1", "p1") is None
    cache3 = ps.QueryViewCache(max_entries=2, persist_dir=tmp_path, max_disk_entries=2)
    assert cache3.get("http://local", "u1", "p1") is None

    # Disk pruning bounds file count per env.
    for idx in range(3):
        cache3.put("http://local", f"u{idx}", f"p{idx}", _sample_query_view(profile=f"p{idx}", cursor=f"c{idx}"))
    disk_files = list(tmp_path.rglob("*.json.gz"))
    assert len(disk_files) == 2

    # 503 retry backs off once with clamped Retry-After on query/changes.
    attempts = {"count": 0}

    def flaky_requester(owner, action, *, timeout=10.0, **fields):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise ps.ServiceBusyError("busy", retry_after=99)
        return _sample_query_view(profile="p9", cursor="c-ok", stars=777)

    bundle = ps.fetch_service_profile(
        "u9", "p9", requester=flaky_requester, cache=cache3, env_url="http://local"
    )
    assert bundle.account.stats["stars"] == 777
    assert attempts["count"] == 2
    assert sleeps == [ps.MAX_503_RETRY_WAIT]

    # Repeated 503 on changes raises without evicting the valid cached cursor.
    def always_busy(owner, action, *, timeout=10.0, **fields):
        raise ps.ServiceBusyError("still busy", retry_after=1)

    with pytest.raises(ps.ServiceBusyError):
        ps.fetch_service_profile(
            "u9", "p9", requester=always_busy, cache=cache3, env_url="http://local"
        )
    assert cache3.get("http://local", "u9", "p9")["cursor"] == "c-ok"


async def test_forced_online_header_and_guarded_demon_split_override(monkeypatch):
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command
    from xiaozu_bot.plugins.gdlevelsearch.render.icons import FORMS

    full_icons = {form.key: idx + 1 for idx, form in enumerate(FORMS)}
    full_icons.update(color1=19, color2=12, glow=True, glowColor=51)

    # Complete local archive still fetches online user for extended header fields.
    complete_local = {
        "account": {"username": "FullPlayer", "account_id": 500},
        "snapshot": {"imported_at": 1700000000},
        "stats": {"stars": 1000, "moons": 200, "demons": 10, "secret_coins": 5, "user_coins": 6, "diamonds": 7},
        "icons": full_icons,
        "levels": {
            "online:101": {
                "completed": True,
                "sources": {"normal": {"completed": True, "stars": 4, "length": 2}},
            }
        },
    }
    monkeypatch.setattr(remote, "selected", SimpleNamespace(read_only=False, lookup=lambda owner: None))
    monkeypatch.setattr(ps.store, "profiles", SimpleNamespace(read_only=False, lookup=lambda owner: complete_local))

    online_calls = []

    def fake_online(name):
        online_calls.append(name)
        return SimpleNamespace(
            user_name="FullPlayer",
            account_id=500,
            global_rank=42,
            follower_count=1234,
            creator_points=9,
            modlevel=2,
            color=1,
            color2=2,
            color3=3,
            acc_glow=False,
        )

    captured = {}
    monkeypatch.setattr(command.gdapi, "get_user_by_name", fake_online)
    monkeypatch.setattr(command.profile_render, "render", lambda model, images: (captured.setdefault("m", model), b"\xff\xd8\xff")[1])

    res = await command.generate("qq:bot:1")
    assert res == b"\xff\xd8\xff"
    assert online_calls == ["FullPlayer"]
    hdr = captured["m"].header
    assert (hdr.global_rank, hdr.followers, hdr.creator_points, hdr.mod_level) == (42, 1234, 9, 2)
    assert hdr.icons["color1"] == 19  # Complete save icons are preserved.


@pytest.mark.parametrize(("total", "raw"), [
    (371, [171, 82, 64, 16, 4, 0, 0, 0, 0, 0, 19, 15]),
    (336, [82, 20, 28, 8, 7, 79, 29, 19, 5, 1, 46, 6]),
    (316, [220, 22, 17, 6, 13, 5, 2, 1, 1, 1, 14, 11]),
])
def test_archive_demon_split_matches_identity_and_total(total, raw):
    from dataclasses import replace

    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command

    account, catalog = _make_bulk_demons(351, 0)
    account = replace(account, account_id=42, stats={"demons": total})
    model = pm.build_profile_model(account, catalog)
    user = SimpleNamespace(account_id=42, demons_count=total, demons_breakdown=raw)
    split = command._archive_demon_split(model, user)
    assert split.classic.all == sum(raw[:5]) < model.gddl_tier_split.tiered_total
    assert split.plat.all == sum(raw[5:10])
    assert (split.weekly.count, split.gauntlet.count) == tuple(raw[10:])
    assert command._archive_demon_split(replace(model, has_exclusions=True), user) is model.demon_split
    for patch in (
        {"account_id": 43}, {"demons_count": total - 1}, {"demons_count": total + 1},
        {"demons_breakdown": [0] * 12}, {"demons_breakdown": [total] * 12},
    ):
        other = SimpleNamespace(**(vars(user) | patch))
        assert command._archive_demon_split(model, other) is model.demon_split
    named = replace(model, header=replace(model.header, account_id=None))
    user.user_name = named.header.username.upper()
    assert command._archive_demon_split(named, user).classic.all == sum(raw[:5])
    user.user_name = "Different"
    assert command._archive_demon_split(named, user) is named.demon_split


def test_special_only_clears_and_main_demons_have_separate_counts():
    from xiaozu_bot.plugins.gdlevelsearch.api.recent_demons import RecentDemon

    levels = [_make_level(i, namespace="official") for i in (14, 18, 20, 21)]
    levels += [_make_level(i, source_key=key) for i, key in enumerate(
        ["weekly:100001", "gauntlet", "event:200001", "daily:1"], 100)]
    levels.append(_make_level(152765701, source_key="weekly:100002", stars=None, length=None))
    catalog = pm.CatalogSnapshot(
        gddl={i: pm.GddlEntry(i, "Special", "Medium", 7.0) for i in range(100, 104)},
        recent_demons={152765701: RecentDemon("Thermodynamix", "classic", 10, 12, "Medium", "", "")},
    )
    wins = [
        {"namespace": "official", "id": 20, "source": "normal", "evidence": "play_report"},
        {"namespace": "online", "id": 100, "source": "weekly", "evidence": "play_report"},
    ]
    model = pm.build_profile_model(
        _make_account(levels), catalog, denominators=pm.DemonDenominators(classic={"Medium": 5}),
        activity_view=_activity_payload(wins=wins),
    )
    split = model.demon_split
    assert split.classic.all == split.classic.counts["Easy"] == 3
    assert split.classic.all_delta == split.classic.deltas["Easy"] == 1
    assert model.collection.items[0].completed == model.top.classic_demons == 5
    assert split.weekly.count == 2 and split.gauntlet.count == 1
    assert model.gddl_tier_split.tiered_total == 4
    assert model.diagnostics.unknown_level_count == 0


def test_daily_demons_are_separate_from_non_dailies_and_weekly():
    from xiaozu_bot.plugins.gdaccount.commands import profile_command as command
    from xiaozu_bot.plugins.gdaccount.render.profile_render import _split_hints

    daily = _make_level(134077341, source_key="daily:3415", length=5)
    regular = _make_level(101, source_key="daily:3416", stars=6)
    event = _make_level(102, source_key="event:200024")
    catalog = pm.CatalogSnapshot()
    model = pm.build_profile_model(_make_account([daily, regular, event]), catalog)
    split = model.demon_split
    assert (split.daily.count, split.event.count, split.weekly.count) == (1, 1, 0)
    assert model.non_demon_split.daily.count == 1
    online = SimpleNamespace(demons_breakdown=[1] * 12)
    patched = command._apply_online_demon(split, online)
    hints = _split_hints(patched, True).split()
    assert hints[::3] == ["Weekly", "Gauntlet", "Event", "Daily"]
    assert hints[1::3] == ["1"] * 4
    partial = pm.build_profile_model(
        _make_account([daily, event], unresolved_slots=(22, 200021)), catalog
    )
    assert _split_hints(partial.demon_split, True).count("1+") == 2
    assert not partial.non_demon_split.daily.visible
    single = pm.build_profile_model(_make_account([daily]), catalog)
    assert not single.non_demon_split.daily.visible
    assert "Event" not in _split_hints(single.demon_split, True)
    empty = pm.build_profile_model(_make_account([regular]), catalog)
    assert not _split_hints(empty.demon_split, True)


def test_save_k76_fallback_respects_online_catalog_priority():
    import base64
    import gzip

    from xiaozu_bot.plugins.gdaccount.services import save

    def row(level, extra=""):
        return (
            f"<k>{level}</k><d><k>k1</k><i>{level}</i><k>k18</k><i>10</i>"
            f"<k>k19</k><i>100</i><k>k25</k><t/><k>k26</k><i>10</i><k>k23</k><i>3</i>{extra}</d>"
        )

    xml = (
        "<plist><dict><k>GJA_001</k><s>K76Tester</s><k>GJA_003</k><i>789</i>"
        "<k>GS_value</k><d><k>5</k><s>4</s><k>6</k><s>40</s><k>28</k><s>0</s>"
        "<k>8</k><s>0</s><k>12</k><s>0</s><k>13</k><s>0</s></d>"
        "<k>GS_completed</k><d></d><k>GLM_03</k><d>"
        # Omitted k76 -> Hard Demon fallback when missing online.
        + row(30001)
        # Explicit k76=3 (Easy) -> Easy fallback when missing online.
        + row(30002, "<k>k76</k><i>3</i>")
        # Explicit k76=6 (Extreme) -> Extreme fallback when missing online.
        + row(30003, "<k>k76</k><i>6</i>")
        # Online GDDL says Medium while save says Easy -> trusted online wins.
        + row(30004, "<k>k76</k><i>3</i>")
        + "</d></dict></plist>"
    )
    raw = base64.urlsafe_b64encode(gzip.compress(xml.encode())).translate(save.XOR)
    parsed = save.parse(raw)
    assert parsed["levels"]["online:30001"]["demon_difficulty"] == "Hard"
    assert parsed["levels"]["online:30002"]["demon_difficulty"] == "Easy"
    assert parsed["levels"]["online:30003"]["demon_difficulty"] == "Extreme"

    account = pm.normalize_local_profile(parsed)
    catalog = pm.CatalogSnapshot(
        gddl={30004: pm.GddlEntry(30004, "TrustedOnline", "Medium", 7.5)}
    )
    model = pm.build_profile_model(account, catalog)
    assert model.demon_split.classic.counts == {
        "Easy": 1,
        "Medium": 1,
        "Hard": 1,
        "Insane": 0,
        "Extreme": 1,
    }
    assert model.demon_split.classic.unclassified == 0




def test_imported_plat_demons_without_lengths():
    from xiaozu_bot.plugins.gdlevelsearch.api.rated_plat import RatedPlat

    rows = {
        138530778: RatedPlat("Really Fun Sorting", "Hard"),
        130554388: RatedPlat("D0ublecr0ssed", "Medium"),
        134077341: RatedPlat("Level Devil", "Easy"),
    }
    catalog = pm.CatalogSnapshot(
        rated_plat=rows,
        gddl={138530778: pm.GddlEntry(138530778, "Really Fun Sorting", "Hard", None)},
        platinfo={134077341: pm.PlatCatalogEntry(134077341, "Level Devil", "1 - BEGINNER")},
    )
    account = _make_account([
        _make_level(i, stars=None, length=None, attempts=n)
        for i, n in zip(rows, (4, 324, 58), strict=True)
    ])
    model = pm.build_profile_model(account, catalog)
    assert [e.level_id for e in model.top.plat.entries] == list(rows)
    assert [e.rank_source for e in model.top.plat.entries] == [
        "official_difficulty", "official_difficulty", "platinfo_tier"
    ]
    assert catalog.lookup_name("online", 130554388) == "D0ublecr0ssed"
    assert list(model.demon_split.plat.counts.values()) == [1, 1, 1, 0, 0]
    assert model.demon_split.plat.all == model.top.plat_demons == 3
    assert pm._infer_mode_without_length(138530778, pm.CatalogSnapshot(gddl=catalog.gddl)) == (
        "unknown", "unknown"
    )


@pytest.mark.parametrize(("level_id", "diff", "face"), [(71681909, "Easy", 2), (74593535, "Medium", 3)])
def test_downgrade_keeps_one_historical_clear(level_id, diff, face):
    from xiaozu_bot.plugins.gdlevelsearch.api.difficulty import CORRECTIONS

    catalog = pm.CatalogSnapshot(
        corrections=CORRECTIONS,
        gddl={level_id: pm.GddlEntry(level_id, "Stale", "Extreme", 30.0)},
    )
    denom = pm.DemonDenominators(classic={diff: 2})
    pin = pm.DisplayPreferences(classic_hardest=f"online:{level_id}")
    old = pm.NormalizedSource("weekly:1", "weekly", 1, True, 100, None, 10, 10, 3)
    level = _make_level(level_id, stars=9, extra_sources={"weekly:1": old})
    model = pm.build_profile_model(_make_account([level]), catalog, denominators=denom, preferences=pin)
    assert model.demon_split.classic.counts[diff] == 1
    assert model.non_demon_split.classic.all == 0
    assert model.top.classic.hardest.face_index == face
    assert model.gddl_tier_split.tiered_total == 0
    item, = model.collection.items
    assert (item.completed, item.denominator) == (1, 3)
    assert denom.classic[diff] == 2

    from xiaozu_bot.plugins.gdaccount.models import progress_model

    progress = progress_model.build_single_level_progress(_make_account([level]), level, catalog)
    assert (progress.stars, progress.face_index, progress.demon_difficulty) == (9, face, None)
    for stars in (9, None):
        current = pm.build_profile_model(_make_account([_make_level(level_id, stars=stars)]), catalog)
        assert current.non_demon_split.classic.counts["easy" if face == 2 else "normal"] == 1
        assert current.demon_split.classic.all == 0


def test_current_rating_overrides_stale_save():
    from xiaozu_bot.plugins.gdlevelsearch.api.rated_plat import RatedPlat

    catalog = pm.CatalogSnapshot(
        rated_plat={106675199: RatedPlat("An Evening Hike", "Easy")},
        gddl={i: pm.GddlEntry(i, "Test", "Medium", 4.5) for i in (106675199, 54321)},
    )
    account = _make_account([_make_level(i, stars=9) for i in (106675199, 54321)])
    model = pm.build_profile_model(account, catalog)
    assert model.demon_split.plat.counts["Easy"] == 1
    assert model.demon_split.classic.counts["Medium"] == 1
    assert model.non_demon_split.classic.all == 0


@pytest.mark.asyncio
async def test_main_level_cover_is_not_gddl_slot(monkeypatch):
    from xiaozu_bot.plugins.gdaccount.commands import b50
    from xiaozu_bot.plugins.gdlevelsearch.api import thumbnail

    async def fetch(key):
        return key.encode()

    monkeypatch.setattr(thumbnail, "_fetch_by_id", fetch)
    account = _make_account([_make_level(1, namespace="official", stars=1)])
    model = pm.build_profile_model(
        account, pm.CatalogSnapshot(), preferences=pm.DisplayPreferences(classic_hardest="official:1")
    )
    entry = model.top.classic.hardest
    assert entry.face_index == 2
    images = await b50.covers([entry, SimpleNamespace(namespace="online", level_id=1)])
    assert images == {("official", 1): b"1", 1: b"14"}


def test_b1_recent_demons_precedence_and_b2_classic_fallback():
    from xiaozu_bot.plugins.gdlevelsearch.api.recent_demons import RecentDemon

    ts = "2026-12-29T12:00:00Z"
    recent = {
        # Plat Easy overriding stale GDDL Medium (An Evening Hike).
        106675199: RecentDemon("An Evening Hike", "plat", 10, 11, "Easy", ts, ts),
        # Classic Easy missing from GDDL (Retail Rush, SkyBridge).
        154515655: RecentDemon("Retail Rush", "classic", 10, 11, "Easy", ts, ts),
        153345398: RecentDemon("SkyBridge", "classic", 10, 11, "Easy", ts, ts),
        # Classic Extreme missing from GDDL (must insert right after GDDL Extremes, before GDDL non-Extremes).
        155000001: RecentDemon("Brand New Extreme", "classic", 10, 15, "Extreme", ts, ts),
        # Classic Insane missing from GDDL (must go after GDDL-rated non-Extremes, above Easy fallback).
        155000002: RecentDemon("Brand New Insane", "classic", 10, 14, "Insane", ts, ts),
        # Classic level present in BOTH recent_demons and GDDL (dedup: counted once).
        155000003: RecentDemon("Already Rated", "classic", 10, 12, "Medium", ts, ts),
    }
    catalog = pm.CatalogSnapshot(
        recent_demons=recent,
        aredl_solo={1001: pm.AredlEntry(1001, "MainListEx", 10, "MainList")},
        gddl={
            1001: pm.GddlEntry(1001, "MainListEx", "Extreme", 34.0),
            1002: pm.GddlEntry(1002, "GddlEx", "Extreme", 25.0),
            1003: pm.GddlEntry(1003, "GddlInsane", "Insane", 17.5),
            106675199: pm.GddlEntry(106675199, "An Evening Hike", "Medium", None),
            155000003: pm.GddlEntry(155000003, "Already Rated", "Medium", 7.2),
        },
        gddl_two_player_ids=frozenset({155000009}),
    )

    # 1) Full ordering test: AREDL -> GDDL Extreme -> Official Extreme fallback -> GDDL non-Extreme -> Official Insane/Easy.
    levels = [
        _make_level(1001, stars=10, length=3),
        _make_level(1002, stars=10, length=3),
        _make_level(155000001, stars=None, length=None),  # no save stars/len; classified via recent_demons
        _make_level(1003, stars=10, length=3),
        _make_level(155000003, stars=10, length=3),
        _make_level(155000002, stars=10, length=3),
        _make_level(154515655, stars=None, length=None),
        _make_level(153345398, stars=10, length=3),
        _make_level(106675199, stars=None, length=None),
        _make_level(155000009, stars=10, length=3),  # 2P Classic without 2P GDDL rating -> stays out of official fallback
    ]
    model = pm.build_profile_model(_make_account(levels), catalog)

    # An Evening Hike classified as Plat Easy (overrides stale GDDL Medium) and counted once.
    assert model.demon_split.plat.counts["Easy"] == 1
    assert model.demon_split.plat.counts["Medium"] == 0
    assert model.demon_split.plat.all == 1

    # Classic Top 5 order: AREDL #10 -> GDDL Extreme T25 -> Official Extreme Demon -> GDDL T17.5 -> GDDL T7.2.
    assert [e.level_id for e in model.top.classic.entries] == [
        1001, 1002, 155000001, 1003, 155000003,
    ]
    ext_fb = model.top.classic.entries[2]
    assert ext_fb.rank_source == "official_difficulty"
    assert ext_fb.rank_display == "Extreme Demon"
    assert ext_fb.gddl_tier is None
    assert ext_fb.is_approximate_order is True

    # Classic Split includes all 8 Solo Classic Demons (+ 1 unclassified 2P = 9 total, no double count on 155000003).
    assert model.demon_split.classic.counts == {
        "Easy": 2,
        "Medium": 1,
        "Hard": 0,
        "Insane": 2,
        "Extreme": 3,
    }
    assert model.demon_split.classic.all == 9
    # Only the 4 levels with real GDDL Rating enter GDDL Tier Split (no fake Tiers!).
    assert model.gddl_tier_split.tiered_total == 4

    # 2) Player with ONLY non-GDDL official Classic Demons -> ranked Extreme -> Insane -> Easy (ID tie-break).
    only_fb = pm.build_profile_model(
        _make_account([
            _make_level(154515655, stars=None, length=None),
            _make_level(153345398, stars=None, length=None),
            _make_level(155000002, stars=10, length=3),
            _make_level(155000009, stars=10, length=3),
        ]),
        catalog,
    )
    assert [e.level_id for e in only_fb.top.classic.entries] == [155000002, 153345398, 154515655]
    assert [e.rank_display for e in only_fb.top.classic.entries] == [
        "Insane Demon", "Easy Demon", "Easy Demon",
    ]
    assert only_fb.gddl_tier_split.tiered_total == 0

    # 3) Manual Hardest on an unrated-by-GDDL Classic Demon shows official difficulty label.
    pinned = pm.build_profile_model(
        _make_account([_make_level(154515655, stars=None, length=None)]),
        catalog,
        preferences=pm.DisplayPreferences(classic_hardest="online:154515655"),
    )
    assert pinned.top.classic.hardest.rank_source == "official_difficulty"
    assert pinned.top.classic.hardest.rank_display == "Easy Demon"
    assert pinned.top.classic.hardest.gddl_tier is None


def test_b1_plat_easy_full_278_id_fixture():
    """Offline regression fixture mirroring NEW_RATE.md B1.5 (278 Plat Easy IDs)."""
    from xiaozu_bot.plugins.gdlevelsearch.api.rated_plat import RatedPlat

    rows = {100000 + i: RatedPlat(f"PlatEasy{i}", "Easy") for i in range(278)}
    catalog = pm.CatalogSnapshot(
        rated_plat=rows,
        gddl={1: pm.GddlEntry(1, "Stub", "Easy", 1.0)},
    )
    denom = pm.DemonDenominators(plat={"Easy": 278, "Medium": 183, "Hard": 168, "Insane": 177, "Extreme": 212})
    account = _make_account([_make_level(lid, stars=None, length=None) for lid in rows])
    model = pm.build_profile_model(account, catalog, denominators=denom)
    assert model.demon_split.plat.counts["Easy"] == 278
    assert model.demon_split.plat.all == 278
    easy_item = next(it for it in model.collection.items if it.mode == "plat" and it.difficulty == "Easy")
    assert (easy_item.completed, easy_item.denominator) == (278, 278)
