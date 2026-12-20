import time

import pytest

from xiaozu_bot.plugins.gdlevelsearch.services.daily_storage import DailyState
from xiaozu_bot.plugins.guess.storage import GuessState
from xiaozu_bot.plugins.jrrp.storage import LuckState
from xiaozu_bot.plugins.zhua.storage import CatchState
from xiaozu_bot.utils import plugin_state


def test_guess_save_and_restore_preserve_deadlines(tmp_path):
    path = tmp_path / "state.json"
    end = time.time() + 45
    state = GuessState(path)
    assert not path.exists()
    with state.change() as data:
        data["sessions"]["g1"] = {"answer": "x", "position": "1 2 3 4", "image_path": "pic"}
        data["statistics"]["total_tries"] = 11
        data["cooldowns"]["g1"] = plugin_state.timed_record("x", end)
        data["cooldowns"]["old"] = plugin_state.timed_record("gone", 1)
    previous = state.snapshot("g1")
    state.start("g1", "new", "2 3 4 5", "new.png")
    state.restore("g1", previous)
    fresh = GuessState(path)
    assert fresh.session("g1") == {"answer": "x", "position": "1 2 3 4", "image_path": "pic"}
    assert fresh.count("total_tries") == 11
    assert fresh.snapshot("g1")[1]["expires_at"] == end
    assert fresh.snapshot("old")[1] is None


@pytest.mark.parametrize("model", [LuckState, CatchState, DailyState, GuessState])
@pytest.mark.parametrize("invalid", ["{", "[]", '{"schema_version": 2}'])
def test_invalid_state_never_overwritten(tmp_path, model, invalid):
    path = tmp_path / "state.json"
    path.write_text(invalid)
    state = model(path)
    assert state.read_only
    with pytest.raises(OSError):
        state.put("1", "x")
    assert path.read_text() == invalid


def test_failed_disk_write_keeps_previous_value(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    state = LuckState(path)
    state.save_luck("42", 66, 300)

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(plugin_state, "write_json_atomic", fail)
    with pytest.raises(OSError):
        state.save_luck("42", 77, 300)
    assert state.lookup("42") == LuckState(path).lookup("42") == "66"


def test_daily_update_is_one_commit(tmp_path, monkeypatch):
    state = DailyState(tmp_path / "state.json")
    saved = []
    monkeypatch.setattr(plugin_state, "write_json_atomic", lambda p, data: saved.append(data))
    state.save_day("2026-12-20", 42, [1, 42], 100)
    assert len(saved) == 1
    assert saved[0]["recent_level_ids"] == [1, 42]
    assert state.lookup("2026-12-20") == "42"


def test_expiration_boundary_and_restart(tmp_path, monkeypatch):
    from types import SimpleNamespace

    now = 20
    monkeypatch.setattr(plugin_state, "time", SimpleNamespace(time=lambda: now))
    path = tmp_path / "state.json"
    state = CatchState(path)
    state.start(42)
    now += 599
    assert CatchState(path).ttl(42) == 1
    now += 1
    assert state.lookup(42) is None
    assert CatchState(path).lookup(42) is None


def test_concurrent_statistics_survive_restart(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "state.json"
    state = GuessState(path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(state.increment, ["total_tries"] * 24))
    assert GuessState(path).count("total_tries") == 24
