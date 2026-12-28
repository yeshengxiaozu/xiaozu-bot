"""Private *gdconfig command for Bot-local *gdprofile display preferences."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass

from nonebot import logger

from . import config_store, profile_command, profile_model, profile_source, remote
from .state import store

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

HELP_TEXT = (
    "*gdconfig 用法（仅限私聊，作用于本人当前选中档案）：\n"
    "• *gdconfig — 查看当前展示模式与两侧 Hardest\n"
    "• *gdconfig mode <auto|classic|plat|both> — 设置 Hardest/Top 展示模式\n"
    "• *gdconfig hardest <关卡ID或关卡名> — 手动指定对应模式的 Hardest\n"
    "• *gdconfig hardest classic auto — 恢复 Classic 自动选择\n"
    "• *gdconfig hardest plat auto — 恢复 Plat 自动选择\n"
    "示例：*gdconfig mode both / *gdconfig hardest Bloodbath\n"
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
        return "RobTop"
    from ..gdlevelsearch.api import cache, gddl_store, platapi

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
        profile_id = remote.selected.lookup(owner)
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
        profile_id = remote.selected.lookup(owner)
        version = remote.selection_version(owner)
        if profile_id is None:
            if store.profiles.read_only:
                raise remote.ServiceError("导入档暂不可用，请稍后再试。")
            local = store.profiles.lookup(owner)
            if not local:
                return None
            bundle = profile_source.FetchedProfileBundle(
                account=profile_model.normalize_local_profile(local),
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


def _status_sync(owner: str) -> str:
    loaded = _load_active_bundle(owner)
    if loaded is None:
        return "暂无个人档案，请私聊 *gdlink 绑定或 *gdimport 导入。"
    _profile_id, pref_key, _version, bundle = loaded
    prefs = config_store.prefs_store.get(pref_key)
    model = profile_source.build_view(
        bundle, include_level_cache=True, preferences=prefs
    )
    if model.top.excluded_manual_hardest:
        config_store.prefs_store.clear_hardest_if_matches(
            pref_key, model.top.excluded_manual_hardest
        )
    view_label = _VIEW_LABELS.get(model.header.profile_mode, model.header.profile_mode)
    name = model.header.username or "未命名"
    lines = [
        f"档案：{name} · {view_label}",
        f"展示模式：{model.top.display_mode}",
        _format_hardest_line("Classic", model.top.classic, model.top.display_mode),
        _format_hardest_line("Plat", model.top.plat, model.top.display_mode),
    ]
    return "\n".join(lines)


def _set_mode_sync(owner: str, mode_arg: str) -> str:
    normalized = mode_arg.strip().casefold()
    if normalized not in profile_model.VALID_DISPLAY_MODES:
        return "展示模式仅支持 auto / classic / plat / both，原设置未变更。"
    meta = _active_selection_meta(owner)
    if meta is None:
        return "暂无个人档案，请私聊 *gdlink 绑定或 *gdimport 导入。"
    _profile_id, pref_key, _version = meta
    config_store.prefs_store.set_mode(pref_key, normalized)
    return f"已将展示模式设为 {normalized}。发送 *gdprofile 查看效果。"


def _reset_hardest_sync(owner: str, side: str) -> str:
    meta = _active_selection_meta(owner)
    if meta is None:
        return "暂无个人档案，请私聊 *gdlink 绑定或 *gdimport 导入。"
    _profile_id, pref_key, _version = meta
    config_store.prefs_store.set_hardest(pref_key, side, None)
    return f"已恢复 {_MODE_LABELS[side]} Hardest 为自动选择。发送 *gdprofile 查看效果。"


def _collect_hardest_candidates(
    account: profile_model.NormalizedAccountInput,
    catalog: profile_model.CatalogSnapshot,
) -> list[HardestCandidate]:
    result: list[HardestCandidate] = []
    for original_key, level in account.levels.items():
        if not level.completed or level.excluded:
            continue
        classified = profile_model.classify_level(
            level.namespace,
            level.level_id,
            stars=level.stars,
            length=level.length,
            stars_conflict=level.stars_conflict,
            mode_conflict=level.mode_conflict,
            catalog=catalog,
            save_demon_difficulty=level.demon_difficulty,
        )
        if classified.mode not in ("classic", "plat"):
            continue
        name = catalog.lookup_name(level.namespace, level.level_id)
        result.append(
            HardestCandidate(
                original_key=original_key,
                namespace=level.namespace,
                level_id=level.level_id,
                mode=classified.mode,
                name=name,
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
    exact = [c for c in pool if c.name and c.name.casefold() == q_cf]
    if len(exact) == 1:
        return "direct", exact
    if len(exact) > 1:
        exact.sort(key=lambda c: (c.mode, c.namespace != "online", c.level_id))
        return "pick", exact

    # Non-exact substring or multi-token name match always enters picker confirmation.
    tokens = q_cf.split()
    fuzzy: list[HardestCandidate] = []
    for item in pool:
        if not item.name:
            continue
        name_cf = item.name.casefold()
        if q_cf in name_cf or (len(tokens) > 1 and all(tok in name_cf for tok in tokens)):
            fuzzy.append(item)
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
        enriched.append(
            HardestCandidate(
                original_key=item.original_key,
                namespace=item.namespace,
                level_id=item.level_id,
                mode=item.mode,
                name=item.name,
                display_name=item.display_name,
                author=author,
            )
        )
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
        return "message", "暂无个人档案，请私聊 *gdlink 绑定或 *gdimport 导入。"
    profile_id, pref_key, version, bundle = loaded
    catalog = profile_model.load_local_catalog(include_level_cache=True)
    pool = _collect_hardest_candidates(bundle.account, catalog)
    kind, matches = _match_hardest_query(query, pool)
    if kind == "none":
        return "message", f"未在当前档案的有效通关记录中找到「{query}」，原设置未变更。"
    if kind == "direct":
        chosen = matches[0]
        if not _selection_unchanged(owner, profile_id, version):
            return "message", "当前档案已切换，原设置未变更，请重试。"
        prefs = config_store.prefs_store.set_hardest(
            pref_key, chosen.mode, chosen.original_key
        )
        return "message", _format_hardest_saved(chosen, prefs)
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
        parts.append(_MODE_LABELS[item.mode])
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
    classified = profile_model.classify_level(
        level.namespace,
        level.level_id,
        stars=level.stars,
        length=level.length,
        stars_conflict=level.stars_conflict,
        mode_conflict=level.mode_conflict,
        catalog=catalog,
        save_demon_difficulty=level.demon_difficulty,
    )
    if classified.mode != chosen.mode:
        return "该关卡的模式已变化或无法判定，原设置未变更。"
    if not _selection_unchanged(
        session.owner, session.profile_id, session.selection_version
    ):
        return "当前档案已切换，本次选择已失效，原设置未变更。"
    prefs = config_store.prefs_store.set_hardest(
        session.pref_key, chosen.mode, chosen.original_key
    )
    return _format_hardest_saved(chosen, prefs)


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
        if sub == "mode":
            parts = rest.split()
            if len(parts) != 1:
                return "用法：*gdconfig mode <auto|classic|plat|both>"
            return await asyncio.to_thread(_set_mode_sync, owner, parts[0])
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
    index = int(stripped)
    if index < 1 or index > len(session.candidates):
        return f"请输入 1-{len(session.candidates)} 的编号，或回复 0 取消。"
    chosen = session.candidates[index - 1]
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
