"""抗故障相关的测试：传输切换、GDBrowser 兜底、本地缓存、Sheets 代理。

这些行为都在「远端网络坏掉」时才生效，正常路径上看不到，所以必须钉死。
"""

from __future__ import annotations

import io
import os
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from xiaozu_bot.plugins.gdlevelsearch.api import cache, gdapi, gdbrowserapi
from xiaozu_bot.plugins.gdlevelsearch.api import thumbnail as thumb
from xiaozu_bot.plugins.gdlevelsearch.api.gdapi import GDLevel
from xiaozu_bot.plugins.gdlevelsearch.updater.jobs import googlesheetapi


@pytest.fixture
def cache_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "cache"
    monkeypatch.setattr(cache, "CACHE_ROOT", root)
    return root


class TestCache:
    def test_bytes_round_trip(self, cache_root: Path) -> None:
        cache.write_bytes("thumbnails", "123", ".webp", b"image")

        assert cache.read_bytes("thumbnails", "123", ".webp") == b"image"
        assert (cache_root / "thumbnails" / "123.webp").exists()

    def test_missing_entry_returns_none(self, cache_root: Path) -> None:
        assert cache.read_bytes("thumbnails", "404", ".webp") is None
        assert cache.read_json("levels", "404") is None

    def test_json_round_trip(self, cache_root: Path) -> None:
        cache.write_json("levels", "7", {"level_id": 7, "level_name": "x"})

        assert cache.read_json("levels", "7") == {"level_id": 7, "level_name": "x"}

    def test_corrupt_json_is_dropped(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = cache_root / "levels" / "9.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")

        assert cache.read_json("levels", "9") is None
        assert not path.exists()

    def test_prune_keeps_newest(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cache, "CACHE_MAX_ENTRIES", 2)
        cache.write_bytes("thumbnails", "a", ".webp", b"x")
        os.utime(cache_root / "thumbnails" / "a.webp", (1000.0, 1000.0))
        cache.write_bytes("thumbnails", "b", ".webp", b"x")
        os.utime(cache_root / "thumbnails" / "b.webp", (2000.0, 2000.0))
        cache.write_bytes("thumbnails", "c", ".webp", b"x")

        remaining = {p.name for p in (cache_root / "thumbnails").iterdir()}
        assert remaining == {"b.webp", "c.webp"}

    def test_read_bytes_touch_throttles_and_tolerates_utime_error(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache.write_bytes("thumbnails", "hit", ".webp", b"payload")
        path = cache_root / "thumbnails" / "hit.webp"
        now = time.time()
        recent = now - 10.0
        stale = now - cache.TOUCH_INTERVAL - 10.0

        os.utime(path, (recent, recent))
        assert cache.read_bytes("thumbnails", "hit", ".webp", touch=True) == b"payload"
        assert abs(path.stat().st_mtime - recent) < 2.0

        os.utime(path, (stale, stale))
        assert cache.read_bytes("thumbnails", "hit", ".webp", touch=True) == b"payload"
        assert path.stat().st_mtime > stale + 100.0

        os.utime(path, (stale, stale))

        def broken_utime(*_args: Any, **_kwargs: Any) -> None:
            raise PermissionError("read-only filesystem")

        monkeypatch.setattr(cache.os, "utime", broken_utime)
        assert cache.read_bytes("thumbnails", "hit", ".webp", touch=True) == b"payload"


def _make_image_bytes(
    size: tuple[int, int] = (16, 16), fmt: str = "PNG"
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (30, 120, 210)).save(buf, format=fmt)
    return buf.getvalue()


class TestThumbnailCache:
    async def test_successful_fetch_fills_cache(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raw = _make_image_bytes((32, 18))

        async def fake_fetch(_tid: str) -> bytes | None:
            return raw

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) == raw
        assert cache.read_bytes("thumbnails", "114502561", ".webp") == raw

    async def test_oversized_remote_thumbnail_is_downscaled_in_cache(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        large = _make_image_bytes((960, 540))

        async def fake_fetch(_tid: str) -> bytes | None:
            return large

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        stored = await thumb.fetch_thumbnail(114502561)
        assert stored is not None
        with Image.open(io.BytesIO(stored)) as im:
            assert im.size == (thumb.THUMB_CACHE_W, thumb.THUMB_CACHE_H)

    async def test_truncated_remote_bytes_are_rejected_and_not_cached(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        truncated = _make_image_bytes((64, 64))[:20]

        async def fake_fetch(_tid: str) -> bytes | None:
            return truncated

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) is None
        assert cache.read_bytes("thumbnails", "114502561", ".webp") is None

    async def test_corrupt_cached_file_is_evicted_and_refetched(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache.write_bytes("thumbnails", "114502561", ".webp", b"not-an-image")
        fresh = _make_image_bytes((24, 24))

        async def fake_fetch(_tid: str) -> bytes | None:
            return fresh

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) == fresh
        assert cache.read_bytes("thumbnails", "114502561", ".webp") == fresh

    async def test_corrupt_cached_file_is_not_unlinked_before_refetch(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache.write_bytes("thumbnails", "114502561", ".webp", b"not-an-image")
        path = cache_root / "thumbnails" / "114502561.webp"

        async def fake_fetch(_tid: str) -> bytes | None:
            return None

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) is None
        assert path.exists()

    async def test_cache_hit_skips_network(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """缩略图不会变，命中缓存就不该再发请求。"""
        cached = _make_image_bytes((16, 16))
        cache.write_bytes("thumbnails", "114502561", ".webp", cached)

        async def fail(_tid: str) -> bytes | None:
            raise AssertionError("命中缓存不该发请求")

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fail)

        assert await thumb.fetch_thumbnail(114502561) == cached

    async def test_failed_fetch_uses_cached_image(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cached = _make_image_bytes((16, 16))
        cache.write_bytes("thumbnails", "114502561", ".webp", cached)

        async def fake_fetch(_tid: str) -> bytes | None:
            return None

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) == cached

    async def test_miss_without_cache_returns_none(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_fetch(_tid: str) -> bytes | None:
            return None

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) is None

    async def test_official_plat_uses_internal_thumbnail_id(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called: list[str] = []

        async def fake_fetch(tid: str) -> bytes | None:
            called.append(tid)
            return None

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(5004) is None
        assert called == ["5004"]


def _level(level_id: int) -> GDLevel:
    level = GDLevel()
    level.level_id = level_id
    level.level_name = "cached level"
    level.stars = 10
    level.is_demon = True
    level.demon_difficulty = 6
    level.length = 3
    level.downloads = 1
    level.likes = 2
    return level


class TestLevelCache:
    def test_successful_lookup_is_stored(
        self, cache_root: Path, stub_requests: Any
    ) -> None:
        response = (
            "1:10565740:2:Bloodbath:5:1:6:503085:8:1:9:1:10:99:14:5"
            ":15:3:18:10:43:6#503085:Riot#~|#10:0:10"
        )
        stub_requests.post(
            "http://www.boomlings.com/database/getGJLevels21.php", text=response
        )

        level = gdapi.get_level_by_id(10565740)

        assert level is not None
        stored = cache.read_json("levels", "10565740")
        assert stored is not None
        assert stored["level_name"] == "Bloodbath"

    def test_outage_falls_back_to_cache(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache.write_json(
            "levels",
            "424242",
            {
                "level_id": 424242,
                "level_name": "from cache",
                "stars": 10,
                "is_demon": True,
                "demon_difficulty": 6,
                "length": 3,
            },
        )

        def boom(**_kwargs: Any) -> Any:
            raise gdapi.GDAPIUnavailable("boomlings down")

        monkeypatch.setattr(gdapi, "_search_levels", boom)
        monkeypatch.setattr(
            gdbrowserapi, "fetch_level_payload", lambda _level_id: None
        )

        level = gdapi.get_level_by_id(424242)

        assert level is not None
        assert level.level_name == "from cache"
        assert level.level_id == 424242

    def test_outage_without_cache_returns_none(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(**_kwargs: Any) -> Any:
            raise gdapi.GDAPIUnavailable("boomlings down")

        monkeypatch.setattr(gdapi, "_search_levels", boom)
        monkeypatch.setattr(
            gdbrowserapi, "fetch_level_payload", lambda _level_id: None
        )

        assert gdapi.get_level_by_id(555555) is None


class TestGDBrowserFallbackLogging:
    """Every boomlings -> GDBrowser fallback path must log visibly."""

    @staticmethod
    def _record_logger(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
        records: list[tuple[str, str]] = []

        class _Logger:
            def warning(self, msg: Any, *args: Any, **_kwargs: Any) -> None:
                records.append(("WARNING", str(msg).format(*args) if args else str(msg)))

            def info(self, msg: Any, *args: Any, **_kwargs: Any) -> None:
                records.append(("INFO", str(msg).format(*args) if args else str(msg)))

        monkeypatch.setattr(gdbrowserapi, "logger", _Logger())
        return records

    def test_level_fallback_logs_trigger_and_hit(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        records = self._record_logger(monkeypatch)

        def boom(**_kwargs: Any) -> Any:
            raise gdapi.GDAPIUnavailable("boomlings 403")

        monkeypatch.setattr(gdapi, "_search_levels", boom)
        monkeypatch.setattr(
            gdbrowserapi,
            "fetch_level_payload",
            lambda _lid: {"id": "10565740", "name": "Bloodbath"},
        )

        level = gdapi.get_level_by_id(10565740)

        assert level is not None
        assert level.level_name == "Bloodbath"
        assert any(lvl == "WARNING" and "fallback" in msg and "10565740" in msg for lvl, msg in records)
        assert any(lvl == "INFO" and "兜底命中" in msg and "Bloodbath" in msg for lvl, msg in records)

    def test_user_search_miss_logs_fallback(
        self, stub_requests: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        records = self._record_logger(monkeypatch)
        stub_requests.post(
            "http://www.boomlings.com/database/getGJUsers20.php", text="-1"
        )
        monkeypatch.setattr(
            gdbrowserapi, "fetch_profile_payload", lambda _name: None
        )

        assert gdapi.get_user_by_name("nobody") is None
        assert any(lvl == "WARNING" and "fallback" in msg and "nobody" in msg for lvl, msg in records)
        assert any(lvl == "WARNING" and "兜底未命中" in msg for lvl, msg in records)

    def test_user_info_1005_block_falls_back_to_gdbrowser_and_logs(
        self, stub_requests: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 1005 block on the second boomlings step must fall back instead of raising."""
        records = self._record_logger(monkeypatch)
        stub_requests.post(
            "http://www.boomlings.com/database/getGJUsers20.php",
            text="1:Riot:2:503085:16:777#9:0:10",
        )
        stub_requests.post(
            "http://www.boomlings.com/database/getGJUserInfo20.php",
            text="1005",
        )
        monkeypatch.setattr(
            gdbrowserapi,
            "fetch_profile_payload",
            lambda _name: {"username": "Riot", "playerID": 503085, "accountID": 777},
        )

        user = gdapi.get_user_by_name("Riot")

        assert user is not None
        assert user.account_id == 777
        assert any(lvl == "WARNING" and "fallback" in msg and "get_user_info" in msg for lvl, msg in records)
        assert any(lvl == "INFO" and "兜底命中" in msg and "777" in msg for lvl, msg in records)

    def test_user_info_miss_logs_fallback(
        self, stub_requests: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        records = self._record_logger(monkeypatch)
        stub_requests.post(
            "http://www.boomlings.com/database/getGJUsers20.php",
            text="1:Riot:2:503085:16:777#9:0:10",
        )
        stub_requests.post(
            "http://www.boomlings.com/database/getGJUserInfo20.php",
            text="-1",
        )
        monkeypatch.setattr(
            gdbrowserapi, "fetch_profile_payload", lambda _name: None
        )

        assert gdapi.get_user_by_name("Riot") is None
        assert any(lvl == "WARNING" and "fallback" in msg and "get_user_info(777)" in msg for lvl, msg in records)


class TestSheetsProxy:
    def test_request_is_forced_through_proxy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}

        class FakeResponse:
            status_code = 200
            reason_phrase = "OK"
            headers = {"content-type": "application/json"}
            content = b"{}"

        def fake_request(method: str, url: str, **kwargs: Any) -> Any:
            captured.update({"method": method, "url": url, **kwargs})
            return FakeResponse()

        monkeypatch.setattr(googlesheetapi, "http_request", fake_request)

        response, content = googlesheetapi._SheetsHttp().request(
            "https://sheets.googleapis.com/v4/spreadsheets",
            "GET",
            headers={"Accept": "application/json"},
        )

        assert captured["mode"] == googlesheetapi.TransportMode.PROXY_ONLY
        # 429 must reach googleapiclient so _execute can apply its 60s quota
        # backoff; the shared HTTP client only retries transport failures here.
        assert captured["policy"].retry_statuses == frozenset()
        assert captured["headers"] == {"Accept": "application/json"}
        assert response.status == 200
        assert response.reason == "OK"
        assert content == b"{}"

    def test_get_service_passes_proxy_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}

        def fake_build(name: str, version: str, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return "SERVICE"

        monkeypatch.setattr(googlesheetapi, "build", fake_build)
        monkeypatch.setenv("GOOGLE_SHEETS_API_KEY", "KEY")

        assert googlesheetapi.SheetAPI.get_service() == "SERVICE"
        assert isinstance(captured["http"], googlesheetapi._SheetsHttp)
