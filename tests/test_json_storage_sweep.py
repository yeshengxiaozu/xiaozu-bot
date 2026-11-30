"""Expiry sweep throttling in ``xiaozu_bot/utils/json_storage.py``.

The full scan is rate limited, so every read path has to hide the values it
reports by checking that key's own ``_exp``, and the scan itself must not run
on every read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from xiaozu_bot.utils import json_storage
from xiaozu_bot.utils.json_storage import JsonRedis


class _Clock:
    """Wall clock for ``_exp`` plus a separately movable sweep clock."""

    def __init__(self) -> None:
        self.wall = 1_000_000.0
        self.mono = 500.0

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono


class _CountingDict(dict):
    """Dict that counts full iterations, i.e. expiry scans."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.items_calls = 0

    def items(self) -> Any:
        self.items_calls += 1
        return super().items()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    stub = _Clock()
    monkeypatch.setattr(json_storage, "time", stub)
    return stub


@pytest.fixture
def redis(tmp_path: Path) -> JsonRedis:
    return JsonRedis(tmp_path / "storage.json")


def _defer_sweep(redis: JsonRedis, clock: _Clock) -> None:
    """Run one sweep, then push the next deadline far into the future."""
    redis._clean_expired()
    redis._next_sweep = clock.mono + 100.0


def test_reads_do_not_scan_the_whole_store(redis: JsonRedis, clock: _Clock) -> None:
    store = _CountingDict({f"k{i}": i for i in range(1000)})
    redis.data = store
    _defer_sweep(redis, clock)
    store.items_calls = 0

    for _ in range(50):
        redis.get("k1")
        redis.ttl("k1")
        redis.exists("k1")
        redis.hget("h", "missing")
        redis.hkeys("h")
        redis.hexists("h", "missing")

    assert store.items_calls == 0


def test_expired_key_still_hidden_while_sweep_deferred(
    redis: JsonRedis, clock: _Clock
) -> None:
    redis.set("exp", "v", ex=10)
    redis.set("keep", "v")
    redis.hset("h", "f", "v")
    _defer_sweep(redis, clock)

    clock.wall += 10  # expired, but the sweep clock did not move

    assert redis.get("exp") is None
    assert redis.ttl("exp") == -2
    assert redis.exists("exp") is False
    assert redis.keys() == ["keep", "h"]
    assert redis.hget("exp", "_val") is None
    assert redis.hkeys("exp") == []
    assert redis.hexists("exp", "_val") is False
    assert redis.get("keep") == "v"
    assert redis.exists("keep") is True
    # Reads only hide the value; deleting it is the sweep's job.
    assert "exp" in redis.data


def test_sweep_runs_again_after_the_interval(redis: JsonRedis, clock: _Clock) -> None:
    redis.set("exp", "v", ex=10)
    redis._clean_expired()  # arms the deadline one interval ahead

    clock.wall += 10
    assert redis._clean_expired() is False  # throttled: nothing scanned yet
    assert "exp" in redis.data

    clock.mono += json_storage._SWEEP_INTERVAL
    assert redis._clean_expired() is True
    assert "exp" not in redis.data
