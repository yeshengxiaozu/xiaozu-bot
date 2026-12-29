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

from xiaozu_bot.utils.plugin_state import PluginState

from ..models import read_model

UNAVAILABLE = "同步档案暂不可用。请稍后重试，或用 *gduse 0 切回导入档。"
REFRESH = "请先用 *gdprofiles 查看本人的账号和设备编号。"


class Selections(PluginState):
    name = "gdaccount"
    sections = ("selected",)
    expiring = "selected"

    def validate(self, data):
        super().validate(data)
        for record in data["selected"].values():
            if not re.fullmatch("[a-f0-9]{32}", record["value"]):
                raise ValueError("Invalid selection")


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


def _read(owner, local, level_id):
    if selected.read_only:
        return None
    profile = selected.lookup(owner)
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
    profile = selected.lookup(owner)
    if profile is None:
        return None
    view = request(owner, "summary", profile=profile)
    info = read_model.service_summary(view, profile)
    record_index(owner, profile, view)
    stats = info["stats"]
    mode = "单设备资料" if view.get("device") else "综合档案（各项取最高）"
    if not stats:
        return f"{info['username']} · 等待设备同步统计"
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
        session.switching = ""
        return False
    row, device = added[0]
    profile = row["id"]
    if not ready(device):
        return None
    if "displayDevice" in row:
        # Pairing must never override a manually pinned device.
        if selected.lookup(owner) != profile:
            selected.put(owner, profile)
        drop_index(owner)
        bump_selection_version(owner)
        session.switching = ""
        session.previous_devices = frozenset()
    else:
        activate(owner, session, profile, device["id"])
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
        "已确认。首次同步后会选用该账号，保留手选模式，稍后用 *gdaccinfo 查看。"
        if approve
        else "已拒绝。"
    )


def profiles(owner, session, arg):
    session.revoke = None
    session.choices = ()
    current = selected.lookup(owner)
    local = "0. 本地导入档"
    if current is None and not selected.read_only:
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
    if not choices:
        lines.append("用 *gduse 0 选择本地档。暂无绑定设备，请用 *gdlink 配对。")
        return "\n".join(lines)
    session.choices = tuple(choices)
    session.listed_until = time.monotonic() + 180
    return "\n".join(
        [
            *lines,
            "*gduse 编号 选资料，0 切回导入档。同一档案的设备共享 PB 和通关记录，游客档相互独立。*gdunlink 设备编号 解绑。",
        ]
    )


def choose(owner, session, arg):
    session.revoke = None
    if arg in ("0", "本地"):
        session.switching = ""
        with selected.change() as draft:
            draft["selected"].pop(owner, None)
        drop_index(owner)
        bump_selection_version(owner)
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
    if previous == profile:
        request(owner, "activate", profile=profile, device=device)
    else:
        selected.put(owner, profile)
        drop_index(owner)
        try:
            request(owner, "activate", profile=profile, device=device)
        except Exception:
            with selected.change() as draft:
                if previous is None:
                    draft["selected"].pop(owner, None)
                else:
                    from xiaozu_bot.utils.plugin_state import timed_record
                    draft["selected"][owner] = timed_record(previous)
            raise
    bump_selection_version(owner)
    _evict_profile_cache(owner, profile)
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
