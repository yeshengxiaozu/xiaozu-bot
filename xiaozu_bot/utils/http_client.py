"""Shared HTTP clients and bounded retry policies.

Deliberately lives in utils so plugins can share HTTP clients without pulling
in each other's package initialization side effects.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse
from urllib.request import getproxies

import httpx
from nonebot import logger


def _detect_system_proxy() -> str | None:
    """Capture the system proxy before NO_PROXY is set below.

    On macOS (and Windows), urllib.getproxies() returns only environment proxy
    vars once NO_PROXY is set, skipping OS-level HTTP/SOCKS proxy configs.
    Capturing the HTTP proxy here lets httpx keep using Clash explicitly while
    the shield below keeps websockets off the OS SOCKS proxy.
    """
    try:
        proxies = getproxies()
    except Exception:
        return None
    return proxies.get("https") or proxies.get("http") or None


def _shield_plain_clients_from_system_socks() -> None:
    """Keep websockets (QQ adapter) off the OS-level SOCKS proxy.

    With NO_PROXY populated in os.environ, urllib.request.getproxies() skips
    macOS sysconf / Windows registry where Clash advertises a SOCKS proxy that
    makes websockets fail with ``ImportError: ... requires python-socks``.
    Must run strictly after _detect_system_proxy().
    """
    if not os.environ.get("NO_PROXY", "").strip():
        os.environ["NO_PROXY"] = "localhost"


_SYSTEM_PROXY = _detect_system_proxy()
_shield_plain_clients_from_system_socks()
# Hosts registered by callers as preferring the proxy on AUTO mode. Everything
# else starts direct so bulk traffic does not needlessly share the proxy pool.
_proxy_hosts: set[str] = set()
_proxy_hosts_lock = threading.Lock()


def register_proxy_host(host: str) -> None:
    """Prefer the system proxy first for ``host`` under TransportMode.AUTO."""
    normalized = host.strip().lower()
    if normalized:
        with _proxy_hosts_lock:
            _proxy_hosts.add(normalized)


def unregister_proxy_host(host: str) -> None:
    """Remove ``host`` from the proxy-preferred set."""
    normalized = host.strip().lower()
    if normalized:
        with _proxy_hosts_lock:
            _proxy_hosts.discard(normalized)

# How long a host keeps the transport that last worked for it. Prevents a dead
# path from costing a full connect timeout on every request for minutes after
# the failure, while still re-probing often enough to notice a TUN toggle.
TRANSPORT_MEMORY_TTL = 300.0
_transport_memory: dict[str, tuple[bool, float]] = {}
_transport_memory_lock = threading.Lock()


class TransportMode:
    """How a request chooses between direct and proxied egress.

    ``AUTO`` alternates between the preferred and the other transport, so one
    attempt never dies on a path the previous attempt already proved dead.
    ``PROXY_ONLY`` is for hosts that are unreachable without the proxy (the
    Google Sheets API); it never falls back to direct.
    """

    AUTO = "auto"
    PROXY_ONLY = "proxy"
    DIRECT_ONLY = "direct"


def system_proxy() -> str | None:
    """The HTTP proxy captured at import time, if any."""
    return _SYSTEM_PROXY


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _remember_transport(host: str, use_proxy: bool) -> None:
    if not host:
        return
    with _transport_memory_lock:
        _transport_memory[host] = (use_proxy, time.monotonic())


def _recall_transport(host: str) -> bool | None:
    if not host:
        return None
    with _transport_memory_lock:
        entry = _transport_memory.get(host)
    if entry is None:
        return None
    use_proxy, stamp = entry
    if time.monotonic() - stamp > TRANSPORT_MEMORY_TTL:
        return None
    return use_proxy


def reset_transport_state() -> None:
    """Forget every remembered transport. Tests and config reloads use this."""
    with _transport_memory_lock:
        _transport_memory.clear()


def _transport_plan(url: str, mode: str) -> tuple[bool, ...]:
    """Ordered transports to try; the first entry is the preferred one."""
    if mode == TransportMode.PROXY_ONLY:
        if _SYSTEM_PROXY:
            return (True,)
        logger.warning(
            "[http] proxy-only request but no system proxy is configured; "
            "falling back to direct: {}",
            safe_url(url),
        )
        return (False,)
    if mode == TransportMode.DIRECT_ONLY:
        return (False,)

    host = _host_of(url)
    with _proxy_hosts_lock:
        preferred = host in _proxy_hosts
    remembered = _recall_transport(host)
    if remembered is not None:
        preferred = remembered
    if not _SYSTEM_PROXY:
        return (False,)
    return (preferred, not preferred)


def _needs_proxy(url: str) -> bool:
    """Preferred transport for a host (kept for callers that only ask this)."""
    return _transport_plan(url, TransportMode.AUTO)[0]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/151.0.0.0 Safari/537.36"
)
_SECRET_QUERY = re.compile(
    r"([?&](?:key|api[_-]?key|token|access_token)=)[^&#]+", re.IGNORECASE
)


def safe_url(url: str) -> str:
    """Hide query-string credentials in logs and user-facing errors."""
    return _SECRET_QUERY.sub(r"\1REDACTED", url)


HTTP_RETRY_ATTEMPTS = 3
HTTP_RETRY_BACKOFF = 0.5
HTTP_RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
_CLIENT_LIMITS = httpx.Limits(
    max_connections=32,
    max_keepalive_connections=16,
    keepalive_expiry=30,
)


class RemoteServiceError(RuntimeError):
    """Base class for transport failures that callers may handle."""


class ServiceUnavailable(httpx.HTTPError, RemoteServiceError):
    """The request could not succeed after the configured retry budget."""


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = HTTP_RETRY_ATTEMPTS
    backoff: float = HTTP_RETRY_BACKOFF
    retry_statuses: frozenset[int] = HTTP_RETRY_STATUS_CODES


DEFAULT_POLICY = RetryPolicy()

_sync_client_lock = threading.Lock()
_sync_clients: dict[bool, httpx.Client] = {}
_sync_custom_clients: set[httpx.Client] = set()
_async_clients: dict[tuple[int, bool], httpx.AsyncClient] = {}
_async_client_lock = asyncio.Lock()


@dataclass(frozen=True)
class ForbiddenEvent:
    """Context delivered to registered HTTP 403 listeners."""

    method: str
    url: str
    response: httpx.Response
    use_proxy: bool | None


ForbiddenListener = Callable[[ForbiddenEvent], None]
_forbidden_listeners_lock = threading.Lock()
_forbidden_listeners: dict[str, list[ForbiddenListener]] = {}


def register_forbidden_listener(host: str, listener: ForbiddenListener) -> None:
    """Register a thread-safe callback for HTTP 403 responses from ``host``.

    Matching is by exact host or subdomain suffix (e.g. ``example.com`` matches
    ``www.example.com``). Listeners may be invoked from worker threads.
    """
    key = host.strip().lower().lstrip(".")
    if not key:
        return
    with _forbidden_listeners_lock:
        bucket = _forbidden_listeners.setdefault(key, [])
        if listener not in bucket:
            bucket.append(listener)


def unregister_forbidden_listener(host: str, listener: ForbiddenListener) -> None:
    """Remove a previously registered HTTP 403 listener for ``host``."""
    key = host.strip().lower().lstrip(".")
    if not key:
        return
    with _forbidden_listeners_lock:
        bucket = _forbidden_listeners.get(key)
        if not bucket:
            return
        if listener in bucket:
            bucket.remove(listener)
        if not bucket:
            _forbidden_listeners.pop(key, None)


def _host_matches(host: str, pattern: str) -> bool:
    return host == pattern or host.endswith("." + pattern)


def _notify_forbidden(
    method: str, url: str, response: httpx.Response, *, use_proxy: bool | None
) -> None:
    if response.status_code != 403:
        return
    host = _host_of(url)
    if not host:
        return
    with _forbidden_listeners_lock:
        matched = [
            listener
            for pattern, bucket in _forbidden_listeners.items()
            if _host_matches(host, pattern)
            for listener in bucket
        ]
    if not matched:
        return
    event = ForbiddenEvent(
        method=method, url=url, response=response, use_proxy=use_proxy
    )
    for listener in matched:
        try:
            listener(event)
        except Exception:
            logger.exception("[http] forbidden listener failed")


def _new_sync_client(
    *,
    verify: str | bool = True,
    trust_env: bool = False,
    use_proxy: bool = False,
) -> httpx.Client:
    proxy = _SYSTEM_PROXY if use_proxy else None
    return httpx.Client(
        proxy=proxy,
        verify=verify,
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
        limits=_CLIENT_LIMITS,
        trust_env=trust_env and proxy is None,
    )


def _get_sync_client(*, use_proxy: bool = False) -> httpx.Client:
    with _sync_client_lock:
        client = _sync_clients.get(use_proxy)
        if client is None:
            client = _new_sync_client(use_proxy=use_proxy)
            _sync_clients[use_proxy] = client
        return client


async def _get_async_client(*, use_proxy: bool = False) -> httpx.AsyncClient:
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, use_proxy)
    client = _async_clients.get(key)
    if client is None:
        async with _async_client_lock:
            client = _async_clients.get(key)
            if client is None:
                kwargs: dict[str, Any] = {
                    "headers": {"User-Agent": USER_AGENT},
                    "follow_redirects": True,
                    "limits": _CLIENT_LIMITS,
                    "trust_env": False,
                }
                if use_proxy and _SYSTEM_PROXY:
                    kwargs["proxy"] = _SYSTEM_PROXY
                client = httpx.AsyncClient(**kwargs)
                _async_clients[key] = client
    return client


class RequestSession:
    """Requests-like facade backed by one reusable httpx client."""

    def __init__(
        self, *, verify: str | bool = True, trust_env: bool = False
    ) -> None:
        self._client = _new_sync_client(verify=verify, trust_env=trust_env)
        with _sync_client_lock:
            _sync_custom_clients.add(self._client)

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        timeout = kwargs.pop("timeout", None)
        if timeout is None:
            raise TypeError("RequestSession.get() missing required 'timeout'")
        return request("GET", url, timeout=timeout, client=self._client, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        timeout = kwargs.pop("timeout", None)
        if timeout is None:
            raise TypeError("RequestSession.post() missing required 'timeout'")
        return request("POST", url, timeout=timeout, client=self._client, **kwargs)

    def close(self) -> None:
        with _sync_client_lock:
            _sync_custom_clients.discard(self._client)
        self._client.close()


def _should_retry(method: str, allow_retry: bool) -> bool:
    return allow_retry or method.upper() in _IDEMPOTENT_METHODS


def request(
    method: str,
    url: str,
    *,
    timeout: float,
    policy: RetryPolicy = DEFAULT_POLICY,
    allow_retry: bool = False,
    client: httpx.Client | None = None,
    mode: str = TransportMode.AUTO,
    **kwargs: Any,
) -> httpx.Response:
    """Perform a bounded synchronous request using a reusable httpx client.

    Each attempt uses the next transport from :func:`_transport_plan`, so a
    request can survive the direct path being broken (TUN on, node down) or the
    proxy being the broken one, without the caller knowing which it needed.
    """
    method = method.upper()
    attempts = max(1, policy.attempts if _should_retry(method, allow_retry) else 1)
    plan = (False,) if client is not None else _transport_plan(url, mode)
    host = _host_of(url)
    last_error: BaseException | None = None

    for attempt in range(1, attempts + 1):
        use_proxy = plan[(attempt - 1) % len(plan)]
        transport = client or _get_sync_client(use_proxy=use_proxy)
        try:
            response = transport.request(method, url, timeout=timeout, **kwargs)
        except httpx.HTTPError as exc:
            last_error = exc
            logger.warning(
                f"[http] {method} {safe_url(url)} transport failure "
                f"{attempt}/{attempts}: {type(exc).__name__}"
            )
        else:
            _notify_forbidden(method, url, response, use_proxy=None if client else use_proxy)
            if response.status_code not in policy.retry_statuses:
                # Never overwrite global transport memory from custom clients
                # or retryable error responses.
                if client is None:
                    _remember_transport(host, use_proxy)
                return response
            last_error = RuntimeError(f"HTTP {response.status_code}")
            logger.warning(
                f"[http] {method} {safe_url(url)} retryable status "
                f"{response.status_code} ({attempt}/{attempts})"
            )

        if attempt < attempts:
            time.sleep(policy.backoff * attempt)

    raise ServiceUnavailable(
        f"{method} {safe_url(url)} failed after {attempts} attempts"
    ) from last_error


async def async_request(
    method: str,
    url: str,
    *,
    timeout: float,
    policy: RetryPolicy = DEFAULT_POLICY,
    retry_if: Callable[[httpx.Response], bool] | None = None,
    allow_retry: bool = False,
    mode: str = TransportMode.AUTO,
    **kwargs: Any,
) -> httpx.Response:
    """Perform a bounded async request using a reusable httpx client."""
    method = method.upper()
    should_retry = _should_retry(method, allow_retry) or retry_if is not None
    attempts = max(1, policy.attempts if should_retry else 1)
    plan = _transport_plan(url, mode)
    host = _host_of(url)
    last_error: BaseException | None = None

    for attempt in range(1, attempts + 1):
        use_proxy = plan[(attempt - 1) % len(plan)]
        client = await _get_async_client(use_proxy=use_proxy)
        try:
            response = await client.request(
                method,
                url,
                timeout=timeout,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            last_error = exc
            logger.warning(
                f"[http] {method} {safe_url(url)} transport failure "
                f"{attempt}/{attempts}: {type(exc).__name__}"
            )
        else:
            _notify_forbidden(method, url, response, use_proxy=use_proxy)
            retry_response = response.status_code in policy.retry_statuses or (
                retry_if is not None and retry_if(response)
            )
            if not retry_response:
                _remember_transport(host, use_proxy)
                return response
            last_error = RuntimeError(f"HTTP {response.status_code}")
            logger.warning(
                f"[http] {method} {safe_url(url)} retryable status "
                f"{response.status_code} ({attempt}/{attempts})"
            )

            if attempt == attempts:
                break

        if attempt < attempts:
            await asyncio.sleep(policy.backoff * attempt)

    raise ServiceUnavailable(
        f"{method} {safe_url(url)} failed after {attempts} attempts"
    ) from last_error


def close_sync_client() -> None:
    """Close shared and custom synchronous clients."""
    with _sync_client_lock:
        clients = list(_sync_custom_clients)
        _sync_custom_clients.clear()
        clients.extend(_sync_clients.values())
        _sync_clients.clear()
    for client in clients:
        client.close()


async def close_async_clients() -> None:
    """Close all async clients associated with active event loops."""
    async with _async_client_lock:
        clients = list(_async_clients.values())
        _async_clients.clear()
    for client in clients:
        await client.aclose()
