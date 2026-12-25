"""Synthetic saves only."""

import base64
import gzip
import json
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from xiaozu_bot.plugins import gdaccount as ga
from xiaozu_bot.plugins.gdaccount import network, save, state
from xiaozu_bot.plugins.gdlevelsearch.commands import random as rnd
from xiaozu_bot.utils import qq_ingress as ingress


def packed():
    def row(level, attempts, progress, extra=""):
        return (
            f"<k>{level}</k><d><k>k1</k><i>{level}</i><k>k18</k><i>{attempts}</i>"
            f"<k>k19</k><i>{progress}</i>{extra}</d>"
        )

    data = (
        "<plist><dict><k>GJA_001</k><s>Demo</s><k>GJA_003</k><i>123</i>"
        "<k>GJA_005</k><s>ignored_test_value</s>"
        "<k>GS_value</k><d><k>5</k><s>3</s><k>6</k><s>123</s><k>28</k><s>0</s>"
        "<k>8</k><s>0</s><k>12</k><s>0</s><k>13</k><s>0</s></d>"
        "<k>GS_completed</k><d><k>d_100007</k><s>1</s><k>n_14</k><s>1</s></d>"
        "<k>GLM_01</k><d>"
        + row(14, 1, 95)
        + row(1, 2, 17)
        + row(5001, 20, 100)
        + "</d>"
        "<k>GLM_03</k><d>"
        + row(0, 99, 100)
        + row(14, 4, 23)
        + row(2, 0, 100)
        + row(10565740, 456, 36, "<k>k20</k><i>100</i><k>k88</k><s>5,7,3,21</s>")
        + row(59075347, 23, 36)
        + row(95228237, 7, 99)
        + row(97713011, 4, 100)
        + row(26681070, 43, 0, "<k>k20</k><i>100</i>")
        + "</d>"
        "<k>GLM_10</k><d>" + row(59075347, 11, 82, "<k>k74</k><i>100007</i>") + "</d>"
        "<k>GLM_16</k><d>" + row(59075347, 12, 42) + "</d></dict></plist>"
    )
    raw = base64.urlsafe_b64encode(gzip.compress(data.encode()))
    return raw.translate(save.XOR)


def test_sources(tmp_path):
    p = save.parse(packed())
    assert "ignored_test_value" not in str(p)
    assert p["stats"]["demons"] == 3
    levels = p["levels"]
    assert not {"official:5001", "online:0", "online:2"} & levels.keys()
    assert levels["official:1"]["normal_percent"] == 17
    item = levels["online:59075347"]
    assert item["completed_sources"] == ["weekly"]
    assert item["normal_percent"] == 36
    assert {r["attempts"] for r in item["sources"].values()} == {23, 11, 12}
    assert levels["online:10565740"]["sources"]["normal"]["progress_deltas"] == [
        5,
        7,
        3,
        21,
    ]
    db = state.AccountStore(tmp_path)
    assert db.replace("a", p)
    assert db.status("a", 1) == 100 and db.status("a", 14) == 23
    assert db.status("a", 26681070) == 0
    assert db.exclusions("a") == {1, 59075347, 97713011}
    assert db.exclusions("b") is None
    assert db.status("b", 1) is None
    assert not (tmp_path / "credentials.json").exists()
    old = deepcopy(p)
    old["levels"].clear()
    assert not db.replace("a", old)
    assert db.status("a", 1) == 100
    assert db.replace("a", old, confirmed=True)
    assert db.exclusions("a") == frozenset()


def test_invalid_utf8_bytes_are_tolerated():
    data = (
        b'<?xml version="1.0"?><plist><dict><k>GJA_001</k><s>Demo</s>'
        b"<k>GJA_003</k><i>123</i><k>GS_value</k><d><k>6</k><s>1</s></d>"
        b"<k>GLM_03</k><d><k>11</k><d><k>k1</k><i>11</i><k>k18</k><i>2</i>"
        b"<k>k19</k><i>50</i></d></d><k>MDLM_001</k><d><k>1</k><d>"
        b"<k>2</k><s>\xab (Rainbow Express)</s></d></d></dict></plist>"
    )
    raw = base64.urlsafe_b64encode(gzip.compress(data)).translate(save.XOR)
    profile = save.parse(raw)
    assert profile["account"]["username"] == "Demo"
    assert profile["stats"]["stars"] == 1
    assert profile["levels"]["online:11"]["normal_percent"] == 50


def test_guardrails(monkeypatch):
    with pytest.raises(ValueError):
        save.parse(b"")
    with pytest.raises(ValueError):
        network.download("https://grouptalk.c2c.qq.com@invalid.example/")
    monkeypatch.setattr(save, "MAX_XML", 30)
    with pytest.raises(ValueError):
        save.parse(packed())


def test_random(monkeypatch):
    query = rnd.parse_args("-u 15 20 7 -d extreme")
    assert query.uncompleted and not rnd.parse_args("15").uncompleted
    calls = []
    rows = [{"id": 0}, {"id": 1}, {"id": 1}]

    def online(**kwargs):
        calls.append(kwargs)
        return {"data": rows}

    monkeypatch.setattr(rnd.Gddl, "_searchlevels_online", online)
    pool = [
        {"id": i, "difficulty": "Extreme", "rating": 17, "enjoyment": 8}
        for i in (1, 2, 3)
    ]
    monkeypatch.setattr(rnd.gddl_store, "_snapshot", lambda: pool)
    assert rnd.choose_uncompleted(query, {1, 2}) == (3, None)
    assert len(calls) == 1 and calls[0]["limit"] > 1 and "excluded" not in calls[0]
    rows.append({"id": 4})
    assert rnd.choose_uncompleted(query, {1, 2}) == (4, None)
    rows.clear()
    assert rnd.choose_uncompleted(query, {1, 2, 3})[0] is None
    pool.clear()
    assert rnd.choose_uncompleted(query, set())[1]


@pytest.fixture(autouse=True)
def replies(monkeypatch):
    from unittest.mock import AsyncMock

    for matcher in (ga.gdimport, ga.gdaccinfo, ga.gdlogout, ga.account_reply):
        monkeypatch.setattr(matcher, "finish", AsyncMock())


def event(text="同意", attachment=None):
    data = {
        "content": text,
        "author": {"id": "fake", "user_openid": "test"},
        "id": uuid.uuid4().hex,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if attachment:
        data["attachments"] = [
            {"filename": "CCGameManager.dat", "url": attachment, "content_type": "file"}
        ]
    from nonebot.adapters.qq import Bot as QQBot

    bot = QQBot(
        object.__new__(ingress.SanitizingQQAdapter),
        "bot",
        SimpleNamespace(use_websocket=True),
    )
    payload = ingress.SanitizingQQAdapter.data_to_payload(
        bot, json.dumps({"op": 0, "s": 1, "t": "C2C_MESSAGE_CREATE", "d": data})
    )
    ev = ingress.SanitizingQQAdapter.payload_to_event(payload)
    assert "test-sensitive" not in repr(payload) + repr(
        ev
    ) + ev.get_event_description() + str(ev.get_message())
    return bot, ev


@pytest.mark.asyncio
async def test_import_and_private_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))
    monkeypatch.setattr(network, "download", lambda _: save.parse(packed()))
    bot, ev = event("*gdimport")
    await ga.handle_gdimport(bot, ev)
    await ga.handle_account_reply(bot, event("同意")[1])
    bot, file = event("", "https://grouptalk.c2c.qq.com/test-sensitive")
    await ga.handle_account_reply(bot, file)
    assert ga.status(bot, ev, 59075347) == 100
    await ga.handle_gdlogout(bot, ev)
    await ga.handle_account_reply(bot, event("确认删除")[1])
    assert ga.status(bot, ev, 59075347) is None
    assert not ingress.pending and not ga.sessions


@pytest.mark.parametrize(
    ("stars", "moons", "outcome"),
    [(123, 0, "一致"), (124, 0, "落后"), (121, 0, "领先"), (121, 1, "混合")],
)
def test_compare(stars, moons, outcome, monkeypatch):
    monkeypatch.setattr(
        network,
        "request",
        lambda *_: f"16:123:3:{stars}:52:{moons}:4:3:13:0:17:0:46:0".encode(),
    )
    assert outcome in network.compare(save.parse(packed()))


@pytest.mark.asyncio
async def test_import_failure_logs_safe_metadata(tmp_path, monkeypatch):
    from nonebot import logger

    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))
    monkeypatch.setattr(network, "request", lambda *args, **kwargs: b"x" * 7)

    def fail(raw):
        raise ValueError("Missing save data")

    monkeypatch.setattr(network, "parse", fail)
    messages = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        bot, ev = event("*gdimport")
        await ga.handle_gdimport(bot, ev)
        await ga.handle_account_reply(bot, event("同意")[1])
        _, file = event("", "https://grouptalk.c2c.qq.com/test-sensitive")
        await ga.handle_account_reply(bot, file)
    finally:
        logger.remove(sink_id)
    line = next(line for line in messages if "[gdaccount]" in line)
    assert "stage=downloading" in line
    assert "phase=parse" in line
    assert "error=ValueError" in line
    assert "reason=Missing save data" in line
    assert "encoded_bytes=7" in line
    assert "cached=" not in line
    assert "test-sensitive" not in line


@pytest.mark.asyncio
async def test_import_missing_upload_logs_reason(tmp_path, monkeypatch):
    from nonebot import logger

    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))
    messages = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        bot, ev = event("*gdimport")
        await ga.handle_gdimport(bot, ev)
        await ga.handle_account_reply(bot, event("同意")[1])
        await ga.handle_account_reply(bot, event(ingress.FILE_MARKER)[1])
    finally:
        logger.remove(sink_id)
    line = next(line for line in messages if "[gdaccount]" in line)
    assert "import rejected reason=missing_upload" in line


def test_parse_error_logs_position():
    from xml.etree.ElementTree import ParseError

    from defusedxml import ElementTree as DefusedET
    from nonebot import logger

    session = SimpleNamespace(stage="downloading", profile=None)
    exc = None
    try:
        DefusedET.fromstring("<x>\x01</x>")
    except ParseError as error:
        exc = error
    assert exc is not None
    exc._gdaccount_phase = "parse"
    exc._gdaccount_encoded_bytes = 9
    exc._gdaccount_parse_line, exc._gdaccount_parse_col = exc.position
    messages = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        ga._log_import_failure(session, exc)
    finally:
        logger.remove(sink_id)
    line = next(line for line in messages if "[gdaccount]" in line)
    assert "phase=parse" in line
    assert "error=ParseError" in line
    assert "parse_line=1" in line
    assert "parse_col=3" in line
    assert "encoded_bytes=9" in line


def test_failed_write_and_corrupt_save(monkeypatch, tmp_path):
    from xiaozu_bot.utils import plugin_state

    db = state.AccountStore(tmp_path)
    profile = save.parse(packed())
    db.replace("a", profile)

    def fail(*args):
        raise OSError

    monkeypatch.setattr(plugin_state, "write_json_atomic", fail)
    with pytest.raises(OSError):
        db.delete("a")
    assert db.profiles.lookup("a") == profile
    assert state.AccountStore(tmp_path).profiles.lookup("a") == profile
    xml = b'<!DOCTYPE root [<!ENTITY x "hi">]><plist><dict/></plist>'
    with pytest.raises(ValueError):
        save.parse(base64.urlsafe_b64encode(gzip.compress(xml)).translate(save.XOR))


@pytest.mark.asyncio
async def test_parallel_cards_and_derived(monkeypatch):
    import asyncio

    from nonebot.exception import FinishedException

    from xiaozu_bot.plugins.gdlevelsearch.commands import search
    from xiaozu_bot.plugins.gdlevelsearch.render import draw
    from xiaozu_bot.plugins.gdlevelsearch.services.search import (
        SearchResult,
        SearchResults,
    )

    fetched = draw.FetchedData(level_id=12345)

    async def fetch(*args):
        return fetched

    monkeypatch.setattr(draw, "_fetch_all_data", fetch)

    async def card(mark):
        return (await draw.create_image_from_gdlevel(12345, personal=mark)).tobytes()

    standard = draw.create_level_image(draw._build_render_data(fetched)).tobytes()
    a, b, c = await asyncio.gather(card(36), card(100), card(None))
    assert len({a, b, c}) == 3 and c == standard
    marks = []

    async def display(*args, **kwargs):
        marks.append(kwargs.get("personal"))

    monkeypatch.setattr(search, "send_result", display)
    monkeypatch.setattr(search, "account_read", lambda *_: 100)

    for name in ("Tower of Infinity", "Tower of Infinity (Deathless)"):
        hits = SearchResults([SearchResult(12345, name)])
        with pytest.raises(FinishedException):
            await search._show_name_results(None, None, "test", 1, name, hits)
    assert marks == [100, 100]
    base = draw._build_render_data(fetched)
    fetched.plat_info = SimpleNamespace(derived_from="base")
    monkeypatch.setattr(draw, "_build_render_data", lambda _: deepcopy(base))
    assert await card(100) == b
    assert await card(36) == standard


@pytest.mark.asyncio
async def test_old_upload_replaced_during_parse(monkeypatch, tmp_path):
    import asyncio
    import threading

    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))
    bot, ev = event("*gdimport")
    await ga.handle_gdimport(bot, ev)
    await ga.handle_account_reply(bot, event("同意")[1])
    started = threading.Event()
    release = threading.Event()

    def parse(_):
        started.set()
        assert release.wait(5)
        return save.parse(packed())

    monkeypatch.setattr(network, "download", parse)
    _, file = event("", "https://grouptalk.c2c.qq.com/test-sensitive")
    task = asyncio.create_task(ga.handle_account_reply(bot, file))
    assert await asyncio.to_thread(started.wait, 5)
    await ga.handle_gdimport(bot, ev)
    release.set()
    assert await task is None
    assert ga.exclusions(bot, ev) is None
    session = ga.sessions[("bot", "test")]
    assert session.stage == "consent"
    ga.close(session)


def test_unavailable_plugin(monkeypatch):
    import nonebot

    from xiaozu_bot.plugins.gdlevelsearch.services.search import account_read

    monkeypatch.setattr(nonebot, "get_plugin", lambda _: None)
    assert account_read("status", None, None, 123) is None
    assert account_read("exclusions", None, None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("matcher", "handler"),
    [
        (ga.gdimport, ga.handle_gdimport),
        (ga.gdaccinfo, ga.handle_gdaccinfo),
        (ga.gdlogout, ga.handle_gdlogout),
    ],
)
async def test_group_account_command_only_sends_hint(monkeypatch, matcher, handler):
    monkeypatch.setattr(ga, "is_group_event", lambda _: True)
    await handler(None, None)
    matcher.finish.assert_awaited_once_with(ga.PRIVATE_ONLY)


@pytest.mark.asyncio
async def test_command_routing_and_session_replies(monkeypatch, tmp_path):
    from nonebot.rule import TrieRule

    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))

    async def matches(text):
        bot, ev = event(text)
        data = {}
        TrieRule.get_value(bot, ev, data)
        return [
            m
            for m in (ga.gdimport, ga.gdaccinfo, ga.gdlogout, ga.account_reply)
            if await m.check_rule(bot, ev, data)
        ]

    assert await matches("*gdimport") == [ga.gdimport]
    assert await matches("*gdimportextra") == []
    assert await matches("同意") == []
    bot, ev = event("*gdimport")
    await ga.handle_gdimport(bot, ev)
    assert await matches("同意") == [ga.account_reply]
    assert await matches("*gdsearch 123") == []
    assert await matches("普通消息") == []
    assert await matches("*gdlogout") == [ga.gdlogout]
    assert await matches("*gdaccinfo") == [ga.gdaccinfo]
    await ga.handle_gdaccinfo(bot, event("*gdaccinfo")[1])
    ga.gdaccinfo.finish.assert_awaited_once()
    assert not ga.sessions


@pytest.mark.asyncio
async def test_import_consent_and_replay(monkeypatch, tmp_path):
    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))
    bot, ev = event("*gdimport")
    await ga.handle_gdimport(bot, ev)
    _, early = event("", "https://grouptalk.c2c.qq.com/test-sensitive")
    assert not ingress.pending
    await ga.handle_account_reply(bot, event("同意")[1])
    await ga.handle_account_reply(bot, early)
    assert not ga.exclusions(bot, ev)
    _, file = event("", "https://grouptalk.c2c.qq.com/test-sensitive")
    assert ingress.pending
    await ga.handle_account_reply(bot, event("取消")[1])
    assert not ingress.pending and not ga.sessions
    await ga.handle_gdimport(bot, ev)
    await ga.handle_account_reply(bot, event("同意")[1])
    await ga.handle_account_reply(bot, file)
    assert ga.exclusions(bot, ev) is None
    await ga.handle_account_reply(bot, event("取消")[1])


@pytest.mark.asyncio
async def test_stale_attachment_allows_fresh_upload(monkeypatch, tmp_path):
    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))
    monkeypatch.setattr(network, "download", lambda _: save.parse(packed()))
    bot, ev = event("*gdimport")
    await ga.handle_gdimport(bot, ev)
    await ga.handle_account_reply(bot, event("同意")[1])
    _, old = event("", "https://grouptalk.c2c.qq.com/test-sensitive")
    old.timestamp = "2000-01-01T00:00:00+00:00"
    await ga.handle_account_reply(bot, old)
    assert ga.exclusions(bot, ev) is None
    _, fresh = event("", "https://grouptalk.c2c.qq.com/test-sensitive")
    await ga.handle_account_reply(bot, fresh)
    assert ga.status(bot, ev, 59075347) == 100
    assert not ingress.pending and not ga.sessions


def test_large_save_keeps_unrated_and_late_completion():
    # The old parser rejected even shallow XML with over three million '<' bytes.
    filler = b"<k>7</k><d><k>k1</k><i>7</i><k>k18</k><i>0</i></d>" * 250001
    xml = (
        b"<plist><dict><k>GS_value</k><d><k>5</k><s>1</s></d>"
        b"<k>GLM_03</k><d><k>11</k><d><k>k18</k><i>1</i><k>k26</k><i>0</i></d>"
        + filler
        + b"<k>12</k><d><k>k18</k><i>1001</i><k>k19</k><i>10</i></d></d>"
        b"<k>GS_completed</k><d><k>c_11</k><s>1</s></d></dict></plist>"
    )
    assert xml.count(b"<") > 3_000_000
    raw = base64.urlsafe_b64encode(gzip.compress(xml, compresslevel=1)).translate(
        save.XOR
    )
    levels = save.parse(raw)["levels"]
    assert set(levels) == {"online:11", "online:12"}
    assert levels["online:11"]["completed"]
    assert levels["online:12"]["normal_percent"] == 10


def test_deep_xml_rejected():
    xml = (
        b"<plist><dict><k>other</k>" + b"<d>" * 130 + b"</d>" * 130 + b"</dict></plist>"
    )
    with pytest.raises(ValueError):
        save.parse(base64.urlsafe_b64encode(gzip.compress(xml)).translate(save.XOR))
