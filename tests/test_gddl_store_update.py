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
from xiaozu_bot.plugins.gdlevelsearch.updater import notify as notify_module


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
        gdlevelsearch.gdsearch_store_update,
        fake_bot,
        make_group_event("*gdsearch_store_update", user_id=10000),
    )

    messages = sent_texts(fake_bot)
    assert messages[0].endswith("GDDL store...")
    assert "GDDL store" in messages[1]
    assert "完成" in messages[1]


async def _successful_update() -> bool:
    return True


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
