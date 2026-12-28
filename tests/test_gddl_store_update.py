from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest

import xiaozu_bot.plugins.gdlevelsearch.updater as updater_pkg
from tests.conftest import FakeBot, run_handler, sent_texts
from xiaozu_bot.plugins.gdlevelsearch.api import gddl_store, gddlapi
from xiaozu_bot.plugins.gdlevelsearch.commands import help as cmd_help
from xiaozu_bot.plugins.gdlevelsearch.updater import notify as notify_module


@pytest.fixture(autouse=True)
def no_scan_spacing(monkeypatch):
    monkeypatch.setattr(gddl_store, "FETCH_INTERVAL", 0)


def test_fetch_all_levels_uses_configured_worker_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workers = gddl_store.FETCH_WORKERS
    total_pages = 1 + workers * 2
    total_levels = total_pages * gddl_store.PAGE_SIZE
    active = 0
    max_active = 0
    lock = threading.Lock()
    first_batch = threading.Barrier(workers)
    calls: list[int] = []
    sleeps: list[float] = []

    def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def fake_page(page: int = 0, **_: Any) -> dict[str, Any]:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            calls.append(page)
        try:
            if 1 <= page <= workers:
                first_batch.wait(timeout=2)
            start = page * gddl_store.PAGE_SIZE
            return {
                "total": total_levels,
                "data": [
                    {"id": start + offset}
                    for offset in range(gddl_store.PAGE_SIZE)
                ],
            }
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(
        gddlapi.Gddl,
        "_searchlevels_online",
        staticmethod(fake_page),
    )
    monkeypatch.setattr(
        gddl_store.time,
        "sleep",
        record_sleep,
    )

    levels = gddl_store.fetch_all_levels()

    assert levels is not None
    assert len(levels.levels) == total_levels
    assert max_active == workers
    assert sorted(calls) == list(range(total_pages))
    assert sleeps == []


def test_first_page_is_retried_before_the_scan_is_abandoned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Page zero defines the page count; one failed attempt used to end the scan."""
    calls: list[int] = []
    sleeps: list[float] = []

    def fake_page(page: int = 0, **__: Any) -> dict[str, Any] | None:
        calls.append(page)
        if page == 0 and calls.count(0) == 1:
            return None
        return {"total": 25, "data": [{"id": 1}]}

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(fake_page))
    monkeypatch.setattr(gddl_store.time, "sleep", sleeps.append)

    result = gddl_store.fetch_all_levels()

    assert result is not None
    assert result.levels == [{"id": 1}]
    assert calls.count(0) == 2
    assert sleeps == [gddl_store.RETRY_DELAYS[0]]


def test_failed_page_walks_the_whole_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page that never recovers costs seconds of waiting, not a full minute."""
    sleeps: list[float] = []

    def fake_page(page: int = 0, **__: Any) -> dict[str, Any] | None:
        if page == 1:
            return None
        return {"total": 26, "data": [{"id": 1}]}

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(fake_page))
    monkeypatch.setattr(gddl_store.time, "sleep", sleeps.append)

    result = gddl_store.fetch_all_levels()

    assert result is not None
    assert result.failed_pages == [1]
    assert sleeps[-len(gddl_store.RETRY_DELAYS) :] == list(gddl_store.RETRY_DELAYS)


def test_fetch_all_levels_collects_failed_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[str] = []

    def fake_page(page: int = 0, **kwargs: Any) -> dict[str, Any] | None:
        assert kwargs.get("quiet") is True
        if page == 2:
            return None
        start = page * gddl_store.PAGE_SIZE
        return {
            "total": 55,
            "data": [{"id": start + offset} for offset in range(gddl_store.PAGE_SIZE)],
        }

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(fake_page))
    monkeypatch.setattr(gddl_store.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(gddl_store.logger, "error", errors.append)

    result = gddl_store.fetch_all_levels()

    assert result is not None
    assert result.failed_pages == [2]
    assert {level["id"] for level in result.levels} == set(range(50))
    assert errors == []


def test_extended_cooldown_is_rechecked(monkeypatch):
    now = 100.0
    gate = gddl_store._ScanGate()
    sleeps = []

    def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds
        if len(sleeps) == 1:
            gate.defer(7)

    monkeypatch.setattr(gddl_store.time, "monotonic", lambda: now)
    monkeypatch.setattr(gddl_store.time, "sleep", sleep)
    monkeypatch.setattr(gddl_store, "FETCH_INTERVAL", 1.25)
    gate.defer(5)
    assert gate.acquire()
    assert now == 112
    assert gate.acquire()
    assert sleeps == [5, 7, 1.25]


def test_scan_handles_429_once_per_attempt(monkeypatch):
    import httpx

    now = 100.0
    calls = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def request(*args, **kwargs):
        calls.append(now)
        policy = kwargs["policy"]
        assert policy.attempts == 1 and 429 not in policy.retry_statuses
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "19"})
        return httpx.Response(200, json={"total": 1, "data": [{"levelId": 7, "id": "uuid"}]})

    monkeypatch.setattr(gddl_store.time, "monotonic", lambda: now)
    monkeypatch.setattr(gddl_store.time, "sleep", sleep)
    monkeypatch.setattr(gddlapi, "http_request", request)
    assert gddl_store.fetch_all_levels().levels == [{"id": 7}]
    assert calls == [100, 119]


def test_empty_followup_page_is_not_complete(monkeypatch, tmp_path):
    def page(page, **kwargs):
        return {"total": 50, "data": [] if page else [{"id": 7}]}

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(page))
    monkeypatch.setattr(gddl_store.time, "sleep", lambda _: None)
    path = tmp_path / "snapshot.json"
    assert gddl_store.fetch_all_levels().failed_pages == [1]
    assert not gddl_store.refresh(path)
    assert not path.exists()


def test_searchlevels_online_quiet_downgrades_transient_http_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    errors: list[str] = []
    warnings: list[str] = []

    def fail_request(*_args: Any, **_kwargs: Any) -> Any:
        raise httpx.ConnectError("429")

    monkeypatch.setattr(gddlapi, "http_request", fail_request)
    monkeypatch.setattr(gddlapi.logger, "error", errors.append)
    monkeypatch.setattr(gddlapi.logger, "warning", warnings.append)

    assert gddlapi.Gddl._searchlevels_online(page=0, quiet=True) is None
    assert errors == []
    assert len(warnings) == 1

    assert gddlapi.Gddl._searchlevels_online(page=0, quiet=False) is None
    assert len(errors) == 1


def test_refresh_escalates_to_error_only_at_failed_page_threshold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot_path = tmp_path / "gddl_levels.json"
    errors: list[str] = []
    warnings: list[str] = []
    monkeypatch.setattr(gddl_store.logger, "error", errors.append)
    monkeypatch.setattr(gddl_store.logger, "warning", warnings.append)

    monkeypatch.setattr(
        gddl_store,
        "fetch_all_levels",
        lambda: gddl_store.FetchResult(
            levels=[{"id": 1}], failed_pages=[2], fetched_at="now"
        ),
    )
    snapshot_path.write_text(json.dumps({"levels": [{"id": 2}]}))
    assert gddl_store.refresh(snapshot_path, reload_after=False) is True
    assert errors == []
    assert len(warnings) == 1

    many_failed = list(range(1, gddl_store.PARTIAL_ERROR_THRESHOLD + 1))
    monkeypatch.setattr(
        gddl_store,
        "fetch_all_levels",
        lambda: gddl_store.FetchResult(
            levels=[{"id": 1}], failed_pages=many_failed, fetched_at="now"
        ),
    )
    assert gddl_store.refresh(snapshot_path, reload_after=False) is True
    assert len(errors) == 1
    assert "partial snapshot published" in errors[0]


def test_refresh_merges_old_data_for_failed_page_by_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot_path = tmp_path / "gddl_levels.json"
    old_snapshot = {
        "fetchedAt": "old",
        "levels": [
            {"id": 25, "name": "old page 1", "fetchedAt": "old"},
            {"id": 26, "name": "also old page 1", "fetchedAt": "old"},
            {"id": 5, "name": "should be replaced", "fetchedAt": "old"},
        ],
    }
    snapshot_path.write_text(json.dumps(old_snapshot), encoding="utf-8")

    def fake_page(page: int = 0, **__: Any) -> dict[str, Any] | None:
        if page == 1:
            return None
        level_id = 5 if page == 0 else 55
        return {"total": 56, "data": [{"id": level_id, "name": "new"}]}

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(fake_page))
    monkeypatch.setattr(gddl_store.time, "sleep", lambda _seconds: None)

    assert gddl_store.refresh(snapshot_path, reload_after=False) is True
    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))

    assert payload["partial"] is True
    assert payload["failedPages"] == [1]
    by_id = {level["id"]: level for level in payload["levels"]}
    assert by_id[5] == {"id": 5, "name": "new", "fetchedAt": payload["fetchedAt"]}
    assert by_id[25]["name"] == "old page 1"
    assert by_id[25]["fetchedAt"] == "old"
    assert by_id[26]["name"] == "also old page 1"

    gddl_store.reload(snapshot_path)
    assert gddl_store.get_by_id(26)["name"] == "also old page 1"
    assert gddl_store.get_by_id(5)["name"] == "new"


def test_failed_page_keeps_old_ids_from_other_id_ranges(tmp_path: Path) -> None:
    """分页是按名次切的，不是按 id 区间，所以不能用 id // PAGE_SIZE 猜页码。

    这里旧快照里的 id 都不在 failed_pages 对应区间里；按旧的猜法会被全部
    丢掉，等于一次部分失败就把快照清空。
    """
    snapshot_path = tmp_path / "gddl_levels.json"
    snapshot_path.write_text(
        json.dumps(
            {
                "fetchedAt": "old",
                "levels": [
                    {"id": 1001, "name": "old high id"},
                    {"id": 99999, "name": "old sparse id"},
                ],
            }
        ),
        encoding="utf-8",
    )

    merged, retained = gddl_store._merge_old_data_for_failed_pages(
        [{"id": 1, "name": "new"}], [2], snapshot_path
    )

    assert retained == 2
    assert {level["id"] for level in merged} == {1, 1001, 99999}


async def test_gddl_store_update_job_refreshes_under_shared_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []

    # A plain function, not `lambda: called.append(...) or True`: the lambda
    # always returned True no matter what, so a production change that read the
    # return value the wrong way would still pass.
    def _refresh() -> bool:
        called.append("refresh")
        return True

    monkeypatch.setattr(updater_pkg, "_gddl_lock", asyncio.Lock())
    monkeypatch.setattr(gddl_store, "refresh", _refresh)

    assert await updater_pkg.gddl_store_update_job() is True
    assert called == ["refresh"]


async def test_gddl_store_update_job_reports_a_failed_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`refresh` returning False must fail the job, not be reported as success."""
    reported: list[str] = []

    def _refresh() -> bool:
        return False

    async def _report(**kwargs: Any) -> None:
        reported.append(str(kwargs.get("title", "")))

    monkeypatch.setattr(updater_pkg, "_gddl_lock", asyncio.Lock())
    monkeypatch.setattr(gddl_store, "refresh", _refresh)
    monkeypatch.setattr(notify_module, "report_error", _report)

    assert await updater_pkg.gddl_store_update_job() is False
    assert reported and "GDDL" in reported[0]


async def test_gdsearch_store_update_command_reports_success(
    monkeypatch: pytest.MonkeyPatch,
    fake_bot: FakeBot,
    make_group_event: Any,
) -> None:
    monkeypatch.setattr(
        updater_pkg,
        "gddl_store_update_job",
        _successful_update,
    )

    await run_handler(
        cmd_help.gdsearch_store_update,
        fake_bot,
        make_group_event("*gdsearch_store_update", user_id=10000),
    )

    messages = sent_texts(fake_bot)
    assert messages[0].endswith("GDDL store...")
    assert "GDDL store" in messages[1]
    assert "完成" in messages[1]


async def _successful_update() -> bool:
    return True


async def test_gdsearch_gddl_update_is_an_alias_for_store_update(
    monkeypatch: pytest.MonkeyPatch,
    fake_bot: FakeBot,
    make_group_event: Any,
) -> None:
    calls: list[str] = []

    async def fake_job() -> bool:
        calls.append("ran")
        return True

    monkeypatch.setattr(updater_pkg, "gddl_store_update_job", fake_job)

    await run_handler(
        cmd_help.gdsearch_gddl_update,
        fake_bot,
        make_group_event("*gdsearch_gddl_update", user_id=10000),
    )

    messages = sent_texts(fake_bot)
    assert calls == ["ran"]
    assert messages[0].endswith("GDDL store...")
    assert "完成" in messages[1]


async def test_gdsearch_aredl_update_forces_reload(
    monkeypatch: pytest.MonkeyPatch,
    fake_bot: FakeBot,
    make_group_event: Any,
) -> None:
    from xiaozu_bot.plugins.gdlevelsearch.api import aredlapi

    calls: list[tuple[bool, bool]] = []

    def fake_reload(*, allow_network: bool = True, force: bool = False) -> bool:
        calls.append((allow_network, force))
        return True

    monkeypatch.setattr(aredlapi, "reload", fake_reload)
    monkeypatch.setattr(aredlapi, "aredl_dict", {1: object(), 2: object(), 3: object()})
    monkeypatch.setattr(aredlapi, "aredl_max_position", 3)

    await run_handler(
        cmd_help.gdsearch_aredl_update,
        fake_bot,
        make_group_event("*gdsearch_aredl_update", user_id=10000),
    )

    messages = sent_texts(fake_bot)
    assert calls == [(True, True)]
    assert messages[0].endswith("AREDL...")
    assert "3 条关卡" in messages[1]
    assert "最大排名 3" in messages[1]


async def test_gdsearch_aredl_update_reports_failure(
    monkeypatch: pytest.MonkeyPatch,
    fake_bot: FakeBot,
    make_group_event: Any,
) -> None:
    from xiaozu_bot.plugins.gdlevelsearch.api import aredlapi

    monkeypatch.setattr(aredlapi, "reload", lambda **_: False)

    await run_handler(
        cmd_help.gdsearch_aredl_update,
        fake_bot,
        make_group_event("*gdsearch_aredl_update", user_id=10000),
    )

    messages = sent_texts(fake_bot)
    assert "失败" in messages[1]


def test_offline_search_refuses_a_minimum_it_cannot_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照行里没有提交数，就不该假装能按 minSubmissionCount 过滤。

    *dailydemon 的条件里带 minSubmissionCount=10；离线匹配器以前直接忽略它，
    于是 3 次提交的关卡也能入选，还会被缓存成当天结果。宁可回"回答不了"。
    """
    monkeypatch.setattr(
        gddl_store,
        "_snapshot",
        lambda: [
            {"id": 1, "name": "Rarely played", "difficulty": "Extreme", "rating": 5},
        ],
    )

    assert (
        gddl_store.search_levels(
            page=0, limit=1, sort="ID", minRating=1, maxRating=9, minEnjoyment=7,
            minSubmissionCount=10,
        )
        is None
    )


def test_offline_search_still_filters_on_fields_it_has(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gddl_store,
        "_snapshot",
        lambda: [
            {"id": 1, "name": "A", "difficulty": "Extreme", "rating": 5, "enjoyment": 2},
            {"id": 2, "name": "B", "difficulty": "Extreme", "rating": 5, "enjoyment": 9},
        ],
    )

    payload = gddl_store.search_levels(page=0, limit=1, sort="ID", minEnjoyment=7)

    assert payload is not None
    assert [level["id"] for level in payload["data"]] == [2]


# --------------------------------------------------------------------------
# GDDL API v4 (4.0.0): rows arrive as UUID id + levelId + mode with string
# enums. Keep the shared snapshot schema stable because a downstream
# project reads gddl_levels.json and keys rows by the in-game id ("id").
# --------------------------------------------------------------------------
def test_fetch_all_levels_normalizes_v4_rows_and_drops_two_player(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_page(page: int = 0, **__: Any) -> dict[str, Any] | None:
        return {
            "total": 2,
            "data": [
                {
                    "id": "6f1c9e2a-0000-4000-8000-000000000001",
                    "levelId": 1000,
                    "mode": "solo",
                    "rating": 20.5,
                    "enjoyment": 7.5,
                    "showcase": None,
                    "name": "Solo Level",
                    "difficulty": "extreme",
                    "rarity": "feature",
                    "publisherName": "Pub",
                    "songName": "Song",
                    "isInPack": False,
                    "isComplete": False,
                },
                {
                    "id": "6f1c9e2a-0000-4000-8000-000000000002",
                    "levelId": 1000,
                    "mode": "two_player",
                    "rating": 6.0,
                    "enjoyment": 8.0,
                    "showcase": None,
                    "name": "Solo Level",
                    "difficulty": "extreme",
                    "rarity": "star",
                    "publisherName": "Pub",
                    "songName": "Song",
                    "isInPack": False,
                    "isComplete": False,
                },
            ],
        }

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(fake_page))
    monkeypatch.setattr(gddl_store.time, "sleep", lambda _seconds: None)

    result = gddl_store.fetch_all_levels()

    assert result is not None
    assert result.levels == [
        {
            "id": 1000,
            "rating": 20.5,
            "enjoyment": 7.5,
            "showcase": None,
            "name": "Solo Level",
            "difficulty": "Extreme",
            "rarity": 1,
            "publisherName": "Pub",
            "songName": "Song",
        }
    ]


def test_refresh_publishes_game_ids_in_shared_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot_path = tmp_path / "gddl_levels.json"

    def fake_page(page: int = 0, **__: Any) -> dict[str, Any] | None:
        return {
            "total": 1,
            "data": [
                {
                    "id": "6f1c9e2a-0000-4000-8000-000000000003",
                    "levelId": 77,
                    "mode": "solo",
                    "rating": 12.5,
                    "enjoyment": 6.0,
                    "showcase": None,
                    "name": "Legacy Shape",
                    "difficulty": "hard",
                    "rarity": "star",
                    "publisherName": "Pub",
                    "songName": "Song",
                    "isInPack": False,
                    "isComplete": False,
                }
            ],
        }

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(fake_page))
    monkeypatch.setattr(gddl_store.time, "sleep", lambda _seconds: None)

    assert gddl_store.refresh(snapshot_path, reload_after=False) is True
    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert payload["levels"] == [
        {
            "id": 77,
            "rating": 12.5,
            "enjoyment": 6.0,
            "showcase": None,
            "name": "Legacy Shape",
            "difficulty": "Hard",
            "rarity": 0,
            "publisherName": "Pub",
            "songName": "Song",
            "fetchedAt": payload["fetchedAt"],
        }
    ]


def test_reload_normalizes_v4_snapshot_rows(tmp_path: Path) -> None:
    snapshot_path = tmp_path / "gddl_levels.json"
    snapshot_path.write_text(
        json.dumps(
            {
                "fetchedAt": "v4",
                "levels": [
                    {
                        "id": "6f1c9e2a-0000-4000-8000-000000000004",
                        "levelId": 1000,
                        "mode": "solo",
                        "rating": 20.5,
                        "enjoyment": 7.5,
                        "showcase": None,
                        "name": "Solo",
                        "difficulty": "extreme",
                        "rarity": "feature",
                        "publisherName": "Pub",
                        "songName": "Song",
                    },
                    {
                        "id": "6f1c9e2a-0000-4000-8000-000000000005",
                        "levelId": 1000,
                        "mode": "two_player",
                        "rating": 5.0,
                        "name": "Two Player",
                        "difficulty": "extreme",
                        "rarity": "star",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    saved_levels = list(gddl_store.levels)
    saved_by_id = dict(gddl_store.by_id)
    saved_by_name = {key: list(value) for key, value in gddl_store._by_name.items()}
    saved_fetched = gddl_store.fetched_at
    try:
        gddl_store.reload(snapshot_path)

        assert len(gddl_store.levels) == 1
        row = gddl_store.get_by_id(1000)
        assert row is not None
        assert row["id"] == 1000
        assert row["name"] == "Solo"
        assert row["difficulty"] == "Extreme"
        assert row["rarity"] == 1
        assert "levelId" not in row
        assert "mode" not in row
    finally:
        gddl_store.levels[:] = saved_levels
        gddl_store.by_id.clear()
        gddl_store.by_id.update(saved_by_id)
        gddl_store._by_name.clear()
        gddl_store._by_name.update(saved_by_name)
        gddl_store.fetched_at = saved_fetched


def test_snapshot_streak_and_shrink_guard(tmp_path, monkeypatch):
    path = tmp_path / "levels.json"
    path.write_text(json.dumps({"levels": [{"id": 1}, {"id": 2}]}))
    errors = []
    monkeypatch.setattr(gddl_store.logger, "error", errors.append)
    result = gddl_store.FetchResult([{"id": 1}], [2], "now")
    monkeypatch.setattr(gddl_store, "fetch_all_levels", lambda: result)
    for _ in range(3):
        assert gddl_store.refresh(path, False)
    assert len(errors) == 1
    assert json.loads(path.read_text())["partialRuns"] == 3
    result.failed_pages.clear()
    result.levels.extend([{"id": 2}, {"id": 3}])
    assert gddl_store.refresh(path, False)
    assert json.loads(path.read_text())["partialRuns"] == 0
    before = path.read_bytes()
    del result.levels[1:]
    assert not gddl_store.refresh(path, False)
    assert path.read_bytes() == before


def test_fetch_two_player_levels_and_ids_validate_mode(monkeypatch):
    monkeypatch.setattr(gddl_store, "FETCH_INTERVAL", 0)
    monkeypatch.setattr(gddl_store.time, "sleep", lambda _seconds: None)
    calls = []

    def fake_two_player(page=0, **kwargs):
        calls.append((page, kwargs))
        if page == 0:
            return {
                "total": 26,
                "data": [
                    {
                        "id": "uuid-1",
                        "levelId": 62556400,
                        "mode": "two_player",
                        "name": "Codependence",
                        "difficulty": "extreme",
                        "rarity": "feature",
                        "rating": 27.5,
                        "enjoyment": 7.2,
                    },
                    {
                        "id": "uuid-2",
                        "levelId": 23298409,
                        "mode": "two_player",
                        "name": "Duelo Maestro",
                        "difficulty": "insane",
                        "rarity": "epic",
                        "rating": 14.2,
                        "enjoyment": 8.0,
                    },
                ],
            }
        return {
            "total": 26,
            "data": [
                {
                    "id": "uuid-2",
                    "levelId": 23298409,
                    "mode": "two_player",
                    "name": "Duelo Maestro",
                    "difficulty": "insane",
                    "rarity": "epic",
                    "rating": 14.2,
                    "enjoyment": 8.0,
                }
            ],
        }

    monkeypatch.setattr(
        gddlapi.Gddl, "_search_two_player_online", staticmethod(fake_two_player)
    )
    fetched = gddl_store.fetch_two_player_levels()
    assert fetched is not None
    assert fetched.failed_pages == []
    by_id = {row["id"]: row for row in fetched.levels}
    assert sorted(by_id) == [23298409, 62556400]
    assert by_id[62556400]["difficulty"] == "Extreme"
    assert by_id[62556400]["rarity"] == 1
    assert by_id[62556400]["rating"] == 27.5
    assert "mode" not in by_id[62556400]
    assert "levelId" not in by_id[62556400]
    assert [page for page, _ in calls] == [0, 1]

    ids, stamp = gddl_store.fetch_two_player_ids()
    assert ids == [23298409, 62556400]
    assert isinstance(stamp, str)

    # If upstream ignores the filter and returns solo rows, reject the scan.
    monkeypatch.setattr(
        gddlapi.Gddl,
        "_search_two_player_online",
        staticmethod(
            lambda page=0, **_: {"total": 1, "data": [{"levelId": 1, "mode": "solo"}]}
        ),
    )
    assert gddl_store.fetch_two_player_levels() is None
    assert gddl_store.fetch_two_player_ids() is None

    # A failed later page is recorded in FetchResult (for old-row merge), while
    # the legacy fetch_two_player_ids helper still requires all pages.
    monkeypatch.setattr(
        gddlapi.Gddl,
        "_search_two_player_online",
        staticmethod(
            lambda page=0, **_: (
                {"total": 26, "data": [{"levelId": 10, "mode": "two_player", "rating": 9.5}]}
                if page == 0
                else None
            )
        ),
    )
    partial = gddl_store.fetch_two_player_levels()
    assert partial is not None
    assert partial.failed_pages == [1]
    assert [row["id"] for row in partial.levels] == [10]
    assert gddl_store.fetch_two_player_ids() is None


def test_refresh_and_reload_two_player_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "gddl_two_player_ids.json"
    saved_levels = list(gddl_store.two_player_levels)
    saved_by_id = dict(gddl_store.two_player_by_id)
    saved_ids = set(gddl_store._two_player_ids)
    saved_stamp = gddl_store.two_player_fetched_at
    try:
        # Legacy levelIds-only file remains readable on cold start.
        path.write_text(
            json.dumps({"fetchedAt": "old", "total": 4, "levelIds": [1, 2, 3, 4]}),
            encoding="utf-8",
        )
        gddl_store.reload_two_player_ids(path)
        assert gddl_store.is_two_player(1)
        assert gddl_store.get_two_player_by_id(1) is None
        assert gddl_store.two_player_fetched_at == "old"

        # Shrink guard refuses a list smaller than half the legacy count.
        monkeypatch.setattr(
            gddl_store,
            "fetch_two_player_levels",
            lambda: gddl_store.FetchResult([{"id": 1, "rating": 5.0}], [], "too-small"),
        )
        assert not gddl_store.refresh_two_player_ids(path, reload_after=False)
        assert json.loads(path.read_text(encoding="utf-8"))["levelIds"] == [1, 2, 3, 4]

        # Partial scan cannot publish over a legacy levelIds-only file (no rows to merge).
        monkeypatch.setattr(
            gddl_store,
            "fetch_two_player_levels",
            lambda: gddl_store.FetchResult(
                [{"id": 10, "rating": 8.0}, {"id": 20, "rating": 12.0}], [1], "partial"
            ),
        )
        assert not gddl_store.refresh_two_player_ids(path, reload_after=False)

        # Full refresh upgrades to full levels + levelIds.
        monkeypatch.setattr(
            gddl_store,
            "fetch_two_player_levels",
            lambda: gddl_store.FetchResult(
                [
                    {"id": 10, "name": "Alpha", "difficulty": "Insane", "rating": 15.5},
                    {"id": 20, "name": "Beta", "difficulty": "Extreme", "rating": 24.0},
                    {"id": 30, "name": "Gamma", "difficulty": "Hard", "rating": 11.2},
                ],
                [],
                "fresh",
            ),
        )
        assert gddl_store.refresh_two_player_ids(path, reload_after=False)
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["levelIds"] == [10, 20, 30]
        assert len(saved["levels"]) == 3
        assert saved["partial"] is False

        # Subsequent partial scan merges missing old full 2P rows by ID.
        monkeypatch.setattr(
            gddl_store,
            "fetch_two_player_levels",
            lambda: gddl_store.FetchResult(
                [
                    {"id": 10, "name": "Alpha", "difficulty": "Insane", "rating": 16.0},
                    {"id": 20, "name": "Beta", "difficulty": "Extreme", "rating": 24.5},
                ],
                [1],
                "partial-ok",
            ),
        )
        assert gddl_store.refresh_two_player_ids(path, reload_after=False)
        merged_payload = json.loads(path.read_text(encoding="utf-8"))
        assert merged_payload["partial"] is True
        assert merged_payload["partialRuns"] == 1
        assert merged_payload["levelIds"] == [10, 20, 30]

        gddl_store.reload_two_player_ids(path)
        assert gddl_store.is_two_player(10)
        assert gddl_store.is_two_player("20")
        assert gddl_store.is_two_player(30)
        assert not gddl_store.is_two_player(1)
        assert not gddl_store.is_two_player(True)
        row10 = gddl_store.get_two_player_by_id(10)
        row30 = gddl_store.get_two_player_by_id("30")
        assert row10 is not None and row10["rating"] == 16.0
        assert row30 is not None and row30["rating"] == 11.2
        assert gddl_store.get_two_player_by_id(True) is None
        assert gddl_store.get_two_player_by_id(0) is None
        assert gddl_store.two_player_fetched_at == merged_payload["fetchedAt"]
    finally:
        gddl_store.two_player_levels[:] = saved_levels
        gddl_store.two_player_by_id.clear()
        gddl_store.two_player_by_id.update(saved_by_id)
        gddl_store._two_player_ids.clear()
        gddl_store._two_player_ids.update(saved_ids)
        gddl_store.two_player_fetched_at = saved_stamp


def test_refresh_default_path_updates_sidecar_best_effort(tmp_path, monkeypatch):
    main_path = tmp_path / "gddl_levels.json"
    monkeypatch.setattr(gddl_store, "DATA_FILE", main_path)
    monkeypatch.setattr(
        gddl_store,
        "fetch_all_levels",
        lambda: gddl_store.FetchResult([{"id": 1}, {"id": 2}], [], "now"),
    )
    called = []

    def fake_sidecar(reload_after=True):
        called.append(reload_after)
        return False

    monkeypatch.setattr(gddl_store, "refresh_two_player_ids", fake_sidecar)
    assert gddl_store.refresh(reload_after=False) is True
    assert called == [False]
