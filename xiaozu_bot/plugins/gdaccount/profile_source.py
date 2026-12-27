"""Profile data fetching layer for *gdprofile (synced service + local import).

Reuses gdaccount's owner hashing, service auth, profile selection, and
read_model normalization without altering existing B50, search, or profile
management behavior. All HTTP and disk reads should be executed in worker
threads (for example via asyncio.to_thread).
"""

from __future__ import annotations

import copy
import hashlib
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from . import profile_model, read_model, remote
from .state import store

QUERY_TIMEOUT = 10.0
ACTIVITY_TIMEOUT = 10.0
SUMMARY_TIMEOUT = 3.0
DEFAULT_CACHE_SIZE = 4


class ServiceAuthError(remote.ServiceError):
    """Raised when the profile service rejects Bot credentials (HTTP 401)."""


class ServiceBusyError(remote.ServiceError):
    """Raised when the profile service heavy slot is saturated (HTTP 503)."""

    def __init__(self, message: str, *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class FullRefreshRequiredError(remote.ServiceError):
    """Raised when /v1/bot/changes requires a full /v1/bot/query (HTTP 409)."""


class SelectionChangedError(remote.ServiceError):
    """Raised when the caller switched active profiles while fetching."""


def _current_env_url() -> str:
    return os.getenv("GD_PROFILE_URL", "").rstrip("/")


def _parse_retry_after(header: str | None) -> int | None:
    if not header:
        return None
    text = header.strip()
    if text.isascii() and text.isdigit():
        return int(text)
    return None


def service_request(
    owner: str,
    action: str,
    *,
    timeout: float = QUERY_TIMEOUT,
    **fields: Any,
) -> dict[str, Any]:
    """Call /v1/bot/<action> preserving 401/404/409/503 semantics."""
    url = _current_env_url()
    token = os.getenv("GD_BOT_TOKEN", "")
    if url not in (remote.LOCAL_URL, remote.TUNNEL_URL) or len(token) < 32 or not token.isascii():
        raise remote.ServiceError("同步服务尚未配置。")
    user = hashlib.sha256(owner.encode()).hexdigest()
    with httpx.Client(
        timeout=timeout, trust_env=False, follow_redirects=False
    ) as client:
        response = client.post(
            f"{url}/v1/bot/{action}",
            headers={
                "Authorization": "Bearer " + token,
                "Accept-Encoding": "gzip",
            },
            json={"user": user, **fields},
        )
    if response.status_code == 200:
        payload = response.json()
        if not isinstance(payload, dict):
            raise remote.ServiceError(remote.UNAVAILABLE)
        return payload
    if response.status_code == 401:
        raise ServiceAuthError("同步服务鉴权失败。")
    if response.status_code == 404:
        raise remote.Missing("记录不存在或已过期。请重新配对或查看 *gdprofiles。")
    if response.status_code == 409:
        raise FullRefreshRequiredError("需要重新同步完整档案。")
    if response.status_code == 503:
        raise ServiceBusyError(
            remote.UNAVAILABLE,
            retry_after=_parse_retry_after(response.headers.get("Retry-After")),
        )
    raise remote.ServiceError(remote.UNAVAILABLE)


class QueryViewCache:
    """Bounded in-memory cache of raw /v1/bot/query views isolated by (env, owner, profile)."""

    def __init__(self, max_entries: int = DEFAULT_CACHE_SIZE) -> None:
        self._max_entries = max(1, max_entries)
        self._entries: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, env_url: str, owner: str, profile_id: str) -> dict[str, Any] | None:
        key = (env_url, owner, profile_id)
        with self._lock:
            value = self._entries.get(key)
            if value is None:
                return None
            self._entries.move_to_end(key)
        # Stored snapshots are replaced, never mutated.
        return copy.deepcopy(value)

    def put(
        self, env_url: str, owner: str, profile_id: str, view: Mapping[str, Any]
    ) -> None:
        key = (env_url, owner, profile_id)
        snapshot = copy.deepcopy(dict(view))
        with self._lock:
            self._entries[key] = snapshot
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def evict(self, env_url: str, owner: str, profile_id: str) -> None:
        with self._lock:
            self._entries.pop((env_url, owner, profile_id), None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


@dataclass(frozen=True)
class FetchedProfileBundle:
    """Normalized account input plus optional activity payload before stat aggregation."""

    account: profile_model.NormalizedAccountInput
    activity_view: dict[str, Any] | None
    activity_degraded_reason: str | None = None
    used_incremental_changes: bool = False
    refreshed_after_409: bool = False
    display_device: str | None = None


def _validate_activity_view(
    payload: Any, expected_profile: str
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise TypeError("Invalid activity payload")
    if payload.get("schemaVersion", 1) != 1 or payload.get("profile") != expected_profile:
        raise ValueError("Unexpected activity profile or version")
    return dict(payload)


def fetch_service_profile(
    owner: str,
    profile_id: str,
    *,
    requester: Callable[..., dict[str, Any]] = service_request,
    cache: QueryViewCache | None = None,
    include_activity: bool = False,
    activity_window: str = profile_model.EXPECTED_ACTIVITY_WINDOW,
    env_url: str | None = None,
    verify_selection: Callable[[], str | None] | None = None,
) -> FetchedProfileBundle:
    """Fetch a synced profile via /v1/bot/query (or /v1/bot/changes) then /v1/bot/activity.

    Query and activity requests are always issued sequentially because the
    server guards both endpoints with a single heavy-query semaphore.
    """
    env = _current_env_url() if env_url is None else env_url
    cached = cache.get(env, owner, profile_id) if cache is not None else None
    used_changes = False
    refreshed_after_409 = False
    raw_view: dict[str, Any] | None = None

    if cached is not None and isinstance(cached.get("cursor"), str) and cached["cursor"]:
        try:
            patch = requester(
                owner,
                "changes",
                timeout=QUERY_TIMEOUT,
                profile=profile_id,
                since=cached["cursor"],
            )
            raw_view = read_model.apply_changes(cached, patch)
            used_changes = True
        except FullRefreshRequiredError:
            if cache is not None:
                cache.evict(env, owner, profile_id)
            refreshed_after_409 = True
        except ValueError:
            # Cursor mismatch or active device change: drop cache and reload full view.
            if cache is not None:
                cache.evict(env, owner, profile_id)
            refreshed_after_409 = True
        except (ServiceAuthError, remote.Missing):
            if cache is not None:
                cache.evict(env, owner, profile_id)
            raise

    if raw_view is None:
        try:
            raw_view = requester(
                owner, "query", timeout=QUERY_TIMEOUT, profile=profile_id
            )
        except (ServiceAuthError, remote.Missing):
            if cache is not None:
                cache.evict(env, owner, profile_id)
            raise

    try:
        account = profile_model.normalize_service_query(raw_view, profile_id)
    except (KeyError, ValueError, TypeError):
        if cache is not None:
            cache.evict(env, owner, profile_id)
        raise

    if cache is not None:
        cache.put(env, owner, profile_id, raw_view)

    activity_view: dict[str, Any] | None = None
    activity_degraded_reason: str | None = None
    if include_activity:
        try:
            raw_activity = requester(
                owner,
                "activity",
                timeout=ACTIVITY_TIMEOUT,
                profile=profile_id,
                window=activity_window,
            )
            activity_view = _validate_activity_view(raw_activity, profile_id)
            cursor = activity_view.get("cursor")
            if not isinstance(cursor, str) or not cursor:
                activity_view = None
                activity_degraded_reason = "missing_cursor"
            elif cursor != raw_view.get("cursor"):
                # One catch-up read only. Never mix totals and deltas across revisions.
                activity_view = None
                fresh = requester(owner, "query", timeout=QUERY_TIMEOUT, profile=profile_id)
                account = profile_model.normalize_service_query(fresh, profile_id)
                raw_view = fresh
                if cache is not None:
                    cache.put(env, owner, profile_id, fresh)
                used_changes = False
                if fresh.get("cursor") == cursor:
                    activity_view = raw_activity
                else:
                    activity_degraded_reason = "cursor_mismatch"
        except (ServiceAuthError, remote.Missing):
            # Per ACTIVITY_API.md: never serve stale cached profile on 401/404.
            if cache is not None:
                cache.evict(env, owner, profile_id)
            raise
        except ServiceBusyError:
            activity_view = None
            activity_degraded_reason = "activity_busy"
        except (
            remote.ServiceError,
            httpx.HTTPError,
            KeyError,
            ValueError,
            TypeError,
        ):
            activity_view = None
            activity_degraded_reason = "activity_unavailable"

    if verify_selection is not None and verify_selection() != profile_id:
        raise SelectionChangedError("当前选用的档案已切换，请重试。")

    return FetchedProfileBundle(
        account=account,
        display_device=(raw_view.get("display") or {}).get("device"),
        activity_view=activity_view,
        activity_degraded_reason=activity_degraded_reason,
        used_incremental_changes=used_changes,
        refreshed_after_409=refreshed_after_409,
    )


def fetch_summary_timestamps(
    owner: str,
    profile_id: str,
    *,
    requester: Callable[..., dict[str, Any]] = service_request,
) -> dict[str, str | None]:
    """Read v7 history timestamps via lightweight /v1/bot/summary without heavy-slot usage."""
    view = requester(
        owner, "summary", timeout=SUMMARY_TIMEOUT, profile=profile_id
    )
    read_model._check_view(view, profile_id)
    return {
        "firstBaselineAt": view.get("firstBaselineAt")
        if isinstance(view.get("firstBaselineAt"), str)
        else None,
        "historyAvailableAt": view.get("historyAvailableAt")
        if isinstance(view.get("historyAvailableAt"), str)
        else None,
        "lastDiskAt": view.get("lastDiskAt")
        if isinstance(view.get("lastDiskAt"), str)
        else None,
    }


def load_profile_bundle(
    owner: str,
    *,
    include_activity: bool = False,
    activity_window: str = profile_model.EXPECTED_ACTIVITY_WINDOW,
    requester: Callable[..., dict[str, Any]] = service_request,
    cache: QueryViewCache | None = None,
) -> FetchedProfileBundle | None:
    """Load the active profile (synced or local import) under the owner lock."""
    with remote._locks[hash(owner) % len(remote._locks)]:
        if remote.selected.read_only:
            raise remote.ServiceError(remote.UNAVAILABLE)
        profile_id = remote.selected.lookup(owner)
        if profile_id is None:
            local = None if store.profiles.read_only else store.profiles.lookup(owner)
            if not local:
                return None
            return FetchedProfileBundle(
                account=profile_model.normalize_local_profile(local),
                activity_view=None,
                activity_degraded_reason=None,
            )
        return fetch_service_profile(
            owner,
            profile_id,
            requester=requester,
            cache=cache,
            include_activity=include_activity,
            activity_window=activity_window,
            verify_selection=lambda: remote.selected.lookup(owner),
        )


def load_profile_view_model(
    owner: str,
    *,
    catalog: profile_model.CatalogSnapshot | None = None,
    denominators: profile_model.DemonDenominators | None = None,
    include_activity: bool = False,
    activity_window: str = profile_model.EXPECTED_ACTIVITY_WINDOW,
    requester: Callable[..., dict[str, Any]] = service_request,
    cache: QueryViewCache | None = None,
    include_level_cache: bool = False,
) -> profile_model.ProfileViewModel | None:
    """Fetch the active profile and build the render-ready ProfileViewModel."""
    bundle = load_profile_bundle(
        owner,
        include_activity=include_activity,
        activity_window=activity_window,
        requester=requester,
        cache=cache,
    )
    if bundle is None:
        return None
    return build_view(bundle, catalog, denominators, include_level_cache)


def build_view(
    bundle: FetchedProfileBundle,
    catalog: profile_model.CatalogSnapshot | None = None,
    denominators: profile_model.DemonDenominators | None = None,
    include_level_cache: bool = False,
) -> profile_model.ProfileViewModel:
    snapshot = (
        catalog
        if catalog is not None
        else profile_model.load_local_catalog(include_level_cache=include_level_cache)
    )
    if denominators is None:
        from ..gdlevelsearch.api import demon_totals

        totals = demon_totals.snapshot()
        if totals is not None:
            denominators = profile_model.DemonDenominators(
                classic=totals.classic, plat=totals.plat, as_of=totals.as_of,
            )
    return profile_model.build_profile_model(
        bundle.account,
        snapshot,
        denominators=denominators,
        activity_view=bundle.activity_view,
        activity_degraded_reason=bundle.activity_degraded_reason,
    )
