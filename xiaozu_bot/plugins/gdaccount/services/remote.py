"""Private profile service. Run all HTTP and disk operations in worker threads."""

import hashlib
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import httpx
from nonebot import logger

from xiaozu_bot.utils.plugin_state import PluginState, timed_record

from ..models import read_model

UNAVAILABLE = "同步档案暂不可用。请稍后重试，或用 *gduse 0 切回导入档。"
REFRESH = "请先用 *gdprofiles 查看本人的账号和设备编号。"
CHECK_PROFILES = "账号不对或数据没更新？私聊发送 *gdprofiles 查看当前选档和设备同步状态。"


class Selections(PluginState):
    name = "gdaccount"
    sections = ("selected",)
    expiring = "selected"

    def empty(self):
        return {
            **super().empty(),
            "manual_local": {},
            "pending_pair": {},
        }

    def validate(self, data):
        super().validate(data)
        for record in data["selected"].values():
            if not re.fullmatch("[a-f0-9]{32}", record["value"]):
                raise ValueError("Invalid selection")
        manual = data.get("manual_local")
        if manual is not None and (
            not isinstance(manual, dict)
            or not all(isinstance(k, str) and v is True for k, v in manual.items())
        ):
            raise ValueError("Invalid manual_local")
        pending = data.get("pending_pair")
        if pending is not None:
            if not isinstance(pending, dict):
                raise ValueError("Invalid pending_pair")
            for k, entry in pending.items():
                if (
                    not isinstance(k, str)
                    or not isinstance(entry, dict)
                    or not isinstance(entry.get("previous_devices"), list)
                    or not all(isinstance(d, str) for d in entry["previous_devices"])
                ):
                    raise ValueError("Invalid pending_pair entry")

    def put(self, key, value, seconds=None):
        skey = str(key)
        with self.change() as data:
            data[self.expiring][skey] = timed_record(
                value, time.time() + seconds if seconds is not None else None
            )
            if isinstance(data.get("manual_local"), dict):
                data["manual_local"].pop(skey, None)
            if isinstance(data.get("pending_pair"), dict):
                data["pending_pair"].pop(skey, None)

    def is_manual_local(self, owner: str) -> bool:
        with self.lock:
            manual = self.data.get("manual_local")
            return bool(isinstance(manual, dict) and manual.get(str(owner)) is True)

    def select_local(self, owner: str) -> None:
        """Atomically switch owner to local import and opt out of auto-selection."""
        skey = str(owner)
        with self.change() as data:
            data["selected"].pop(skey, None)
            data.setdefault("manual_local", {})[skey] = True
            if isinstance(data.get("pending_pair"), dict):
                data["pending_pair"].pop(skey, None)

    def pending_pair_devices(self, owner: str) -> frozenset[str] | None:
        with self.lock:
            pending = self.data.get("pending_pair")
            if not isinstance(pending, dict):
                return None
            entry = pending.get(str(owner))
            if not isinstance(entry, dict):
                return None
            return frozenset(entry.get("previous_devices") or ())

    def mark_pending_pair(self, owner: str, previous_devices) -> None:
        """Persist pending post-pairing auto-selection across timeouts and restarts."""
        skey = str(owner)
        with self.change() as data:
            if isinstance(data.get("manual_local"), dict):
                data["manual_local"].pop(skey, None)
            data.setdefault("pending_pair", {})[skey] = {
                "previous_devices": sorted(str(d) for d in previous_devices),
            }

    def clear_pending_pair(self, owner: str) -> None:
        skey = str(owner)
        with self.lock:
            pending = self.data.get("pending_pair")
            if not isinstance(pending, dict) or skey not in pending:
                return
        with self.change() as data:
            if isinstance(data.get("pending_pair"), dict):
                data["pending_pair"].pop(skey, None)


class RemoteIndex(PluginState):
    name = "gdaccount"
    sections = ("index",)
    expiring = "index"

    def validate(self, data):
        super().validate(data)
        for record in data["index"].values():
            entry = record["value"]
            if not isinstance(entry, dict) or not re.fullmatch(
                "[a-f0-9]{32}", str(entry.get("profile") or "")
            ):
                raise ValueError("Invalid remote index entry")


LOCAL_URL = "http://127.0.0.1:18766"
TUNNEL_URL = "http://127.0.0.1:18769"


def selection_path(folder):
    url = os.getenv("GD_PROFILE_URL", "").rstrip("/")
    return folder / ("selection-remote.json" if url == TUNNEL_URL else "selection.json")


def index_path(folder):
    url = os.getenv("GD_PROFILE_URL", "").rstrip("/")
    return folder / ("remote_index-remote.json" if url == TUNNEL_URL else "remote_index.json")


selected = Selections(selection_path(Path(__file__).resolve().parents[1] / "data"))
index = RemoteIndex(index_path(Path(__file__).resolve().parents[1] / "data"))


def record_index(owner, profile_id, view, *, preserve_existing=False):
    """Best-effort update of the local owner->profile metadata index."""
    if not profile_id or not re.fullmatch("[a-f0-9]{32}", str(profile_id)):
        return
    if index.read_only or not isinstance(view, dict):
        return
    try:
        previous = index.lookup(owner) if preserve_existing else None
        if previous and previous.get("profile") != profile_id:
            previous = None
        username = view.get("username")
        if not isinstance(username, str) or not username.strip():
            username = (previous or {}).get("username") or ""
        raw_aid = view.get("accountId")
        if isinstance(raw_aid, bool) or not isinstance(raw_aid, int) or raw_aid <= 0:
            raw_aid = (previous or {}).get("account_id")
        raw_stats = view.get("stats")
        stats = (
            dict(raw_stats)
            if isinstance(raw_stats, dict)
            else dict((previous or {}).get("stats") or {})
        )
        last_disk_at = view.get("lastDiskAt")
        if not isinstance(last_disk_at, str) or not last_disk_at:
            last_disk_at = (previous or {}).get("last_disk_at")
        entry = {
            "profile": profile_id,
            "username": username.strip(),
            "account_id": raw_aid if isinstance(raw_aid, int) and raw_aid > 0 else None,
            "stats": stats,
            "last_disk_at": last_disk_at,
            "updated_at": time.time(),
        }
        index.put(owner, entry)
    except Exception:
        return


def drop_index(owner):
    """Best-effort removal of an owner from the local remote index."""
    if index.read_only:
        return
    try:
        with index.change() as draft:
            draft["index"].pop(str(owner), None)
    except Exception:
        return


class ServiceError(Exception):
    pass


class Missing(ServiceError):
    pass


_REAL_HTTPX_CLIENT = httpx.Client
_http_client_lock = threading.Lock()
_http_client: httpx.Client | None = None


def _shared_http_client() -> httpx.Client:
    global _http_client
    client = _http_client
    if client is None or client.is_closed:
        with _http_client_lock:
            client = _http_client
            if client is None or client.is_closed:
                client = _REAL_HTTPX_CLIENT(
                    timeout=10.0,
                    trust_env=False,
                    follow_redirects=False,
                    limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
                )
                _http_client = client
    return client


def request(owner, action, **fields):
    url = os.getenv("GD_PROFILE_URL", "").rstrip("/")
    token = os.getenv("GD_BOT_TOKEN", "")
    if url not in (LOCAL_URL, TUNNEL_URL) or len(token) < 32 or not token.isascii():
        raise ServiceError("同步服务尚未配置。")
    user = hashlib.sha256(owner.encode()).hexdigest()
    if httpx.Client is _REAL_HTTPX_CLIENT:
        response = _shared_http_client().post(
            f"{url}/v1/bot/{action}",
            headers={"Authorization": "Bearer " + token},
            json={"user": user, **fields},
            timeout=3,
        )
    else:
        with httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client:
            response = client.post(
                f"{url}/v1/bot/{action}",
                headers={"Authorization": "Bearer " + token},
                json={"user": user, **fields},
            )
    if response.status_code == 404:
        raise Missing("记录不存在或已过期。请重新配对或查看 *gdprofiles。")
    if response.status_code != 200:
        raise ServiceError(UNAVAILABLE)
    return response.json()


def read(owner, local, level_id=None):
    with _locks[hash(owner) % len(_locks)]:
        return _read(owner, local, level_id)


def read_status_and_coins(owner, local, level_id):
    with _locks[hash(owner) % len(_locks)]:
        return _read_status_and_coins(owner, local, level_id)


def _read_status_and_coins(owner, local, level_id):
    if selected.read_only:
        return None, None
    profile = resolve_selected(owner, passive=True)
    if profile is None:
        return local(owner, level_id)
    if level_id <= 0:
        return None, None
    try:
        namespace, number = read_model.level_key(level_id).split(":")
        view = request(
            owner,
            "level",
            profile=profile,
            level={"namespace": namespace, "id": int(number)},
        )
        mark = read_model.service_status(view, profile, level_id)
        coins = read_model.service_level_coins(view, profile, level_id)
        return (mark, coins) if selected.lookup(owner) == profile else (None, None)
    except (
        ServiceError,
        httpx.HTTPError,
        KeyError,
        ValueError,
        AttributeError,
        TypeError,
    ):
        return None, None


def _read(owner, local, level_id):
    if selected.read_only:
        return None
    profile = resolve_selected(owner, passive=True)
    if profile is None:
        return local(owner) if level_id is None else local(owner, level_id)
    try:
        if level_id is None:
            view = request(owner, "completed", profile=profile)
            result = read_model.service_exclusions(view, profile)
        elif level_id > 0:
            namespace, number = read_model.level_key(level_id).split(":")
            view = request(
                owner,
                "level",
                profile=profile,
                level={"namespace": namespace, "id": int(number)},
            )
            result = read_model.service_status(view, profile, level_id)
        else:
            return None
        return result if selected.lookup(owner) == profile else None
    except (
        ServiceError,
        httpx.HTTPError,
        KeyError,
        ValueError,
        AttributeError,
        TypeError,
    ):
        return None


def summary(owner):
    if selected.read_only:
        raise ServiceError(UNAVAILABLE)
    profile = resolve_selected(owner)
    if profile is None:
        return None
    view = request(owner, "summary", profile=profile)
    info = read_model.service_summary(view, profile)
    record_index(owner, profile, view)
    stats = info["stats"]
    mode = "单设备同步档" if view.get("device") else "综合档案（各项取最高）"
    if not stats:
        return f"{info['username']} · {mode}\n等待设备同步统计"
    return (
        f"{info['username']} · {mode}\nStars {stats.get('stars', '—')} / "
        f"Moons {stats.get('moons', '—')} / Demon {stats.get('demons', '—')}"
    )


@dataclass
class Session:
    pairing: str = ""
    expires: float = 0
    reviewed: bool = False
    switching: str = ""
    previous_devices: frozenset = frozenset()
    choices: tuple = ()
    listed_until: float = 0
    revoke: tuple | None = None


# Keep transient prompts bounded. No codes or device tokens are cached.
_sessions = OrderedDict()
_guard = threading.Lock()
_locks = [threading.RLock() for _ in range(64)]
# Monotonic per-owner version bumped on any local selection/device/profile edit
# so in-flight *gdprofile renders can detect stale switches without an extra RPC.
_selection_versions: dict[str, int] = {}
_version_lock = threading.Lock()
_cache_evictors: list = []
_AUTO_SELECT_COOLDOWN = 30.0
_auto_select_retry_after: OrderedDict[str, float] = OrderedDict()
_unselected_reasons: OrderedDict[str, str] = OrderedDict()


def _set_bounded(table: OrderedDict, key: str, value) -> None:
    table[key] = value
    table.move_to_end(key)
    if len(table) > 1024:
        table.popitem(last=False)


def _clear_auto_select_state(owner: str) -> None:
    with _guard:
        _auto_select_retry_after.pop(owner, None)
        _unselected_reasons.pop(owner, None)


def _set_auto_select_cooldown(owner: str) -> None:
    with _guard:
        _set_bounded(_auto_select_retry_after, owner, time.monotonic() + _AUTO_SELECT_COOLDOWN)


def _set_unselected_reason(owner: str, reason: str | None) -> None:
    with _guard:
        if reason is None:
            _unselected_reasons.pop(owner, None)
        else:
            _set_bounded(_unselected_reasons, owner, reason)


def unselected_hint(owner: str) -> str | None:
    """Return a contextual hint when the last resolve_selected() found synced state not yet active."""
    with _guard:
        reason = _unselected_reasons.get(owner)
    if reason == "multiple_profiles":
        return "检测到多个已同步档案，请私聊 *gdprofiles 查看并用 *gduse 编号选用。"
    if reason == "awaiting_snapshot":
        return "已绑定同步设备，正在等待游戏内完成首次完整同步；请检查 Mod 同步状态或私聊 *gdprofiles 查看。"
    if reason == "waiting_device":
        return "配对已确认，正在等待新设备。请检查游戏内 Mod 的 Status，稍后私聊 *gdprofiles 查看。"
    return None


def no_profile_hint(owner: str) -> str:
    return unselected_hint(owner) or (
        "暂无个人档案。已绑定请私聊 *gdprofiles 检查设备同步状态。\n"
        "首次使用请私聊 *gdlink 配对，或用 *gdimport 导入存档。"
    )


def _service_configured() -> bool:
    url = os.getenv("GD_PROFILE_URL", "").rstrip("/")
    token = os.getenv("GD_BOT_TOKEN", "")
    return url in (LOCAL_URL, TUNNEL_URL) and len(token) >= 32 and token.isascii()


def _device_has_snapshot(owner: str, row: dict, device: dict):
    """Return True or summary dict when a device has an uploaded snapshot (disk or memory).

    ProgressBatch-only devices have seq > 0, diskKnown = False, and empty stats/icons
    in /v1/bot/summary. Waiting for a real snapshot prevents replacing an existing local
    import with an empty synced summary.
    """
    if device.get("diskKnown") or device.get("hasSnapshot"):
        return True
    if not ready(device):
        return False
    view = request(owner, "summary", profile=row["id"])
    if isinstance(view, dict) and (view.get("stats") or view.get("icons")):
        return view
    return False


def _commit_auto_select(owner: str, row: dict, device: dict | None, summary_view=None) -> str | None:
    profile = row.get("id")
    if not isinstance(profile, str) or not re.fullmatch("[a-f0-9]{32}", profile):
        return None
    if "displayDevice" in row:
        # Auto-selection must never override a manually pinned device.
        if selected.lookup(owner) != profile:
            selected.put(owner, profile)
        elif isinstance(selected, Selections):
            selected.clear_pending_pair(owner)
        if isinstance(summary_view, dict):
            record_index(owner, profile, summary_view)
        else:
            drop_index(owner)
        bump_selection_version(owner)
        _evict_profile_cache(owner, profile)
    else:
        if device is None:
            return None
        with _guard:
            session = _sessions.get(owner)
        activate(owner, session or Session(), profile, device["id"])
        if isinstance(summary_view, dict):
            record_index(owner, profile, summary_view)
    with _guard:
        session = _sessions.get(owner)
        if session is not None:
            session.switching = ""
            session.previous_devices = frozenset()
            session.choices = ()
            session.revoke = None
    _clear_auto_select_state(owner)
    return profile


def resolve_selected(owner: str, *, passive: bool = False) -> str | None:
    """Return active synced profile ID, auto-selecting late-synced profiles when safe.

    When `passive=True` (high-frequency group search lookups), only owners with a
    persisted post-pairing `pending_pair` record hit the service, rate-limited by a
    short cooldown. Explicit personal commands (`passive=False`) also recover
    previously paired profiles whose initial sync landed after the 5-minute pairing
    poll expired, unless the user explicitly opted into local mode via `*gduse 0`.
    """
    with _locks[hash(owner) % len(_locks)]:
        if selected.read_only:
            return None
        current = selected.lookup(owner)
        if not isinstance(selected, Selections):
            return current
        pending = selected.pending_pair_devices(owner)
        if not passive:
            _set_unselected_reason(owner, None)
        if current is not None and pending is None:
            return current
        if passive and pending is None:
            return current
        if current is None and selected.is_manual_local(owner):
            return None
        if not _service_configured():
            return current
        if passive:
            with _guard:
                retry_after = _auto_select_retry_after.get(owner, 0.0)
            if time.monotonic() < retry_after:
                return current
        try:
            rows = request(owner, "profiles")
        except (ServiceError, httpx.HTTPError, OSError, KeyError, ValueError, TypeError):
            if passive:
                _set_auto_select_cooldown(owner)
            return current
        if not isinstance(rows, list):
            return current

        if pending is not None:
            added = [
                (row, dev)
                for row in rows
                for dev in row.get("devices", ())
                if isinstance(dev, dict) and dev.get("id") not in pending
            ]
            if len(added) == 1:
                row, dev = added[0]
                if dev.get("revoked"):
                    try:
                        selected.clear_pending_pair(owner)
                    except OSError:
                        pass
                else:
                    try:
                        snap = _device_has_snapshot(owner, row, dev)
                    except (ServiceError, httpx.HTTPError, OSError, KeyError, ValueError, TypeError):
                        snap = False
                    if snap:
                        try:
                            picked = _commit_auto_select(
                                owner, row, dev, snap if isinstance(snap, dict) else None
                            )
                            if picked is not None:
                                return picked
                        except (ServiceError, httpx.HTTPError, OSError):
                            return current
                    else:
                        if passive:
                            _set_auto_select_cooldown(owner)
                        elif current is None:
                            _set_unselected_reason(owner, "awaiting_snapshot")
                        return current
            elif len(added) > 1:
                try:
                    selected.clear_pending_pair(owner)
                except OSError:
                    pass
                if current is not None:
                    return current
            else:
                # The new device may not be visible yet. Never claim an old one.
                if passive:
                    _set_auto_select_cooldown(owner)
                else:
                    _set_unselected_reason(owner, "waiting_device")
                return current

        if current is not None or passive:
            return current

        candidates = []
        has_linked_device = False
        for row in rows:
            if not isinstance(row, dict):
                continue
            linked = [
                d for d in row.get("devices", ())
                if isinstance(d, dict) and not d.get("revoked")
            ]
            if not linked:
                continue
            has_linked_device = True
            direct = next(
                (d for d in linked if d.get("diskKnown") or d.get("hasSnapshot")),
                None,
            )
            if direct is not None:
                candidates.append((row, direct, None))
                continue
            ready_linked = [d for d in linked if ready(d)]
            if not ready_linked:
                continue
            try:
                snap = _device_has_snapshot(owner, row, ready_linked[0])
            except (ServiceError, httpx.HTTPError, OSError, KeyError, ValueError, TypeError):
                snap = False
            if snap:
                candidates.append(
                    (row, ready_linked[0], snap if isinstance(snap, dict) else None)
                )

        if len(candidates) == 1:
            row, dev, snap_view = candidates[0]
            try:
                picked = _commit_auto_select(owner, row, dev, snap_view)
                if picked is not None:
                    return picked
            except (ServiceError, httpx.HTTPError, OSError):
                return None
        elif len(candidates) > 1:
            _set_unselected_reason(owner, "multiple_profiles")
        elif has_linked_device:
            _set_unselected_reason(owner, "awaiting_snapshot")
        return None


def register_cache_evictor(callback) -> None:
    """Register a callback(owner, profile_id) invoked when a synced profile changes."""
    with _version_lock:
        if callback not in _cache_evictors:
            _cache_evictors.append(callback)


def _evict_profile_cache(owner: str, profile_id: str | None) -> None:
    if not profile_id:
        return
    with _version_lock:
        callbacks = tuple(_cache_evictors)
    for callback in callbacks:
        try:
            callback(owner, profile_id)
        except Exception as exc:
            logger.debug(f"[gdaccount] cache evictor failed: {type(exc).__name__}")


def selection_version(owner: str) -> int:
    with _version_lock:
        return _selection_versions.get(str(owner), 0)


def bump_selection_version(owner: str) -> int:
    key = str(owner)
    with _version_lock:
        nxt = _selection_versions.get(key, 0) + 1
        _selection_versions[key] = nxt
        return nxt


def run(owner, operation, *args):
    with _locks[hash(owner) % len(_locks)]:
        try:
            if operation is summary:
                return summary(owner)
            with _guard:
                session = _sessions.setdefault(owner, Session())
                _sessions.move_to_end(owner)
                if len(_sessions) > 1024:
                    _sessions.popitem(last=False)
            return operation(owner, session, *args)
        except ServiceError as exc:
            return str(exc)
        except (
            httpx.HTTPError,
            OSError,
            KeyError,
            ValueError,
            AttributeError,
            TypeError,
        ):
            return UNAVAILABLE


def start_pair(owner, session):
    message = pair(owner, session, "")
    return message, session.pairing, session.expires


def preview(owner, pairing):
    info = request(owner, "pending", pairing=pairing)
    if info["state"] != "pending":
        return None
    if info.get("identity") == "guest":
        return (
            f"游客绑定请求 · {info['platform']}\n"
            "确认后新建独立游客档，不合并已有进度。登录 GD 后请先解绑再重新配对，"
            "旧档仍可查看。是本人操作请回复「确认」，否则回复「拒绝」。"
        )
    return (
        f"绑定请求：{info['username']} · {info['platform']}\n"
        "请核对用户名和平台。是本人操作请回复「确认」，否则回复「拒绝」。"
    )


def mark_reviewed(owner, session, pairing):
    if session.pairing == pairing and time.monotonic() < session.expires:
        session.reviewed = True
        return True
    return False


def decide_pair(owner, session, pairing, arg):
    if session.pairing != pairing:
        return "配对已更新，请核对最新提示。"
    if arg == "确认" and session.reviewed and time.monotonic() < session.expires:
        # Only one pairing per owner can be approved. Capture device IDs before
        # approval so even a fast claim or a second device on one profile is visible.
        if selected.read_only:
            raise ServiceError(UNAVAILABLE)
        session.previous_devices = frozenset(
            d["id"] for row in request(owner, "profiles") for d in row["devices"]
        )
    text = pair(owner, session, arg)
    if not session.pairing and arg == "确认":
        session.switching = pairing
        if isinstance(selected, Selections):
            try:
                selected.mark_pending_pair(owner, session.previous_devices)
            except OSError:
                pass
        _clear_auto_select_state(owner)
    return text, not session.pairing


def ready(device):
    # Any accepted upload (disk/memory snapshot or progress batch) is queryable;
    # diskKnown only gates 7-day activity baselines.
    return bool(
        device.get("diskKnown")
        or device.get("hasSnapshot")
        or device.get("seq", 0) > 0
    )


def select_claimed(owner, session, pairing):
    if (
        not pairing
        or session.switching != pairing
        or time.monotonic() >= session.expires
    ):
        return False
    added = [
        (row, device)
        for row in request(owner, "profiles")
        for device in row["devices"]
        if device["id"] not in session.previous_devices
    ]
    if not added:
        return None
    if len(added) != 1 or added[0][1]["revoked"] or time.monotonic() >= session.expires:
        expired = time.monotonic() >= session.expires
        session.switching = ""
        if not expired and isinstance(selected, Selections):
            try:
                selected.clear_pending_pair(owner)
            except OSError:
                pass
        return False
    row, device = added[0]
    profile = row["id"]
    if not ready(device):
        return None
    if "displayDevice" in row:
        # Pairing must never override a manually pinned device.
        if selected.lookup(owner) != profile:
            selected.put(owner, profile)
        elif isinstance(selected, Selections):
            selected.clear_pending_pair(owner)
        drop_index(owner)
        bump_selection_version(owner)
        session.switching = ""
        session.previous_devices = frozenset()
    else:
        activate(owner, session, profile, device["id"])
    _clear_auto_select_state(owner)
    session.choices = ()
    session.revoke = None
    return True


def pair(owner, session, arg):
    session.revoke = None
    if not arg:
        session.switching = ""
        session.previous_devices = frozenset()
        session.pairing = ""
        session.reviewed = False
        result = request(owner, "start")
        code = result["code"]
        if (
            not re.fullmatch("[A-HJKMNP-Z2-9]{16}", code)
            or code.isdigit()
            or code.isalpha()
        ):
            raise ServiceError(UNAVAILABLE)
        session.pairing = result["pairing"]
        session.expires = time.monotonic() + 300
        grouped = "-".join(code[i : i + 4] for i in range(0, 16, 4))
        is_tunnel = os.getenv("GD_PROFILE_URL", "").rstrip("/") == TUNNEL_URL
        if is_tunnel:
            guide = (
                "请在 5 分钟内在游戏内的 GD Profile Sync Mod 中填入以上配对码，请勿转发。"
                "还没有安装？可前往群文件下载安装。"
            )
        else:
            guide = (
                "请在 5 分钟内在游戏内（本地测试环境）的 GD Profile Sync Mod 中填入以上配对码，请勿转发。"
            )
        return (
            f"{grouped}\n{guide}\n"
            "填码后请等待私聊确认提示，未收到可发 *gdlink 查看。"
            "首次同步后自动选用该账号，默认合并多设备资料，保留手选模式。群聊搜关会展示个人进度。"
        )
    if not session.pairing or time.monotonic() >= session.expires:
        return "请先用 *gdlink 领取新码。"
    if arg == "查看":
        prompt = preview(owner, session.pairing)
        session.reviewed = bool(prompt)
        return prompt or "请先在游戏内填码，已处理的配对可用 *gdprofiles 查看。"
    if arg not in ("确认", "拒绝") or (arg == "确认" and not session.reviewed):
        return "请先用 *gdlink 查看 核对用户名和平台。"
    approve = arg == "确认"
    request(owner, "decide", pairing=session.pairing, approve=approve)
    session.pairing = ""
    return (
        "已确认配对。首次同步后会选用该账号，保留手选模式。\n"
        f"稍后用 *gdaccinfo 核对当前档案。\n{CHECK_PROFILES}"
        if approve
        else "已拒绝。"
    )


def profiles(owner, session, arg):
    from ..storage.state import store

    session.revoke = None
    session.choices = ()
    current = selected.lookup(owner)
    local = "0. 本地导入档"
    if store.profiles.read_only:
        local += "（暂不可用）"
    elif store.profiles.lookup(owner) is None:
        local += "（未导入）"
    elif current is None and not selected.read_only:
        local += " ✓"
    try:
        rows = request(owner, "profiles")
    except Missing:
        rows = []
    except (ServiceError, httpx.HTTPError):
        return f"{local}\n{UNAVAILABLE}"
    choices = []
    lines = [local]
    retained = False
    for row in rows:
        if current == row["id"]:
            record_index(owner, row["id"], row, preserve_existing=True)
        linked = [d for d in row["devices"] if not d["revoked"]]
        display = row.get("displayDevice", row["active"])
        if current == row["id"] and (not linked or any(
            d["revoked"] and d["id"] == display for d in row["devices"]
        )):
            retained = True
        if not linked and row.get("identity") == "guest" and any(map(ready, row["devices"])):
            label = f"{row['username']} · 已解绑历史档"
            if current == row["id"]:
                label += " ✓"
            choices.append((row["id"], "merged", label, True))
            lines.append(f"{len(choices)}. {label}")
        if linked and "displayDevice" in row:
            synced = any(ready(d) for d in linked)
            disk_synced = any(d.get("diskKnown", True) for d in linked if ready(d))
            label = f"{row['username']} · 综合档案"
            if not synced:
                label += "（等待首次同步）"
            elif not disk_synced:
                label += "（仅内存同步）"
            if display is None and current == row["id"]:
                label += " ✓"
            choices.append((row["id"], "merged", label, synced))
            lines.append(f"{len(choices)}. {label}")
        for number, device in enumerate(linked, 1):
            active = display == device["id"]
            label = f"{row['username']} · {device['platform']} #{number} · 同步序号 {device['seq']}"
            if not ready(device):
                label += "（等待首次同步）"
            elif not device.get("diskKnown", True):
                label += "（仅内存同步）"
            if active and current == row["id"]:
                label += " ✓"
            choices.append((row["id"], device["id"], label, ready(device)))
            lines.append(f"{len(choices)}. {label}")
    if retained:
        lines.append("当前仍显示已解绑设备的最后记录。")
    pending = selected.pending_pair_devices(owner) if isinstance(selected, Selections) else None
    waiting = pending is not None and not any(
        d["id"] not in pending for row in rows for d in row["devices"]
    )
    if waiting:
        lines.append("配对已确认，正在等待新设备。请检查游戏内 Mod 的 Status，稍后再查。")
    if not choices:
        if not waiting:
            lines.append("暂无绑定设备，请用 *gdlink 配对。")
        return "\n".join(lines)
    session.choices = tuple(choices)
    session.listed_until = time.monotonic() + 180
    return "\n".join(
        [
            *lines,
            "✓ 表示当前档案。同步序号增加表示收到新上传，若保存后一直不变，请检查 Mod 的 Status。",
            "*gduse 行首编号 切换档案，0 切回本地档。*gdunlink 设备行首编号 解绑。编号 3 分钟内有效。",
            "同一档案的设备共享 PB 和通关记录，游客档相互独立。",
        ]
    )


def choose(owner, session, arg):
    session.revoke = None
    if arg in ("0", "本地"):
        session.switching = ""
        if isinstance(selected, Selections):
            selected.select_local(owner)
        else:
            with selected.change() as draft:
                draft["selected"].pop(owner, None)
        drop_index(owner)
        bump_selection_version(owner)
        _clear_auto_select_state(owner)
        return "已切回本地导入档，可用 *gdaccinfo 查看。"
    profile, device, _, synced = choice(session, arg)
    if not synced:
        return "设备尚未完成首次同步，请在游戏中检查 Status，再用 *gdprofiles 刷新。"
    session.switching = ""
    activate(owner, session, profile, device)
    return "已选用同步档案，可用 *gdaccinfo 查看。"


def activate(owner, session, profile, device):
    if selected.read_only:
        raise ServiceError(UNAVAILABLE)
    # Switching devices on the same profile requires no local write. For a
    # different profile, persist the choice before changing its active device.
    previous = selected.lookup(owner)
    was_manual = isinstance(selected, Selections) and selected.is_manual_local(owner)
    prev_pending = (
        selected.pending_pair_devices(owner)
        if isinstance(selected, Selections)
        else None
    )
    if previous == profile:
        request(owner, "activate", profile=profile, device=device)
        if isinstance(selected, Selections):
            selected.clear_pending_pair(owner)
    else:
        selected.put(owner, profile)
        drop_index(owner)
        try:
            request(owner, "activate", profile=profile, device=device)
        except Exception:
            with selected.change() as draft:
                if previous is None:
                    draft["selected"].pop(owner, None)
                    if was_manual:
                        draft.setdefault("manual_local", {})[owner] = True
                else:
                    draft["selected"][owner] = timed_record(previous)
                if prev_pending is not None:
                    draft.setdefault("pending_pair", {})[owner] = {
                        "previous_devices": sorted(prev_pending),
                    }
            raise
    bump_selection_version(owner)
    _evict_profile_cache(owner, profile)
    _clear_auto_select_state(owner)
    session.switching = ""
    session.previous_devices = frozenset()


def choice(session, arg):
    if (
        time.monotonic() >= session.listed_until
        or not re.fullmatch("[1-9][0-9]{0,5}", arg)
        or int(arg) > len(session.choices)
    ):
        raise ServiceError(REFRESH)
    return session.choices[int(arg) - 1]


def unlink(owner, session, arg):
    previous, session.revoke = session.revoke, None
    if arg == "0":
        return "如需删除本地导入档，请发送 *gdlogout，再回复「确认删除」。这不会解绑同步设备。"
    if arg != "确认":
        item = choice(session, arg)
        if item[1] == "merged":
            return "综合档案不能解绑，请选择具体设备的编号。"
        session.revoke = item
        return f"{item[2]}\n发 *gdunlink 确认 停止该设备上传。已同步记录会保留。"
    if not previous or time.monotonic() >= session.listed_until:
        return REFRESH
    profile, device, _, _ = previous
    request(owner, "revoke", profile=profile, device=device)
    bump_selection_version(owner)
    _evict_profile_cache(owner, profile)
    session.choices = ()
    return "已解绑该设备，保留已同步记录。用 *gdprofiles 查看或 *gduse 0 切回导入档。"
