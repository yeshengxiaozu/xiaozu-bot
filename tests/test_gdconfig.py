"""Offline acceptance tests for *gdconfig display preferences and *gdprofile modes."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from xiaozu_bot.plugins import gdaccount as ga
from xiaozu_bot.plugins.gdaccount.commands import config_command, profile_command
from xiaozu_bot.plugins.gdaccount.models import profile_model as pm
from xiaozu_bot.plugins.gdaccount.render import profile_render
from xiaozu_bot.plugins.gdaccount.services import profile_source as ps
from xiaozu_bot.plugins.gdaccount.services import remote
from xiaozu_bot.plugins.gdaccount.storage import config_store, state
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
    assert "*gdconfig help" in status_text.splitlines()[-1]
    assert "*gdconfig 2p duo" in help_text
    assert "PickerUser" in status_text and "展示模式：auto" in status_text

    # Invalid mode preserves original setting.
    bad_mode = await config_command.handle_command(skey, owner, "mode invalid")
    assert "原设置未变更" in bad_mode
    assert config_store.prefs_store.get(config_store.profile_key(owner, PROFILE_A)).mode == "auto"

    # Case-insensitive mode switch to plat, then direct exact hardest for Classic shows hidden hint.
    ok_mode = await config_command.handle_command(skey, owner, "MODE PLAT")
    assert "*gdconfig mode auto" in ok_mode
    assert "plat" in ok_mode
    direct = await config_command.handle_command(skey, owner, "hardest Bloodbath")
    assert "已设置 Classic Hardest：Bloodbath (101)" in direct
    assert "执行以下以撤销更改：\n*gdconfig hardest classic auto" in direct
    pinned = await config_command.handle_command(skey, owner, "")
    assert "Bloodbath (101) · 手动" in pinned and "当前无关卡调整" in pinned
    assert "当前仅展示 Plat" in direct

    # Direct by ID.
    monkeypatch.setattr(config_command, "_online_metadata", lambda _: (None, None, None))
    by_id = await config_command.handle_command(skey, owner, "hardest 201")
    assert "已设置 Plat Hardest：Coaster Mountain (201)" in by_id

    # Multi-word exact unique name.
    multi = await config_command.handle_command(skey, owner, "hardest Black Blizzard")
    assert "*gdconfig hardest online:101" in multi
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
    assert "*gdconfig hardest online:106" in reset_reply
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


def test_correction_read_and_generation(tmp_path):
    from xiaozu_bot.plugins.gdaccount.models import read_model

    raw = _make_query_view(PROFILE_A)
    raw["corrections"] = {"online:101": {"solo": True}}
    assert pm.normalize_service_query(raw, PROFILE_A).solo_levels == {"online:101"}
    patch = {
        "profile": PROFILE_A,
        "since": "cur-1",
        "cursor": "2",
        "active": None,
        "username": "test",
        "devices": [],
        "excluded": ["online:101"],
        "current": None,
        "disk": None,
        "history": {},
        "completed": {"online:101": False},
        "corrections": {"online:101": {"normal": 0, "practice": 0}},
    }
    new = read_model.apply_changes(raw, patch)
    level = pm.normalize_service_query(new, PROFILE_A).levels["online:101"]
    assert level.normal_percent == level.practice_percent == 0
    assert level.sources["normal"].attempts == 10
    assert level.sources["normal"].normal_percent == 100
    assert not level.completed
    assert (
        read_model.apply_changes(
            new, {"profile": PROFILE_A, "since": "2", "cursor": "2"}
        )
        is new
    )
    cleared = read_model.apply_changes(
        new, dict(patch, since="2", cursor="3", corrections={})
    )
    assert (
        pm.normalize_service_query(cleared, PROFILE_A)
        .levels["online:101"]
        .normal_percent
        is None
    )
    cache = ps.QueryViewCache(persist_dir=tmp_path)
    key = (remote.LOCAL_URL, "test", PROFILE_A)
    generation = cache.generation(*key)
    cache.put(*key, raw)
    cache.evict(*key)
    cache.put(*key, raw, generation=generation)
    assert cache.get(*key) is None
    assert not list(tmp_path.rglob("*.gz"))


def test_solo_duo_catalog_and_b50(monkeypatch):
    from dataclasses import replace

    from xiaozu_bot.plugins.gdaccount.commands import b50

    account = _make_account([_make_level(101), _make_level(114697399, length=5)])
    catalog = pm.CatalogSnapshot(
        gddl={101: pm.GddlEntry(101, "Test", "Insane", 19)},
        gddl_two_player={101: pm.GddlEntry(101, "Test", "Hard", 12)},
        arepl={114697399: pm.AredlEntry(114697399, "Ambidexter", 7, "MainList")},
    )
    duo = pm.build_profile_model(account, catalog)
    assert duo.top.classic.hardest.rank_display == "2P · GDDL T12.00"
    assert duo.top.plat.hardest.rank_display == "2P · 5 - TOUGH"
    assert duo.gddl_tier_split.max_tier == 12
    solo = pm.build_profile_model(
        replace(account, solo_levels=frozenset(account.levels)), catalog
    )
    assert solo.top.classic.hardest.rank_display == "Solo · GDDL T19.00"
    assert solo.top.plat.hardest.rank_display == "Solo · AREPL #7"
    monkeypatch.setattr(b50.Aredl, "getrankpair", lambda _: (None, None))
    monkeypatch.setattr(b50.gddl_store, "is_two_player", lambda _: True)
    monkeypatch.setattr(
        b50.gddl_store, "get_two_player_by_id", lambda _: {"rating": 12}
    )
    monkeypatch.setattr(b50.gddl_store, "get_by_id", lambda _: {"rating": 19})
    assert b50.select([101])[0][0].tier == 12
    assert b50.select([101], {"online:101"})[0][0].tier == 19


@pytest.mark.asyncio
async def test_correct_selection_cancel_local_and_namespace(monkeypatch):
    owner, key = "owner", ("a", "b")
    calls = []
    view = _make_query_view(
        PROFILE_A, level_specs=[("online:1", 10, 3, True), ("official:1", 1, 1, True)]
    )

    def request(owner, action, **fields):
        calls.append(action)
        if action == "query":
            return view
        if action == "changes":
            return {"profile": PROFILE_A, "since": "cur-1", "cursor": "cur-1"}
        assert action == "level"
        return {
            "profile": PROFILE_A,
            "level": fields["level"],
            "raw": {"normal": 100, "completed": True},
            "correction": {"normal": None},
            "completed": True,
            "excluded": False,
            "normal": 100,
        }

    monkeypatch.setattr(ps, "service_request", request)
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: _make_catalog())
    monkeypatch.setattr(config_command, "_lookup_author", lambda *_: None)
    missing = await config_command.handle_command(key, owner, "level 1")
    assert "暂无个人档案" in missing and "*gdprofiles" in missing
    assert not calls
    remote.selected.put(owner, PROFILE_A)
    assert "编号" in await config_command.handle_command(key, owner, "normal 0 1")
    assert not config_command.matches_reply(key, "确认修正")
    assert "取消" in await config_command.handle_reply(key, "0")
    assert "official:1" in await config_command.handle_command(key, owner, "level official:1")
    assert "编号" in await config_command.handle_command(key, owner, "normal 0 1")
    remote.bump_selection_version(owner)
    assert "失效" in await config_command.handle_reply(key, "1")
    assert "correct" not in calls


@pytest.mark.asyncio
async def test_server_corrections_contract(monkeypatch):
    """Run against an optional local checkout using an isolated SQLite database."""
    import hashlib
    import importlib.util
    import os
    from pathlib import Path

    root = os.getenv("GD_TEST_SERVER_ROOT")
    if not root:
        pytest.skip("Set GD_TEST_SERVER_ROOT to a local server checkout")
    monkeypatch.syspath_prepend(root)
    spec = importlib.util.spec_from_file_location(
        "gd_server_fixture", Path(root) / "tests/test_server.py"
    )
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    c = fixture.Tests()
    c.setUp()
    try:
        owner, key = "synthetic", ("a", "b")
        user = hashlib.sha256(owner.encode()).hexdigest()
        link = c.pair(user=user, account=102)
        pid = link["profile"]
        remote.selected.put(owner, pid)
        c.s["data"]["levels"][0].update(
            normal=100, completed=True, practice=100, length=3, levelName="Server Sky"
        )
        c.s["accountId"] = 102
        c.post("device/sync", c.s, t=link["token"])
        monkeypatch.setenv("GD_PROFILE_URL", remote.LOCAL_URL)
        monkeypatch.setenv("GD_BOT_TOKEN", c.secret)
        writes = []

        class Transport:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def post(self, url, **kwargs):
                if url.endswith("/correct"):
                    writes.append(kwargs["json"])
                return c.c.post(url.removeprefix(remote.LOCAL_URL), **kwargs)

        monkeypatch.setattr(ps.httpx, "Client", lambda **_: Transport())
        monkeypatch.setattr(
            pm,
            "load_local_catalog",
            lambda **_: pm.CatalogSnapshot(gddl_two_player_ids=frozenset({10565740, 101})),
        )
        monkeypatch.setattr(config_command, "_lookup_author", lambda *_: None)
        c.post(
            "bot/correct",
            {"user": user, "profile": pid, "level": c.level, "practice": 0},
        )
        pref = config_store.profile_key(owner, pid)
        assert "Server Sky" in await config_command.handle_command(key, owner, "hardest server sky")
        assert config_store.prefs_store.get(pref).classic_hardest == "online:10565740"
        for command, expected, undo in [
            ("2p solo", "Solo", "2p duo"),
            ("2p duo", "Duo", "2p solo"),
            ("2p solo", "Solo", "2p duo"),
            ("normal 67", "67%", "completed restore"),
            ("normal clear", "未知", "normal 67"),
            ("completed restore", "Duo", "completed exclude"),
            ("completed exclude", "已排除", "completed restore"),
            ("completed restore", "Duo", "completed exclude"),
        ]:
            result = await config_command.handle_command(key, owner, command + " online:10565740")
            assert expected in result and "确认修正" not in result
            assert f"*gdconfig {undo} online:10565740" in result
            assert key not in config_command.sessions
            if command == "normal 67":
                assert result.splitlines()[-4] == "执行以下以撤销更改："
                assert result.splitlines()[-3:] == [
                    "*gdconfig completed restore online:10565740",
                    "*gdconfig 2p solo online:10565740",
                    "*gdconfig hardest online:10565740",
                ]
                status = await config_command.handle_command(key, owner, "")
                assert "已排除通关 / 普通 PB 67%" in status and "Solo" not in status
            if command == "2p duo":
                assert "撤销 Solo" in result
            level = ps.fetch_level_detail(owner, pid, c.level)
            assert level["practice"] == 0
            if command == "2p duo":
                assert writes[-1]["solo"] is False
                assert level["completed"] and level["normal"] == 100
                assert not level["correction"]["solo"]
            if command == "2p solo":
                info = await config_command.handle_command(key, owner, "level online:10565740")
                assert "*gdconfig 2p duo online:10565740" in info
            account = ps.fetch_service_profile(owner, pid).account
            assert account.levels["online:10565740"].normal_percent == level["normal"]
            assert bool(account.solo_levels) == level["correction"]["solo"]
        assert len(writes) == 8 and writes[3]["excluded"] and writes[3]["normal"] == 67
        assert all("practice" not in w for w in writes)
        assert "当前无关卡调整" in await config_command.handle_command(key, owner, "")
        # A native win leaves a previously set 0% override dormant.
        other = {"namespace": "online", "id": 101}
        row = dict(other, source="normal", normal=80, length=3)
        c.s["data"]["levels"].append(row)
        for seq in (2, 3):
            rev = c.post("bot/query", {"user": user, "profile": pid})["devices"][0]["revision"]
            c.s.update(snapshotId=f"s{seq}", baseRevision=rev, deviceSeq=seq)
            c.post("device/sync", c.s, t=link["token"])
            if seq == 2:
                ps.submit_level_correction(owner, pid, other, {"normal": 0})
                row.update(normal=100, completed=True)
        before = ps.fetch_level_detail(owner, pid, other)
        assert before["completed"] and before["correction"]["normal"] == 0
        for command in ("completed exclude", "normal 67", "normal clear", "normal 0"):
            result = await config_command.handle_command(key, owner, command + " online:101")
            undo = result.splitlines()[-1]
            assert undo == "*gdconfig completed restore:0 online:101"
            await config_command.handle_command(key, owner, undo.removeprefix("*gdconfig "))
            assert ps.fetch_level_detail(owner, pid, other) == before
        result = await config_command.handle_command(key, owner, "2p solo online:101")
        assert result.splitlines()[-2:] == [
            "*gdconfig 2p duo online:101",
            "*gdconfig completed restore:0 online:101",
        ]
        for line in result.splitlines()[-2:]:
            await config_command.handle_command(key, owner, line.removeprefix("*gdconfig "))
        assert ps.fetch_level_detail(owner, pid, other) == before
        with pytest.raises(ps.CorrectionConflictError) as conflict:
            ps.submit_level_correction(owner, pid, c.level, {"normal": 1})
        assert conflict.value.code == "exclude_first"
        with pytest.raises(ps.CorrectionValidationError):
            ps.submit_level_correction(owner, pid, c.level, {"normal": 100})
        with pytest.raises(remote.Missing):
            ps.fetch_level_detail("another-owner", pid, c.level)
    finally:
        c.doCleanups()


@pytest.mark.asyncio
async def test_direct_readback_failure_does_not_repost(monkeypatch):
    key, owner = ("a", "b"), "test"
    remote.selected.put(owner, PROFILE_A)
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: _make_catalog())
    monkeypatch.setattr(config_command, "_lookup_author", lambda *_: None)
    writes = []

    def request(owner, action, **fields):
        if action == "query":
            return _make_query_view(
                PROFILE_A, level_specs=[("online:101", 10, 3, False)]
            )
        if action == "level":
            if writes:
                raise remote.ServiceError("unavailable")
            return {
                "profile": PROFILE_A,
                "level": fields["level"],
                "raw": {"normal": 50, "completed": False},
                "correction": {"normal": None},
                "normal": 50,
                "excluded": False,
                "completed": False,
            }
        assert action == "correct"
        writes.append(fields)
        return {"ok": True}

    monkeypatch.setattr(ps, "service_request", request)
    result = await config_command.handle_command(key, owner, "normal 0 101")
    assert "待核实" in result and "*gdconfig normal clear online:101" in result
    assert key not in config_command.sessions
    assert len(writes) == 1 and writes[0]["normal"] == 0 and "excluded" not in writes[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_read", [False, True])
async def test_conflict_refreshes_once_without_resubmit(monkeypatch, fail_read):
    key, owner = ("a", "b"), "test"
    remote.selected.put(owner, PROFILE_A)
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: _make_catalog())
    monkeypatch.setattr(config_command, "_lookup_author", lambda *_: None)
    calls = []

    def request(owner, action, **fields):
        if action == "query":
            return _make_query_view(PROFILE_A, level_specs=[("online:101", 10, 3, False)])
        calls.append(action)
        if action == "correct":
            raise ps.CorrectionConflictError("exclude_first", "冲突")
        won = len(calls) > 1
        if won and fail_read:
            raise remote.ServiceError("unavailable")
        return {
            "profile": PROFILE_A, "level": fields["level"], "excluded": False, "completed": won,
            "normal": 100 if won else 50, "raw": {"normal": 100 if won else 50, "completed": won},
            "correction": {"normal": None, "solo": False},
        }

    monkeypatch.setattr(ps, "service_request", request)
    reply = await config_command.handle_command(key, owner, "normal 0 101")
    assert calls == ["level", "correct", "level"]
    assert "冲突" in reply and ("待核实" not in reply)
    assert ("*gdconfig level online:101" if fail_read else "100%") in reply
    assert "50%" not in reply


def test_all_active_adjustments_and_revert_commands():
    view = _make_query_view(PROFILE_A, excluded=["online:103", "official:1"])
    view["corrections"] = {
        "online:103": {"normal": 0},
        "online:104": {"solo": True},
        "online:105": {"solo": False, "practice": 5},
    }
    account = pm.normalize_service_query(view, PROFILE_A)
    lines = config_command._active_adjustments(account, _make_catalog())
    assert len(lines) == 4
    assert "official:1" in lines[1]
    assert "online:103" in lines[2] and "普通 PB 0%" in lines[2]
    assert "online:104" in lines[3] and lines[3].endswith(" · Solo")
    before = {"correction": {"normal": 0}}
    assert config_command._revert_commands("online:103", before, {"excluded": False}) == [
        "completed exclude online:103", "normal 0 online:103"
    ]
    assert config_command._revert_commands("online:103", before, {"normal": 67}) == ["normal 0 online:103"]
    text = "\n".join(lines * 50)
    chunks = ga._config_chunks(text)
    assert all(len(part) <= 1400 for part in chunks)
    assert "\n".join(chunks) == text
    assert "存档" not in ga.PRIVATE_ONLY


@pytest.mark.parametrize(("length", "side"), [(0, "classic"), (5, "plat")])
def test_pin_online_metadata_roundtrip(monkeypatch, tmp_path, length, side):
    from xiaozu_bot.plugins.gdlevelsearch.api import boomlings

    account = _make_account([
        _make_level(777, stars=0, length=None),
        _make_level(778, excluded=True),
        _make_level(779, completed=False),
    ])
    catalog = pm.CatalogSnapshot()
    calls = []

    def lookup(query, **_):
        calls.append(query)
        return SimpleNamespace(levels=[
            SimpleNamespace(level_id=999, level_name="Wrong", length=1),
            SimpleNamespace(level_id=777, level_name="Into the Night", length=length,
                            difficulty_numerator=30, difficulty_denominator=10),
        ])

    monkeypatch.setattr(boomlings, "search_levels_page", lookup)
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: catalog)
    monkeypatch.setattr(config_command, "_selection_unchanged", lambda *_: True)
    bundle = SimpleNamespace(account=account)
    monkeypatch.setattr(config_command, "_load_active_bundle", lambda _: (None, "k", 0, bundle))
    for query in ("778", "779", "Into the Night", "555"):
        config_command._prepare_hardest_sync("u", query)
    assert not calls
    _, reply = config_command._prepare_hardest_sync("u", "777")
    assert "Into the Night" in reply
    config_store.prefs_store.set_mode("k", "both")
    store = config_store.PreferenceStore(tmp_path / "profile_prefs.json")
    prefs = store.get("k")
    assert getattr(prefs, f"{side}_hardest") == "online:777"
    model = pm.build_profile_model(account, catalog, preferences=prefs)
    entry = getattr(model.top, side).hardest
    assert entry.display_name == "Into the Night" and not entry.name_missing
    assert entry.mode == side and entry.is_manual
    assert entry.face_index == 4
    assert model.demon_split == pm.build_profile_model(account, catalog).demon_split
    assert calls == ["777"]
    store.clear_hardest_if_matches("k", [(side, "online:777")])
    assert getattr(store.get("k"), f"{side}_hardest_name") is None


def test_pin_backfill_deduplicates_and_preserves_edits(monkeypatch):
    store = config_store.prefs_store
    for key in ("a", "b", "c"):
        store.state.put(key, {"classic_hardest": "online:13519"})
    calls = []

    def lookup(level_id):
        calls.append(level_id)
        store.set_hardest("c", "classic", "online:7", "New")
        return "The Nightmare", "classic", 11

    monkeypatch.setattr(config_command, "_online_metadata", lookup)
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: pm.CatalogSnapshot())
    assert config_command.backfill_hardest_names() == 2
    assert config_command.backfill_hardest_names() == 0
    assert calls == [13519]
    assert store.get("a").classic_hardest_name == "The Nightmare"
    assert store.get("c").classic_hardest_name == "New"
    store.set_hardest("a", "classic", None)
    assert store.get("a").classic_hardest_name is None


def test_pin_metadata_mismatch_and_failure(monkeypatch):
    from xiaozu_bot.plugins.gdlevelsearch.api import boomlings

    chosen = config_command.HardestCandidate("online:7", "online", 7, "unknown", None, "Level #7")
    other = SimpleNamespace(level_id=8, level_name="Wrong", length=5)
    monkeypatch.setattr(boomlings, "search_levels_page", lambda *a, **k: SimpleNamespace(levels=[other]))
    assert config_command._resolve_pin(chosen) is None
    known = config_command.HardestCandidate("online:7", "online", 7, "classic", "Old", "Old")
    other.level_id = 7
    assert config_command._resolve_pin(known) is None

    def fail(*a, **k):
        raise TimeoutError

    monkeypatch.setattr(boomlings, "search_levels_page", fail)
    assert config_command._resolve_pin(known) == known
    assert config_command._resolve_pin(chosen) is None


@pytest.mark.parametrize("device", [None, "phone", "local"])
@pytest.mark.parametrize(("length", "side"), [(2, "classic"), (5, "plat")])
def test_profile_name_pin(monkeypatch, tmp_path, device, length, side):
    name = "Into the Sky"
    if device == "local":
        account = pm.normalize_local_profile({"levels": {"online:777": {
            "completed": True,
            "sources": {"normal": {"stars": 0, "length": length, "levelName": name}},
        }}})
    else:
        view = _make_query_view(PROFILE_A, device=device, level_specs=[("online:777", 0, length, True)])
        patch = dict(view, since=view["cursor"], cursor="next", completed={}, history={
            "online:777:normal:0": dict(view["history"]["online:777:normal:0"], levelName=name),
        })
        updated = pm.read_model.apply_changes(view, patch)
        account = pm.normalize_service_query(updated, PROFILE_A)
        assert pm.normalize_service_query(view, PROFILE_A).levels["online:777"].level_name is None
    catalog = pm.CatalogSnapshot()
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: catalog)
    monkeypatch.setattr(config_command, "_selection_unchanged", lambda *_: True)
    monkeypatch.setattr(config_command, "_online_metadata", lambda _: pytest.fail("unexpected lookup"))
    bundle = SimpleNamespace(account=account)
    monkeypatch.setattr(config_command, "_load_active_bundle", lambda _: (None, "k", 0, bundle))
    _, reply = config_command._prepare_hardest_sync("u", "into THE sky")
    assert name in reply
    prefs = config_store.PreferenceStore(tmp_path / "profile_prefs.json").get("k")
    entry = getattr(pm.build_profile_model(account, catalog, preferences=prefs).top, side).hardest
    assert entry.display_name == name and entry.is_manual
    assert catalog.lookup_name("online", 777) is None


def test_profile_name_picker(monkeypatch):
    view = _make_query_view(PROFILE_A, level_specs=[
        ("online:777", 0, None, True), ("online:778", 0, None, True),
        ("online:779", 0, 2, False),
    ])
    for row in view["history"].values():
        row["levelName"] = "Same Name"
    account = pm.normalize_service_query(view, PROFILE_A)
    catalog = pm.CatalogSnapshot(unrated_names={777: "Other Name"})
    calls = []
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: catalog)
    monkeypatch.setattr(config_command, "_selection_unchanged", lambda *_: True)
    monkeypatch.setattr(config_command, "_lookup_author", lambda *_: None)
    monkeypatch.setattr(config_command, "_online_metadata", lambda i: (calls.append(i), "plat", None))
    bundle = SimpleNamespace(account=account)
    monkeypatch.setattr(config_command, "_load_active_bundle", lambda _: (None, "k", 0, bundle))
    kind, (_, _, _, items, total) = config_command._prepare_hardest_sync("u", "Same Name")
    assert kind == "pick" and total == 2 and not calls
    session = SimpleNamespace(owner="u", profile_id=None, pref_key="k", selection_version=0)
    assert "Same Name" in config_command._confirm_hardest_sync(session, items[0])
    assert calls == [777] and config_store.prefs_store.get("k").plat_hardest == "online:777"
    pool = config_command._collect_hardest_candidates(account, catalog, all_levels=True)
    assert len(config_command._match_hardest_query("same name", pool)[1]) == 3
    assert config_command._match_hardest_query("other name", pool)[0] == "direct"


def test_profile_name_guards(monkeypatch):
    from xiaozu_bot.plugins.gdlevelsearch.api import boomlings

    view = _make_query_view(PROFILE_A, level_specs=[
        ("official:1", 1, 1, True), ("online:1", 0, 2, True), ("online:777", 0, None, True),
    ])
    view["history"]["official:1:normal:0"]["levelName"] = "Wrong"
    view["history"]["online:777:normal:0"]["levelName"] = "Lost Star"
    bundle = SimpleNamespace(account=pm.normalize_service_query(view, PROFILE_A))
    monkeypatch.setattr(config_command, "_load_active_bundle", lambda _: (None, "k", 0, bundle))
    monkeypatch.setattr(config_command, "_lookup_author", lambda *_: None)
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: pm.CatalogSnapshot())
    monkeypatch.setattr(config_command, "_selection_unchanged", lambda *_: True)
    monkeypatch.setattr(boomlings, "search_levels_page", lambda *_a, **_k: pytest.fail("lookup"))
    prepare = config_command._prepare_hardest_sync
    assert prepare("u", "1")[0] == "pick"
    for query in ("official:1", "Stereo Madness"):
        assert "Stereo Madness" in prepare("u", query)[1]
    for level_id in (111, 777):
        def lookup(*_a, level_id=level_id, **_k):
            if level_id == 777:
                monkeypatch.setattr(config_command, "_selection_unchanged", lambda *_: False)
            return SimpleNamespace(levels=[SimpleNamespace(level_id=level_id, length=2, level_name="X")])

        monkeypatch.setattr(boomlings, "search_levels_page", lookup)
        prepare("u", "Lost Star")
        assert config_store.prefs_store.get("k").classic_hardest == "official:1"


@pytest.mark.asyncio
async def test_local_import_corrections_full_flow(monkeypatch):
    from xiaozu_bot.plugins.gdaccount.commands import b50

    monkeypatch.setattr(b50, "store", state.store)
    owner, key = "QQ:bot-1:local-corr", ("a", "local-corr")
    local = _make_local_profile(
        "Alice",
        account_id=1001,
        level_ids=((101, 10, 3), (102, 10, 3), (201, 10, 5)),
    )
    assert state.store.replace(owner, local)

    catalog = _make_catalog()
    catalog.gddl_two_player[102] = pm.GddlEntry(102, "Cataclysm", "Hard", 12.0)
    monkeypatch.setattr(pm, "load_local_catalog", lambda **_: catalog)
    monkeypatch.setattr(config_command, "_lookup_author", lambda *_: None)
    monkeypatch.setattr(
        ps,
        "service_request",
        lambda *_a, **_k: pytest.fail("local corrections must not call sync server"),
    )

    # Pin Hardest first to verify exclude clears it while preserving corrections.
    pkey = config_store.profile_key(owner, None)
    config_store.prefs_store.set_hardest(pkey, "classic", "online:101", "Bloodbath")

    # Query level detail on local import.
    detail = await config_command.handle_command(key, owner, "level Bloodbath")
    assert "Bloodbath (online:101)" in detail
    assert "已通关" in detail
    assert "completed exclude" in detail

    # Exclude completion -> clears Hardest pin, updates status/exclusions/b50/profile.
    res = await config_command.handle_command(key, owner, "completed exclude Bloodbath")
    assert "已保存" in res
    assert "已排除" in res
    assert "已清除手选 Hardest" in res
    assert config_store.prefs_store.get(pkey).classic_hardest is None
    assert state.store.status(owner, 101) is None
    assert 101 not in state.store.exclusions(owner)
    b50_ids, b50_header = b50.profile(owner, None)
    assert 101 not in b50_ids
    assert 102 in b50_ids

    # Lower normal PB on excluded level, then clear it, then restore completion.
    res = await config_command.handle_command(key, owner, "normal 74 online:101")
    assert "普通 PB 74%" in res
    assert state.store.status(owner, 101) == 74
    status_text = await config_command.handle_command(key, owner, "")
    assert "已排除通关 / 普通 PB 74%" in status_text

    # Setting display mode must preserve local corrections.
    assert "both" in await config_command.handle_command(key, owner, "mode both")
    assert config_store.prefs_store.get_local_corrections(owner)["online:101"]["normal"] == 74

    res = await config_command.handle_command(key, owner, "completed restore online:101")
    assert "已通关" in res
    assert state.store.status(owner, 101) == 100
    assert 101 in state.store.exclusions(owner)

    # 2P solo declaration on local import propagates to b50 and profile model.
    res = await config_command.handle_command(key, owner, "2p solo online:102")
    assert "Solo" in res
    _, b50_header = b50.profile(owner, None)
    assert "online:102" in b50_header["solo_levels"]
    bundle = ps.load_profile_bundle(owner)
    assert bundle is not None
    assert "online:102" in bundle.account.solo_levels

    # Re-importing for the same player preserves local corrections; different player clears them.
    local_newer = _make_local_profile(
        "Alice",
        account_id=1001,
        level_ids=((101, 10, 3), (102, 10, 3)),
    )
    assert state.store.replace(owner, local_newer, confirmed=True)
    assert "online:102" in config_store.prefs_store.get_local_corrections(owner)

    other = _make_local_profile("Bob", account_id=2002)
    assert state.store.replace(owner, other, confirmed=True)
    assert config_store.prefs_store.get_local_corrections(owner) == {}


async def test_gdconfig_hide_blocks_others_and_falls_back_to_public(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from xiaozu_bot.plugins.gdaccount.commands import profile_command
    from xiaozu_bot.plugins.gdaccount.storage import state

    alice = "QQ:bot1:u_alice"
    bob = "QQ:bot1:u_bob"
    key = (alice, "c2c:u_alice")

    local_store = state.AccountStore(tmp_path)
    alice_prof = _make_local_profile(
        "AliceGD", account_id=1001, level_ids=((101, 10, 3),)
    )
    local_store.replace(alice, alice_prof, confirmed=True)
    monkeypatch.setattr(state, "store", local_store)
    monkeypatch.setattr(config_command, "store", local_store)
    monkeypatch.setattr(profile_command, "store", local_store)

    sel = remote.Selections(tmp_path / "selection.json")
    monkeypatch.setattr(remote, "selected", sel)
    monkeypatch.setattr(
        remote, "resolve_selected", lambda owner_key, passive=False: sel.lookup(owner_key)
    )
    monkeypatch.setattr(
        config_store,
        "prefs_store",
        config_store.PreferenceStore(tmp_path / "prefs.json"),
    )
    monkeypatch.setattr(profile_command, "_remote_configured", lambda: False)
    monkeypatch.setattr(
        pm, "load_local_catalog", lambda include_level_cache=False: pm.CatalogSnapshot()
    )

    # Default is visible.
    status0 = await config_command.handle_command(key, alice, "hide")
    assert "公开可查" in status0
    assert config_store.prefs_store.is_hidden(alice) is False

    # Enable hide.
    res_on = await config_command.handle_command(key, alice, "hide on")
    assert "已开启档案隐藏" in res_on
    assert "*gdconfig hide off" in res_on
    assert config_store.prefs_store.is_hidden(alice) is True

    overview = await config_command.handle_command(key, alice, "")
    assert "已隐藏" in overview

    # Self lookup by name or mention still returns Alice's own archive.
    loaded_self, _ = profile_command._load_target(alice, "AliceGD")
    assert loaded_self is not None and loaded_self[0] == alice
    loaded_self_at, _ = profile_command._load_target(alice, "u_alice", is_mention=True)
    assert loaded_self_at is not None and loaded_self_at[0] == alice

    # Other user cannot load Alice's archive by @mention, QQ id, or GD username.
    loaded_bob_at, _ = profile_command._load_target(bob, "u_alice", is_mention=True)
    assert loaded_bob_at is None
    loaded_bob_name, _ = profile_command._load_target(bob, "AliceGD")
    assert loaded_bob_name is None

    # generate() for Bob querying Alice's GD username falls back to Boomlings public data.
    public_user = SimpleNamespace(
        user_name="AliceGD",
        stars=123,
        moons=10,
        demons_count=5,
        secret_coins=10,
        user_coins=20,
        diamonds=50,
        account_id=1001,
        color=0,
        color2=3,
        color3=None,
        acc_glow=False,
        acc_icon=1,
        acc_ship=1,
        acc_ball=1,
        acc_bird=1,
        acc_dart=1,
        acc_robot=1,
        acc_spider=1,
        acc_swing=1,
        acc_jetpack=1,
        global_rank=None,
        follower_count=None,
        creator_points=None,
        modlevel=None,
        demons_breakdown=None,
        classic_levels=None,
        platformer_levels=None,
    )
    monkeypatch.setattr(profile_command, "_fetch_online_target", lambda q: public_user)
    captured_models = []
    monkeypatch.setattr(
        profile_command.profile_render,
        "render",
        lambda model, *a, **kw: (captured_models.append(model), b"PNG_FALLBACK")[1],
    )
    out = await profile_command.generate(bob, target="AliceGD")
    assert out == b"PNG_FALLBACK"
    assert len(captured_models) == 1
    assert captured_models[0].header.profile_mode == "online"

    # @mention lookup by Bob returns privacy-safe message without leaking archive.
    out_at = await profile_command.generate(bob, target="u_alice", is_mention=True)
    assert isinstance(out_at, str) and "已隐藏" in out_at

    # Disable hide -> Bob can see Alice's archive again.
    res_off = await config_command.handle_command(key, alice, "hide off")
    assert "已关闭档案隐藏" in res_off
    assert config_store.prefs_store.is_hidden(alice) is False
    loaded_bob_again, _ = profile_command._load_target(bob, "AliceGD")
    assert loaded_bob_again is not None and loaded_bob_again[0] == alice

    async def hide_during_fetch(entries):
        await config_command.handle_command(key, alice, "hide on")
        return {}

    monkeypatch.setattr(profile_command.b50, "covers", hide_during_fetch)
    monkeypatch.setattr(profile_command, "_should_fetch_online", lambda header: False)
    result = await profile_command.generate(bob, "u_alice", is_mention=True)
    assert config_store.prefs_store.is_hidden(alice)
    assert isinstance(result, str)
    own = await profile_command.generate(alice, "u_alice", is_mention=True)
    assert isinstance(own, bytes)
