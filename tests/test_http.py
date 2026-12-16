"""gdlevelsearch/api/http.py 的共享请求策略。"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest
import requests

from xiaozu_bot.plugins.gdlevelsearch.api.http import (
    RequestSession,
    RetryPolicy,
    ServiceUnavailable,
    async_request,
    request,
)
from xiaozu_bot.utils import http_client
from xiaozu_bot.utils.http_client import set_forbidden_listener


class TestRequest:
    def test_retries_then_succeeds(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        responses = [
            make_response(503),
            make_response(200, json_data={"ok": True}),
        ]
        seen: list[dict[str, Any]] = []

        def _route(**call: Any) -> Any:
            seen.append(call)
            return responses[len(seen) - 1]

        stub_requests.get("https://example.test/a", _route)

        response = request("GET", "https://example.test/a", timeout=5)

        assert response.json() == {"ok": True}
        assert len(stub_requests.calls) == 2
        assert all(call["timeout"] == 5 for call in stub_requests.calls)

    def test_retryable_status_exhaustion_raises(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get("https://example.test/a", make_response(429))

        with pytest.raises(ServiceUnavailable):
            request("GET", "https://example.test/a", timeout=5)

        assert len(stub_requests.calls) == 3

    def test_error_message_redacts_api_key(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get("https://example.test/a", make_response(429))

        with pytest.raises(ServiceUnavailable) as caught:
            request(
                "GET",
                "https://example.test/a?key=SECRET123&x=1",
                timeout=5,
                policy=RetryPolicy(backoff=0),
            )

        assert "SECRET123" not in str(caught.value)
        assert "key=REDACTED" in str(caught.value)

    def test_non_retryable_status_returns_immediately(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get("https://example.test/a", make_response(404))

        response = request("GET", "https://example.test/a", timeout=5)

        assert response.status_code == 404
        assert len(stub_requests.calls) == 1

    def test_transport_exception_retries_then_raises(
        self, stub_requests: Any
    ) -> None:
        stub_requests.get("https://example.test/a", requests.Timeout("boom"))

        with pytest.raises(ServiceUnavailable):
            request(
                "GET",
                "https://example.test/a",
                timeout=5,
                policy=RetryPolicy(backoff=0),
            )

        assert len(stub_requests.calls) == 3


class TestRequestSession:
    def test_get_forwards_params_and_timeout(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.get(
            "https://example.test/search",
            make_response(200, json_data={"hits": []}),
        )
        session = RequestSession()

        response = session.get(
            "https://example.test/search",
            params={"q": "x"},
            timeout=7,
        )

        assert response.json() == {"hits": []}
        call = stub_requests.calls[-1]
        assert call["timeout"] == 7
        assert call["params"] == {"q": "x"}

    def test_post_forwards_data(
        self, stub_requests: Any, make_response: Any
    ) -> None:
        stub_requests.post(
            "https://example.test/upload",
            make_response(200, json_data={"ok": True}),
        )
        session = RequestSession()

        response = session.post(
            "https://example.test/upload",
            data={"name": "x"},
            timeout=7,
        )

        assert response.json() == {"ok": True}
        call = stub_requests.calls[-1]
        assert call["timeout"] == 7
        assert call["data"] == {"name": "x"}

    def test_get_requires_timeout(self) -> None:
        with pytest.raises(TypeError, match="timeout"):
            RequestSession().get("https://example.test/a")

    def test_post_requires_timeout(self) -> None:
        with pytest.raises(TypeError, match="timeout"):
            RequestSession().post("https://example.test/a")


class TestAsyncRequest:
    async def test_retries_then_succeeds(self, stub_httpx: Any) -> None:
        responses = [
            httpx.Response(503),
            httpx.Response(200, content=b"ok"),
        ]
        seen: list[Any] = []

        def _route(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return responses[len(seen) - 1]

        stub_httpx.get("https://example.test/a", _route)

        response = await async_request(
            "GET",
            "https://example.test/a",
            timeout=5,
            policy=RetryPolicy(backoff=0),
        )

        assert response.content == b"ok"
        assert len(seen) == 2

    async def test_empty_200_retries_via_predicate(self, stub_httpx: Any) -> None:
        responses = [
            httpx.Response(200, content=b""),
            httpx.Response(200, content=b"data"),
        ]
        seen: list[Any] = []

        def _route(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return responses[len(seen) - 1]

        stub_httpx.get("https://example.test/a", _route)

        response = await async_request(
            "GET",
            "https://example.test/a",
            timeout=5,
            policy=RetryPolicy(backoff=0),
            retry_if=lambda resp: resp.status_code == 200 and not resp.content,
        )

        assert response.content == b"data"
        assert len(seen) == 2

    async def test_exhaustion_raises(self, stub_httpx: Any) -> None:
        stub_httpx.get("https://example.test/a", httpx.Response(503))

        with pytest.raises(ServiceUnavailable):
            await async_request(
                "GET",
                "https://example.test/a",
                timeout=5,
                policy=RetryPolicy(backoff=0),
            )

        assert len(stub_httpx.requests) == 3

    async def test_transport_exception_retries_then_raises(
        self, stub_httpx: Any
    ) -> None:
        stub_httpx.get("https://example.test/a", httpx.ConnectTimeout("boom"))

        with pytest.raises(ServiceUnavailable):
            await async_request(
                "GET",
                "https://example.test/a",
                timeout=5,
                policy=RetryPolicy(backoff=0),
            )

        assert len(stub_httpx.requests) == 3

    async def test_404_returns_immediately(self, stub_httpx: Any) -> None:
        stub_httpx.get("https://example.test/a", httpx.Response(404))

        response = await async_request(
            "GET",
            "https://example.test/a",
            timeout=5,
        )

        assert response.status_code == 404
        assert len(stub_httpx.requests) == 1


class TestRetryPolicy:
    def test_defaults_come_from_constants(self) -> None:
        policy = RetryPolicy()
        assert policy.attempts == 3
        assert policy.backoff == 0.5
        assert 429 in policy.retry_statuses
        assert 500 in policy.retry_statuses
        assert 502 in policy.retry_statuses
        assert 503 in policy.retry_statuses
        assert 504 in policy.retry_statuses

class TestTransportFailover:
    """直连和代理互为备份：任何一条路断了，下一次尝试换另一条。"""

    @pytest.fixture(autouse=True)
    def _clean_memory(self) -> Any:
        import xiaozu_bot.utils.http_client as hc

        hc.reset_transport_state()
        try:
            yield
        finally:
            hc.reset_transport_state()

    def test_second_attempt_switches_transport(
        self, monkeypatch: Any, make_response: Any
    ) -> None:
        import xiaozu_bot.utils.http_client as hc

        used: list[bool] = []

        class FakeClient:
            def __init__(self, use_proxy: bool) -> None:
                self.use_proxy = use_proxy

            def request(self, method: str, url: str, **kwargs: Any) -> Any:
                used.append(self.use_proxy)
                if not self.use_proxy:
                    raise httpx.ConnectError("direct path is dead")
                return make_response(200, text="ok")

        monkeypatch.setattr(hc, "_SYSTEM_PROXY", "http://127.0.0.1:7897")
        monkeypatch.setattr(
            hc, "_get_sync_client", lambda *, use_proxy=False: FakeClient(use_proxy)
        )

        response = request(
            "GET",
            "https://example.test/a",
            timeout=5,
            policy=RetryPolicy(attempts=2, backoff=0),
        )

        assert response.status_code == 200
        assert used == [False, True]

    async def test_async_second_attempt_switches_transport(
        self, monkeypatch: Any
    ) -> None:
        import xiaozu_bot.utils.http_client as hc

        used: list[bool] = []

        class FakeClient:
            def __init__(self, use_proxy: bool) -> None:
                self.use_proxy = use_proxy

            async def request(self, method: str, url: str, **kwargs: Any) -> Any:
                used.append(self.use_proxy)
                if not self.use_proxy:
                    raise httpx.ConnectTimeout("direct path is dead")
                return httpx.Response(200, content=b"ok")

        monkeypatch.setattr(hc, "_SYSTEM_PROXY", "http://127.0.0.1:7897")

        async def fake_client(*, use_proxy: bool = False) -> Any:
            return FakeClient(use_proxy)

        monkeypatch.setattr(hc, "_get_async_client", fake_client)

        response = await async_request(
            "GET",
            "https://example.test/a",
            timeout=5,
            policy=RetryPolicy(attempts=2, backoff=0),
        )

        assert response.content == b"ok"
        assert used == [False, True]

    def test_proxy_hosts_try_proxy_first(self, monkeypatch: Any) -> None:
        import xiaozu_bot.utils.http_client as hc

        monkeypatch.setattr(hc, "_SYSTEM_PROXY", "http://127.0.0.1:7897")

        assert hc._transport_plan(
            "https://levelthumbs.prevter.me/thumbnail/1", hc.TransportMode.AUTO
        ) == (True, False)
        assert hc._transport_plan(
            "http://www.boomlings.com/database/x", hc.TransportMode.AUTO
        ) == (False, True)

    def test_proxy_only_never_falls_back(self, monkeypatch: Any) -> None:
        """Sheets 请求必须永远走代理，断掉也不能改走直连。"""
        import xiaozu_bot.utils.http_client as hc

        monkeypatch.setattr(hc, "_SYSTEM_PROXY", "http://127.0.0.1:7897")

        plan = hc._transport_plan(
            "https://sheets.googleapis.com/v4/spreadsheets",
            hc.TransportMode.PROXY_ONLY,
        )

        assert plan == (True,)

    def test_remembered_transport_goes_first(self, monkeypatch: Any) -> None:
        import xiaozu_bot.utils.http_client as hc

        monkeypatch.setattr(hc, "_SYSTEM_PROXY", "http://127.0.0.1:7897")
        hc._remember_transport("www.boomlings.com", True)

        assert hc._transport_plan(
            "http://www.boomlings.com/database/x", hc.TransportMode.AUTO
        ) == (True, False)

    def test_no_system_proxy_means_single_transport(self, monkeypatch: Any) -> None:
        import xiaozu_bot.utils.http_client as hc

        monkeypatch.setattr(hc, "_SYSTEM_PROXY", None)

        assert hc._transport_plan(
            "https://levelthumbs.prevter.me/x", hc.TransportMode.AUTO
        ) == (False,)


class TestForbiddenListener:
    @pytest.fixture
    def forbidden_calls(self) -> Any:
        calls: list[str] = []
        set_forbidden_listener(calls.append)
        try:
            yield calls
        finally:
            set_forbidden_listener(None)

    def test_boomlings_403_notifies(
        self, stub_httpx: Any, forbidden_calls: list[str]
    ) -> None:
        url = "http://www.boomlings.com/database/getGJLevels21.php"
        stub_httpx.post(url, httpx.Response(403))

        response = request("POST", url, timeout=5)

        assert response.status_code == 403
        assert forbidden_calls == [f"POST {url}"]

    async def test_async_boomlings_403_notifies(
        self, stub_httpx: Any, forbidden_calls: list[str]
    ) -> None:
        url = "http://www.boomlings.com/database/getGJLevels21.php"
        stub_httpx.post(url, httpx.Response(403))

        response = await async_request("POST", url, timeout=5)

        assert response.status_code == 403
        assert forbidden_calls == [f"POST {url}"]

    def test_non_boomlings_403_is_ignored(
        self, stub_httpx: Any, forbidden_calls: list[str]
    ) -> None:
        url = "https://example.test/a"
        stub_httpx.get(url, httpx.Response(403))

        request("GET", url, timeout=5)

        assert forbidden_calls == []

    def test_boomlings_200_is_ignored(
        self, stub_httpx: Any, forbidden_calls: list[str]
    ) -> None:
        url = "http://www.boomlings.com/database/getGJLevels21.php"
        stub_httpx.post(url, httpx.Response(200, content=b"ok"))

        request("POST", url, timeout=5)

        assert forbidden_calls == []


class TestSystemSocksShield:
    def test_sets_no_proxy_without_duplicating_existing_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NO_PROXY", "localhost, geometrydash.eu")

        http_client._shield_plain_clients_from_system_socks()
        http_client._shield_plain_clients_from_system_socks()

        assert os.environ["NO_PROXY"] == (
            "localhost,geometrydash.eu,history.geometrydash.eu"
        )

    def test_populates_no_proxy_when_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NO_PROXY", raising=False)

        http_client._shield_plain_clients_from_system_socks()

        assert os.environ["NO_PROXY"] == "history.geometrydash.eu,geometrydash.eu"
