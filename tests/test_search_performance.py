import asyncio
import threading
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from xiaozu_bot.plugins.gdlevelsearch.api import gddlapi
from xiaozu_bot.plugins.gdlevelsearch.render import draw
from xiaozu_bot.plugins.gdlevelsearch.services import performance, prefetch, search


def test_name_deadline_uses_snapshot_without_overriding_online_empty(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(search, "SOURCE_LOOKUP_TIMEOUT", 0.05)
    monkeypatch.setattr(gddlapi.Gddl, "getlevelsbyname", lambda _: release.wait(2))
    hit = object()
    monkeypatch.setattr(gddlapi.Gddl, "snapshot_by_name", lambda _: [hit])
    try:
        assert search._lookup_sources("missing")["gddl"] == [hit]
    finally:
        release.set()
    monkeypatch.setattr(gddlapi.Gddl, "getlevelsbyname", lambda _: [])
    monkeypatch.setattr(search, "SOURCE_LOOKUP_TIMEOUT", 2)
    assert search._lookup_sources("missing")["gddl"] == []


def test_local_prediction_rejects_conflicts_and_tombstones(monkeypatch):
    monkeypatch.setattr(gddlapi.Gddl, "snapshot_by_name", lambda _: [SimpleNamespace(ID=42)])
    monkeypatch.setattr(search.Nlw, "getlevelbyname", lambda _: [SimpleNamespace(id=0)])
    monkeypatch.setattr(search.Platapi, "getlevelbyname", lambda _: None)
    monkeypatch.setattr(search.UnratedLevels, "getlevelbyname", lambda _: None)
    monkeypatch.setattr(search.Ratedplus, "getlevelbyname", lambda _: [])
    monkeypatch.setattr(search.RecentDemons, "getlevelbyname", lambda _: [])
    assert search.unique_local_id("one") == 42
    monkeypatch.setattr(search.Ratedplus, "getlevelbyname", lambda _: [SimpleNamespace(id=7)])
    assert search.unique_local_id("one") is None
    monkeypatch.setattr(search.Ratedplus, "getlevelbyname", lambda _: [])
    monkeypatch.setattr(search.RecentDemons, "getlevelbyname", lambda _: [(99, SimpleNamespace())])
    assert search.unique_local_id("one") is None
    monkeypatch.setattr(gddlapi.Gddl, "snapshot_by_name", lambda _: [])
    assert search.unique_local_id("one") == 99


async def test_prefetch_only_reuses_confirmed_id(monkeypatch):
    calls = []
    level = SimpleNamespace(level_id=42)
    monkeypatch.setattr(prefetch, "get_level_by_id", lambda n: calls.append(n) or level)
    monkeypatch.setattr(draw, "get_level_by_id", lambda n: calls.append(n) or None)
    token = prefetch.current.set(prefetch.start(42))
    try:
        assert await draw._official_source(42) is level
        assert await draw._official_source(9) is None
        assert calls == [42, 9]
        failed = Future()
        failed.set_exception(ValueError())
        prefetch.current.set((9, failed))
        assert await draw._official_source(9) is None
        assert calls[-2:] == [9, 9]
    finally:
        prefetch.current.reset(token)


async def test_thumbnail_timeout_cancels_only_thumbnail(monkeypatch):
    cancelled = asyncio.Event()

    async def stalled(_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(draw, "fetch_thumbnail", stalled)
    monkeypatch.setattr(draw, "THUMBNAIL_BUDGET", 0.01)
    assert await draw._thumbnail_source(42) is None
    assert cancelled.is_set()


async def test_only_aggregates_are_logged(monkeypatch):
    from collections import deque

    logs = []
    monkeypatch.setattr(performance, "_window", deque(maxlen=512))
    monkeypatch.setattr(performance, "_started", performance.time.monotonic() - 3601)
    monkeypatch.setattr(performance.logger, "info", logs.append)

    @performance.tracked
    async def run(query):
        await performance.measure("name", asyncio.sleep(0))

    for _ in range(19):
        await run("private")
    assert not logs
    await run("private")
    assert len(logs) == 1 and "private" not in logs[0] and "name=20/" in logs[0]
    assert not performance._window


async def test_name_lookup_overlaps_official_lookup(monkeypatch):
    from nonebot.exception import FinishedException

    from xiaozu_bot.plugins.gdlevelsearch.commands import search as cmd

    began = threading.Event()
    confirmed = threading.Event()
    sent = []

    def fetch(level_id):
        began.set()
        assert confirmed.wait(2)
        return SimpleNamespace(level_id=level_id)

    def lookup(name):
        assert began.wait(2)
        confirmed.set()
        return search.SearchResults([search.SearchResult(42, name)])

    async def send(bot, event, level_id):
        sent.append(await draw._official_source(level_id))

    monkeypatch.setattr(cmd, "unique_local_id", lambda _: 42)
    monkeypatch.setattr(cmd, "search_by_name", lookup)
    monkeypatch.setattr(prefetch, "get_level_by_id", fetch)
    monkeypatch.setattr(cmd, "send_result", send)
    monkeypatch.setattr(draw, "get_level_by_id", lambda _: None)
    generation = cmd._sessions.begin("overlap")
    try:
        with pytest.raises(FinishedException):
            await cmd._handle_name_only(None, None, "overlap", generation, "one")
        assert [level.level_id for level in sent] == [42]
        assert prefetch.current.get() is None
    finally:
        cmd._sessions.drop("overlap")
