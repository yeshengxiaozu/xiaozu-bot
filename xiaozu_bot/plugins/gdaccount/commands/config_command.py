"""Private *gdconfig command for display preferences and profile corrections."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace

from nonebot import logger

from ..models import profile_model
from ..services import profile_source, remote
from ..storage import config_store
from ..storage.state import store
from . import profile_command

PICKER_TIMEOUT_SECONDS = 120
MAX_CANDIDATES = 15

_FIRST_TOKEN_RE = re.compile(r"^\s*(\S+)(?:\s+(.*))?$", re.DOTALL)
_MODE_LABELS = {
    "classic": "Classic",
    "plat": "Plat",
}
_VIEW_LABELS = {
    "merged": "综合档案",
    "single": "单设备资料",
    "local": "本地导入档",
}

HELP_HINT = "发送 *gdconfig help 查看全部配置命令。"

HELP_TEXT = (
    "*gdconfig 用法（仅限私聊，作用于本人当前选中档案）：\n"
    "• *gdconfig — 查看展示模式、Hardest 和生效中的关卡调整\n"
    "• *gdconfig mode <auto|classic|plat|both> — 设置 Hardest/Top 展示模式\n"
    "• *gdconfig hardest <关卡ID或关卡名> — 手动指定对应模式的 Hardest\n"
    "• *gdconfig hardest classic auto — 恢复 Classic 自动选择\n"
    "• *gdconfig hardest plat auto — 恢复 Plat 自动选择\n"
    "• *gdconfig level <关卡> — 查询当前档案关卡状态\n"
    "• *gdconfig normal <0-99|clear> <关卡> — 修正普通 PB\n"
    "• *gdconfig completed <exclude|restore> <关卡> — 取消或恢复通关\n"
    "• *gdconfig 2p solo <关卡> — 声明单人通关双人关\n"
    "• *gdconfig 2p duo <关卡> — 撤销 Solo 声明，恢复默认 Duo\n"
    "• *gdconfig hide <on|off> — 隐藏个人档案，禁止他人主动查询导入/同步数据\n"
    "示例：*gdconfig mode both / *gdconfig hardest Bloodbath / *gdconfig hide on\n"
    "选定关卡后立即生效，反馈附撤销命令。下调已通关关卡的 PB 会同时取消通关。\n"
    "修改后请发送 *gdprofile 查看效果。"
)


@dataclass(frozen=True)
class HardestCandidate:
    original_key: str
    namespace: str
    level_id: int
    mode: str  # "classic" | "plat"
    name: str | None
    display_name: str
    author: str | None = None
    by_id: bool = False
    alias: str | None = None
    face_index: int | None = None

    def names(self):
        return (value.casefold() for value in (self.name, self.alias) if value)


@dataclass(eq=False, repr=False)
class ConfigSession:
    key: tuple[str, str]
    owner: str
    pref_key: str
    profile_id: str | None
    selection_version: int
    candidates: tuple[HardestCandidate, ...]
    timer: asyncio.TimerHandle | None = None
    busy: bool = False
    action: str = ""
    value: str = ""
    two_player: bool = False
    username: str = ""


sessions: dict[tuple[str, str], ConfigSession] = {}


def close(session: ConfigSession | None) -> None:
    if session and sessions.get(session.key) is session:
        sessions.pop(session.key, None)
        if session.timer is not None:
            session.timer.cancel()
            session.timer = None


def close_for(key: tuple[str, str]) -> None:
    close(sessions.get(key))


def _open_picker(
    key: tuple[str, str],
    owner: str,
    pref_key: str,
    profile_id: str | None,
    selection_version: int,
    candidates: tuple[HardestCandidate, ...],
) -> ConfigSession:
    close_for(key)
    session = ConfigSession(
        key=key,
        owner=owner,
        pref_key=pref_key,
        profile_id=profile_id,
        selection_version=selection_version,
        candidates=candidates,
    )
    sessions[key] = session
    session.timer = asyncio.get_running_loop().call_later(
        PICKER_TIMEOUT_SECONDS, close, session
    )
    return session


def _format_level_id(namespace: str, level_id: int) -> str:
    return f"official:{level_id}" if namespace == "official" else str(level_id)


def _lookup_author(namespace: str, level_id: int) -> str | None:
    if namespace == "official":
        from ...gdlevelsearch.api.official_levels import get_official_meta

        meta = get_official_meta(level_id)
        return meta.author if meta is not None else "RobTop"
    from ...gdlevelsearch.api import cache, gddl_store, platapi

    row = gddl_store.get_by_id(level_id)
    if isinstance(row, Mapping):
        pub = row.get("publisherName")
        if isinstance(pub, str) and pub.strip():
            return pub.strip()
    plat = platapi.platdata.getlevelbyid(str(level_id))
    if plat is not None and plat.creator:
        return plat.creator
    cached = cache.read_json("levels", str(level_id))
    if isinstance(cached, Mapping):
        creator = cached.get("creator_name")
        if isinstance(creator, str) and creator.strip():
            return creator.strip()
    return None


def _active_selection_meta(owner: str) -> tuple[str | None, str, int] | None:
    """Return (profile_id, pref_key, selection_version) for caller's active archive."""
    with remote._locks[hash(owner) % len(remote._locks)]:
        if remote.selected.read_only:
            raise remote.ServiceError(remote.UNAVAILABLE)
        profile_id = remote.resolve_selected(owner)
        version = remote.selection_version(owner)
        if profile_id is not None:
            return profile_id, config_store.profile_key(owner, profile_id), version
        if store.profiles.read_only:
            raise remote.ServiceError("导入档暂不可用，请稍后再试。")
        local = store.profiles.lookup(owner)
        if not local:
            return None
        return None, config_store.profile_key(owner, None), version


def _load_active_bundle(
    owner: str,
) -> tuple[str | None, str, int, profile_source.FetchedProfileBundle] | None:
    with remote._locks[hash(owner) % len(remote._locks)]:
        if remote.selected.read_only:
            raise remote.ServiceError(remote.UNAVAILABLE)
        profile_id = remote.resolve_selected(owner)
        version = remote.selection_version(owner)
        if profile_id is None:
            if store.profiles.read_only:
                raise remote.ServiceError("导入档暂不可用，请稍后再试。")
            local = store.profiles.lookup(owner)
            if not local:
                return None
            bundle = profile_source.FetchedProfileBundle(
                account=profile_model.normalize_local_profile(
                    local,
                    corrections=config_store.prefs_store.get_local_corrections(owner),
                ),
                activity_view=None,
                activity_degraded_reason=None,
            )
            return None, config_store.profile_key(owner, None), version, bundle
        bundle = profile_source.fetch_service_profile(
            owner,
            profile_id,
            cache=profile_command._query_cache,
            include_activity=False,
            verify_selection=lambda: remote.selected.lookup(owner),
        )
        return profile_id, config_store.profile_key(owner, profile_id), version, bundle


def _format_hardest_line(
    label: str,
    section: profile_model.ModeTopSection,
    display_mode: str,
) -> str:
    hidden_by_mode = (
        (display_mode == "classic" and section.mode == "plat")
        or (display_mode == "plat" and section.mode == "classic")
    )
    hidden_note = "（当前未展示）" if hidden_by_mode else ""
    if section.hardest is None:
        return f"{label} Hardest：暂无{hidden_note}"
    entry = section.hardest
    source_tag = "手动" if entry.is_manual else "自动"
    id_text = _format_level_id(entry.namespace, entry.level_id)
    return f"{label} Hardest：{entry.display_name} ({id_text}) · {source_tag}{hidden_note}"


def _active_adjustments(account, catalog):
    labels = {}
    for key in account.excluded:
        labels.setdefault(key, []).append("已排除通关")
    for key, value in account.normal_corrections.items():
        labels.setdefault(key, []).append(f"普通 PB {value}%")
    for key in account.solo_levels:
        labels.setdefault(key, []).append("Solo")
    if not labels:
        return ["当前无关卡调整。"]
    lines = [f"生效中的关卡调整（{len(labels)} 关）"]
    for key in sorted(labels, key=profile_model.parse_original_key):
        level = account.levels.get(key)
        name = (level and level.level_name) or catalog.lookup_name(*profile_model.parse_original_key(key))
        title = f"{' '.join(name.split())} ({key})" if name else key
        lines.append(f"• {title} · {' / '.join(labels[key])}")
    return lines


def _undo(commands):
    if not commands:
        return ""
    return "\n执行以下以撤销更改：\n" + "\n".join(f"*gdconfig {cmd}" for cmd in commands)


def _status_sync(owner: str) -> str:
    loaded = _load_active_bundle(owner)
    if loaded is None:
        return f"暂无个人档案，请私聊 *gdlink 绑定。\n{HELP_HINT}"
    _profile_id, pref_key, _version, bundle = loaded
    prefs = config_store.prefs_store.get(pref_key)
    catalog = profile_model.load_local_catalog(include_level_cache=True)
    model = profile_source.build_view(bundle, catalog=catalog, preferences=prefs)
    if model.top.excluded_manual_hardest:
        config_store.prefs_store.clear_hardest_if_matches(
            pref_key, model.top.excluded_manual_hardest
        )
    view_label = _VIEW_LABELS.get(model.header.profile_mode, model.header.profile_mode)
    name = model.header.username or "未命名"
    hidden = config_store.prefs_store.is_hidden(owner)
    privacy_line = (
        "档案隐私：已隐藏（禁止他人主动查询导入/同步数据）"
        if hidden
        else "档案隐私：公开可查"
    )
    lines = [
        f"档案：{name} · {view_label}",
        f"展示模式：{model.top.display_mode}",
        privacy_line,
        _format_hardest_line("Classic", model.top.classic, model.top.display_mode),
        _format_hardest_line("Plat", model.top.plat, model.top.display_mode),
        *_active_adjustments(bundle.account, catalog),
        HELP_HINT,
    ]
    return "\n".join(lines)


def _set_hide_sync(owner: str, arg: str) -> str:
    token = arg.strip().casefold()
    if not token:
        hidden = config_store.prefs_store.is_hidden(owner)
        state_text = "已隐藏（禁止他人主动查询导入/同步数据）" if hidden else "公开可查"
        return f"当前档案隐私：{state_text}\n用法：*gdconfig hide on 或 *gdconfig hide off"
    if token in ("on", "true", "1", "开", "开启"):
        target = True
    elif token in ("off", "false", "0", "关", "关闭"):
        target = False
    else:
        return "用法：*gdconfig hide on 或 *gdconfig hide off"
    previous = config_store.prefs_store.set_hidden(owner, target)
    undo = _undo([f"hide {'on' if previous else 'off'}"]) if previous != target else ""
    if target:
        return (
            "已开启档案隐藏：他人无法主动查询你的导入/同步档案"
            "（按 GD 用户名查询将回退公开资料），本人查询不受影响。"
            f"{undo}"
        )
    return f"已关闭档案隐藏：恢复允许他人通过 *gdprofile 查询你的档案。{undo}"


def _set_mode_sync(owner: str, mode_arg: str) -> str:
    normalized = mode_arg.strip().casefold()
    if normalized not in profile_model.VALID_DISPLAY_MODES:
        return "展示模式仅支持 auto / classic / plat / both，原设置未变更。"
    meta = _active_selection_meta(owner)
    if meta is None:
        return "暂无个人档案，请私聊 *gdlink 绑定。"
    _profile_id, pref_key, _version = meta
    with config_store.prefs_store.lock:
        previous = config_store.prefs_store.get(pref_key).mode
        config_store.prefs_store.set_mode(pref_key, normalized)
    undo = _undo([f"mode {previous}"]) if previous != normalized else ""
    return f"已将展示模式设为 {normalized}。发送 *gdprofile 查看效果。{undo}"


def _reset_hardest_sync(owner: str, side: str) -> str:
    meta = _active_selection_meta(owner)
    if meta is None:
        return "暂无个人档案，请私聊 *gdlink 绑定。"
    _profile_id, pref_key, _version = meta
    _, undo = _update_pin(pref_key, side, None)
    return f"已恢复 {_MODE_LABELS[side]} Hardest 为自动选择。发送 *gdprofile 查看效果。{undo}"


def _online_metadata(level_id: int) -> tuple[str | None, str | None, int | None]:
    from ...gdlevelsearch.api import boomlings
    from ...gdlevelsearch.api.difficulty import face_index

    try:
        page = boomlings.search_levels_page(str(level_id), raise_on_request_error=True)
        for level in page.levels:
            if level.level_id != level_id:
                continue
            length = level.length
            mode = None
            if type(length) is int and 0 <= length <= 5:
                mode = "plat" if length == 5 else "classic"
            name = level.level_name
            return (name.strip() or None if isinstance(name, str) else None), mode, face_index(level) or None
    except Exception as exc:
        logger.warning(f"[gdconfig] Hardest {level_id}: {type(exc).__name__}")
    return None, None, None


def backfill_hardest_names() -> int:
    prefs = config_store.prefs_store
    pending = prefs.missing_names()
    if not pending:
        return 0
    catalog = profile_model.load_local_catalog(include_level_cache=True)
    cache = {}
    count = 0
    for key, side, pin in pending:
        namespace, level_id = profile_model.parse_original_key(pin)
        if pin not in cache:
            name, mode, _ = _online_metadata(level_id) if namespace == "online" else (None, "classic", None)
            cache[pin] = (name or catalog.lookup_name(namespace, level_id), mode)
        name, mode = cache[pin]
        if name and mode in (None, side):
            count += prefs.fill_name(key, side, pin, name)
    return count


def _resolve_pin(chosen: HardestCandidate) -> HardestCandidate | None:
    if chosen.namespace != "online":
        return chosen
    name, mode, face = _online_metadata(chosen.level_id)
    if not chosen.by_id and chosen.name:
        name = chosen.name
    if mode and chosen.mode not in ("unknown", mode):
        return None
    if not mode and chosen.mode == "unknown":
        return None
    return replace(
        chosen, mode=mode or chosen.mode, name=name or chosen.name, face_index=face,
        display_name=name or chosen.display_name,
    )


def _update_pin(pref_key, side, key, name=None, face=None):
    with config_store.prefs_store.lock:
        previous = getattr(config_store.prefs_store.get(pref_key), f"{side}_hardest")
        prefs = config_store.prefs_store.set_hardest(pref_key, side, key, name, face)
    target = previous or f"{side} auto"
    return prefs, _undo([f"hardest {target}"]) if previous != key else ""


def _collect_hardest_candidates(
    account: profile_model.NormalizedAccountInput,
    catalog: profile_model.CatalogSnapshot,
    *, all_levels=False, query="",
) -> list[HardestCandidate]:
    result: list[HardestCandidate] = []
    exact = profile_model.parse_original_key(query.casefold())
    numeric = int(query) if query.isascii() and query.isdigit() else None
    by_id = exact is not None or numeric is not None
    for original_key, level in account.levels.items():
        if exact and original_key != query.casefold():
            continue
        if numeric is not None and numeric != level.level_id:
            continue
        if not all_levels and (not level.completed or level.excluded):
            continue
        classified = profile_model.classify_record(level, catalog)
        can_resolve = classified.mode_source == "unknown" and level.length is None
        if not all_levels and classified.mode == "unknown" and not can_resolve:
            continue
        catalog_name = catalog.lookup_name(level.namespace, level.level_id)
        name = level.level_name or catalog_name
        result.append(
            HardestCandidate(
                original_key=original_key,
                namespace=level.namespace,
                level_id=level.level_id,
                mode=classified.mode,
                name=name,
                by_id=by_id,
                alias=catalog_name if catalog_name != name else None,
                display_name=name or f"Level #{level.level_id}",
            )
        )
    return result


def _match_hardest_query(
    query: str, pool: list[HardestCandidate]
) -> tuple[str, list[HardestCandidate]]:
    """Return ('direct'|'pick'|'none', matches) for a hardest query."""
    cleaned = query.strip()
    if not cleaned:
        return "none", []
    q_cf = cleaned.casefold()

    # Direct original key (e.g. official:14 or online:10565740).
    if profile_model.parse_original_key(q_cf) is not None:
        key_hits = [c for c in pool if c.original_key == q_cf]
        if len(key_hits) == 1:
            return "direct", key_hits
        return "none", []

    # Pure positive integer ID match.
    if cleaned.isascii() and cleaned.isdigit():
        num = int(cleaned)
        if num > 0:
            id_hits = [c for c in pool if c.level_id == num]
            if len(id_hits) == 1:
                return "direct", id_hits
            if len(id_hits) > 1:
                id_hits.sort(key=lambda c: (c.namespace != "online", c.level_id))
                return "pick", id_hits

    # Exact case-insensitive name match.
    exact = [c for c in pool if q_cf in c.names()]
    if len(exact) == 1:
        return "direct", exact
    if len(exact) > 1:
        exact.sort(key=lambda c: (c.mode, c.namespace != "online", c.level_id))
        return "pick", exact

    # Non-exact substring or multi-token name match always enters picker confirmation.
    tokens = q_cf.split()
    fuzzy = [
        item for item in pool
        if any(
            q_cf in name or (len(tokens) > 1 and all(tok in name for tok in tokens))
            for name in item.names()
        )
    ]
    if not fuzzy:
        return "none", []
    fuzzy.sort(
        key=lambda c: (
            not (c.name or "").casefold().startswith(q_cf),
            len(c.name or ""),
            (c.name or "").casefold(),
            c.namespace != "online",
            c.level_id,
        )
    )
    return "pick", fuzzy


def _attach_authors(items: list[HardestCandidate]) -> tuple[HardestCandidate, ...]:
    enriched: list[HardestCandidate] = []
    for item in items:
        author = _lookup_author(item.namespace, item.level_id)
        enriched.append(replace(item, author=author))
    return tuple(enriched)


def _format_hardest_saved(
    candidate: HardestCandidate, prefs: profile_model.DisplayPreferences
) -> str:
    mode_label = _MODE_LABELS[candidate.mode]
    id_text = _format_level_id(candidate.namespace, candidate.level_id)
    first_line = f"已设置 {mode_label} Hardest：{candidate.display_name} ({id_text})"
    if prefs.mode == "plat" and candidate.mode == "classic":
        return f"{first_line}\n当前仅展示 Plat，设置已保存但当前不展示，切换至 both 可查看两侧。"
    if prefs.mode == "classic" and candidate.mode == "plat":
        return f"{first_line}\n当前仅展示 Classic，设置已保存但当前不展示，切换至 both 可查看两侧。"
    return first_line


def _selection_unchanged(
    owner: str, expected_profile_id: str | None, expected_version: int
) -> bool:
    with remote._locks[hash(owner) % len(remote._locks)]:
        if remote.selected.read_only:
            return False
        if remote.selected.lookup(owner) != expected_profile_id:
            return False
        if remote.selection_version(owner) != expected_version:
            return False
        if expected_profile_id is None:
            return not store.profiles.read_only and store.profiles.lookup(owner) is not None
        return True


def _prepare_hardest_sync(owner: str, query: str):
    loaded = _load_active_bundle(owner)
    if loaded is None:
        return "message", "暂无个人档案，请私聊 *gdlink 绑定。"
    profile_id, pref_key, version, bundle = loaded
    catalog = profile_model.load_local_catalog(include_level_cache=True)
    pool = _collect_hardest_candidates(bundle.account, catalog, query=query)
    kind, matches = _match_hardest_query(query, pool)
    if kind == "none":
        return "message", f"未在当前档案的有效通关记录中找到「{query}」，原设置未变更。"
    if kind == "direct":
        chosen = matches[0]
        if chosen.by_id or chosen.mode == "unknown":
            chosen = _resolve_pin(chosen)
            if chosen is None:
                return "message", "无法确认该关卡的模式或与档案冲突，原设置未变更。"
        if not _selection_unchanged(owner, profile_id, version):
            return "message", "当前档案已切换，原设置未变更，请重试。"
        prefs, undo = _update_pin(pref_key, chosen.mode, chosen.original_key, chosen.name, chosen.face_index)
        return "message", _format_hardest_saved(chosen, prefs) + undo
    total = len(matches)
    shown = _attach_authors(matches[:MAX_CANDIDATES])
    return "pick", (profile_id, pref_key, version, shown, total)


def _format_candidate_list(
    candidates: tuple[HardestCandidate, ...], total: int
) -> str:
    lines = ["找到多个候选关卡，请回复编号选择（回复 0 取消）："]
    for idx, item in enumerate(candidates, 1):
        parts = [item.display_name]
        if item.author:
            parts.append(item.author)
        parts.append(_format_level_id(item.namespace, item.level_id))
        parts.append(_MODE_LABELS.get(item.mode, "模式未知"))
        lines.append(f"{idx}. " + " · ".join(parts))
    if total > len(candidates):
        lines.append(f"共命中 {total} 个关卡，仅展示前 {len(candidates)} 个，建议输入关卡 ID 精确设置。")
    return "\n".join(lines)


def _confirm_hardest_sync(
    session: ConfigSession, chosen: HardestCandidate
) -> str:
    if not _selection_unchanged(
        session.owner, session.profile_id, session.selection_version
    ):
        return "当前档案已切换，本次选择已失效，原设置未变更。"
    loaded = _load_active_bundle(session.owner)
    if loaded is None:
        return "当前档案已变更或不可用，本次选择已失效，原设置未变更。"
    profile_id, pref_key, version, bundle = loaded
    if (
        profile_id != session.profile_id
        or pref_key != session.pref_key
        or version != session.selection_version
    ):
        return "当前档案已切换，本次选择已失效，原设置未变更。"
    level = bundle.account.levels.get(chosen.original_key)
    if level is None or not level.completed or level.excluded:
        return "该关卡已不再是当前档案的有效通关记录，原设置未变更。"
    catalog = profile_model.load_local_catalog(include_level_cache=True)
    classified = profile_model.classify_record(level, catalog)
    if level.level_name:
        chosen = replace(chosen, name=level.level_name, display_name=level.level_name)
    if classified.mode != chosen.mode or classified.mode_source == "conflict":
        return "该关卡的模式已变化或无法判定，原设置未变更。"
    if chosen.by_id or chosen.mode == "unknown":
        chosen = _resolve_pin(chosen)
    if chosen is None:
        return "该关卡的模式已变化或无法判定，原设置未变更。"
    if not _selection_unchanged(
        session.owner, session.profile_id, session.selection_version
    ):
        return "当前档案已切换，本次选择已失效，原设置未变更。"
    prefs, undo = _update_pin(session.pref_key, chosen.mode, chosen.original_key, chosen.name, chosen.face_index)
    return _format_hardest_saved(chosen, prefs) + undo


def _find_levels(owner, query):
    with remote._locks[hash(owner) % len(remote._locks)]:
        meta = _active_selection_meta(owner)
        if not meta:
            raise remote.ServiceError(
                "暂无个人档案，请私聊 *gdlink 绑定或 *gdimport 导入存档。"
            )
        profile, pref, version, bundle = _load_active_bundle(owner)
    catalog = profile_model.load_local_catalog(include_level_cache=True)
    pool = _collect_hardest_candidates(
        bundle.account, catalog, all_levels=True, query=query
    )
    kind, matches = _match_hardest_query(query, pool)
    if not matches:
        raise remote.ServiceError("当前档案未找到该关卡，请核对 ID 或关卡名。")
    return (
        profile,
        pref,
        version,
        bundle.account.username,
        kind,
        _attach_authors(matches[:MAX_CANDIDATES]),
        len(matches),
        catalog,
    )


def _percent(value):
    return "未知" if value is None else f"{value}%"


def _summary(view, two_player):
    correction = view["correction"]["normal"]
    state = (
        "已排除" if view["excluded"] else "已通关" if view["completed"] else "未通关"
    )
    if two_player and view["completed"]:
        state += " · Solo" if view["correction"]["solo"] else " · Duo"
    override = "无" if correction is None else _percent(correction)
    return (
        f"{state} · 普通 PB {_percent(view['normal'])}\n"
        f"原始 {_percent(view['raw']['normal'])} · 修正 {override}"
    )


def _plan_edit(session, view):
    action, value = session.action, session.value
    if action == "completed":
        if not view["raw"]["completed"]:
            raise remote.ServiceError("没有原始通关记录，无法修改通关资格。")
        if value.startswith("restore:"):
            normal = int(value.split(":")[1])
            raw = view["raw"]["normal"]
            if view["correction"]["solo"]:
                raise remote.ServiceError("请先撤销 Solo 声明，再恢复旧 PB 修正。")
            if raw is None or normal >= raw:
                raise remote.ServiceError("旧修正必须低于已知的原始普通 PB。")
            return {"excluded": False, "normal": normal}, (
                f"恢复通关并保留旧 PB 修正 {normal}%（通关优先）"
            )
        exclude = value == "exclude"
        if view["excluded"] == exclude:
            raise remote.ServiceError("通关资格已经是目标状态。")
        return {"excluded": exclude}, (
            "取消通关"
            if exclude
            else "恢复通关"
        )
    if action == "2p":
        if not session.two_player or not view["completed"]:
            raise remote.ServiceError("仅支持已有效通关且目录确认的双人关。")
        solo = value == "solo"
        if view["correction"]["solo"] == solo:
            raise remote.ServiceError(f"当前已是 {value.title()}，无需修改。")
        return {"solo": solo}, ("声明 Solo 通关" if solo else "撤销 Solo 声明，恢复默认 Duo")
    previous = view["correction"]["normal"]
    if previous == (None if value == "clear" else int(value)) and not (
        value != "clear" and view["completed"]
    ):
        raise remote.ServiceError("普通 PB 修正未变化，无需修改。")
    if value == "clear":
        return {"normal": None}, "清除普通 PB 修正，通关资格不变"
    raw = view["raw"]["normal"]
    if raw is None or int(value) >= raw:
        raise remote.ServiceError(
            "原始普通 PB 未知，无法下调。" if raw is None else f"修正值须低于 {raw}%。"
        )
    patch = {"normal": int(value)}
    message = f"普通 PB 改为 {int(value)}%"
    if view["completed"]:
        patch["excluded"] = True
        message += "，同时取消通关"
    return patch, message


def _revert_commands(key, before, patch):
    previous = before["correction"]
    old_pb = previous["normal"]
    restore = "restore" if old_pb is None else f"restore:{old_pb}"
    if "solo" in patch:
        commands = [f"2p {'solo' if previous['solo'] else 'duo'} {key}"]
        if patch["solo"] and old_pb is not None:
            commands.append(f"completed {restore} {key}")
        return commands
    if patch.get("excluded") is True:
        commands = [f"completed {restore} {key}"]
        if previous.get("solo"):
            commands.append(f"2p solo {key}")
        return commands
    if before.get("completed"):
        if old_pb is None:
            return [f"normal clear {key}"]
        return [f"completed {restore} {key}"]
    if "excluded" in patch:
        commands = [f"completed exclude {key}"]
        if previous["normal"] is not None:
            commands.append(f"normal {previous['normal']} {key}")
        return commands
    value = previous["normal"]
    return [f"normal {value if value is not None else 'clear'} {key}"]


def _edit_sync(session, chosen, catalog=None):
    owner, profile = session.owner, session.profile_id
    level = {"namespace": chosen.namespace, "id": chosen.level_id}
    title = f"{session.username} · {chosen.display_name} ({chosen.original_key})"

    def _fetch_detail():
        if profile is None:
            return profile_source.fetch_local_level_detail(owner, level)
        return profile_source.fetch_level_detail(owner, profile, level)

    def _submit(patch):
        if profile is None:
            return profile_source.submit_local_level_correction(owner, level, patch)
        return profile_source.submit_level_correction(owner, profile, level, patch)

    with remote._locks[hash(owner) % len(remote._locks)]:
        if not _selection_unchanged(owner, profile, session.selection_version):
            return "档案已切换，操作已失效。"
        catalog = catalog or profile_model.load_local_catalog(
            include_level_cache=True
        )
        session.two_player = chosen.namespace == "online" and bool(
            catalog.variant(chosen.level_id, chosen.mode)
        )
        view = _fetch_detail()
        summary = f"{title}\n{_summary(view, session.two_player)}"
        if session.action == "level":
            actions = []
            if view["raw"]["completed"]:
                actions.append(
                    "completed restore" if view["excluded"] else "completed exclude"
                )
            raw = view["raw"]["normal"]
            if raw is not None and raw > 0:
                actions.append(f"normal 0-{raw - 1}")
            if view["correction"]["normal"] is not None:
                actions.append("normal clear")
            if session.two_player and view["completed"]:
                target = "duo" if view["correction"]["solo"] else "solo"
                actions.append(f"*gdconfig 2p {target} {chosen.original_key}")
            return summary + (
                "\n可用操作 " + "、".join(actions)
                if actions
                else "\n暂无可用修正。"
            )
        patch, description = _plan_edit(session, view)
        commands = _revert_commands(chosen.original_key, view, patch)
        if patch.get("excluded") and view["correction"].get("solo"):
            description += "，已清除 Solo 声明"
        if (
            ((patch.get("excluded") is False and "normal" not in patch) or patch.get("solo"))
            and view["correction"]["normal"] is not None
        ):
            description += "，已清除普通 PB 修正"
        if sessions.get(session.key) is not session or not _selection_unchanged(
            owner, profile, session.selection_version
        ):
            return "操作已失效。"
        try:
            _submit(patch)
            if not _selection_unchanged(owner, profile, session.selection_version):
                return "提交后档案已切换，请切回原档案核实。"
            # Invalidate renders prepared before the correction.
            session.selection_version = remote.bump_selection_version(owner)
        except profile_source.CorrectionConflictError as exc:
            try:
                current = _fetch_detail()
                detail = _summary(current, session.two_player)
            except (profile_source.ServiceAuthError, remote.Missing):
                raise
            except Exception:
                return f"{exc} 未能读取最新状态，请用 *gdconfig level {chosen.original_key} 查询。"
            if not _selection_unchanged(owner, profile, session.selection_version):
                return "档案已切换，操作已失效。"
            return f"{exc}\n{title}\n{detail}"
        except (
            profile_source.CorrectionValidationError,
            profile_source.ServiceAuthError,
            remote.Missing,
        ):
            raise
        except Exception:
            return "提交结果未知，请先用 *gdconfig level 核实，勿重复提交。"
        if patch.get("excluded"):
            store = config_store.prefs_store
            try:
                with store.lock:
                    prefs = store.get(session.pref_key)
                    if chosen.original_key in (prefs.classic_hardest, prefs.plat_hardest):
                        if store.clear_hardest_if_matches(
                            session.pref_key,
                            [(side, chosen.original_key) for side in ("classic", "plat")],
                        ):
                            description += "，已清除手选 Hardest"
                            commands.append(f"hardest {chosen.original_key}")
                        else:
                            description += "（手选 Hardest 清理失败，请核对）"
            except Exception:
                description += "（手选 Hardest 清理失败，请核对）"
        undo = _undo(commands)
        try:
            view = _fetch_detail()
            if not _selection_unchanged(owner, profile, session.selection_version):
                return "提交后档案已切换，请切回原档案核实。"
            return f"已保存 · {title}\n{description}\n{_summary(view, session.two_player)}{undo}"
        except Exception:
            return f"已提交，回读待核实。请用 *gdconfig level {chosen.original_key} 查询，无需重复写入。{undo}"


async def _edit(session, chosen, catalog=None):
    session.busy = True
    if session.timer:
        session.timer.cancel()
    try:
        result = await asyncio.to_thread(_edit_sync, session, chosen, catalog)
        if sessions.get(session.key) is not session:
            return "原操作已失效。"
        return result
    except remote.ServiceError as exc:
        return str(exc)
    except Exception as exc:
        logger.warning(f"[gdconfig] level request failed: {type(exc).__name__}")
        return "查询失败，请稍后再试。"
    finally:
        close(session)


async def _start_edit(key, owner, action, rest):
    value, query = "", rest
    if action != "level":
        args = rest.split(maxsplit=1)
        if len(args) != 2:
            return HELP_TEXT
        value, query = args[0].lower(), args[1]
        patterns = {
            "normal": "clear|[0-9]{1,2}",
            "completed": "exclude|restore(?::[0-9]{1,2})?",
            "2p": "solo|duo",
        }
        if not re.fullmatch(patterns[action], value):
            return HELP_TEXT
    if not query:
        return HELP_TEXT
    pending = _open_picker(key, owner, "", None, -1, ())
    pending.busy = True
    try:
        (
            profile,
            pref,
            version,
            username,
            kind,
            candidates,
            total,
            catalog,
        ) = await asyncio.to_thread(_find_levels, owner, query)
        if (
            not await asyncio.to_thread(_selection_unchanged, owner, profile, version)
            or sessions.get(key) is not pending
        ):
            return "操作已失效。"
    finally:
        close(pending)
    session = _open_picker(key, owner, pref, profile, version, candidates)
    session.action, session.value, session.username = action, value, username
    if kind == "direct":
        return await _edit(session, candidates[0], catalog)
    prompt = _format_candidate_list(candidates, total)
    return prompt if action == "level" else "选定后立即生效。\n" + prompt


async def handle_command(
    session_key: tuple[str, str], owner: str, raw_arg: str
) -> str:
    text = raw_arg.strip()
    try:
        if not text:
            return await asyncio.to_thread(_status_sync, owner)
        match = _FIRST_TOKEN_RE.match(text)
        if match is None:
            return HELP_TEXT
        sub = match.group(1).casefold()
        rest = (match.group(2) or "").strip()

        if sub in ("help", "帮助"):
            return HELP_TEXT
        if sub in ("level", "normal", "completed", "2p"):
            return await _start_edit(session_key, owner, sub, rest)
        if sub == "mode":
            parts = rest.split()
            if len(parts) != 1:
                return "用法：*gdconfig mode <auto|classic|plat|both>"
            return await asyncio.to_thread(_set_mode_sync, owner, parts[0])
        if sub == "hide":
            parts = rest.split()
            if len(parts) > 1:
                return "用法：*gdconfig hide <on|off>"
            return await asyncio.to_thread(_set_hide_sync, owner, parts[0] if parts else "")
        if sub == "hardest":
            if not rest:
                return "用法：*gdconfig hardest <关卡ID或关卡名> 或 *gdconfig hardest <classic|plat> auto"
            parts = rest.split()
            if (
                len(parts) == 2
                and parts[0].casefold() in ("classic", "plat")
                and parts[1].casefold() == "auto"
            ):
                return await asyncio.to_thread(
                    _reset_hardest_sync, owner, parts[0].casefold()
                )
            outcome, payload = await asyncio.to_thread(
                _prepare_hardest_sync, owner, rest
            )
            if outcome == "message":
                return payload
            profile_id, pref_key, version, candidates, total = payload
            _open_picker(
                session_key, owner, pref_key, profile_id, version, candidates
            )
            return _format_candidate_list(candidates, total)
        return "未识别的配置指令，请发送 *gdconfig help 查看用法。"
    except remote.ServiceError as exc:
        return str(exc)
    except Exception as exc:
        logger.warning(f"[gdconfig] command failed: {type(exc).__name__}")
        return "暂时无法处理配置请求，请稍后再试。"


def matches_reply(session_key: tuple[str, str], text: str) -> bool:
    if session_key not in sessions:
        return False
    stripped = text.strip()
    return stripped in ("0", "取消", "结束") or (stripped.isascii() and stripped.isdigit())


async def handle_reply(session_key: tuple[str, str], text: str) -> str | None:
    session = sessions.get(session_key)
    if session is None:
        return None
    if session.busy:
        return "正在校验选择，请稍后再试。"
    stripped = text.strip()
    if stripped in ("0", "取消", "结束"):
        close(session)
        return "已取消，原设置未变更。"
    if not (stripped.isascii() and stripped.isdigit()):
        return None
    if len(stripped) > 10:
        return "编号过长，请重新选择。"
    index = int(stripped)
    if index < 1 or index > len(session.candidates):
        return f"请输入 1-{len(session.candidates)} 的编号，或回复 0 取消。"
    chosen = session.candidates[index - 1]
    if session.action:
        return await _edit(session, chosen)
    session.busy = True
    if session.timer is not None:
        session.timer.cancel()
        session.timer = None
    try:
        return await asyncio.to_thread(_confirm_hardest_sync, session, chosen)
    except remote.ServiceError as exc:
        return str(exc)
    except Exception as exc:
        logger.warning(f"[gdconfig] picker confirm failed: {type(exc).__name__}")
        return "校验通关状态失败，原设置未变更，请稍后再试。"
    finally:
        close(session)
