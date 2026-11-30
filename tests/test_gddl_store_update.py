from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pytest

import xiaozu_bot.plugins.gdlevelsearch.updater as updater_pkg
from tests.conftest import FakeBot, run_handler, sent_texts
from xiaozu_bot.plugins import gdlevelsearch
from xiaozu_bot.plugins.gdlevelsearch import gddl_store, gddlapi


def test_fetch_all_levels_uses_five_request_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = 0
    max_active = 0
    lock = threading.Lock()
    first_batch = threading.Barrier(5)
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
            if 1 <= page <= 5:
                first_batch.wait(timeout=2)
            start = page * gddl_store.PAGE_SIZE
            return {
                "total": 275,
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
    assert len(levels.levels) == 275
    assert max_active == 5
    assert sorted(calls) == list(range(11))
    assert sleeps == [gddl_store.FETCH_INTERVAL, gddl_store.FETCH_INTERVAL]


def test_fetch_all_levels_collects_failed_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_page(page: int = 0, **__: Any) -> dict[str, Any] | None:
        if page == 2:
            return None
        start = page * gddl_store.PAGE_SIZE
        return {
            "total": 55,
            "data": [{"id": start + offset} for offset in range(gddl_store.PAGE_SIZE)],
        }

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(fake_page))
    monkeypatch.setattr(gddl_store.time, "sleep", lambda _seconds: None)

    result = gddl_store.fetch_all_levels()

    assert result is not None
    assert result.failed_pages == [2]
    assert {level["id"] for level in result.levels} == set(range(50))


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


async def test_gddl_store_update_job_refreshes_under_shared_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []
    monkeypatch.setattr(updater_pkg, "_gddl_lock", asyncio.Lock())
    monkeypatch.setattr(
        gddl_store,
        "refresh",
        lambda: called.append("refresh") or True,
    )

    assert await updater_pkg.gddl_store_update_job() is True
    assert called == ["refresh"]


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
        gdlevelsearch.gdsearch_store_update,
        fake_bot,
        make_group_event("*gdsearch_store_update", user_id=10000),
    )

    messages = sent_texts(fake_bot)
    assert messages[0].endswith("GDDL store...")
    assert messages[1].startswith("✅ GDDL store")


async def _successful_update() -> bool:
    return True


def test_partial_scan_retains_sparse_unseen_ids_and_complete_scan_removes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps({"levels": [{"id": 100000}, {"id": 900000}]}))
    result = gddl_store.FetchResult(
        levels=[{"id": 100000, "name": "updated"}, {"id": 800000}],
        failed_pages=[1], fetched_at="now",
    )
    monkeypatch.setattr(gddl_store, "fetch_all_levels", lambda: result)
    assert gddl_store.refresh(path)
    assert gddl_store.get_by_id(900000) is not None
    assert gddl_store.get_by_id(100000)["name"] == "updated"
    result = gddl_store.FetchResult(result.levels, [], "now")
    assert gddl_store.refresh(path)
    assert gddl_store.get_by_id(900000) is None
    assert {x["id"] for x in json.loads(path.read_text())["levels"]} == {100000, 800000}


async def test_daily_gddl_update_publishes_after_main_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "gddl_levels.json"
    started = threading.Event()
    release = threading.Event()

    def fetch() -> gddl_store.FetchResult:
        started.set()
        assert release.wait(5)
        return gddl_store.FetchResult([{"id": 987654}], [], "now")

    monkeypatch.setattr(gddl_store, "DATA_FILE", path)
    monkeypatch.setattr(gddl_store, "fetch_all_levels", fetch)
    monkeypatch.setattr(updater_pkg, "_gddl_lock", asyncio.Lock())
    task = asyncio.create_task(updater_pkg.gddl_update_job())
    assert await asyncio.to_thread(started.wait, 5)
    assert not path.exists()
    release.set()
    await task
    assert json.loads(path.read_text())["levels"][0]["id"] == 987654
    assert gddl_store.get_by_id(987654) is not None


def test_gddl_search_without_api_key(
    monkeypatch: pytest.MonkeyPatch, stub_requests: Any, make_response: Any
) -> None:
    monkeypatch.delenv("GDDL_API_KEY", raising=False)
    stub_requests.get(
        "https://gdladder.com/api/levels",
        make_response(json_data={"total": 1, "data": [{"id": 1}]}),
    )
    result = gddlapi.Gddl._searchlevels_online(page=0, limit=1)
    assert result == {"total": 1, "data": [{"id": 1}]}
    assert "Authorization" not in stub_requests.calls[-1]["headers"]


def test_offline_name_filter_does_not_return_unrelated_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gddl_store, "levels", [
        {"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"},
    ])
    result = gddl_store.search_levels(name="beta", limit=10)
    assert [row["id"] for row in result["data"]] == [2]


def test_malformed_page_is_partial_and_retains_previous_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = tmp_path / "gddl_levels.json"
    snapshot.write_text(json.dumps({"levels": [{"id": 90001}, {"id": 90002}]}))

    def page(page: int = 0, **kwargs: Any) -> dict[str, Any]:
        if page == 0:
            return {"total": 26, "data": [{"id": 90001, "name": "updated"}]}
        return {"total": 26, "data": "invalid"}

    monkeypatch.setattr(gddlapi.Gddl, "_searchlevels_online", staticmethod(page))
    monkeypatch.setattr(gddl_store.time, "sleep", lambda _: None)
    assert gddl_store.refresh(snapshot, reload_after=False)
    payload = json.loads(snapshot.read_text())
    assert payload["failedPages"] == [1]
    assert {row["id"] for row in payload["levels"]} == {90001, 90002}


def test_reload_and_refresh_cannot_publish_stale_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = tmp_path / "gddl_levels.json"
    snapshot.write_text(json.dumps({"levels": [{"id": 10}], "fetchedAt": "old"}))
    entered = threading.Event()
    release = threading.Event()
    original = gddl_store._rebuild_indexes

    def rebuild(rows: list[dict[str, Any]], stamp: str | None) -> None:
        if stamp == "old":
            entered.set()
            assert release.wait(5)
        original(rows, stamp)

    monkeypatch.setattr(gddl_store, "_rebuild_indexes", rebuild)
    monkeypatch.setattr(
        gddl_store, "fetch_all_levels",
        lambda: gddl_store.FetchResult([{"id": 20}], [], "new"),
    )
    reloader = threading.Thread(target=gddl_store.reload, args=(snapshot,))
    refresher = threading.Thread(target=gddl_store.refresh, args=(snapshot,))
    reloader.start()
    try:
        assert entered.wait(5)
        refresher.start()
    finally:
        release.set()
        reloader.join(5)
        if refresher.ident is not None:
            refresher.join(5)
    assert not reloader.is_alive() and not refresher.is_alive()
    assert gddl_store.get_by_id(20) is not None
    assert gddl_store.get_by_id(10) is None
    assert json.loads(snapshot.read_text())["levels"][0]["id"] == 20
