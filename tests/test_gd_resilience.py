"""抗故障相关的测试：传输切换、GDBrowser 兜底、本地缓存、Sheets 代理。

这些行为都在「远端网络坏掉」时才生效，正常路径上看不到，所以必须钉死。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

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
        for key in ("a", "b", "c"):
            cache.write_bytes("thumbnails", key, ".webp", b"x")

        remaining = {p.name for p in (cache_root / "thumbnails").iterdir()}
        assert len(remaining) == 2
        assert "a.webp" not in remaining


class TestThumbnailCache:
    async def test_successful_fetch_fills_cache(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_fetch(_tid: str) -> bytes | None:
            return b"webp-bytes"

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) == b"webp-bytes"
        assert cache.read_bytes("thumbnails", "114502561", ".webp") == b"webp-bytes"

    async def test_cache_hit_skips_network(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """缩略图不会变，命中缓存就不该再发请求。"""
        cache.write_bytes("thumbnails", "114502561", ".webp", b"cached")

        async def fail(_tid: str) -> bytes | None:
            raise AssertionError("命中缓存不该发请求")

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fail)

        assert await thumb.fetch_thumbnail(114502561) == b"cached"

    async def test_failed_fetch_uses_cached_image(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache.write_bytes("thumbnails", "114502561", ".webp", b"cached")

        async def fake_fetch(_tid: str) -> bytes | None:
            return None

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) == b"cached"

    async def test_miss_without_cache_returns_none(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_fetch(_tid: str) -> bytes | None:
            return None

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fake_fetch)

        assert await thumb.fetch_thumbnail(114502561) is None

    async def test_official_levels_skip_cache(
        self, cache_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fail(_tid: str) -> bytes | None:
            raise AssertionError("官方关不该发请求")

        monkeypatch.setattr(thumb, "_fetch_thumbnail", fail)

        assert await thumb.fetch_thumbnail(-4) is None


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
