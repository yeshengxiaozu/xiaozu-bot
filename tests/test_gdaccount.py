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
from xiaozu_bot.plugins.gdaccount.services import network, remote, save
from xiaozu_bot.plugins.gdaccount.storage import state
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


def test_import_fast_and_streaming_agree(monkeypatch):
    raw = packed()
    xml = gzip.decompress(base64.urlsafe_b64decode(raw.translate(save.XOR)))
    xml = xml.replace(b"<k>GLM_03</k><d>", (
        b"<k>GLM_03</k><d><k>999</k><d><k>k1</k><i>999</i>"
        b"<k>k2</k><s>A &amp; B</s><k>k18</k><i>5000000000</i>"
        b"<k>k19</k><i>100</i></d>"
    ))
    raw = base64.urlsafe_b64encode(gzip.compress(xml)).rstrip(b"=").translate(save.XOR)
    assert save._decompress_bounded(raw) == xml
    assert save._try_fast_parse_xml(xml) is not None
    fast = save.parse(raw)
    monkeypatch.setattr(save, "_FAST_MAX_RAW", 0)
    slow = save.parse(raw)
    for result in (fast, slow):
        del result["snapshot"]["imported_at"]
    assert fast == slow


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


def test_parse_preserves_stars_and_length_metadata(tmp_path):
    def row(level, attempts, progress, extra=""):
        return (
            f"<k>{level}</k><d><k>k1</k><i>{level}</i><k>k18</k><i>{attempts}</i>"
            f"<k>k19</k><i>{progress}</i>{extra}</d>"
        )

    xml = (
        "<plist><dict><k>GJA_001</k><s>MetaUser</s><k>GJA_003</k><i>456</i>"
        "<k>GS_value</k><d><k>unique_14_3</k><s>1</s><k>unique_14_1</k><s>1</s><k>5</k><s>2</s><k>6</k><s>50</s><k>28</k><s>20</s>"
        "<k>8</k><s>0</s><k>12</k><s>0</s><k>13</k><s>0</s></d>"
        "<k>GS_completed</k><d></d>"
        "<k>GS_3</k><d><k>1001_1</k><s>1</s><k>1001_2</k><s>1</s><k>1005_1_100001</k><s>1</s></d>"
        "<k>GS_4</k><d><k>1001_2</k><s>1</s><k>1001_3</k><s>1</s><k>1006_1_g</k><s>1</s></d>"
        "<k>GS_8</k><d><k>unique_14_1</k><s>1</s></d>"
        "<k>GLM_01</k><d>"
        + row(14, 10, 100, "<k>k26</k><i>14</i>")
        + "</d>"
        "<k>GLM_03</k><d>"
        + row(1001, 5, 100, "<k>k2</k><s> Blue &amp; Sky </s><k>k26</k><i>0</i><k>k23</k><i>0</i>")
        + row(1002, 8, 100, "<k>k26</k><i>10</i><k>k23</k><i>5</i>")
        + row(1003, 3, 100, "<k>k26</k><i>256</i><k>k23</k><i>6</i>")
        + row(1004, 4, 100, "<k>k26</k><i>-1</i><k>k23</k><s>bad</s>")
        + row(1005, 6, 50)
        + row(1010, 0, 0, "<k>k2</k><s>Cached Sky</s>")
        + row(1006, 7, 100, "<k>k26</k><i>10</i><k>k23</k><i>3</i>")
        + "</d>"
        "<k>GLM_10</k><d>"
        + row(1010, 1, 100, "<k>k74</k><i>100002</i>")
        + row(1005, 2, 100, "<k>k2</k><s>Weekly Star</s><k>k74</k><i>100001</i><k>k26</k><i>10</i><k>k23</k><i>4</i>")
        + "</d>"
        "<k>GLM_16</k><d>"
        + row(1006, 2, 100, "<k>k26</k><i>9</i><k>k23</k><i>5</i>")
        + "</d></dict></plist>"
    )
    raw = base64.urlsafe_b64encode(gzip.compress(xml.encode())).translate(save.XOR)
    parsed = save.parse(raw)
    levels = parsed["levels"]

    assert levels["online:1001"]["levelName"] == "Blue & Sky"
    assert levels["online:1005"]["levelName"] == "Weekly Star"

    # Official level keeps its stars (>10), secret coins (GS_value and GS_8), and missing length as None.
    assert levels["official:14"]["stars"] == 14
    assert levels["official:14"]["length"] is None
    assert levels["official:14"]["coins"] == 2
    assert levels["official:14"]["verified_coins"] == 2
    assert levels["official:14"]["sources"]["normal"]["stars"] == 14
    assert levels["official:14"]["sources"]["normal"]["length"] is None
    assert levels["official:14"]["sources"]["normal"]["coins"] == 2

    # Explicit zeroes (unrated / Tiny) are preserved as 0; overlapping GS_3/GS_4 coin slots deduplicate.
    assert levels["online:1001"]["stars"] == 0
    assert levels["online:1001"]["length"] == 0
    assert levels["online:1001"]["coins"] == 3
    assert levels["online:1001"]["verified_coins"] == 2
    assert levels["online:1001"]["sources"]["normal"]["stars"] == 0
    assert levels["online:1001"]["sources"]["normal"]["length"] == 0
    assert levels["online:1001"]["sources"]["normal"]["coins"] == 3
    assert levels["online:1001"]["sources"]["normal"]["verified_coins"] == 2

    # Platformer Demon stores stars=10 and length=5, with 0 coins when absent.
    assert levels["online:1002"]["stars"] == 10
    assert levels["online:1002"]["length"] == 5
    assert levels["online:1002"]["coins"] == 0
    assert levels["online:1002"]["verified_coins"] == 0

    # Out-of-range or malformed values normalize to None.
    assert levels["online:1003"]["stars"] is None
    assert levels["online:1003"]["length"] is None
    assert levels["online:1004"]["stars"] is None
    assert levels["online:1004"]["length"] is None

    # Missing normal metadata falls back to other sources at level summary,
    # while keeping normal source values as None; timely/gauntlet coins map to their sources.
    assert levels["online:1005"]["sources"]["normal"]["stars"] is None
    assert levels["online:1005"]["sources"]["normal"]["length"] is None
    assert levels["online:1005"]["sources"]["normal"]["coins"] == 0
    assert levels["online:1005"]["sources"]["weekly:100001"]["stars"] == 10
    assert levels["online:1005"]["sources"]["weekly:100001"]["length"] == 4
    assert levels["online:1005"]["sources"]["weekly:100001"]["coins"] == 1
    assert levels["online:1005"]["coins"] == 1
    assert levels["online:1005"]["verified_coins"] == 0
    assert levels["online:1005"]["stars"] == 10
    assert levels["online:1005"]["length"] == 4
    assert levels["online:1006"]["sources"]["gauntlet"]["verified_coins"] == 1
    assert levels["online:1006"]["verified_coins"] == 1

    # Conflicting sources keep per-source metadata intact; summary prefers normal.
    assert levels["online:1006"]["stars"] == 10
    assert levels["online:1006"]["length"] == 3
    assert levels["online:1006"]["sources"]["normal"]["stars"] == 10
    assert levels["online:1006"]["sources"]["gauntlet"]["stars"] == 9
    assert levels["online:1006"]["sources"]["gauntlet"]["length"] == 5

    # Upgrading an older stored profile (missing stars/length) does not trigger confirmation.
    legacy = deepcopy(parsed)
    for rec in legacy["levels"].values():
        rec.pop("stars", None)
        rec.pop("length", None)
        for src in rec["sources"].values():
            src.pop("stars", None)
            src.pop("length", None)
    db = state.AccountStore(tmp_path)
    assert db.replace("u", legacy)
    assert db.replace("u", parsed)
    assert levels["online:1010"]["levelName"] == "Cached Sky"
    assert set(levels["online:1010"]["sources"]) == {"weekly:100002"}
    blank = deepcopy(parsed)
    blank["levels"]["online:1001"]["levelName"] = None
    blank["levels"]["online:1001"]["sources"]["normal"]["levelName"] = None
    assert db.replace("u", deepcopy(blank))
    assert state.AccountStore(tmp_path).profiles.lookup("u")["levels"]["online:1001"]["levelName"] == "Blue & Sky"
    blank["account"]["account_id"] = 987
    assert db.replace("u", blank, confirmed=True)
    assert not db.profiles.lookup("u")["levels"]["online:1001"]["levelName"]


@pytest.mark.parametrize("bad", [b"\xab", b"\x00", b"\x1a", b"\xbf", "\u2e2e".encode(), "\u00bf".encode()])
def test_invalid_utf8_bytes_are_tolerated(bad):
    data = (
        b'<?xml version="1.0"?><plist><dict><k>GJA_001</k><s>Demo</s>'
        b"<k>GJA_003</k><i>123</i><k>GS_value</k><d><k>6</k><s>1</s></d>"
        b"<k>GLM_03</k><d><k>11</k><d><k>k1</k><i>11</i><k>k18</k><i>2</i>"
        b"<k>k19</k><i>50</i></d></d><k>MDLM_001</k><d><k>1</k><d>"
        b"<k>2</k><s>" + bad + b" (Rainbow Express)</s></d></d></dict></plist>"
    )
    raw = base64.urlsafe_b64encode(gzip.compress(data)).translate(save.XOR)
    profile = save.parse(raw)
    assert profile["account"]["username"] == "Demo"
    assert profile["stats"]["stars"] == 1
    assert profile["levels"]["online:11"]["normal_percent"] == 50
    assert profile["account"]["account_id"] == 123
    if bad == b"\x00":
        damaged = data.replace(b"<i>123</i>", b"<i>12\x003</i>")
        with pytest.raises(ValueError, match="account ID"):
            save.parse(base64.urlsafe_b64encode(gzip.compress(damaged)).translate(save.XOR))


def test_guardrails(monkeypatch):
    with pytest.raises(ValueError):
        save.parse(b"")
    with pytest.raises(ValueError):
        network.download("https://grouptalk.c2c.qq.com@invalid.example/")
    monkeypatch.setattr(save, "MAX_XML", 30)
    with pytest.raises(ValueError):
        save.parse(packed())


def test_illegal_xml_control_chars_tolerated():
    import io

    data = (
        b"<plist><dict><k>GJA_001</k><s>Demo</s>"
        b"<k>GJA_003</k><i>123</i><k>GS_value</k><d><k>6</k><s>1</s></d>"
        b"<k>GLM_03</k><d><k>11</k><d><k>k1</k><i>11</i><k>k18</k><i>2</i>"
        b"<k>k19</k><i>50</i><k>k2</k><s>Bad\x0bName&#26;&#x1a;&#0;&#38;\x0c\x1b\xef\xbf\xbe</s>"
        b"</d></d></dict></plist>"
    )
    raw = base64.urlsafe_b64encode(gzip.compress(data)).translate(save.XOR)
    profile = save.parse(raw)
    assert profile["account"]["username"] == "Demo"
    assert profile["levels"]["online:11"]["normal_percent"] == 50

    # Verify numeric reference split across read() boundaries never causes EOF or ParseError.
    bounded = save._BoundedXML(io.BytesIO(b"<a>&#26;&amp;&#38;</a>"))
    pieces = []
    while part := bounded.read(3):
        pieces.append(part)
    assert b"".join(pieces).decode("utf-8") == "<a>\ufffd&amp;&#38;</a>"


def test_parse_error_summary_masks_content_and_redacts_gja(monkeypatch, tmp_path):
    cache_dir = tmp_path / "failed_imports"
    monkeypatch.setattr(network, "FAILED_IMPORTS_DIR", cache_dir)
    bad = (
        b'<?xml version="1.0"?>\n'
        b"<plist><dict><k>k2</k><s>SecretTitle & Boom</s></dict></plist>"
    )
    raw = base64.urlsafe_b64encode(gzip.compress(bad)).translate(save.XOR)
    col = bad.splitlines()[1].index(b"&")
    summary = save.parse_error_summary(raw, 2, col)
    assert summary is not None
    assert "SecretTitle" not in summary
    assert "Boom" not in summary
    assert "[&]" in summary
    assert summary.startswith("key=k2 window=")

    gja_bad = (
        b'<?xml version="1.0"?>\n'
        b"<plist><dict><k>GJA_002</k><s>Pass&Word123</s></dict></plist>"
    )
    gja_raw = base64.urlsafe_b64encode(gzip.compress(gja_bad)).translate(save.XOR)
    gja_col = gja_bad.splitlines()[1].index(b"&")
    assert (
        save.parse_error_summary(gja_raw, 2, gja_col)
        == "key=GJA_002 window=redacted"
    )

    monkeypatch.setattr(network, "request", lambda *a, **kw: raw)
    with pytest.raises(Exception) as exc_info:
        network.download("https://grouptalk.c2c.qq.com/file")
    exc = exc_info.value
    assert isinstance(exc._gdaccount_parse_code, int)
    assert "SecretTitle" not in exc._gdaccount_parse_shape
    assert "&[_]" in exc._gdaccount_parse_shape
    cached = cache_dir / exc._gdaccount_failed_file
    assert cached.read_bytes() == raw
    assert "SecretTitle" not in cached.name


def test_failed_import_cache_prunes_old_and_excess(monkeypatch, tmp_path):
    import os
    import time

    cache_dir = tmp_path / "failed_imports"
    cache_dir.mkdir()
    monkeypatch.setattr(network, "FAILED_IMPORTS_DIR", cache_dir)
    monkeypatch.setattr(network, "FAILED_IMPORTS_MAX", 2)
    monkeypatch.setattr(network, "FAILED_IMPORTS_TTL_SECONDS", 60)

    expired = cache_dir / "expired.dat"
    expired.write_bytes(b"old")
    stale_time = time.time() - 120
    os.utime(expired, (stale_time, stale_time))

    names = []
    for idx in range(3):
        name = network._cache_failed_import(f"payload-{idx}".encode())
        assert name is not None
        names.append(name)
        stamp = time.time() - (3 - idx)
        os.utime(cache_dir / name, (stamp, stamp))
    # Re-prune after explicit mtimes so ordering is deterministic on fast disks.
    network._prune_failed_imports(cache_dir, time.time())
    remaining = sorted(p.name for p in cache_dir.glob("*.dat"))
    assert not expired.exists()
    assert remaining == sorted(names[-2:])


def test_streaming_save_skips_platsave_blobs_and_forbids_entities(monkeypatch):
    import tracemalloc

    from defusedxml.common import EntitiesForbidden

    # Large k4 / k128 / k131 blobs (>2 MiB XML) should stream through without
    # retaining the blobs in Python allocations.
    blob = b"A" * (1 << 20)
    data = (
        b'<?xml version="1.0"?>'
        b"<!DOCTYPE plist PUBLIC '-//Apple//DTD PLIST 1.0//EN' 'http://example.com/p.dtd'>"
        b"<plist><dict><k>GJA_001</k><s>Demo</s>"
        b"<k>GJA_003</k><i>123</i><k>GS_value</k><d><k>6</k><s>5</s></d>"
        b"<k>GLM_03</k><d><k>11</k><d>"
        b"<k>k1</k><i>11</i><k>k18</k><i>4</i><k>k19</k><i>100</i>"
        b"<k>k4</k><s>" + blob + b"</s>"
        b"<k>k128</k><s>" + blob + b"</s>"
        b"<k>k131</k><s>" + blob + b"</s>"
        b"</d></d></dict></plist>"
    )
    encoded = (
        base64.urlsafe_b64encode(gzip.compress(data)) + b"\r\n"
    ).translate(save.XOR) + b"\0\0"
    raw = bytearray(encoded)

    tracemalloc.start()
    try:
        profile = save.parse(raw)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert profile["account"]["username"] == "Demo"
    assert profile["levels"]["online:11"]["completed"] is True
    # Peak traced Python heap stays well under the 3 MiB uncompressed blobs.
    assert peak < 1_500_000

    # download() releases the bytearray buffer immediately after parsing.
    buf = bytearray(encoded)
    monkeypatch.setattr(network, "request", lambda *a, **kw: buf)
    downloaded = network.download("https://grouptalk.c2c.qq.com/file")
    assert downloaded["levels"]["online:11"]["completed"] is True
    assert len(buf) == 0

    # Entity declarations remain forbidden (matches defusedxml).
    xxe = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE plist [<!ENTITY x "boom">]>'
        b"<plist><dict><k>GJA_001</k><s>&x;</s></dict></plist>"
    )
    xxe_raw = base64.urlsafe_b64encode(gzip.compress(xxe)).translate(save.XOR)
    with pytest.raises(EntitiesForbidden):
        save.parse(xxe_raw)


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
def replies(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from xiaozu_bot.plugins.gdaccount.storage import config_store

    monkeypatch.setattr(
        config_store,
        "prefs_store",
        config_store.PreferenceStore(tmp_path / "profile_prefs.json"),
    )
    for matcher in (
        ga.gdimport,
        ga.gdaccinfo,
        ga.gdlogout,
        ga.gdpair,
        ga.gdprofiles,
        ga.gduse,
        ga.gdunlink,
        ga.gdconfig,
        ga.account_reply,
        ga.config_reply,
    ):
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

    # Production may choose a random background on each render.
    monkeypatch.setattr(draw, "pick_special_theme", lambda: None, raising=False)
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
        (ga.gdpair, ga.handle_gdpair),
        (ga.gdprofiles, ga.handle_gdprofiles),
        (ga.gduse, ga.handle_gduse),
        (ga.gdunlink, ga.handle_gdunlink),
        (ga.gdconfig, ga.handle_gdconfig),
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
            for m in (
                ga.gdimport,
                ga.gdaccinfo,
                ga.gdlogout,
                ga.gdpair,
                ga.gdprofiles,
                ga.gduse,
                ga.gdunlink,
                ga.gdconfig,
                ga.account_reply,
                ga.config_reply,
            )
            if await m.check_rule(bot, ev, data)
        ]

    for name in ("gdlink", "gdbind", "gdpair"):
        for suffix in ("", " 查看", " 确认", " 拒绝"):
            assert await matches(f"*{name}{suffix}") == [ga.gdpair]
        assert await matches(f"*{name}extra") == []
    assert await matches("*gdprofiles") == [ga.gdprofiles]
    assert await matches("*gdconfig") == [ga.gdconfig]
    assert await matches("*gdconfig mode both") == [ga.gdconfig]
    assert await matches("*gdconfigextra") == []
    assert await matches("*gduse") == [ga.gduse]
    assert await matches("*gdunlink") == [ga.gdunlink]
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


@pytest.fixture
def service(tmp_path, monkeypatch, stub_httpx):
    monkeypatch.setattr(state, "store", state.AccountStore(tmp_path))
    monkeypatch.setattr(ga, "store", state.store)
    monkeypatch.setattr(
        remote, "selected", remote.Selections(tmp_path / "selection.json")
    )
    from collections import OrderedDict

    monkeypatch.setattr(remote, "_sessions", OrderedDict())
    monkeypatch.setattr(remote, "_auto_select_retry_after", OrderedDict())
    monkeypatch.setattr(remote, "_unselected_reasons", OrderedDict())
    monkeypatch.setenv("GD_PROFILE_URL", "http://127.0.0.1:18766")
    monkeypatch.setenv("GD_BOT_TOKEN", "x" * 32)
    return stub_httpx


@pytest.mark.asyncio
async def test_private_pair_review(service, monkeypatch):
    from unittest.mock import AsyncMock

    from nonebot.adapters.qq import Message

    code = "K7ZM4RXAHP93V6QT"
    service.post("/v1/bot/start", json={"code": code, "pairing": "private-id"})
    service.post(
        "/v1/bot/pending",
        json={
            "state": "pending",
            "username": "Test",
            "platform": "windows",
            "accountId": 987654,
        },
    )
    service.post("/v1/bot/decide", json={"state": "approved"})
    import httpx

    old = {"id": "old", "revoked": 0}
    new = {"id": "new", "revoked": 0, "seq": 1, "diskKnown": True}
    devices = iter(([old], [old, dict(new, seq=0, diskKnown=False)], [new, old]))
    service.post(
        "/v1/bot/profiles",
        lambda _: httpx.Response(
            200, json=[{"id": "a" * 32, "active": "old", "devices": next(devices)}]
        ),
    )
    service.post("/v1/bot/activate", json={"ok": True})
    bot, ev = event("*gdpair")
    send = AsyncMock()
    monkeypatch.setattr(type(bot), "send_to_c2c", send)
    monkeypatch.setattr(ga.pairing, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(ga.pair_reply, "finish", AsyncMock())
    await ga.handle_gdpair(bot, ev, Message(""))
    assert "K7ZM-4RXA-HP93-V6QT" in send.await_args.kwargs["message"]
    key = ga.owner(bot, ev)
    assert key not in service.requests[0].content.decode()
    assert code not in repr(remote._sessions)
    remote.run(key, remote.pair, "确认")
    remote.run("QQ:other:test", remote.pair, "确认")
    assert len(service.requests) == 1
    _, confirm = event("确认")
    state = {}
    assert not await ga.is_pair_reply(bot, confirm, state)
    await ga.pairing.pending[key].task
    first, second = send.await_args_list
    assert first.kwargs["msg_id"] == second.kwargs["msg_id"] == ev.id
    assert first.kwargs["msg_seq"] + 1 == second.kwargs["msg_seq"]
    preview = second.kwargs["message"]
    assert "Test" in preview and "windows" in preview
    assert "987654" not in preview and "private-id" not in preview
    assert await ga.is_pair_reply(bot, confirm, state)
    await ga.handle_pair_reply(bot, confirm, state)
    assert send.await_count == 3
    assert send.await_args.kwargs["msg_id"] == confirm.id
    assert "已确认" in send.await_args.kwargs["message"]
    assert "*gdaccinfo" in send.await_args.kwargs["message"]
    assert "*gdprofiles" in send.await_args.kwargs["message"]
    ga.pair_reply.finish.assert_not_awaited()
    assert not await ga.is_pair_reply(bot, confirm, {})
    remote.run(key, remote.pair, "确认")
    assert json.loads(service.requests[-1].content)["approve"] is True
    assert remote.selected.lookup(key) is None
    await ga.pairing.switch_tasks[key]
    assert remote.selected.lookup(key) == "a" * 32
    assert json.loads(service.requests[-1].content)["device"] == "new"
    assert key not in ga.pairing.switch_tasks
    remote.run(key, remote.pair, "")
    remote.run(key, remote.pair, "查看")
    remote._sessions[key].expires = 0
    remote.run(key, remote.pair, "确认")
    assert len(service.requests) == 9


@pytest.mark.asyncio
async def test_pair_fallback_and_stale_reply(service, monkeypatch):
    from unittest.mock import AsyncMock

    service.post("/v1/bot/start", json={"code": "K7ZM4RXAHP93V6QT", "pairing": "p"})
    service.post(
        "/v1/bot/pending",
        json={"state": "pending", "username": "Test", "platform": "windows"},
    )
    service.post("/v1/bot/decide", json={"state": "rejected"})
    bot, ev = event("*gdpair")
    send = AsyncMock(side_effect=[None, TimeoutError(), None, None, None])
    monkeypatch.setattr(type(bot), "send_to_c2c", send)
    monkeypatch.setattr(ga.pairing, "POLL_SECONDS", 0.01)
    key = ga.owner(bot, ev)
    await ga.pairing.handle(key, bot, ev, "")
    old = ga.pairing.pending[key]
    await old.task
    assert not old.reviewed
    assert not remote._sessions[key].reviewed
    await ga.pairing.handle(key, bot, ev, "查看")
    assert old.reviewed
    await ga.pairing.handle(key, bot, ev, "")
    assert await ga.pairing.handle(key, bot, ev, "确认", old) is None
    newer = ga.pairing.pending[key]
    ga.pairing.close(key, old)
    await newer.task
    assert newer.reviewed
    assert not any(req.url.path.endswith("/decide") for req in service.requests)
    await ga.pairing.handle(key, bot, ev, "拒绝", newer)
    assert key not in ga.pairing.pending
    assert not json.loads(service.requests[-1].content)["approve"]


def test_guest_archive(service):
    key, pid = "QQ:bot:guest", "b" * 32
    service.post("/v1/bot/pending", json={
        "identity": "guest", "state": "pending", "platform": "android",
    })
    assert "独立游客档" in remote.preview(key, "pair")
    service.post("/v1/bot/profiles", json=[{
        "id": pid, "identity": "guest", "username": "游客 · android #1",
        "devices": [{"id": "old", "revoked": True, "diskKnown": True}],
        "active": "old", "displayDevice": None,
    }])
    service.post("/v1/bot/activate", json={"ok": True})
    assert "已解绑历史档" in remote.run(key, remote.profiles, "")
    assert "不能解绑" in remote.run(key, remote.unlink, "1")
    remote.run(key, remote.choose, "1")
    assert remote.selected.lookup(key) == pid


def test_merged_mode_and_pin(service):
    key = "QQ:bot:user"
    pid = "a" * 32
    remote.selected.put(key, pid)
    devices = [
        {"id": name, "platform": name, "seq": 1, "revoked": False}
        for name in ("windows", "android")
    ]
    row = {"id": pid, "username": "Demo", "devices": devices,
           "active": "windows", "displayDevice": None}
    service.post("/v1/bot/profiles", json=[row])
    service.post("/v1/bot/activate", json={"ok": True})
    listing = remote.run(key, remote.profiles, "")
    assert "1. Demo · 综合档案 ✓" in listing
    assert "不能解绑" in remote.run(key, remote.unlink, "1")
    remote.run(key, remote.choose, "3")
    assert json.loads(service.requests[-1].content)["device"] == "android"
    session = remote._sessions[key]
    session.switching = "pair"
    session.expires = remote.time.monotonic() + 30
    session.previous_devices = frozenset({"android"})
    assert remote.run(key, remote.select_claimed, "pair") is True
    assert service.requests[-1].url.path.endswith("/profiles")
    remote.run(key, remote.profiles, "")
    remote.run(key, remote.choose, "1")
    assert json.loads(service.requests[-1].content)["device"] == "merged"


def test_profiles_recycle_revoked_slots(service):
    key = "QQ:bot:user"

    def device(name, revoked):
        return {"id": name, "platform": "windows", "seq": 1, "revoked": revoked}

    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": "a" * 32,
                "username": "Old",
                "active": "old",
                "devices": [device("old", True)],
            },
            {
                "id": "b" * 32,
                "username": "New",
                "active": "retired",
                "devices": [
                    device("retired", True),
                    device("first", False),
                    device("gone", True),
                    device("second", False),
                ],
            },
        ],
    )
    service.post("/v1/bot/activate", json={"ok": True})
    service.post("/v1/bot/revoke", json={"ok": True})
    listing = remote.run(key, remote.profiles, "")
    assert "Old" not in listing
    lines = listing.splitlines()
    assert lines[0].startswith("0. 本地")
    for n in (1, 2):
        assert lines[n].startswith(f"{n}. New") and f"#{n}" in lines[n]
    assert any("同步序号" in line and "Status" in line for line in lines[3:])
    remote.selected.put(key, "a" * 32)
    retained = remote.run(key, remote.profiles, "").splitlines()
    assert retained[1:3] == lines[1:3]
    assert "已解绑设备的最后记录" in retained[3]
    remote.run(key, remote.choose, "1")
    assert json.loads(service.requests[-1].content)["device"] == "first"
    remote.run(key, remote.unlink, "2")
    remote.run(key, remote.unlink, "确认")
    assert json.loads(service.requests[-1].content)["device"] == "second"
    assert remote.run(key, remote.choose, "1") == remote.REFRESH


@pytest.mark.parametrize(
    "reason", ["manual", "ambiguous", "revoked", "expired", "replaced"]
)
def test_auto_select_does_not_override_choice(service, reason):
    key = "QQ:test:owner"
    remote.selected.put(key, "b" * 32)
    session = remote.Session(switching="p", expires=0 if reason == "expired" else 1e12)
    remote._sessions[key] = session
    devices = [{"id": "first", "revoked": reason == "revoked"}]
    if reason == "ambiguous":
        devices.append({"id": "second", "revoked": False})
    if reason == "manual":
        remote.run(key, remote.choose, "0")
    service.post("/v1/bot/profiles", json=[{"id": "a" * 32, "devices": devices}])
    assert (
        remote.run(key, remote.select_claimed, "other" if reason == "replaced" else "p")
        is False
    )
    assert remote.selected.lookup(key) == (None if reason == "manual" else "b" * 32)
    assert not any(req.url.path.endswith("/activate") for req in service.requests)


def test_first_snapshot_and_write_failure(service, monkeypatch):
    owner = "QQ:bot:write"
    profile = "a" * 32
    remote.selected.put(owner, "b" * 32)
    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": profile,
                "username": "Test",
                "active": "old",
                "devices": [
                    {
                        "id": "new",
                        "platform": "windows",
                        "seq": 0,
                        "diskKnown": False,
                        "revoked": False,
                    },
                    {
                        "id": "old",
                        "platform": "windows",
                        "seq": 1,
                        "diskKnown": True,
                        "revoked": False,
                    },
                ],
            }
        ],
    )
    service.post("/v1/bot/activate", json={"ok": True})
    remote.run(owner, remote.profiles, "")
    remote.run(owner, remote.choose, "1")
    assert len(service.requests) == 1

    def fail(*args):
        raise OSError("simulated write failure")

    monkeypatch.setattr(remote.selected, "put", fail)
    assert remote.run(owner, remote.choose, "2") == remote.UNAVAILABLE
    assert remote.selected.lookup(owner) == "b" * 32
    assert len(service.requests) == 1


def test_memory_only_device_selectable_and_auto_selected(service):
    owner = "QQ:bot:memonly"
    profile = "c" * 32
    device = {
        "id": "memdev",
        "platform": "windows",
        "seq": 1,
        "diskKnown": False,
        "revoked": False,
    }
    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": profile,
                "username": "MemUser",
                "active": "memdev",
                "displayDevice": None,
                "devices": [device],
            }
        ],
    )
    service.post("/v1/bot/activate", json={"ok": True})

    # Memory-only upload (seq > 0, diskKnown = False) must trigger auto-selection.
    session = remote.Session(
        switching="pair-mem",
        expires=remote.time.monotonic() + 60,
        previous_devices=frozenset(),
    )
    remote._sessions[owner] = session
    assert remote.run(owner, remote.select_claimed, "pair-mem") is True
    assert remote.selected.lookup(owner) == profile

    # Listing marks memory-only status without blocking *gduse selection.
    remote.run(owner, remote.choose, "0")
    listing = remote.run(owner, remote.profiles, "")
    assert "MemUser · 综合档案（仅内存同步）" in listing
    assert "MemUser · windows #1 · 同步序号 1（仅内存同步）" in listing
    assert "等待首次同步" not in listing
    assert "已选用同步档案" in remote.run(owner, remote.choose, "1")
    assert remote.selected.lookup(owner) == profile


@pytest.mark.asyncio
async def test_gdprofile_accepts_glued_mention_and_rejects_glued_text():
    from nonebot.adapters.qq import Message, MessageSegment
    from nonebot.rule import TrieRule

    async def matched(msg: Message) -> bool:
        bot, ev = event("")
        ev.content = ""
        ev.get_message = lambda: msg
        data: dict = {}
        TrieRule.get_value(bot, ev, data)
        return await ga.gdprofile.check_rule(bot, ev, data)

    assert await matched(Message([MessageSegment.text("*gdprofile")])) is True
    assert await matched(Message([MessageSegment.text("*gdprofile foo")])) is True
    assert (
        await matched(
            Message([
                MessageSegment.text("*gdprofile"),
                MessageSegment.mention_user("6AEB51A91795B14C952188F2B6599C93"),
                MessageSegment.text(" "),
            ])
        )
        is True
    )
    assert await matched(Message([MessageSegment.text("*gdprofileextra")])) is False
    assert await matched(Message([MessageSegment.text("*gdprofiles")])) is False


def test_activate_failed_keeps_old_selection(service):
    owner = "QQ:bot:failed"
    remote.selected.put(owner, "b" * 32)
    service.post("/v1/bot/activate", status_code=404)
    remote.run(owner, remote.activate, "a" * 32, "gone")
    assert remote.Selections(remote.selected.file_path).lookup(owner) == "b" * 32


def test_switch_and_revoke(service):
    a, b = "a" * 32, "b" * 32
    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": p,
                "username": "Test",
                "active": d,
                "devices": [{"id": d, "platform": "windows", "seq": 2, "revoked": 0}],
            }
            for p, d in ((a, "first"), (b, "second"))
        ],
    )
    service.post("/v1/bot/activate", json={"ok": True})
    service.post("/v1/bot/revoke", json={"ok": True})
    service.post(
        "/v1/bot/level",
        json={
            "profile": b,
            "level": {"namespace": "official", "id": 14},
            "completed": False,
            "normal": 53,
        },
    )
    service.post(
        "/v1/bot/completed", json={"profile": b, "official": [14], "online": [1, 27]}
    )
    key = "QQ:bot:user"
    assert remote.read(key, lambda *_: 7, 1) == 7
    assert not service.requests
    listing = remote.run(key, remote.profiles, "")
    assert a not in listing
    assert "未导入" in listing.splitlines()[0] and "✓" not in listing.splitlines()[0]
    assert listing.splitlines()[1].startswith("1. Test")
    remote.run(key, remote.unlink, "1")
    hint = remote.run(key, remote.unlink, "0")
    assert "*gdlogout" in hint and "确认删除" in hint
    remote.run(key, remote.unlink, "确认")
    remote.run("QQ:bot:other", remote.choose, "1")
    assert len(service.requests) == 1
    remote.run(key, remote.choose, "1")
    assert remote.read(key, lambda *_: 7, 1) is None
    remote.run(key, remote.choose, "2")
    assert remote.Selections(remote.selected.file_path).lookup(key) == b
    lines = remote.run(key, remote.profiles, "").splitlines()
    assert "✓" not in lines[0] and "✓" in lines[2]
    assert remote.read(key, None, 1) == 53
    assert json.loads(service.requests[-1].content)["level"] == {
        "namespace": "official",
        "id": 14,
    }
    assert remote.read(key, None) == {1, 27}
    assert remote.read(key, None, -4) is None
    remote.run(key, remote.unlink, "2")
    remote.run("QQ:bot:other", remote.unlink, "确认")
    assert service.requests[-1].url.path.endswith("/completed")
    remote.run(key, remote.unlink, "确认")
    assert service.requests[-1].url.path.endswith("/revoke")
    assert json.loads(service.requests[-1].content)["device"] == "second"
    remote.run(key, remote.choose, "本地")
    assert remote.read(key, lambda *_: 7, 1) == 7


@pytest.mark.parametrize("status", [401, 404, 429, 500, 307])
def test_unavailable_never_substitutes_other_account(service, status):
    remote.selected.put("owner", "a" * 32)
    for action in ("level", "completed", "summary"):
        service.post(
            "/v1/bot/" + action,
            status_code=status,
            headers={"location": "https://example.invalid"},
        )
    assert remote.read("owner", lambda *_: 100, 1) is None
    assert remote.read("owner", lambda *_: {42}) is None
    assert remote.run("owner", remote.summary)
    assert len(service.requests) == 3


@pytest.mark.parametrize("arg", ["0", "本地"])
def test_local_choice_offline(service, monkeypatch, arg):
    monkeypatch.delenv("GD_PROFILE_URL")
    remote.selected.put("owner", "a" * 32)
    assert remote.run("owner", remote.profiles, "").startswith("0. 本地")
    remote.run("owner", remote.choose, arg)
    assert remote.selected.lookup("owner") is None
    assert not service.requests


def test_private_tunnel_isolation(service, monkeypatch, tmp_path):
    local = remote.selection_path(tmp_path)
    remote.Selections(local).put("owner", "a" * 32)
    monkeypatch.setenv("GD_PROFILE_URL", remote.TUNNEL_URL)
    tunnel = remote.selection_path(tmp_path)
    assert local != tunnel and remote.Selections(tunnel).lookup("owner") is None
    service.post("/v1/bot/start", json={"code": "K7ZM4RXAHP93V6QT", "pairing": "p"})
    reply = remote.run("owner", remote.pair, "")
    assert "群文件" in reply and "公网版" not in reply
    assert str(service.requests[-1].url) == remote.TUNNEL_URL + "/v1/bot/start"
    monkeypatch.setenv("GD_PROFILE_URL", "https://gdaccount.yeshengxiaozu.bot.cd")
    remote.run("owner", remote.pair, "")
    assert len(service.requests) == 1


def test_loopback_only(service, monkeypatch):
    monkeypatch.setenv("GD_PROFILE_URL", "http://example.invalid")
    assert remote.run("owner", remote.pair, "")
    assert not service.requests


@pytest.mark.asyncio
async def test_account_guidance_while_waiting_for_device(service):
    bot, ev = event("*gdaccinfo")
    owner = ga.owner(bot, ev)
    service.post("/v1/bot/profiles", json=[])
    await ga.handle_gdaccinfo(bot, ev)
    reply = ga.gdaccinfo.finish.await_args.args[0]
    assert all(cmd in reply for cmd in ("*gdprofiles", "*gdlink", "*gdimport"))
    assert "*gdprofile" in reply.split()

    remote.selected.mark_pending_pair(owner, [])
    await ga.handle_gdaccinfo(bot, ev)
    reply = ga.gdaccinfo.finish.await_args.args[0]
    assert "*gdprofiles" in reply and "*gdlink" not in reply
    listing = remote.run(owner, remote.profiles, "")
    assert "Status" in listing and "*gdlink" not in listing
    assert state.store.replace(owner, save.parse(packed()))
    assert "✓" in remote.run(owner, remote.profiles, "").splitlines()[0]


@pytest.mark.asyncio
async def test_late_sync_auto_selects_on_gdaccinfo_without_rebind(service, tmp_path, monkeypatch):
    """A device that finishes its first disk snapshot after pairing timeout auto-selects on query."""
    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))
    pid = "c" * 32
    bot, ev = event("*gdaccinfo")
    owner = ga.owner(bot, ev)
    assert remote.selected.lookup(owner) is None
    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": pid,
                "username": "BlueBeaker",
                "active": "dev1",
                "displayDevice": None,
                "devices": [
                    {
                        "id": "dev1",
                        "platform": "windows",
                        "seq": 1,
                        "revision": 1,
                        "revoked": 0,
                        "diskKnown": 1,
                    }
                ],
            }
        ],
    )
    service.post(
        "/v1/bot/summary",
        json={
            "schemaVersion": 1,
            "profile": pid,
            "username": "BlueBeaker",
            "device": None,
            "stats": {"stars": 1899, "moons": 14980, "demons": 271},
            "icons": {"cube": 1},
        },
    )
    await ga.handle_gdaccinfo(bot, ev)
    reply = ga.gdaccinfo.finish.await_args.args[0]
    assert "BlueBeaker" in reply and "1899" in reply and "14980" in reply
    assert reply.count("*gdprofiles") == 1
    assert reply.split().index("*gdprofile") < reply.split().index("*gdprofiles")
    assert remote.selected.lookup(owner) == pid
    assert remote.Selections(remote.selected.file_path).lookup(owner) == pid


@pytest.mark.asyncio
async def test_late_sync_distinguishes_memory_snapshot_from_progress_only(
    service, tmp_path, monkeypatch
):
    """Memory-only snapshots auto-select; progress-batch-only devices (empty stats) wait."""
    monkeypatch.setattr(ga, "store", state.AccountStore(tmp_path))
    pid = "d" * 32
    bot, ev = event("*gdaccinfo")
    owner = ga.owner(bot, ev)
    summary_payload = {
        "schemaVersion": 1,
        "profile": pid,
        "username": "Stallia",
        "device": None,
        "stats": {},
        "icons": {},
    }
    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": pid,
                "username": "Stallia",
                "active": "dev1",
                "displayDevice": None,
                "devices": [
                    {
                        "id": "dev1",
                        "platform": "windows",
                        "seq": 19,
                        "revision": 19,
                        "revoked": 0,
                        "diskKnown": 0,
                    }
                ],
            }
        ],
    )
    import httpx

    service.post("/v1/bot/summary", lambda _: httpx.Response(200, json=summary_payload))

    # Progress-batch-only device must not auto-select and must report a helpful waiting hint.
    await ga.handle_gdaccinfo(bot, ev)
    assert remote.selected.lookup(owner) is None
    assert "等待游戏内完成首次完整同步" in ga.gdaccinfo.finish.await_args.args[0]

    # Once a memory-only snapshot populates stats, auto-selection activates immediately.
    summary_payload["stats"] = {"stars": 500, "moons": 100, "demons": 10}
    await ga.handle_gdaccinfo(bot, ev)
    assert remote.selected.lookup(owner) == pid
    assert "Stallia" in ga.gdaccinfo.finish.await_args.args[0]
    assert "500" in ga.gdaccinfo.finish.await_args.args[0]


def test_manual_local_opt_out_persists_and_blocks_auto_select(service):
    owner = "QQ:bot:localchoice"
    pid = "e" * 32
    remote.selected.put(owner, pid)
    remote.run(owner, remote.choose, "0")
    assert remote.selected.lookup(owner) is None

    # Reload from disk to verify persistence across bot restarts.
    reloaded = remote.Selections(remote.selected.file_path)
    assert reloaded.is_manual_local(owner) is True
    remote.selected = reloaded

    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": pid,
                "username": "LocalFirst",
                "active": "dev1",
                "displayDevice": None,
                "devices": [{"id": "dev1", "platform": "windows", "seq": 1, "revoked": 0, "diskKnown": 1}],
            }
        ],
    )
    assert remote.resolve_selected(owner) is None
    assert not service.requests


def test_pending_pair_waits_for_new_device_on_active_read(service, tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(remote, "index", remote.RemoteIndex(tmp_path / "index.json"))
    owner = "QQ:bot:waiting"
    remote.run(owner, remote.choose, "0")
    session = remote._sessions[owner]
    session.switching = "pair"
    session.previous_devices = frozenset({"old"})
    remote.selected.mark_pending_pair(owner, session.previous_devices)
    rows = [{
        "id": "a" * 32, "displayDevice": None,
        "devices": [{"id": "old", "diskKnown": True}],
    }]
    service.post("/v1/bot/profiles", lambda _: httpx.Response(200, json=rows))
    assert remote.resolve_selected(owner) is None
    assert remote.selected.lookup(owner) is None
    assert remote.selected.pending_pair_devices(owner) == frozenset({"old"})
    assert session.switching == "pair"

    rows.append({
        "id": "b" * 32, "displayDevice": None,
        "devices": [{"id": "new", "diskKnown": True}],
    })
    assert remote.resolve_selected(owner) == "b" * 32
    assert remote.selected.pending_pair_devices(owner) is None
    assert not session.switching


def test_pending_pair_survives_restart_and_resolves_on_passive_read(service):
    from collections import OrderedDict

    owner = "QQ:bot:restarted"
    pid = "f" * 32
    service.post("/v1/bot/start", json={"code": "K7ZM4RXAHP93V6QT", "pairing": "p1"})
    service.post("/v1/bot/pending", json={"state": "pending", "username": "Demo", "platform": "windows"})
    service.post("/v1/bot/decide", json={"state": "approved"})
    devices_seq = [
        [],
        [
            {
                "id": pid,
                "username": "Demo",
                "active": "newdev",
                "displayDevice": None,
                "devices": [
                    {
                        "id": "newdev",
                        "platform": "windows",
                        "seq": 1,
                        "revoked": 0,
                        "diskKnown": 1,
                    }
                ],
            }
        ],
    ]
    import httpx

    calls = iter(devices_seq)
    service.post("/v1/bot/profiles", lambda _: httpx.Response(200, json=next(calls)))
    service.post(
        "/v1/bot/level",
        json={
            "profile": pid,
            "level": {"namespace": "online", "id": 10565740},
            "completed": True,
            "normal": 100,
        },
    )

    remote.run(owner, remote.pair, "")
    remote.run(owner, remote.pair, "查看")
    remote.run(owner, remote.decide_pair, "p1", "确认")
    assert remote.selected.pending_pair_devices(owner) == frozenset()

    # Simulate a bot restart losing in-memory pairing sessions and polling tasks.
    remote._sessions = OrderedDict()
    remote.selected = remote.Selections(remote.selected.file_path)
    assert remote.selected.pending_pair_devices(owner) == frozenset()

    # Even a passive group search read picks up the late-synced device automatically.
    assert remote.read(owner, lambda *_: 0, 10565740) == 100
    assert remote.selected.lookup(owner) == pid
    assert remote.selected.pending_pair_devices(owner) is None


def test_selections_loads_legacy_file_without_new_keys(tmp_path):
    path = tmp_path / "selection-remote.json"
    pid = "1" * 32
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": "gdaccount",
                "selected": {"QQ:bot:u1": {"value": pid, "expires_at": None}},
            }
        ),
        encoding="utf-8",
    )
    loaded = remote.Selections(path)
    assert not loaded.read_only
    assert loaded.lookup("QQ:bot:u1") == pid
    assert not loaded.is_manual_local("QQ:bot:u1")
    assert loaded.pending_pair_devices("QQ:bot:u1") is None


def test_multiple_ready_profiles_does_not_guess_and_sets_hint(service):
    owner = "QQ:bot:multi"
    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": "a" * 32,
                "username": "Acc1",
                "active": "d1",
                "displayDevice": None,
                "devices": [{"id": "d1", "platform": "windows", "seq": 1, "revoked": 0, "diskKnown": 1}],
            },
            {
                "id": "b" * 32,
                "username": "Acc2",
                "active": "d2",
                "displayDevice": None,
                "devices": [{"id": "d2", "platform": "android", "seq": 2, "revoked": 0, "diskKnown": 1}],
            },
        ],
    )
    assert remote.resolve_selected(owner) is None
    assert remote.selected.lookup(owner) is None
    assert "多个已同步档案" in (remote.unselected_hint(owner) or "")


@pytest.mark.asyncio
async def test_late_sync_preserves_local_import_while_progress_only_and_upgrades_on_snapshot(
    service, tmp_path, monkeypatch
):
    """A user with a local import keeps it while Mod only sent progress batches, then auto-upgrades once a snapshot arrives."""
    from xiaozu_bot.plugins.gdaccount.commands import profile_command

    db = state.AccountStore(tmp_path)
    monkeypatch.setattr(ga, "store", db)
    monkeypatch.setattr(profile_command, "store", db)
    bot, ev = event("*gdaccinfo")
    owner = ga.owner(bot, ev)
    assert db.replace(owner, save.parse(packed()))
    monkeypatch.setattr(network, "compare", lambda _: "一致")

    pid = "9" * 32
    summary_payload = {
        "schemaVersion": 1,
        "profile": pid,
        "username": "InideuX",
        "device": None,
        "stats": {},
        "icons": {},
    }
    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": pid,
                "username": "InideuX",
                "active": "dev1",
                "displayDevice": None,
                "devices": [
                    {
                        "id": "dev1",
                        "platform": "windows",
                        "seq": 79,
                        "revision": 79,
                        "revoked": 0,
                        "diskKnown": 0,
                    }
                ],
            }
        ],
    )
    import httpx

    service.post("/v1/bot/summary", lambda _: httpx.Response(200, json=summary_payload))

    await ga.handle_gdaccinfo(bot, ev)
    assert remote.selected.lookup(owner) is None
    assert "Demo" in ga.gdaccinfo.finish.await_args.args[0]
    local_reply = ga.gdaccinfo.finish.await_args.args[0]
    assert "本地导入档" in local_reply and local_reply.count("*gdprofiles") == 1
    assert "*gdprofile" in local_reply.split()

    # Once Mod uploads its snapshot, *gdaccinfo upgrades to the synced profile.
    summary_payload["stats"] = {"stars": 9999, "moons": 200, "demons": 500}
    await ga.handle_gdaccinfo(bot, ev)
    assert remote.selected.lookup(owner) == pid
    assert "InideuX" in ga.gdaccinfo.finish.await_args.args[0]
    assert "9999" in ga.gdaccinfo.finish.await_args.args[0]


@pytest.mark.asyncio
async def test_late_sync_auto_selects_on_gdprofile_self_and_mention(
    service, tmp_path, monkeypatch
):
    from xiaozu_bot.plugins.gdaccount.commands import profile_command
    from xiaozu_bot.plugins.gdaccount.services import profile_source

    db = state.AccountStore(tmp_path)
    monkeypatch.setattr(ga, "store", db)
    monkeypatch.setattr(profile_command, "store", db)
    monkeypatch.setattr(profile_source, "store", db)
    monkeypatch.setattr(profile_command, "_query_cache", profile_source.QueryViewCache(max_entries=4))
    monkeypatch.setattr(profile_command.b50, "covers", lambda entries: _async_val({}))
    monkeypatch.setattr(profile_command, "_fetch_online_user", lambda header: _async_val(None))

    pid = "7" * 32
    owner = "QQ:bot:bluebeaker"
    service.post(
        "/v1/bot/profiles",
        json=[
            {
                "id": pid,
                "username": "BlueBeaker",
                "active": "dev1",
                "displayDevice": None,
                "devices": [
                    {
                        "id": "dev1",
                        "platform": "windows",
                        "seq": 1,
                        "revision": 1,
                        "revoked": 0,
                        "diskKnown": 1,
                    }
                ],
            }
        ],
    )
    service.post(
        "/v1/bot/query",
        json={
            "schemaVersion": 1,
            "profile": pid,
            "cursor": "cur-1",
            "username": "BlueBeaker",
            "active": "dev1",
            "display": {
                "device": None,
                "stats": {"stars": 1899, "moons": 14980, "demons": 271},
                "icons": {},
            },
            "devices": [
                {
                    "id": "dev1",
                    "platform": "windows",
                    "seq": 1,
                    "revision": 1,
                    "revoked": 0,
                    "diskKnown": 1,
                }
            ],
            "current": {"stats": {"stars": 1899, "moons": 14980, "demons": 271}, "icons": {}, "levels": {}},
            "disk": None,
            "history": {},
            "completed": [],
            "excluded": [],
            "corrections": {},
        },
    )

    result = await profile_command.generate(owner)
    assert isinstance(result, bytes) and result.startswith(b"\xff\xd8\xff")
    assert remote.selected.lookup(owner) == pid


async def _async_val(value):
    return value
