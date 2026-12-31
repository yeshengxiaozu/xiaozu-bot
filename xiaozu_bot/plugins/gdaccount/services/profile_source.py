"""Profile data fetching layer for *gdprofile (synced service + local import).

Reuses gdaccount's owner hashing, service auth, profile selection, and
read_model normalization without altering existing B50, search, or profile
management behavior. All HTTP and disk reads should be executed in worker
threads (for example via asyncio.to_thread).
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import os
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from nonebot import logger

from ..models import profile_model, read_model
from ..storage.state import store
from . import remote

QUERY_TIMEOUT = 10.0
ACTIVITY_TIMEOUT = 10.0
SUMMARY_TIMEOUT = 3.0
DEFAULT_CACHE_SIZE = 8
DEFAULT_DISK_CACHE_SIZE = 64
DEFAULT_503_RETRY_WAIT = 1.0
MIN_503_RETRY_WAIT = 0.5
MAX_503_RETRY_WAIT = 4.0

_sleep = time.sleep


class ServiceAuthError(remote.ServiceError):
    """Raised when the profile service rejects Bot credentials (HTTP 401)."""


class ServiceBusyError(remote.ServiceError):
    """Raised when the profile service heavy slot is saturated (HTTP 503)."""

    def __init__(self, message: str, *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class CorrectionConflictError(remote.ServiceError):
    def __init__(self, code, detail) -> None:
        self.code = code
        self.detail = detail
        super().__init__(detail)


class CorrectionValidationError(remote.ServiceError):
    pass


def fetch_level_detail(owner, profile, level):
    view = service_request(owner, "level", profile=profile, level=level)
    if view.get("schemaVersion", 1) != 1 or view.get("profile") != profile or view.get("level") != level or "raw" not in view:
        raise remote.ServiceError("单关数据不匹配，请稍后重试。")
    return view


def submit_level_correction(owner, profile, level, patch):
    if not patch or set(patch) - {"normal", "excluded", "solo"}:
        raise CorrectionValidationError("修正内容无效。")
    result = service_request(owner, "correct", profile=profile, level=level, **patch)
    if result.get("ok") is not True:
        raise remote.ServiceError("写入结果未知，请先查询关卡。")
    remote._evict_profile_cache(owner, profile)


def fetch_local_level_detail(owner: str, level: Mapping[str, Any]) -> dict[str, Any]:
    """Read raw + corrected state for one level in the caller's local import."""
    if store.profiles.read_only:
        raise remote.ServiceError("导入档暂不可用，请稍后再试。")
    local = store.profiles.lookup(owner)
    if not local:
        raise remote.Missing("本地导入档不存在或已清除。")
    from ..storage import config_store

    key = f"{level['namespace']}:{level['id']}"
    rec = (local.get("levels") or {}).get(key) or {}
    sources = rec.get("sources") if isinstance(rec.get("sources"), Mapping) else None
    raw_normal_val = (
        sources["normal"].get("normal_percent")
        if sources is not None and isinstance(sources.get("normal"), Mapping)
        else rec.get("normal_percent")
    )
    raw_normal = profile_model._extract_int_field(raw_normal_val, minimum=0, maximum=100)
    raw_practice = profile_model._extract_int_field(
        rec.get("practice_percent"), minimum=0, maximum=100
    )
    raw_completed = bool(rec.get("completed"))
    corr = config_store.prefs_store.get_local_corrections(owner).get(key) or {}
    corr_normal = corr.get("normal")
    if type(corr_normal) is not int or not (0 <= corr_normal <= 99):
        corr_normal = None
    corr_solo = bool(corr.get("solo"))
    completed, excluded, effective_normal, _ = read_model.local_correction_effect(
        raw_completed, raw_normal, corr
    )
    return {
        "schemaVersion": 1,
        "profile": None,
        "level": {"namespace": level["namespace"], "id": level["id"]},
        "raw": {
            "normal": raw_normal,
            "practice": raw_practice,
            "completed": raw_completed,
        },
        "correction": {"normal": corr_normal, "practice": None, "solo": corr_solo},
        "excluded": excluded,
        "normal": effective_normal,
        "completed": completed,
    }


def submit_local_level_correction(
    owner: str, level: Mapping[str, Any], patch: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate and persist a level correction on a local import (server-equivalent rules)."""
    if not patch or set(patch) - {"normal", "excluded", "solo"}:
        raise CorrectionValidationError("修正内容无效。")
    from ..storage import config_store

    key = f"{level['namespace']}:{level['id']}"
    if profile_model.parse_original_key(key) is None:
        raise CorrectionValidationError("修正参数不合法，请检查关卡和百分比。")
    state = fetch_local_level_detail(owner, level)
    raw = state["raw"]
    patch_excluded = patch.get("excluded") if "excluded" in patch else None
    excluded = state["excluded"] if patch_excluded is None else bool(patch_excluded)
    updated = dict(state["correction"])
    if patch_excluded is not None and not raw["completed"] and not state["excluded"]:
        raise CorrectionConflictError("not_completed", "没有有效通关证据。")
    if excluded:
        updated["solo"] = False
    elif raw["completed"] and (patch_excluded is False or patch.get("solo") is True):
        updated["normal"] = None

    if "normal" in patch:
        value = patch["normal"]
        if value is not None:
            if type(value) is not int or not (0 <= value <= 99):
                raise CorrectionValidationError("修正参数不合法，请检查关卡和百分比。")
            restoring = patch_excluded is False and not (
                bool(patch["solo"]) if patch.get("solo") is not None else updated["solo"]
            )
            if raw["completed"] and not excluded and not restoring:
                raise CorrectionConflictError(
                    "exclude_first", "该关卡已通关，下调普通 PB 需要同时取消通关。"
                )
            if raw["normal"] is None:
                raise CorrectionConflictError("normal_unknown", "原始普通 PB 未知。")
            if value >= raw["normal"]:
                raise CorrectionConflictError("normal_not_lower", "修正值必须低于原始普通 PB。")
        updated["normal"] = value

    if "solo" in patch and patch["solo"] is not None:
        solo_val = bool(patch["solo"])
        if solo_val and (excluded or not raw["completed"]):
            raise CorrectionConflictError("not_completed", "没有有效通关证据。")
        updated["solo"] = solo_val

    config_store.prefs_store.set_level_correction(
        config_store.profile_key(owner, None),
        key,
        excluded=excluded,
        normal=updated["normal"],
        solo=updated["solo"],
    )
    return {"ok": True}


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
    if httpx.Client is remote._REAL_HTTPX_CLIENT:
        response = remote._shared_http_client().post(
            f"{url}/v1/bot/{action}",
            headers={
                "Authorization": "Bearer " + token,
                "Accept-Encoding": "gzip",
            },
            json={"user": user, **fields},
            timeout=timeout,
        )
    else:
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
    if action == "correct" and response.status_code == 422:
        raise CorrectionValidationError("修正参数不合法，请检查关卡和百分比。")
    if action == "correct" and response.status_code == 409:
        code = response.json().get("detail")
        messages = {
            "not_completed": "没有有效通关证据。",
            "exclude_first": "该关卡已通关，下调普通 PB 需要同时取消通关。",
            "normal_unknown": "原始普通 PB 未知。",
            "normal_not_lower": "修正值必须低于原始普通 PB。",
            "practice_unknown": "原始练习记录未知。",
            "practice_not_lower": "修正值必须低于原始记录。",
        }
        raise CorrectionConflictError(code, messages.get(code, "档案状态已变化，请重新查询。"))
    if response.status_code == 409 and action == "changes":
        raise FullRefreshRequiredError("需要重新同步完整档案。")
    if response.status_code == 503:
        raise ServiceBusyError(
            remote.UNAVAILABLE,
            retry_after=_parse_retry_after(response.headers.get("Retry-After")),
        )
    raise remote.ServiceError(remote.UNAVAILABLE)


_COMPACT_JSON = json.JSONEncoder(separators=(",", ":"), ensure_ascii=False)


class QueryViewCache:
    """Bounded RAM LRU + optional gzip disk cache isolated by (env, owner, profile)."""

    def __init__(
        self,
        max_entries: int = DEFAULT_CACHE_SIZE,
        *,
        persist_dir: Path | None = None,
        max_disk_entries: int = DEFAULT_DISK_CACHE_SIZE,
    ) -> None:
        self._max_entries = max(1, max_entries)
        self._persist_dir = Path(persist_dir) if persist_dir is not None else None
        self._max_disk_entries = max(1, max_disk_entries)
        # Stores immutable (raw_view, normalized_account_or_None) pairs.
        self._entries: OrderedDict[
            tuple[str, str, str], tuple[dict[str, Any], profile_model.NormalizedAccountInput | None]
        ] = OrderedDict()
        self._lock = threading.Lock()
        # Striped per-key locks serialize concurrent fetch->merge->put for the same profile.
        self._generations = {}
        self._key_locks = [threading.RLock() for _ in range(64)]

    def lock_for(self, env_url: str, owner: str, profile_id: str) -> threading.RLock:
        digest = hashlib.sha256(f"{env_url}\0{owner}\0{profile_id}".encode()).digest()
        return self._key_locks[digest[0] % len(self._key_locks)]

    def _env_dir(self, env_url: str) -> Path | None:
        if self._persist_dir is None:
            return None
        env_tag = hashlib.sha256((env_url or "default").encode()).hexdigest()[:12]
        return self._persist_dir / env_tag

    def _disk_path(self, env_url: str, owner: str, profile_id: str) -> Path | None:
        env_dir = self._env_dir(env_url)
        if env_dir is None:
            return None
        key_hash = hashlib.sha256(f"{owner}\0{profile_id}".encode()).hexdigest()[:24]
        return env_dir / f"{key_hash}.json.gz"

    def _read_disk(self, path: Path, profile_id: str) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            with gzip.open(path, "rb") as fh:
                payload = json.loads(fh.read().decode("utf-8"))
            if (
                not isinstance(payload, dict)
                or payload.get("profile") != profile_id
                or not isinstance(payload.get("cursor"), str)
                or not payload["cursor"]
            ):
                return None
            try:
                os.utime(path, None)
            except OSError:
                pass
            return payload
        except (OSError, ValueError, EOFError) as exc:
            logger.debug(f"[gdprofile] query cache disk read skipped: {type(exc).__name__}")
            return None

    def _write_disk(self, env_url: str, owner: str, profile_id: str, snapshot: dict[str, Any]) -> None:
        path = self._disk_path(env_url, owner, profile_id)
        if path is None:
            return
        tmp_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            encoded = _COMPACT_JSON.encode(snapshot).encode("utf-8")
            fd, raw_tmp = tempfile.mkstemp(dir=path.parent, prefix=".qcache-", suffix=".tmp")
            tmp_path = Path(raw_tmp)
            try:
                with (
                    os.fdopen(fd, "wb") as raw_fh,
                    gzip.GzipFile(fileobj=raw_fh, mode="wb", compresslevel=1) as gz,
                ):
                    gz.write(encoded)
                try:
                    tmp_path.chmod(0o600)
                except OSError:
                    pass
                os.replace(tmp_path, path)
                tmp_path = None
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            self._prune_disk(path.parent)
        except OSError as exc:
            logger.debug(f"[gdprofile] query cache disk write skipped: {type(exc).__name__}")

    def _prune_disk(self, env_dir: Path) -> None:
        try:
            files = [p for p in env_dir.iterdir() if p.is_file() and p.name.endswith(".json.gz")]
            if len(files) <= self._max_disk_entries:
                return
            files.sort(key=lambda p: p.stat().st_mtime)
            for stale in files[: len(files) - self._max_disk_entries]:
                try:
                    stale.unlink()
                except OSError:
                    pass
        except OSError:
            return

    def _put_memory(
        self,
        key: tuple[str, str, str],
        snapshot: dict[str, Any],
        account: profile_model.NormalizedAccountInput | None = None,
    ) -> None:
        with self._lock:
            self._entries[key] = (snapshot, account)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def get(self, env_url: str, owner: str, profile_id: str) -> dict[str, Any] | None:
        key = (env_url, owner, profile_id)
        with self.lock_for(*key):
            entry = self._get_entry_locked(key)
            return copy.deepcopy(entry[0]) if entry is not None else None

    def _get_entry_locked(
        self, key: tuple[str, str, str]
    ) -> tuple[dict[str, Any], profile_model.NormalizedAccountInput | None] | None:
        env_url, owner, profile_id = key
        with self._lock:
            value = self._entries.get(key)
            if value is not None:
                self._entries.move_to_end(key)
                return value
        path = self._disk_path(env_url, owner, profile_id)
        if path is None:
            return None
        loaded = self._read_disk(path, profile_id)
        if loaded is None:
            return None
        self._put_memory(key, loaded, None)
        return (loaded, None)

    def generation(self, env_url, owner, profile_id):
        with self.lock_for(env_url, owner, profile_id):
            return self._generations.get((env_url, owner, profile_id), 0)

    def put(self, env_url, owner, profile_id, view, *, generation=None):
        key = (env_url, owner, profile_id)
        with self.lock_for(*key):
            if generation is not None and generation != self.generation(*key):
                return
            snapshot = copy.deepcopy(dict(view))
            self._put_memory(key, snapshot, None)
            if isinstance(snapshot.get("cursor"), str) and snapshot["cursor"]:
                self._write_disk(*key, snapshot)

    def _put_immutable_locked(
        self,
        key: tuple[str, str, str],
        snapshot: dict[str, Any],
        account: profile_model.NormalizedAccountInput,
        *,
        generation: int | None,
        write_disk: bool,
    ) -> None:
        if generation is not None and generation != self.generation(*key):
            return
        self._put_memory(key, snapshot, account)
        if write_disk and isinstance(snapshot.get("cursor"), str) and snapshot["cursor"]:
            self._write_disk(*key, snapshot)

    def evict(self, env_url: str, owner: str, profile_id: str) -> None:
        key = (env_url, owner, profile_id)
        with self.lock_for(*key):
            self._generations[key] = self.generation(*key) + 1
            with self._lock:
                self._entries.pop(key, None)
            path = self._disk_path(*key)
            if path is not None:
                try:
                    path.unlink()
                except OSError:
                    pass

    def clear(self, *, include_disk: bool = False) -> None:
        with self._lock:
            self._entries.clear()
        if include_disk and self._persist_dir is not None and self._persist_dir.exists():
            for path in self._persist_dir.rglob("*.json.gz"):
                try:
                    path.unlink()
                except OSError:
                    pass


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


def _call_with_503_retry(
    requester: Callable[..., dict[str, Any]],
    owner: str,
    action: str,
    *,
    timeout: float,
    **fields: Any,
) -> dict[str, Any]:
    """Retry once after a bounded Retry-After sleep when the service returns 503."""
    try:
        return requester(owner, action, timeout=timeout, **fields)
    except ServiceBusyError as exc:
        raw_wait = DEFAULT_503_RETRY_WAIT if exc.retry_after is None else float(exc.retry_after)
        wait = min(MAX_503_RETRY_WAIT, max(MIN_503_RETRY_WAIT, raw_wait))
        _sleep(wait)
        return requester(owner, action, timeout=timeout, **fields)


def fetch_service_profile(
    owner: str,
    profile_id: str,
    *,
    requester: Callable[..., dict[str, Any]] | None = None,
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
    req = service_request if requester is None else requester
    env = _current_env_url() if env_url is None else env_url
    key_tuple = (env, owner, profile_id)
    key_lock = cache.lock_for(*key_tuple) if cache is not None else nullcontext()
    with key_lock:
        generation = cache.generation(*key_tuple) if cache else None
        cached_entry = cache._get_entry_locked(key_tuple) if cache is not None else None
        cached = cached_entry[0] if cached_entry is not None else None
        cached_account = cached_entry[1] if cached_entry is not None else None
        used_changes = False
        refreshed_after_409 = False
        raw_view: dict[str, Any] | None = None
        account: profile_model.NormalizedAccountInput | None = None
        cursor_changed = True

        if cached is not None and isinstance(cached.get("cursor"), str) and cached["cursor"]:
            try:
                patch = _call_with_503_retry(
                    req,
                    owner,
                    "changes",
                    timeout=QUERY_TIMEOUT,
                    profile=profile_id,
                    since=cached["cursor"],
                )
                raw_view = read_model.apply_changes(cached, patch)
                used_changes = True
                if raw_view is cached and patch.get("cursor") == cached["cursor"]:
                    cursor_changed = False
                    if cached_account is not None:
                        account = cached_account
                elif cached_account is not None:
                    account = profile_model.patch_service_account(
                        cached_account, cached, raw_view, patch, profile_id
                    )
            except FullRefreshRequiredError:
                if cache is not None:
                    cache.evict(*key_tuple)
                refreshed_after_409 = True
            except ValueError:
                # Cursor mismatch or active device change: drop cache and reload full view.
                if cache is not None:
                    cache.evict(*key_tuple)
                refreshed_after_409 = True
            except (ServiceAuthError, remote.Missing):
                if cache is not None:
                    cache.evict(*key_tuple)
                raise

        if raw_view is None:
            generation = cache.generation(*key_tuple) if cache else None
            try:
                raw_view = _call_with_503_retry(
                    req, owner, "query", timeout=QUERY_TIMEOUT, profile=profile_id
                )
            except (ServiceAuthError, remote.Missing):
                if cache is not None:
                    cache.evict(*key_tuple)
                raise

        if account is None:
            try:
                account = profile_model.normalize_service_query(raw_view, profile_id)
            except (KeyError, ValueError, TypeError):
                if cache is not None:
                    cache.evict(*key_tuple)
                raise

        if cache is not None and (cursor_changed or cached_account is None):
            cache._put_immutable_locked(
                key_tuple,
                raw_view,
                account,
                generation=generation,
                write_disk=cursor_changed,
            )

        activity_view: dict[str, Any] | None = None
        activity_degraded_reason: str | None = None
        if include_activity:
            try:
                raw_activity = req(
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
                    fresh = _call_with_503_retry(
                        req, owner, "query", timeout=QUERY_TIMEOUT, profile=profile_id
                    )
                    account = profile_model.normalize_service_query(fresh, profile_id)
                    raw_view = fresh
                    if cache is not None:
                        cache._put_immutable_locked(
                            key_tuple,
                            fresh,
                            account,
                            generation=generation,
                            write_disk=True,
                        )
                    used_changes = False
                    if fresh.get("cursor") == cursor:
                        activity_view = raw_activity
                    else:
                        activity_degraded_reason = "cursor_mismatch"
            except (ServiceAuthError, remote.Missing):
                # Per ACTIVITY_API.md: never serve stale cached profile on 401/404.
                if cache is not None:
                    cache.evict(*key_tuple)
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
    requester: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, str | None]:
    """Read v7 history timestamps via lightweight /v1/bot/summary without heavy-slot usage."""
    req = service_request if requester is None else requester
    view = req(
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
    requester: Callable[..., dict[str, Any]] | None = None,
    cache: QueryViewCache | None = None,
) -> FetchedProfileBundle | None:
    """Load the active profile (synced or local import) under the owner lock."""
    with remote._locks[hash(owner) % len(remote._locks)]:
        if remote.selected.read_only:
            raise remote.ServiceError(remote.UNAVAILABLE)
        profile_id = remote.resolve_selected(owner)
        if profile_id is None:
            local = None if store.profiles.read_only else store.profiles.lookup(owner)
            if not local:
                return None
            from ..storage import config_store

            return FetchedProfileBundle(
                account=profile_model.normalize_local_profile(
                    local,
                    corrections=config_store.prefs_store.get_local_corrections(owner),
                ),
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
    requester: Callable[..., dict[str, Any]] | None = None,
    cache: QueryViewCache | None = None,
    include_level_cache: bool = False,
    preferences: profile_model.DisplayPreferences | None = None,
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
    return build_view(
        bundle,
        catalog,
        denominators,
        include_level_cache,
        preferences=preferences,
    )


def build_view(
    bundle: FetchedProfileBundle,
    catalog: profile_model.CatalogSnapshot | None = None,
    denominators: profile_model.DemonDenominators | None = None,
    include_level_cache: bool = False,
    *,
    preferences: profile_model.DisplayPreferences | None = None,
) -> profile_model.ProfileViewModel:
    snapshot = (
        catalog
        if catalog is not None
        else profile_model.load_local_catalog(include_level_cache=include_level_cache)
    )
    if denominators is None:
        from ...gdlevelsearch.api import demon_totals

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
        preferences=preferences,
    )
