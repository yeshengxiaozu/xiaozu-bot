from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pytest

from tests.conftest import run_handler
from xiaozu_bot.plugins import ai, say
from xiaozu_bot.plugins.gdlevelsearch import gddl_store
from xiaozu_bot.plugins.gdlevelsearch.commands import manage
from xiaozu_bot.plugins.gdlevelsearch.updater import paths, runner
from xiaozu_bot.plugins.gdlevelsearch.updater.jobs import getmetadata


async def test_tts_timeout_holds_slot_and_discards_late_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    release = threading.Event()
    second_started = threading.Event()
    first_path = tmp_path / "first.wav"
    second_path = tmp_path / "second.wav"
    sent: list[str] = []
    replies: list[str] = []

    def generate(text: str, instruct: str | None, output: str) -> str:
        if text == "first":
            started.set()
            assert release.wait(5)
            first_path.write_bytes(b"audio")
            return str(first_path)
        second_started.set()
        second_path.write_bytes(b"audio")
        return str(second_path)

    async def send(bot: Any, event: Any, path: str) -> None:
        sent.append(path)

    class Matcher:
        async def finish(self, text: str) -> None:
            replies.append(text)

    monkeypatch.setattr(say, "_TTS_SEMAPHORE", asyncio.Semaphore(1))
    monkeypatch.setattr(say, "TTS_TIMEOUT", 0.1)
    monkeypatch.setattr(say, "sync_generate_audio", generate)
    monkeypatch.setattr(say, "send_audio", send)
    first = asyncio.create_task(say._speak(Matcher(), None, None, "first", None))
    assert await asyncio.to_thread(started.wait, 2)
    await first
    assert replies and "超时" in replies[0]
    monkeypatch.setattr(say, "TTS_TIMEOUT", 3)
    second = asyncio.create_task(say._speak(Matcher(), None, None, "second", None))
    await asyncio.sleep(0.05)
    assert not second_started.is_set()
    release.set()
    await second
    await asyncio.sleep(0)
    assert second_started.is_set()
    assert sent == [str(second_path)]
    assert not first_path.exists() and not second_path.exists()


async def test_manual_page_and_unrelated_staging_are_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    staging = data / ".staging"
    staging.mkdir(parents=True)
    monkeypatch.setattr(paths, "DATA_DIR", data)
    monkeypatch.setattr(paths, "STAGING_DIR", staging)
    monkeypatch.setattr(getmetadata, "DATA_DIR", data)
    monkeypatch.setattr(runner, "_lock", asyncio.Lock())
    monkeypatch.setattr(manage, "UNMATCHED_PATH", data / "metadata_unmatched.json")
    monkeypatch.setattr(manage, "METADATA_CACHE_PATH", data / "metadata.json")
    monkeypatch.setattr(manage, "manage_sessions", {})
    monkeypatch.setattr(manage, "reload_all", lambda: None)
    entries = [{"name": f"level{i}", "creator": "a"} for i in range(11)]
    manage.save_unmatched(entries)
    (data / "nong_index.json").write_text('{"1":"old"}')
    (staging / "nong_index.json").write_text('{"1":"unrelated"}')
    (data / "nlw_levels.json").write_text('{"levels":[{"name":"live"}]}')
    (staging / "nlw_levels.json").write_text('{"levels":[{"name":"stale"}]}')
    seen: list[str] = []

    def enrich(levels: list[dict], **kwargs: Any) -> None:
        seen.append(levels[0]["name"])

    monkeypatch.setattr(getmetadata, "enrich_levels_with_ids", enrich)
    event = SimpleNamespace(get_session_id=lambda: "one")
    await manage._process_input(event, "")
    await manage._process_input(event, "n")
    result = await manage._process_input(event, "11 12345")
    assert "level10" in result
    assert len(manage.load_unmatched()) == 10
    assert seen == ["live"]
    assert json.loads((data / "nong_index.json").read_text()) == {"1": "old"}
    assert (staging / "nong_index.json").exists()


def test_publisher_rejects_corrupt_and_shrunken_song_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    stage = data / ".staging"
    stage.mkdir(parents=True)
    monkeypatch.setattr(paths, "DATA_DIR", data)
    monkeypatch.setattr(paths, "STAGING_DIR", stage)
    old = {str(i): {"name": str(i)} for i in range(10)}
    (data / "nong_index.json").write_text(json.dumps(old))
    (stage / "nong_index.json").write_text('{"1":{"name":"one"}}')
    (data / "nlw_levels.json").write_text('{"levels":[{},{}]}')
    (stage / "nlw_levels.json").write_text('{')
    assert paths.publish() == []
    assert json.loads((data / "nong_index.json").read_text()) == old
    assert json.loads((data / "nlw_levels.json").read_text()) == {"levels": [{}, {}]}
    (stage / "nong_index.json").write_text(json.dumps(old))
    assert paths.publish() == ["nong_index.json"]


def test_offline_min_submission_count_excludes_unknown() -> None:
    rows = [{"id": 1, "submissionCount": 9}, {"id": 2, "submissionCount": 10}, {"id": 3}]
    assert [r["id"] for r in rows if gddl_store._matches(r, {"minSubmissionCount": 10})] == [2]


def test_ai_capacity_only_evicts_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai, "context_map", {str(i): [] for i in range(501)})
    monkeypatch.setattr(ai, "_last_seen", {str(i): 1000 + i for i in range(501)})
    monkeypatch.setattr(ai.time, "time", lambda: 1500)
    ai._evict_idle_sessions()
    assert len(ai.context_map) == len(ai._last_seen) == 500
    assert "0" not in ai.context_map and "500" in ai.context_map


async def test_ai_expired_history_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, fake_bot: Any, make_group_event: Any
) -> None:
    monkeypatch.setattr(ai, "context_map", {"ob11:group:456": [{"role": "user", "content": "old secret"}]})
    monkeypatch.setattr(ai, "_last_seen", {"ob11:group:456": 1000})
    monkeypatch.setattr(ai.time, "time", lambda: 1000 + ai.CONTEXT_IDLE_TTL + 1)
    captured: dict = {}

    async def request(*args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"response": "ok"})

    monkeypatch.setattr(ai, "async_request", request)
    event = make_group_event(group_id=456)
    await run_handler(ai.ai_cmd, fake_bot, event, arg="new")
    assert "old secret" not in str(captured["json"]["messages"])


def test_difficulty_check_reads_search_snapshot() -> None:
    from scripts import check_gddl_difficulties as check

    rows = [{"id": 9912, "difficulty": "Extreme"}]
    assert check.build_gddl_difficulties(rows) == {9912: "Extreme"}
    level = [{"id": 9912, "name": "x", "creator": "a"}]
    rule = check.Rule("lw_levels.json", "Extreme")
    assert check.check_rule(rule, level, check.build_gddl_difficulties(rows)) == []
    rows[0]["difficulty"] = "Hard"
    assert len(check.check_rule(rule, level, check.build_gddl_difficulties(rows))) == 1


def test_metadata_prune_fails_closed_with_missing_sources(tmp_path: Path) -> None:
    import subprocess
    import sys

    data = tmp_path / "data"
    data.mkdir()
    target = data / "metadata.json"
    original = '[{"name":"A", "creator":"B", "id":1}]'
    target.write_text(original)
    (data / "nlw_levels.json").write_text('{"levels":[]}')
    script = Path(__file__).resolve().parents[1] / "scripts/find_metadata_duplicates.py"
    cmd = [sys.executable, str(script), "--path", str(target), "--data-dir", str(data)]
    report = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert report.returncode == 0 and "未覆盖" in report.stdout
    prune = subprocess.run([*cmd, "--prune"], capture_output=True, text=True, check=False)
    assert prune.returncode != 0 and "拒绝" in prune.stderr
    assert target.read_text() == original
    assert not Path(str(target) + ".bak").exists()


def test_song_index_is_reloaded_in_same_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xiaozu_bot.plugins import gdlevelsearch
    from xiaozu_bot.plugins.gdlevelsearch.render import draw

    path = tmp_path / "nong_index.json"
    monkeypatch.setattr(draw, "NONG_PATH", path)
    monkeypatch.setattr(draw, "nong_index", {"5": "old"})
    for name in ("gddl_store", "nlwapi", "platapi", "aredlapi", "listsapi", "ratedplusapi", "unratedlevels"):
        monkeypatch.setattr(getattr(gdlevelsearch, name), "reload", lambda: None)
    path.write_text('{"5":"new"}')
    gdlevelsearch.reload_all()
    assert draw.nong_index == {"5": "new"}
    path.write_text('{bad')
    gdlevelsearch.reload_all()
    assert draw.nong_index == {"5": "new"}


async def test_guess_starts_are_serialized_per_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xiaozu_bot.plugins import guess
    from xiaozu_bot.utils.json_storage import JsonRedis

    monkeypatch.setattr(guess, "r", JsonRedis(tmp_path / "guess.json"))
    monkeypatch.setattr(guess, "getid", lambda event: event.group)
    monkeypatch.setattr(guess, "is_group_event", lambda event: True)
    entered = asyncio.Event()
    release = asyncio.Event()
    sent: list[str] = []

    class Finished(Exception):
        pass

    class Matcher:
        async def finish(self, *args: Any, **kwargs: Any) -> None:
            raise Finished

    async def generate(bot: Any, size: Any, matcher: Any, event: Any) -> None:
        if event.group == "A":
            entered.set()
            await release.wait()
        guess.r.hset(guess.ANSWER_KEY, event.group, "answer")
        sent.append(event.group)

    monkeypatch.setattr(guess, "guessstart", generate)
    handler = guess._guess_start_handler(Matcher(), (256, 256))

    async def run(group: str) -> None:
        try:
            await handler(None, SimpleNamespace(group=group))
        except Finished:
            pass

    first = asyncio.create_task(run("A"))
    await entered.wait()
    second = asyncio.create_task(run("A"))
    await run("B")
    assert sent == ["B"]
    release.set()
    await asyncio.gather(first, second)
    assert sent == ["B", "A"]


def test_search_network_failure_does_not_mark_last_page(monkeypatch: pytest.MonkeyPatch) -> None:
    import pytest

    from xiaozu_bot.plugins.gdlevelsearch.commands import fullsearch

    session = fullsearch.FullSearchSession(fullsearch.FullSearchQuery(query="x"))
    calls: list[int] = []

    def request(*, query: str, page: int, **kwargs: Any) -> Any:
        calls.append(page)
        if len(calls) == 1:
            raise fullsearch.GDAPIUnavailable("offline")
        if len(calls) == 2:
            return SimpleNamespace(is_empty=False, total=9999, total_is_capped=True, levels=["level"])
        return SimpleNamespace(is_empty=True, levels=[])

    monkeypatch.setattr(fullsearch, "search_levels_page", request)
    with pytest.raises(fullsearch.GDAPIUnavailable):
        session.go_next()
    assert session.page == 0 and session.last_page is None and 1 not in session.pages
    assert session.go_next() == (True, "")
    assert session.page == 1 and session.current_levels == ["level"]
    assert not session.go_next()[0]
    assert session.last_page == 1


def test_selected_updater_job_succeeds_only_with_output(tmp_path: Path) -> None:
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[1]
    script = """
import json, sys
from pathlib import Path
from scripts import run_updater
runner = run_updater.import_submodule("updater.runner")
paths = run_updater.import_submodule("updater.paths")
paths.DATA_DIR = Path(sys.argv[1])
paths.STAGING_DIR = paths.DATA_DIR / ".staging"
mode = sys.argv[2]
def job():
    if mode == "write":
        paths.staged("nlw_levels.json").write_text(json.dumps({"levels": [{"id": 12}]}))
runner.JOBS = {"nlw": job}
runner.OUTPUTS = {"nlw": ("nlw_levels.json",)}
sys.argv = ["run_updater.py", "nlw"]
raise SystemExit(run_updater.main())
"""
    success_dir = tmp_path / "success"
    result = subprocess.run(
        [sys.executable, "-c", script, str(success_dir), "write"],
        cwd=repo, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads((success_dir / "nlw_levels.json").read_text())["levels"] == [{"id": 12}]
    failed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "missing"), "skip"],
        cwd=repo, capture_output=True, text=True, check=False,
    )
    assert failed.returncode == 1
    assert "没有生成输出" in failed.stdout


def test_creator_audit_matches_per_level_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import audit_creator_names as audit

    monkeypatch.setattr(audit, "load_constants", lambda path: {})
    (tmp_path / "gddl_levels.json").write_text(json.dumps({"levels": [
        {"id": 1, "publisherName": "Alice"}, {"id": 2, "publisherName": "Bob"},
    ]}))
    for _, filename, _ in audit.SHEETS:
        (tmp_path / filename).write_text(json.dumps({"levels": [
            {"id": 1, "name": "One", "creator": "Bob"},
            {"id": 2, "name": "Two", "creator": "Alice"},
            {"id": 3, "name": "Unknown", "creator": "Alice"},
        ]}))
    findings, _ = audit.collect(tmp_path)
    assert {(entry["id"], entry["kind"]) for entry in findings} == {
        ("1", "renamed"), ("2", "renamed"), ("3", "unknown"),
    }


async def test_cancelled_navigation_keeps_lock_until_worker_finishes() -> None:
    from xiaozu_bot.utils.async_tools import await_thread_completion

    entered = threading.Event()
    release = threading.Event()
    lock = asyncio.Lock()
    second_entered = asyncio.Event()

    def work() -> None:
        entered.set()
        assert release.wait(5)

    async def first() -> None:
        async with lock:
            await await_thread_completion(work)

    async def second() -> None:
        async with lock:
            second_entered.set()

    first_task = asyncio.create_task(first())
    assert await asyncio.to_thread(entered.wait, 2)
    first_task.cancel()
    second_task = asyncio.create_task(second())
    await asyncio.sleep(0.05)
    assert not second_entered.is_set()
    release.set()
    try:
        await first_task
    except asyncio.CancelledError:
        pass
    await second_task
    assert second_entered.is_set()


async def test_ai_debug_and_error_logs_do_not_include_messages(
    monkeypatch: pytest.MonkeyPatch, fake_bot: Any, make_group_event: Any
) -> None:
    entries: list[str] = []
    sentinel = "private-sentinel-do-not-log"

    class Logger:
        def __getattr__(self, name: str) -> Any:
            return lambda *args, **kwargs: entries.append(str(args))

    async def request(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"unexpected": sentinel},
        )

    monkeypatch.setattr(ai, "logger", Logger())
    monkeypatch.setattr(ai, "context_map", {})
    monkeypatch.setattr(ai, "_last_seen", {})
    monkeypatch.setattr(ai, "async_request", request)
    await run_handler(ai.ai_cmd, fake_bot, make_group_event(), arg=sentinel)
    assert entries and sentinel not in " ".join(entries)


def test_sheet_rows_with_multiple_blank_id_variants_are_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xiaozu_bot.plugins.gdlevelsearch.updater.jobs import platbatch, platdiff

    entries = platdiff.build_plat_diff_list({
        "names": ["TIER 1", "Null", "Null (Coin)", "Null (Deathless)"],
        "ids": ["", "12345", "", "  "],
    })
    stage = tmp_path / ".staging"
    stage.mkdir()
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paths, "STAGING_DIR", stage)
    (stage / "platdiff.json").write_text(json.dumps({
        "entries": [entry.to_dict() for entry in entries],
    }))
    merged = platbatch.process_derived_levels(platbatch.merge_plat_data())
    assert set(merged) == {"Null", "Null (Coin)", "Null (Deathless)"}
    assert merged["Null (Coin)"].id == merged["Null (Deathless)"].id == "12345"


def test_publisher_rejects_invalid_encoding_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / ".staging"
    stage.mkdir()
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paths, "STAGING_DIR", stage)
    (tmp_path / "nlw_levels.json").write_text('{"levels":[{"id":1}]}')
    (stage / "nlw_levels.json").write_bytes(b"\xff\xfe")
    (stage / "ids_levels.json").write_text('{"levels":[{"id":2}]}')
    assert paths.publish() == ["ids_levels.json"]
    assert json.loads((tmp_path / "nlw_levels.json").read_text())["levels"] == [{"id": 1}]
