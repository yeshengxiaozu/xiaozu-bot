"""Offline unit tests for two-in-one *gdprogress (model, render, command)."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from tests.conftest import only_text, run_handler
from xiaozu_bot.plugins import gdaccount
from xiaozu_bot.plugins.gdaccount.commands import profile_command, progress_command
from xiaozu_bot.plugins.gdaccount.models import profile_model as pm
from xiaozu_bot.plugins.gdaccount.models import progress_model as pgm
from xiaozu_bot.plugins.gdaccount.render import progress_render as pgr
from xiaozu_bot.plugins.gdaccount.services import profile_source as ps
from xiaozu_bot.plugins.gdaccount.services import remote


def _source(
    key: str = "normal",
    *,
    completed: bool = False,
    normal_percent: int | None = 78,
    practice_percent: int | None = 100,
    attempts: int | None = 1200,
    stars: int | None = 10,
    length: int | None = 4,
    progress_deltas: tuple[int, ...] | None = None,
) -> pm.NormalizedSource:
    origin, slot = pm._parse_source_key(key)
    return pm.NormalizedSource(
        source_key=key,
        origin=origin,
        slot=slot,
        completed=completed,
        normal_percent=normal_percent,
        practice_percent=practice_percent,
        attempts=attempts,
        stars=stars,
        length=length,
        progress_deltas=progress_deltas,
    )


def _level(
    level_id: int,
    *,
    namespace: str = "online",
    completed: bool = False,
    excluded: bool = False,
    normal_percent: int | None = 78,
    sources: dict[str, pm.NormalizedSource] | None = None,
    stars: int | None = 10,
    length: int | None = 4,
) -> pm.NormalizedLevel:
    srcs = sources or {
        "normal": _source(
            "normal",
            completed=completed,
            normal_percent=normal_percent,
            stars=stars,
            length=length,
        )
    }
    return pm.NormalizedLevel(
        original_key=f"{namespace}:{level_id}",
        namespace=namespace,
        level_id=level_id,
        completed=completed and not excluded,
        excluded=excluded,
        sources=srcs,
        normal_percent=normal_percent,
        practice_percent=100,
        stars=stars,
        length=length,
        stars_conflict=False,
        length_conflict=False,
        mode_conflict=False,
    )


def _account(
    levels: list[pm.NormalizedLevel],
    *,
    source_kind: str = "service",
    profile_mode: str = "merged",
    username: str = "SynthPlayer",
    excluded: frozenset[str] = frozenset(),
    normal_corrections: dict[str, int] | None = None,
    solo_levels: frozenset[str] = frozenset(),
) -> pm.NormalizedAccountInput:
    return pm.NormalizedAccountInput(
        source_kind=source_kind,
        profile_mode=profile_mode,
        username=username,
        stats={"stars": 1000, "moons": 200, "demons": 50},
        icons={"cube": 1, "color1": 9, "color2": 12, "glow": True, "glowColor": 9},
        levels={lv.original_key: lv for lv in levels},
        excluded=excluded,
        manual_hardest=None,
        unresolved_slots=(),
        normal_corrections=normal_corrections or {},
        solo_levels=solo_levels,
    )


def _activity_view(
    *,
    as_of: str = "2027-01-04T08:30:00.000Z",
    history_available_at: str | None = "2026-12-27T08:30:00.000Z",
    coverage_flags: list[str] | None = None,
    macro_fields: dict | None = None,
    wins: list[dict] | None = None,
    activity: list[dict] | None = None,
    attempt_coverage: dict | None = None,
) -> dict:
    return {
        "schemaVersion": 1,
        "profile": "p1",
        "activityVersion": 1,
        "cursor": "c1",
        "asOf": as_of,
        "window": {
            "kind": "rolling168h",
            "start": "2026-12-28T08:30:00.000Z",
            "end": as_of,
        },
        "coverage": {
            "enabledAt": "2026-12-27T00:25:15.000Z",
            "firstBaselineAt": history_available_at,
            "historyAvailableAt": history_available_at,
            "lastDiskAt": as_of,
            "state": "partial" if coverage_flags else "observed",
            "flags": list(coverage_flags or []),
            "truncated": False,
            "omittedRows": 0,
        },
        "macro": {"mode": "merged", "fields": macro_fields or {}},
        "wins": list(wins or []),
        "activity": list(activity or []),
        "attemptCoverage": attempt_coverage
        or {
            "candidateKeys": 0,
            "comparableKeys": 0,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 0,
            "complete": True,
        },
    }


# ---------------------------------------------------------------------------
# 1. Single-level model & renderer tests
# ---------------------------------------------------------------------------


def test_single_level_k88_autofold_and_render():
    src = _source(
        "normal",
        completed=False,
        normal_percent=78,
        attempts=14820,
        progress_deltas=(12, 9, 13, 8, 11, 8, 10, 7),
    )
    lv = _level(10565740, completed=False, normal_percent=78, sources={"normal": src})
    catalog = pm.CatalogSnapshot(
        gddl={10565740: pm.GddlEntry(10565740, "Bloodbath", "Extreme", 23.98)},
        aredl_solo={10565740: pm.AredlEntry(10565740, "Bloodbath", 889, "MainList")},
    )
    act = _activity_view(
        activity=[
            {
                "namespace": "online",
                "id": 10565740,
                "source": "normal",
                "normal": {"before": 61, "best": 78, "raised": True},
                "attempts": [{"device": "d1", "insideDelta": 1240, "flags": []}],
                "flags": [],
            }
        ],
        attempt_coverage={
            "candidateKeys": 1,
            "comparableKeys": 1,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 1240,
            "complete": True,
        },
    )
    model = pgm.build_single_level_progress(
        _account([lv]), lv, catalog, author="Riot", activity_view=act
    )
    assert model.display_name == "Bloodbath"
    assert model.primary_badge == "AREDL #889"
    assert model.secondary_badge == "GDDL T23.98"
    assert model.show_pb_bar is True and model.normal_pb == 78
    assert model.total_attempts == 14820 and model.attempts_is_lower_bound is False
    assert model.seven_day_attempts == 1240 and model.seven_day_lower_bound is False
    assert model.seven_day_pb_raised is True
    assert (model.seven_day_pb_before, model.seven_day_pb_best) == (61, 78)
    assert [s.percent for s in model.milestones] == [12, 21, 34, 42, 53, 61, 71, 78]
    assert [s.is_recent for s in model.milestones] == [
        False, False, False, False, False, False, True, True,
    ]
    assert model.show_progression is True
    # Only Normal source exists -> Entry Sources auto-folded!
    assert model.show_sources is False

    png_folded = pgr.render_single_level(model, {})
    with Image.open(BytesIO(png_folded)) as im_folded:
        assert im_folded.width == pgr.SINGLE_WIDTH
        folded_h = im_folded.height

    # Multi-source expands Entry Sources and uses max single-source attempts lower bound.
    lv_multi = _level(
        10565740,
        completed=True,
        normal_percent=78,
        sources={
            "normal": src,
            "weekly:100": _source(
                "weekly:100", completed=True, normal_percent=100, attempts=320
            ),
        },
    )
    m_multi = pgm.build_single_level_progress(_account([lv_multi]), lv_multi, catalog)
    assert m_multi.show_sources is True
    assert [s.origin for s in m_multi.active_sources] == ["normal", "weekly"]
    assert m_multi.total_attempts == 14820 and m_multi.attempts_is_lower_bound is True

    png_multi = pgr.render_single_level(m_multi, {})
    with Image.open(BytesIO(png_multi)) as im_multi:
        assert im_multi.height > folded_h


def test_single_level_a1_exclusion_caps_k88_and_a5_plat_pb():
    # A1: Excluded level with normal correction=67 caps k88 milestones at 67 and hides raw 100.
    src_corr = _source(
        "normal",
        completed=False,
        normal_percent=67,
        attempts=500,
        progress_deltas=(20, 25, 22, 18, 15),  # cumulative: 20, 45, 67, 85, 100
    )
    lv_corr = _level(
        201, completed=True, excluded=True, normal_percent=67, sources={"normal": src_corr}
    )
    acc_corr = _account(
        [lv_corr],
        excluded=frozenset({"online:201"}),
        normal_corrections={"online:201": 67},
    )
    m_corr = pgm.build_single_level_progress(acc_corr, lv_corr, pm.CatalogSnapshot())
    assert [s.percent for s in m_corr.milestones] == [20, 45, 67]
    assert m_corr.status_label == "Excluded"

    # Excluded with raw 100 cleared to None -> hides k88 completely and hides PB bar.
    lv_excl_none = _level(
        202, completed=True, excluded=True, normal_percent=None, sources={"normal": src_corr}
    )
    acc_none = _account([lv_excl_none], excluded=frozenset({"online:202"}))
    m_none = pgm.build_single_level_progress(acc_none, lv_excl_none, pm.CatalogSnapshot())
    assert m_none.milestones == () and m_none.show_progression is False
    assert m_none.show_pb_bar is False

    # A5: Plat hides PB bar for 0 and 100, shows PB bar for 1..99 (autoscroller).
    for pct, expect_bar in ((0, False), (67, True), (100, False)):
        lv_plat = _level(
            300 + pct,
            completed=(pct == 100),
            normal_percent=pct,
            stars=10,
            length=5,
        )
        m_plat = pgm.build_single_level_progress(
            _account([lv_plat]), lv_plat, pm.CatalogSnapshot()
        )
        assert m_plat.show_pb_bar is expect_bar
        png = pgr.render_single_level(m_plat, {})
        assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_k88_normalized_from_both_local_and_service():
    local = {
        "account": {"account_id": 1, "username": "Local"},
        "snapshot": {"source": "file"},
        "stats": {"stars": 100},
        "levels": {
            "online:999": {
                "completed": False,
                "normal_percent": 50,
                "sources": {
                    "normal": {
                        "completed": False,
                        "normal_percent": 50,
                        "attempts": 80,
                        "progress_deltas": [15, 20, 15],
                        "stars": 10,
                        "length": 3,
                    }
                },
            }
        },
    }
    norm_local = pm.normalize_local_profile(local)
    assert norm_local.levels["online:999"].sources["normal"].progress_deltas == (15, 20, 15)

    service_view = {
        "schemaVersion": 1,
        "profile": "p1",
        "username": "Synced",
        "cursor": "c1",
        "active": None,
        "devices": [],
        "current": {
            "stats": {"stars": 100},
            "icons": {},
            "levels": {
                "online:999:normal:0": {
                    "normal": 50,
                    "attempts": 80,
                    "k88": "15,20,15",
                }
            },
        },
        "disk": None,
        "history": {"online:999:normal:0": {"normal": 50, "won": False}},
        "completed": [],
        "excluded": [],
        "corrections": {},
    }
    norm_svc = pm.normalize_service_query(service_view, "p1")
    assert norm_svc.levels["online:999"].sources["normal"].progress_deltas == (15, 20, 15)


# ---------------------------------------------------------------------------
# 2. Weekly digest model & renderer tests
# ---------------------------------------------------------------------------


def test_weekly_digest_model_and_render():
    lv_bb = _level(10565740, completed=False, normal_percent=78, stars=10, length=4)
    lv_plat = _level(122287167, completed=True, normal_percent=100, stars=10, length=5)
    lv_excl = _level(999999, completed=True, excluded=True, normal_percent=None, stars=10, length=3)
    catalog = pm.CatalogSnapshot(
        gddl={
            10565740: pm.GddlEntry(10565740, "Bloodbath", "Extreme", 23.98),
            122287167: pm.GddlEntry(122287167, "SUMMER", "Extreme", None),
        },
        aredl_solo={10565740: pm.AredlEntry(10565740, "Bloodbath", 889, "MainList")},
        arepl={122287167: pm.AredlEntry(122287167, "SUMMER", 165, "MainList")},
    )
    act = _activity_view(
        macro_fields={
            "stars": {"displayDelta": 42, "insideDelta": 42, "flags": []},
            "moons": {"displayDelta": 15, "insideDelta": 10, "flags": ["straddles_start"]},
            "demons": {"displayDelta": 2, "insideDelta": 2, "flags": []},
        },
        wins=[
            {
                "namespace": "online",
                "id": 122287167,
                "source": "normal",
                "evidence": "play_report",
                "stars": 10,
                "length": 5,
                "firstObserved": "2027-01-03T10:00:00.000Z",
            },
            {
                "namespace": "online",
                "id": 999999,
                "source": "normal",
                "evidence": "play_report",
                "stars": 10,
                "length": 3,
                "firstObserved": "2027-01-03T11:00:00.000Z",
            },
        ],
        activity=[
            {
                "namespace": "online",
                "id": 10565740,
                "source": "normal",
                "stars": 10,
                "length": 4,
                "normal": {"before": 61, "best": 78, "raised": True},
                "attempts": [{"device": "d1", "insideDelta": 1240, "flags": []}],
                "flags": [],
            },
            {
                "namespace": "online",
                "id": 122287167,
                "source": "normal",
                "stars": 10,
                "length": 5,
                "normal": {"before": 0, "best": 100, "raised": True},
                "attempts": [{"device": "d1", "insideDelta": 420, "flags": []}],
                "flags": [],
            },
        ],
        attempt_coverage={
            "candidateKeys": 2,
            "comparableKeys": 2,
            "unknownKeys": 0,
            "overlapKeys": 0,
            "comparableSubtotal": 1660,
            "complete": True,
        },
    )
    acc = _account([lv_bb, lv_plat, lv_excl], excluded=frozenset({"online:999999"}))
    model = pgm.build_weekly_progress(acc, catalog, activity_view=act)
    assert model.has_content is True
    assert model.window_label == "12-28 ~ 01-04 · 7 Days"
    # straddles_start prefers insideDelta (10) with lower_bound=True.
    gains_by_label = {g.label: g for g in model.macro_gains}
    assert gains_by_label["Stars"].value == 42 and gains_by_label["Stars"].is_lower_bound is False
    assert gains_by_label["Moons"].value == 10 and gains_by_label["Moons"].is_lower_bound is True
    # Excluded win 999999 filtered out; SUMMER preserved with UTC+8 date 01-03.
    assert [c.level_id for c in model.recent_clears] == [122287167]
    assert model.recent_clears[0].rank_badge == "AREPL #165"
    assert model.recent_clears[0].observed_date == "01-03"
    # Focus cards: Bloodbath shows PB bar + pb_before=61; Plat cleared 100 hides PB bar (A5).
    assert [c.level_id for c in model.focus.cards] == [10565740, 122287167]
    assert model.focus.cards[0].show_pb_bar is True and model.focus.cards[0].pb_before == 61
    assert model.focus.cards[1].show_pb_bar is False

    png = pgr.render_weekly(model, {})
    with Image.open(BytesIO(png)) as im:
        assert im.width == 1440
        assert im.height > 400


# ---------------------------------------------------------------------------
# 3. Command routing, picker session, and selection-change guard
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_progress_sessions():
    progress_command.sessions.clear()
    yield
    for sess in list(progress_command.sessions.values()):
        progress_command.close(sess)


async def test_gdprogress_help_and_local_weekly_message(
    monkeypatch, fake_bot, make_group_event
):
    from nonebot.adapters.onebot.v11 import Message

    # Help
    await run_handler(
        gdaccount.gdprogress,
        fake_bot,
        make_group_event("*gdprogress help"),
        arg=Message("help"),
    )
    assert "*gdprogress" in only_text(fake_bot)

    # Local import + no-arg weekly -> explains synced-only & suggests single-level
    local_acc = _account([_level(10565740)], source_kind="local", profile_mode="local")
    monkeypatch.setattr(
        progress_command,
        "_load_bundle_sync",
        lambda owner, include_activity=False: (
            None,
            0,
            ps.FetchedProfileBundle(
                account=local_acc,
                activity_view=None,
                activity_degraded_reason=None,
            ),
        ),
    )
    fake_bot.calls.clear()
    await run_handler(
        gdaccount.gdprogress,
        fake_bot,
        make_group_event("*gdprogress"),
        arg=Message(""),
    )
    text = only_text(fake_bot)
    assert "本地导入档" in text and "*gdprogress <关卡名或ID>" in text
    assert "*gdprofiles" in text


async def test_gdprogress_single_level_picker_and_cancel(monkeypatch):
    lv1 = _level(101, completed=False, normal_percent=55)
    lv2 = _level(102, completed=True, normal_percent=100)
    acc = _account([lv1, lv2])
    catalog = pm.CatalogSnapshot(
        gddl={
            101: pm.GddlEntry(101, "Bloodlust", "Extreme", 30.0),
            102: pm.GddlEntry(102, "Bloodbath", "Extreme", 24.0),
        }
    )
    bundle = ps.FetchedProfileBundle(
        account=acc, activity_view=None, activity_degraded_reason=None
    )
    monkeypatch.setattr(
        progress_command,
        "_load_bundle_sync",
        lambda owner, include_activity=False: ("p1", 1, bundle),
    )
    monkeypatch.setattr(pm, "load_local_catalog", lambda include_level_cache=False: catalog)
    monkeypatch.setattr(remote, "selected", SimpleNamespace(read_only=False, lookup=lambda o: "p1"))
    monkeypatch.setattr(remote, "selection_version", lambda o: 1)

    async def _no_thumbs(ids):
        return {}

    monkeypatch.setattr(progress_command, "_fetch_thumbnails", _no_thumbs)

    key = ("owner1", "group_1_u1")
    # Ambiguous partial query opens picker session.
    res = await progress_command.handle_command(key, "owner1", "Blood")
    assert isinstance(res, str) and "请回复编号" in res
    assert progress_command.matches_reply(key, "1") is True
    assert progress_command.matches_reply(key, "9") is False

    # Reply 1 renders PNG card.
    picked = await progress_command.handle_reply(key, "1")
    assert isinstance(picked, bytes) and picked[:8] == b"\x89PNG\r\n\x1a\n"
    assert key not in progress_command.sessions

    # Re-open picker and cancel with 0.
    await progress_command.handle_command(key, "owner1", "Blood")
    cancelled = await progress_command.handle_reply(key, "0")
    assert cancelled == "已取消选择。"
    assert key not in progress_command.sessions


async def test_gdprogress_weekly_warming_up_and_selection_guard(monkeypatch):
    acc = _account([_level(10565740)])
    # Warming up (only 24h elapsed -> 168h = 7 days remaining)
    warm_act = _activity_view(
        history_available_at="2027-01-03T08:30:00.000Z",
        as_of="2027-01-04T08:30:00.000Z",
    )
    bundle = ps.FetchedProfileBundle(
        account=acc, activity_view=warm_act, activity_degraded_reason=None
    )
    monkeypatch.setattr(
        progress_command,
        "_load_bundle_sync",
        lambda owner, include_activity=False: ("p1", 1, bundle),
    )
    monkeypatch.setattr(pm, "load_local_catalog", lambda include_level_cache=False: pm.CatalogSnapshot())

    msg = await progress_command.generate_weekly("owner1")
    assert isinstance(msg, str) and "8 天基线" in msg and "7 天" in msg

    # Selection changed mid-generation aborts weekly image send.
    ready_act = _activity_view(
        macro_fields={"stars": {"displayDelta": 10, "insideDelta": 10, "flags": []}}
    )
    ready_bundle = ps.FetchedProfileBundle(
        account=acc, activity_view=ready_act, activity_degraded_reason=None
    )
    monkeypatch.setattr(
        progress_command,
        "_load_bundle_sync",
        lambda owner, include_activity=False: ("p1", 1, ready_bundle),
    )
    monkeypatch.setattr(
        progress_command, "_selection_unchanged", lambda o, p, v: False
    )
    monkeypatch.setattr(profile_command, "_query_cache", ps.QueryViewCache(max_entries=2))
    aborted = await progress_command.generate_weekly("owner1")
    assert isinstance(aborted, str) and "档案已切换" in aborted


def test_single_level_coins_completion_date_and_live_events():
    # Classic level with k88 + live pb_events dates + exact completedAt + coins.
    lv = _level(
        10565740,
        normal_percent=100,
        completed=True,
        sources={
            "normal": _source(
                "normal",
                completed=True,
                normal_percent=100,
                attempts=5000,
                progress_deltas=(40, 35, 25),
            )
        },
    )
    lv = pm.replace(lv, collected_coins=2)
    acc = _account([lv])
    cat = pm.CatalogSnapshot()
    events = [
        {"order": 1, "before": 40, "after": 75, "achievedAt": "2026-12-28T16:30:00.000Z"},
        {"order": 2, "before": 75, "after": 100, "achievedAt": "2026-12-30T14:00:00.000Z"},
    ]
    model = pgm.build_single_level_progress(
        acc,
        lv,
        cat,
        author="Riot",
        completion_item={"completedAt": "2026-12-30T14:00:00.000Z"},
        pb_events=events,
        total_coins=3,
        coin_kind="verified",
    )
    assert model.completed_date_label == "2026-12-30"
    assert model.total_coins == 3
    assert model.collected_coins == 2
    assert model.progression_source == "k88+events"
    assert [s.achieved_date for s in model.milestones] == [None, "12-29", "12-30"]
    png = pgr.render_single_level(model)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"

    # Plat level with NO k88 uses live pb_events for 1-99% progression.
    plat_lv = _level(
        111111,
        length=5,
        normal_percent=65,
        completed=False,
        sources={
            "normal": _source(
                "normal",
                completed=False,
                normal_percent=65,
                attempts=120,
                length=5,
                progress_deltas=None,
            )
        },
    )
    plat_acc = _account([plat_lv])
    plat_events = [
        {"order": 1, "before": 0, "after": 32, "achievedAt": "2026-12-29T02:00:00.000Z"},
        {"order": 2, "before": 32, "after": 65, "achievedAt": "2026-12-30T02:00:00.000Z"},
    ]
    plat_model = pgm.build_single_level_progress(
        plat_acc,
        plat_lv,
        pm.CatalogSnapshot(),
        pb_events=plat_events,
        total_coins=0,
    )
    assert plat_model.show_progression is True
    assert plat_model.progression_source == "events"
    assert [(s.percent, s.achieved_date) for s in plat_model.milestones] == [
        (32, "12-29"),
        (65, "12-30"),
    ]
    assert plat_model.total_coins == 0
    assert plat_model.completed_date_label is None

    # Excluded level must suppress completion date, collected coins, and events above lowered PB.
    excl_lv = pm.replace(lv, completed=False, excluded=True, normal_percent=50)
    excl_acc = _account([excl_lv], excluded=frozenset({"online:10565740"}))
    excl_acc = pm.replace(excl_acc, normal_corrections={"online:10565740": 50})
    excl_model = pgm.build_single_level_progress(
        excl_acc,
        excl_lv,
        cat,
        completion_item={"completedAt": "2026-12-30T14:00:00.000Z"},
        pb_events=events,
        total_coins=3,
    )
    assert excl_model.completed_date_label is None
    assert excl_model.collected_coins is None
    assert all(s.percent <= 50 for s in excl_model.milestones)


def test_load_bundle_sync_local_profile_with_corrections(tmp_path, monkeypatch):
    from xiaozu_bot.plugins.gdaccount.storage import config_store, state

    owner = "QQ:bot1:u_local"
    local_store = state.AccountStore(tmp_path)
    local_store.replace(
        owner,
        {
            "account": {"username": "LocalUser", "account_id": 101},
            "snapshot": {"imported_at": 1700000000},
            "stats": {"stars": 10, "moons": 0, "demons": 1},
            "levels": {
                "online:55224007": {
                    "completed": True,
                    "normal_percent": 100,
                    "practice_percent": 100,
                    "coins": 2,
                    "sources": {
                        "normal": {
                            "completed": True,
                            "normal_percent": 100,
                            "practice_percent": 100,
                            "attempts": 50,
                            "stars": 10,
                            "length": 3,
                            "coins": 2,
                        }
                    },
                }
            },
        },
        confirmed=True,
    )
    sel = remote.Selections(tmp_path / "selection.json")
    monkeypatch.setattr(remote, "selected", sel)
    monkeypatch.setattr(
        remote, "resolve_selected", lambda o, passive=False: sel.lookup(o)
    )
    monkeypatch.setattr(progress_command, "store", local_store)
    monkeypatch.setattr(
        config_store,
        "prefs_store",
        config_store.PreferenceStore(tmp_path / "prefs.json"),
    )

    loaded = progress_command._load_bundle_sync(owner)
    assert loaded is not None
    profile_id, _, bundle = loaded
    assert profile_id is None
    assert bundle.account.username == "LocalUser"
    assert bundle.account.levels["online:55224007"].collected_coins == 2


@pytest.mark.parametrize("before", [75, None, False, 0])
def test_event_fluke_requires_explicit_zero(before):
    lv = _level(
        152862257, completed=True, normal_percent=100,
        sources={"normal": _source(completed=True, normal_percent=100)},
    )
    event = {"after": 100}
    if before is not None:
        event["before"] = before
    model = pgm.build_single_level_progress(
        _account([lv]), lv, pm.CatalogSnapshot(), pb_events=[event],
    )
    assert model.is_full_fluke is (type(before) is int and before == 0)
    if before == 75:
        assert [step.percent for step in model.milestones] == [75, 100]
        assert model.milestones[-1].delta == 25
        assert model.show_progression


def test_classic_full_fluke_and_non_normal_source_pb_fallback():
    # Classic 0->100 single k88 step triggers Full Fluke and folds progression chart.
    fluke_lv = _level(
        152862257,
        normal_percent=100,
        completed=True,
        sources={
            "normal": _source(
                "normal",
                completed=True,
                normal_percent=100,
                attempts=1,
                progress_deltas=(100,),
            )
        },
    )
    fluke_m = pgm.build_single_level_progress(
        _account([fluke_lv]),
        fluke_lv,
        pm.CatalogSnapshot(),
        total_coins=3,
        coin_kind="verified",
    )
    assert fluke_m.is_full_fluke is True
    assert fluke_m.show_progression is False
    fluke_png = pgr.render_single_level(fluke_m)
    normal_lv = _level(
        152862257,
        normal_percent=100,
        completed=True,
        sources={
            "normal": _source(
                "normal",
                completed=True,
                normal_percent=100,
                attempts=1,
                progress_deltas=None,
            )
        },
    )
    normal_m = pgm.build_single_level_progress(
        _account([normal_lv]),
        normal_lv,
        pm.CatalogSnapshot(),
        total_coins=3,
        coin_kind="verified",
    )
    assert normal_m.is_full_fluke is False
    assert fluke_png != pgr.render_single_level(normal_m)

    # Plat 0->100 must NEVER trigger Full Fluke.
    plat_lv = _level(
        114697399,
        length=5,
        normal_percent=100,
        completed=True,
        sources={
            "normal": _source(
                "normal",
                completed=True,
                normal_percent=100,
                length=5,
                progress_deltas=(100,),
            )
        },
    )
    plat_m = pgm.build_single_level_progress(
        _account([plat_lv]), plat_lv, pm.CatalogSnapshot()
    )
    assert plat_m.is_full_fluke is False

    # Weekly-only uncompleted level falls back to Weekly PB instead of "No progress recorded".
    weekly_lv = _level(
        152862257,
        normal_percent=None,
        completed=False,
        sources={
            "weekly:100500": _source(
                "weekly:100500",
                completed=False,
                normal_percent=73,
                attempts=45,
                progress_deltas=(30, 43),
            )
        },
    )
    weekly_m = pgm.build_single_level_progress(
        _account([weekly_lv]), weekly_lv, pm.CatalogSnapshot()
    )
    assert weekly_m.normal_pb == 73
    assert weekly_m.show_pb_bar is True
    assert weekly_m.status_label == "In Progress"


async def test_online_extras_fallback_and_weekly_error_guard(monkeypatch):
    # Cache miss falls back to gdapi.get_level_by_id for coins and author.
    lv = _level(999123, normal_percent=100, completed=True)
    monkeypatch.setattr(
        "xiaozu_bot.plugins.gdlevelsearch.api.cache.read_json",
        lambda kind, key: None,
    )
    monkeypatch.setattr(
        progress_command.gdapi,
        "get_level_by_id",
        lambda lid: SimpleNamespace(coins=3, verified_coins=True, creator_name="OnlineAuthor"),
    )
    _, _, total_coins, coin_kind, author = progress_command._fetch_single_level_extras_sync(
        "owner1", None, lv
    )
    assert (total_coins, coin_kind, author) == (3, "verified", "OnlineAuthor")

    # Missing local icons falls back to gdapi.get_user_by_name.
    acc = pm.replace(_account([lv], username="AliceGD"), icons={})
    monkeypatch.setattr(
        progress_command.gdapi,
        "get_user_by_name",
        lambda name: SimpleNamespace(
            user_name="AliceGD",
            account_id=1001,
            color=19,
            color2=12,
            color3=51,
            acc_glow=True,
            acc_icon=141,
            acc_ship=1,
            acc_ball=1,
            acc_bird=1,
            acc_dart=1,
            acc_robot=1,
            acc_spider=1,
            acc_swing=1,
            acc_jetpack=1,
        ),
    )
    icons = progress_command._fetch_online_icons_sync(acc)
    assert icons.get("cube") == 141 and icons.get("color1") == 19

    # generate_weekly catches unexpected exceptions cleanly.
    monkeypatch.setattr(
        progress_command,
        "_load_bundle_sync",
        lambda owner, include_activity=False: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    msg = await progress_command.generate_weekly("owner1")
    assert isinstance(msg, str) and "暂时无法生成" in msg


def test_status_and_coins_end_to_end_local_and_service(tmp_path, monkeypatch):
    from xiaozu_bot.plugins.gdaccount.storage import config_store, state

    owner = "QQ:bot1:u_coins"
    local_store = state.AccountStore(tmp_path)
    local_store.replace(
        owner,
        {
            "account": {"username": "CoinUser", "account_id": 7},
            "snapshot": {"imported_at": 1700000000},
            "stats": {"stars": 10, "moons": 0, "demons": 1},
            "levels": {
                "online:55224007": {
                    "completed": True,
                    "normal_percent": 100,
                    "practice_percent": 100,
                    "coins": 2,
                    "sources": {"normal": {"coins": 2}},
                }
            },
        },
        confirmed=True,
    )
    sel = remote.Selections(tmp_path / "selection.json")
    monkeypatch.setattr(remote, "selected", sel)
    monkeypatch.setattr(
        remote, "resolve_selected", lambda o, passive=False: sel.lookup(o)
    )
    monkeypatch.setattr(
        config_store,
        "prefs_store",
        config_store.PreferenceStore(tmp_path / "prefs.json"),
    )

    # Local path
    assert remote.read_status_and_coins(owner, local_store.status_and_coins, 55224007) == (100, 2)

    # Synced path
    pid = "a" * 32
    sel.put(owner, pid)
    monkeypatch.setattr(
        remote,
        "request",
        lambda o, ep, **kw: {
            "schemaVersion": 1,
            "profile": pid,
            "level": kw["level"],
            "normal": 100,
            "practice": 100,
            "completed": True,
            "excluded": False,
            "collectedCoins": 3,
        },
    )
    assert remote.read_status_and_coins(owner, local_store.status_and_coins, 55224007) == (100, 3)


async def test_official_level_unified_mapping_face_and_cover(monkeypatch):
    from io import BytesIO

    from PIL import Image

    from xiaozu_bot.plugins.gdlevelsearch.api import official_levels, thumbnail

    # Stereo Madness: 1 Star Easy -> face 2 (NOT Auto 1), thumb "1"
    sm = official_levels.get_official_meta(1)
    assert sm is not None
    assert (sm.name, sm.stars, sm.difficulty, sm.face_index, sm.thumb_id) == (
        "Stereo Madness",
        1,
        "Easy",
        2,
        "1",
    )
    assert official_levels.resolve_level_face_index(
        namespace="official", level_id=1, stars=1
    ) == 2
    assert official_levels.resolve_difficulty_label(
        namespace="official", level_id=1, stars=1
    ) == "Easy"

    # Clubstep / Deadlocked / The Secret Hollow
    assert official_levels.resolve_level_face_index(
        namespace="official", level_id=14, stars=14
    ) == 10
    assert official_levels.get_official_meta(5004).mode == "plat"
    assert official_levels.official_thumbnail_id(5004) == "5004"

    # Online 1-star is still Auto (face 1)
    assert official_levels.resolve_level_face_index(
        namespace="online", level_id=123456, stars=1
    ) == 1
    assert official_levels.resolve_difficulty_label(
        namespace="online", level_id=123456, stars=1
    ) == "Auto"

    # Single-level progress model for Stereo Madness uses official face=2 & RobTop & 3 secret coins
    lv = pm.replace(
        _level(
            1,
            namespace="official",
            stars=1,
            normal_percent=100,
            completed=True,
            sources={
                "normal": _source(
                    "normal",
                    completed=True,
                    normal_percent=100,
                    attempts=1042,
                    stars=1,
                    progress_deltas=(1, 84, 4, 11),
                )
            },
        ),
        level_name="Stereo Madness",
        collected_coins=3,
    )
    m = pgm.build_single_level_progress(_account([lv]), lv, pm.CatalogSnapshot())
    assert m.face_index == 2
    assert m.stars == 1
    assert m.author == "RobTop"
    assert (m.total_coins, m.collected_coins, m.coin_kind) == (3, 3, "secret")
    assert "★" not in (m.primary_badge or "")

    # _fetch_thumbnails dispatches official levels through fetch_main_level_thumbnail
    buf = BytesIO()
    Image.new("RGB", (64, 36), "#2255cc").save(buf, "PNG")
    fake_cover = buf.getvalue()

    called: list[int] = []

    async def fake_main_thumb(num: int):
        called.append(num)
        return fake_cover

    monkeypatch.setattr(thumbnail, "fetch_main_level_thumbnail", fake_main_thumb)
    images = await progress_command._fetch_thumbnails([("official", 1)])
    assert called == [1]
    assert images[("official", 1)] == fake_cover

    png = pgr.render_single_level(m, images)
    with Image.open(BytesIO(png)) as img:
        # Center of cover should carry the blue fetched thumbnail, not grey placeholder
        px = img.getpixel((46 + 522 // 2, 134 + 18 + 294 // 2))
        assert px[2] > px[0] + 80

