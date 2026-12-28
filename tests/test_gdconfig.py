"""Offline acceptance tests for *gdconfig display preferences and *gdprofile modes."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from xiaozu_bot.plugins import gdaccount as ga
from xiaozu_bot.plugins.gdaccount import (
    config_command,
    config_store,
    profile_command,
    profile_render,
    remote,
    state,
)
from xiaozu_bot.plugins.gdaccount import profile_model as pm
from xiaozu_bot.plugins.gdaccount import profile_source as ps
from xiaozu_bot.utils import qq_ingress as ingress

PROFILE_A = "a" * 32
PROFILE_B = "b" * 32


def _make_level(
    level_id: int,
    *,
    namespace: str = "online",
    stars: int | None = 10,
    length: int | None = 3,
    completed: bool = True,
    excluded: bool = False,
) -> pm.NormalizedLevel:
    key = f"{namespace}:{level_id}"
    return pm.NormalizedLevel(
        original_key=key,
        namespace=namespace,
        level_id=level_id,
        completed=completed and not excluded,
        excluded=excluded,
        sources={
            "normal": pm.NormalizedSource(
                source_key="normal",
                origin="normal",
                slot=None,
                completed=completed and not excluded,
                normal_percent=100 if completed else 50,
                practice_percent=None,
                attempts=10,
                stars=stars,
                length=length,
            )
        },
        normal_percent=100 if completed else 50,
        practice_percent=None,
        stars=stars,
        length=length,
        stars_conflict=False,
        length_conflict=False,
        mode_conflict=False,
    )


def _make_account(
    levels: list[pm.NormalizedLevel],
    *,
    excluded: frozenset[str] = frozenset(),
    manual_hardest: str | None = None,
    source_kind: str = "service",
    profile_mode: str = "merged",
) -> pm.NormalizedAccountInput:
    return pm.NormalizedAccountInput(
        source_kind=source_kind,
        profile_mode=profile_mode,
        username="PrefPlayer",
        stats={"stars": 1000, "moons": 50, "demons": 50},
        icons={},
        levels={lv.original_key: lv for lv in levels},
        excluded=excluded,
        manual_hardest=manual_hardest,
    )


def _make_catalog() -> pm.CatalogSnapshot:
    return pm.CatalogSnapshot(
        gddl={
            101: pm.GddlEntry(101, "Bloodbath", "Extreme", 24.5),
            102: pm.GddlEntry(102, "Cataclysm", "Extreme", 20.5),
            103: pm.GddlEntry(103, "The Nightmare", "Easy", 1.5),
            104: pm.GddlEntry(104, "The Nightmare", "Hard", 11.2),
            105: pm.GddlEntry(105, "Black Blizzard", "Extreme", 28.0),
            106: pm.GddlEntry(106, "Sonic Wave", "Extreme", 29.0),
            201: pm.GddlEntry(201, "Coaster Mountain", "Medium", None),
            202: pm.GddlEntry(202, "Jet Lag", "Easy", None),
        },
        aredl_solo={
            101: pm.AredlEntry(101, "Bloodbath", position=600, status="MainList"),
            105: pm.AredlEntry(105, "Black Blizzard", position=400, status="MainList"),
            106: pm.AredlEntry(106, "Sonic Wave", position=300, status="MainList"),
        },
        arepl={
            201: pm.AredlEntry(201, "Coaster Mountain", position=100, status="MainList"),
        },
        platinfo={
            201: pm.PlatCatalogEntry(201, "Coaster Mountain", "7 - DIFFICULT", pemonlist=100),
            202: pm.PlatCatalogEntry(202, "Jet Lag", "2 - SIMPLE"),
            203: pm.PlatCatalogEntry(203, "Unrated Plat Tower", "9 - CRUEL", tpl=42),
        },
        unrated_names={109: "My Unrated Classic"},
    )


def _make_query_view(
    profile_id: str,
    *,
    username: str = "SyncUser",
    level_specs: list[tuple[str, int, int, bool]] | None = None,
    excluded: list[str] | None = None,
    device: str | None = None,
    cursor: str = "cur-1",
    manual_hardest: str | None = None,
) -> dict:
    specs = level_specs or [
        ("online:101", 10, 3, True),
        ("online:102", 10, 3, True),
        ("online:103", 10, 3, True),
        ("online:104", 10, 3, True),
        ("online:105", 10, 3, True),
        ("online:106", 10, 3, True),
        ("online:201", 10, 5, True),
    ]
    live: dict[str, dict] = {}
    history: dict[str, dict] = {}
    completed: list[str] = []
    for orig, stars, length, won in specs:
        wire = f"{orig}:normal:0"
        live[wire] = {
            "normal": 100 if won else 50,
            "attempts": 10,
            "stars": stars,
            "length": length,
        }
        history[wire] = {
            "normal": 100 if won else 50,
            "won": won,
            "stars": stars,
            "length": length,
        }
        if won:
            completed.append(orig)
    return {
        "schemaVersion": 1,
        "profile": profile_id,
        "cursor": cursor,
        "active": device,
        "username": username,
        "devices": [],
        "display": {
            "device": device,
            "stats": {"stars": 500, "moons": 50, "demons": len(completed)},
            "icons": {},
        },
        "current": {"levels": live, "unresolvedSlots": []},
        "history": history,
        "disk": {"levels": {}},
        "completed": completed,
        "excluded": list(excluded or []),
        "manualHardest": manual_hardest,
    }


def _make_local_profile(
    username: str,
    *,
    account_id: int | None,
    player_id: int | None = None,
    level_ids: tuple[tuple[int, int, int], ...] = ((101, 10, 3), (201, 10, 5)),
) -> dict:
    levels = {}
    for lid, stars, length in level_ids:
        key = f"online:{lid}"
        levels[key] = {
            "completed": True,
            "normal_percent": 100,
            "practice_percent": None,
            "completed_sources": ["normal"],
            "sources": {
                "normal": {
                    "completed": True,
                    "normal_percent": 100,
                    "practice_percent": None,
                    "attempts": 5,
                    "stars": stars,
                    "length": length,
                }
            },
        }
    return {
        "account": {
            "username": username,
            "account_id": account_id,
            "player_id": player_id,
        },
        "stats": {"stars": 100, "moons": 10, "demons": len(level_ids)},
        "snapshot": {"imported_at": 1700000000},
        "levels": levels,
    }


def _fake_c2c_event(text: str, user_id: str = "user-1"):
    from nonebot.adapters.qq import Bot as QQBot
    from nonebot.adapters.qq.config import BotInfo

    bot = QQBot(
        object.__new__(ingress.SanitizingQQAdapter),
        "bot-1",
        BotInfo(id="bot-1", token="t", secret="s"),
    )
    ev = ga.QQC2CMessageCreateEvent.model_validate(
        {
            "content": text,
            "author": {"id": "fake", "user_openid": user_id},
            "id": "msg-1",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    return bot, ev


@pytest.fixture(autouse=True)
def _isolate_gdaccount_state(monkeypatch, tmp_path):
    monkeypatch.setattr(
        config_store,
        "prefs_store",
        config_store.PreferenceStore(tmp_path / "profile_prefs.json"),
    )
    monkeypatch.setattr(remote, "selected", remote.Selections(tmp_path / "selection.json"))
    monkeypatch.setattr(remote, "index", remote.RemoteIndex(tmp_path / "remote_index.json"))
    monkeypatch.setattr(state, "store", state.AccountStore(tmp_path))
    monkeypatch.setattr(ga, "store", state.store)
    monkeypatch.setattr(
        profile_command,
        "_query_cache",
        ps.QueryViewCache(max_entries=4, persist_dir=None),
    )
    monkeypatch.setattr(profile_command, "store", state.store)
    monkeypatch.setattr(config_command, "store", state.store)
    monkeypatch.setattr(ps, "store", state.store)
    config_command.sessions.clear()
    ga.sessions.clear()
    yield
    for sess in list(config_command.sessions.values()):
        config_command.close(sess)
    for sess in list(ga.sessions.values()):
        ga.close(sess)


# ---------------------------------------------------------------------------
# Acceptance 1, 2, 3, 4: Model-level display modes, dual pins & stat invariance
# ---------------------------------------------------------------------------


def test_acceptance_1_default_auto_ignores_remote_manual_and_both_reveals_minority():
    # 5 Classic + 1 Plat (16.7% < 20% threshold) -> auto hides Plat, both reveals both.
    levels = [
        _make_level(101, length=3),
        _make_level(102, length=3),
        _make_level(103, length=3),
        _make_level(104, length=3),
        _make_level(105, length=3),
        _make_level(201, length=5),
    ]
    catalog = _make_catalog()
    account = _make_account(levels, manual_hardest="online:201")

    # Remote manualHardest is never imported or fallen back to when Bot prefs are absent.
    auto_model = pm.build_profile_model(account, catalog)
    assert auto_model.top.layout == "classic_only"
    assert auto_model.top.classic.visible is True
    assert auto_model.top.plat.visible is False
    assert auto_model.top.plat.manual_hardest_applied is False

    both_model = pm.build_profile_model(
        account, catalog, preferences=pm.DisplayPreferences(mode="both")
    )
    assert both_model.top.layout == "dual"
    assert both_model.top.classic.visible is True
    assert both_model.top.plat.visible is True

    # Empty side under `both` does not render an empty panel; explicit single mode with no
    # candidates falls back to undetermined / empty Top state.
    classic_only_acc = _make_account([_make_level(101, length=3)])
    both_single = pm.build_profile_model(
        classic_only_acc, catalog, preferences=pm.DisplayPreferences(mode="both")
    )
    assert both_single.top.layout == "classic_only"
    assert both_single.top.plat.visible is False
    plat_empty = pm.build_profile_model(
        classic_only_acc, catalog, preferences=pm.DisplayPreferences(mode="plat")
    )
    assert plat_empty.top.layout == "undetermined"
    assert plat_empty.top.classic.visible is False
    assert plat_empty.top.plat.visible is False
    assert profile_render.render(plat_empty)  # Reuses empty Top state without crashing.


def test_acceptance_2_dual_manual_pins_survive_hide_and_deduplicate():
    levels = [
        _make_level(101, length=3),
        _make_level(105, length=3),
        _make_level(106, length=3),
        _make_level(201, length=5),
        _make_level(202, length=5),
    ]
    catalog = _make_catalog()
    account = _make_account(levels)

    # Explicit `classic` hides Plat even when Plat has a valid manual pin.
    hidden = pm.build_profile_model(
        account,
        catalog,
        preferences=pm.DisplayPreferences(
            mode="classic",
            classic_hardest="online:101",
            plat_hardest="online:202",
        ),
    )
    assert hidden.top.layout == "classic_only"
    assert hidden.top.classic.visible is True
    assert hidden.top.plat.visible is False
    assert [e.level_id for e in hidden.top.classic.entries] == [101, 106, 105]
    assert hidden.top.plat.hardest is not None and hidden.top.plat.hardest.level_id == 202

    # Switching back to `both` restores both pins with deduplication.
    restored = pm.build_profile_model(
        account,
        catalog,
        preferences=pm.DisplayPreferences(
            mode="both",
            classic_hardest="online:101",
            plat_hardest="online:202",
        ),
    )
    assert restored.top.layout == "dual"
    assert [e.level_id for e in restored.top.classic.entries] == [101, 106, 105]
    assert [e.level_id for e in restored.top.plat.entries] == [202, 201]
    assert len({e.level_id for e in restored.top.classic.entries}) == 3
    assert len({e.level_id for e in restored.top.plat.entries}) == 2


def test_acceptance_3_reset_or_exclude_one_side_keeps_other_side():
    levels = [
        _make_level(101, length=3, excluded=True),
        _make_level(105, length=3),
        _make_level(201, length=5),
        _make_level(202, length=5),
    ]
    catalog = _make_catalog()
    account = _make_account(levels, excluded=frozenset({"online:101"}))
    model = pm.build_profile_model(
        account,
        catalog,
        preferences=pm.DisplayPreferences(
            mode="both",
            classic_hardest="online:101",
            plat_hardest="online:202",
        ),
    )
    # Excluded Classic pin falls back to auto and is flagged for local cleanup; Plat pin stays.
    assert model.top.classic.hardest is not None and model.top.classic.hardest.level_id == 105
    assert model.top.classic.manual_hardest_applied is False
    assert model.top.plat.hardest is not None and model.top.plat.hardest.level_id == 202
    assert model.top.plat.manual_hardest_applied is True
    assert model.top.excluded_manual_hardest == (("classic", "online:101"),)

    # Missing (not excluded) level does NOT trigger preference deletion.
    missing_model = pm.build_profile_model(
        _make_account([_make_level(105, length=3), _make_level(202, length=5)]),
        catalog,
        preferences=pm.DisplayPreferences(
            mode="both",
            classic_hardest="online:101",
            plat_hardest="online:202",
        ),
    )
    assert missing_model.top.excluded_manual_hardest == ()
    assert missing_model.top.classic.hardest.level_id == 105


def test_acceptance_4_four_modes_keep_all_other_sections_identical():
    levels = [
        _make_level(101, length=3),
        _make_level(102, length=3),
        _make_level(103, length=3),
        _make_level(105, length=3),
        _make_level(106, length=3),
        _make_level(201, length=5),
        _make_level(301, stars=5, length=3),
    ]
    catalog = _make_catalog()
    denoms = pm.DemonDenominators(
        classic={"Easy": 2, "Medium": 2, "Hard": 2, "Insane": 2, "Extreme": 4},
        plat={"Easy": 2, "Medium": 2, "Hard": 2, "Insane": 2, "Extreme": 2},
        as_of="2026-12-28",
    )
    account = _make_account(levels)
    models = {
        mode: pm.build_profile_model(
            account,
            catalog,
            denominators=denoms,
            preferences=pm.DisplayPreferences(mode=mode),
        )
        for mode in ("auto", "classic", "plat", "both")
    }
    baseline = models["auto"]
    for mode, m in models.items():
        assert m.demon_split == baseline.demon_split, mode
        assert m.non_demon_split == baseline.non_demon_split, mode
        assert m.gddl_tier_split == baseline.gddl_tier_split, mode
        assert m.collection == baseline.collection, mode
        assert m.header == baseline.header, mode


# ---------------------------------------------------------------------------
# Acceptance 5: Persistence across restart, device switch, peer query & sync
# ---------------------------------------------------------------------------


def test_acceptance_5_persistence_restart_device_switch_peer_query_and_no_server_write(
    monkeypatch, tmp_path
):
    prefs_file = tmp_path / "persist_prefs.json"
    monkeypatch.setattr(config_store, "prefs_store", config_store.PreferenceStore(prefs_file))
    owner_a = "QQ:bot-1:alice"
    owner_b = "QQ:bot-1:bob"
    remote.selected.put(owner_a, PROFILE_A)

    catalog = _make_catalog()
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: catalog)
    actions_called: list[str] = []
    current_view = _make_query_view(PROFILE_A, username="AliceGD", device=None, cursor="c1")

    def fake_service_request(owner, action, **fields):
        actions_called.append(action)
        if action == "query":
            return deepcopy(current_view)
        if action == "changes":
            return {
                "schemaVersion": 1,
                "profile": PROFILE_A,
                "since": fields["since"],
                "cursor": "c2",
                "active": current_view["active"],
                "username": current_view["username"],
                "devices": [],
                "display": current_view["display"],
                "current": None,
                "disk": None,
                "history": {},
                "completed": {},
                "excluded": list(current_view["excluded"]),
                "manualHardest": "online:106",
            }
        raise AssertionError(f"Unexpected server call: {action}")

    monkeypatch.setattr(ps, "service_request", fake_service_request)

    # Save display mode & manual pins locally (zero server writes).
    pkey = config_store.profile_key(owner_a, PROFILE_A)
    config_store.prefs_store.set_mode(pkey, "both")
    config_store.prefs_store.set_hardest(pkey, "classic", "online:101")
    config_store.prefs_store.set_hardest(pkey, "plat", "online:201")
    assert actions_called == []

    # Simulate Bot restart by reloading from disk.
    monkeypatch.setattr(config_store, "prefs_store", config_store.PreferenceStore(prefs_file))
    assert config_store.prefs_store.get(pkey) == pm.DisplayPreferences(
        mode="both", classic_hardest="online:101", plat_hardest="online:201"
    )

    # Own query (merged view) applies prefs and ignores remote manualHardest.
    loaded_merged = profile_command._load(owner_a)
    assert loaded_merged is not None
    assert loaded_merged[3].top.layout == "dual"
    assert loaded_merged[3].top.classic.hardest.level_id == 101
    assert loaded_merged[3].top.plat.hardest.level_id == 201

    # Switch to single-device view & incremental changes: prefs remain intact.
    current_view = _make_query_view(PROFILE_A, username="AliceGD", device="dev-1", cursor="c3")
    profile_command._query_cache.clear()
    loaded_single = profile_command._load(owner_a)
    assert loaded_single is not None
    assert loaded_single[3].header.profile_mode == "single"
    assert loaded_single[3].top.classic.hardest.level_id == 101

    # Peer query by Bob for AliceGD applies Alice's archive prefs.
    loaded_peer, _ = profile_command._load_target(owner_b, "AliceGD")
    assert loaded_peer is not None
    assert loaded_peer[3].top.layout == "dual"
    assert loaded_peer[3].top.classic.hardest.level_id == 101
    assert "hardest" not in actions_called and "correct" not in actions_called

    # Confirmed exclusion clears ONLY the excluded side on next read.
    current_view["excluded"] = ["online:101"]
    profile_command._query_cache.clear()
    loaded_excluded = profile_command._load(owner_a)
    assert loaded_excluded is not None
    assert loaded_excluded[3].top.classic.hardest.level_id == 106
    assert config_store.prefs_store.get(pkey) == pm.DisplayPreferences(
        mode="both", classic_hardest=None, plat_hardest="online:201"
    )


def test_acceptance_5_local_import_replacement_clears_prefs_for_different_player():
    owner = "QQ:bot-1:local-u"
    p1 = _make_local_profile("Alice", account_id=1001)
    p1_newer = _make_local_profile("Alice", account_id=1001)
    p2 = _make_local_profile("Bob", account_id=2002)

    assert state.store.replace(owner, p1)
    pkey = config_store.profile_key(owner, None)
    config_store.prefs_store.set_mode(pkey, "classic")
    config_store.prefs_store.set_hardest(pkey, "classic", "online:101")

    # Same player update preserves local preferences.
    assert state.store.replace(owner, p1_newer, confirmed=True)
    assert config_store.prefs_store.get(pkey).mode == "classic"
    assert config_store.prefs_store.get(pkey).classic_hardest == "online:101"

    # Replacing with a different player's save clears local preferences.
    assert state.store.replace(owner, p2, confirmed=True)
    assert config_store.prefs_store.get(pkey) == pm.DisplayPreferences()


# ---------------------------------------------------------------------------
# Acceptance 6: *gdconfig command parsing, picker flow, cancel, timeout & switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acceptance_6_gdconfig_commands_direct_and_picker_flows(monkeypatch):
    catalog = _make_catalog()
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: catalog)
    monkeypatch.setattr(config_command, "_lookup_author", lambda ns, lid: f"Author{lid}")

    bot, ev = _fake_c2c_event("*gdconfig")
    owner = ga.owner(bot, ev)
    skey = ga.session_key(bot, ev)
    remote.selected.put(owner, PROFILE_A)
    view_a = _make_query_view(PROFILE_A, username="PickerUser")
    view_b = _make_query_view(
        PROFILE_B,
        username="OtherProfile",
        level_specs=[("online:102", 10, 3, True)],
    )

    def fake_service_request(_owner, action, **fields):
        pid = fields.get("profile")
        target_view = view_a if pid == PROFILE_A else view_b
        if action == "query":
            return deepcopy(target_view)
        if action == "changes":
            return {
                "schemaVersion": 1,
                "profile": pid,
                "since": fields["since"],
                "cursor": target_view["cursor"],
                "active": target_view["active"],
                "username": target_view["username"],
                "devices": [],
            }
        raise AssertionError(f"Unexpected action: {action}")

    monkeypatch.setattr(ps, "service_request", fake_service_request)

    # Help works and status shows current settings.
    help_text = await config_command.handle_command(skey, owner, "HELP")
    assert "*gdconfig mode" in help_text
    status_text = await config_command.handle_command(skey, owner, "")
    assert "PickerUser" in status_text and "展示模式：auto" in status_text

    # Invalid mode preserves original setting.
    bad_mode = await config_command.handle_command(skey, owner, "mode invalid")
    assert "原设置未变更" in bad_mode
    assert config_store.prefs_store.get(config_store.profile_key(owner, PROFILE_A)).mode == "auto"

    # Case-insensitive mode switch to plat, then direct exact hardest for Classic shows hidden hint.
    ok_mode = await config_command.handle_command(skey, owner, "MODE PLAT")
    assert "plat" in ok_mode
    direct = await config_command.handle_command(skey, owner, "hardest Bloodbath")
    assert "已设置 Classic Hardest：Bloodbath (101)" in direct
    assert "当前仅展示 Plat" in direct

    # Direct by ID.
    by_id = await config_command.handle_command(skey, owner, "hardest 201")
    assert "已设置 Plat Hardest：Coaster Mountain (201)" in by_id

    # Multi-word exact unique name.
    multi = await config_command.handle_command(skey, owner, "hardest Black Blizzard")
    assert "Black Blizzard (105)" in multi
    assert skey not in config_command.sessions

    # Duplicate exact name ("The Nightmare" -> 103 & 104) opens picker showing author, ID, mode.
    dup_prompt = await config_command.handle_command(skey, owner, "hardest The Nightmare")
    assert "1." in dup_prompt and "2." in dup_prompt
    assert "Author103" in dup_prompt and "103" in dup_prompt and "Classic" in dup_prompt
    assert skey in config_command.sessions

    # Cancel with 0 keeps previous Classic Hardest (105).
    cancelled = await config_command.handle_reply(skey, "0")
    assert "已取消" in cancelled
    assert skey not in config_command.sessions
    assert (
        config_store.prefs_store.get(config_store.profile_key(owner, PROFILE_A)).classic_hardest
        == "online:105"
    )

    # Non-exact single match STILL opens picker confirmation, then selecting 1 saves it.
    fuzzy_prompt = await config_command.handle_command(skey, owner, "hardest Sonic")
    assert "1. Sonic Wave" in fuzzy_prompt
    assert skey in config_command.sessions
    picked = await config_command.handle_reply(skey, "1")
    assert "Sonic Wave (106)" in picked
    assert (
        config_store.prefs_store.get(config_store.profile_key(owner, PROFILE_A)).classic_hardest
        == "online:106"
    )

    # Reset Classic to auto preserves Plat pin and display mode.
    reset_reply = await config_command.handle_command(skey, owner, "HARDEST CLASSIC AUTO")
    assert "Classic" in reset_reply
    prefs_after_reset = config_store.prefs_store.get(
        config_store.profile_key(owner, PROFILE_A)
    )
    assert prefs_after_reset.classic_hardest is None
    assert prefs_after_reset.plat_hardest == "online:201"
    assert prefs_after_reset.mode == "plat"

    # No match preserves settings.
    no_hit = await config_command.handle_command(skey, owner, "hardest Nonexistent Level")
    assert "未在当前档案的有效通关记录中找到" in no_hit
    assert skey not in config_command.sessions

    # Mid-picker archive switch invalidates selection and modifies NEITHER archive.
    await config_command.handle_command(skey, owner, "hardest The Nightmare")
    assert skey in config_command.sessions
    remote.selected.put(owner, PROFILE_B)
    remote.bump_selection_version(owner)
    stale_reply = await config_command.handle_reply(skey, "1")
    assert "已切换" in stale_reply
    assert (
        config_store.prefs_store.get(config_store.profile_key(owner, PROFILE_A)).classic_hardest
        is None
    )
    assert (
        config_store.prefs_store.get(config_store.profile_key(owner, PROFILE_B)).classic_hardest
        is None
    )


@pytest.mark.asyncio
async def test_acceptance_6_picker_timeout_and_reverify_excluded(monkeypatch):
    catalog = _make_catalog()
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: catalog)
    monkeypatch.setattr(config_command, "PICKER_TIMEOUT_SECONDS", 0.02)

    bot, ev = _fake_c2c_event("*gdconfig")
    owner = ga.owner(bot, ev)
    skey = ga.session_key(bot, ev)
    remote.selected.put(owner, PROFILE_A)
    view_a = _make_query_view(PROFILE_A, username="VerifyUser", cursor="c1")

    def fake_service_request(_owner, action, **fields):
        if action == "query":
            return deepcopy(view_a)
        if action == "changes":
            return {
                "schemaVersion": 1,
                "profile": PROFILE_A,
                "since": fields["since"],
                "cursor": view_a["cursor"],
                "active": None,
                "username": view_a["username"],
                "devices": [],
                "display": view_a["display"],
                "current": None,
                "disk": None,
                "history": {},
                "completed": {},
                "excluded": list(view_a["excluded"]),
                "manualHardest": None,
            }
        raise AssertionError(action)

    monkeypatch.setattr(ps, "service_request", fake_service_request)

    # Timeout closes picker cleanly.
    await config_command.handle_command(skey, owner, "hardest The Nightmare")
    assert skey in config_command.sessions
    await asyncio.sleep(0.05)
    assert skey not in config_command.sessions
    assert await config_command.handle_reply(skey, "1") is None

    # Re-verification before write rejects a level that became excluded mid-picker.
    monkeypatch.setattr(config_command, "PICKER_TIMEOUT_SECONDS", 60)
    await config_command.handle_command(skey, owner, "hardest The Nightmare")
    assert skey in config_command.sessions
    view_a["cursor"] = "c2"
    view_a["excluded"] = ["online:103"]
    rejected = await config_command.handle_reply(skey, "1")
    assert "不再是当前档案的有效通关记录" in rejected
    assert (
        config_store.prefs_store.get(config_store.profile_key(owner, PROFILE_A)).classic_hardest
        is None
    )


@pytest.mark.asyncio
async def test_gdconfig_handler_and_session_mutual_exclusion(monkeypatch):
    bot, ev = _fake_c2c_event("*gdconfig help")
    finish = AsyncMock()
    monkeypatch.setattr(ga.gdconfig, "finish", finish)

    # Open an import session, then run *gdconfig -> import session must be closed.
    skey = ga.session_key(bot, ev)
    ga.begin(skey, "consent")
    assert skey in ga.sessions
    await ga.handle_gdconfig(bot, ev, SimpleNamespace(extract_plain_text=lambda: "help"))
    assert skey not in ga.sessions
    finish.assert_awaited_once()
    assert "*gdconfig mode" in finish.await_args.args[0]
