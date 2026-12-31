"""Two-in-one *gdprogress command (single-level progress card & 7-day digest)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace

from nonebot import logger

from ...gdlevelsearch.api import gdapi, official_levels, thumbnail
from ..models import profile_model, progress_model
from ..render import progress_render
from ..services import profile_source, remote
from ..storage import config_store
from ..storage.state import store
from . import config_command, profile_command

PICKER_TIMEOUT_SECONDS = 60
_slots = asyncio.Semaphore(2)
_THUMB_SLOTS = asyncio.Semaphore(6)
_THUMB_TIMEOUT = 8.0

HELP_TEXT = (
    "*gdprogress 用法（私聊或群聊，作用于本人当前档案）：\n"
    "• *gdprogress <关卡名或ID> — 生成单关进度卡（PB、总次数、破纪录曲线，本地档与同步档均可用）\n"
    "• *gdprogress — 生成本人近 7 日进度周报（同步档满 8 天基线后开放）\n"
    "示例：*gdprogress Bloodbath / *gdprogress 10565740 / *gdprogress"
)


@dataclass(eq=False, repr=False)
class ProgressPickerSession:
    key: tuple[str, str]
    owner: str
    profile_id: str | None
    selection_version: int
    candidates: tuple[config_command.HardestCandidate, ...]
    timer: asyncio.TimerHandle | None = None
    busy: bool = False


sessions: dict[tuple[str, str], ProgressPickerSession] = {}


def close(session: ProgressPickerSession | None) -> None:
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
    profile_id: str | None,
    selection_version: int,
    candidates: tuple[config_command.HardestCandidate, ...],
) -> ProgressPickerSession:
    close_for(key)
    session = ProgressPickerSession(
        key=key,
        owner=owner,
        profile_id=profile_id,
        selection_version=selection_version,
        candidates=candidates,
    )
    sessions[key] = session
    session.timer = asyncio.get_running_loop().call_later(
        PICKER_TIMEOUT_SECONDS, close, session
    )
    return session


def matches_reply(key: tuple[str, str], text: str) -> bool:
    session = sessions.get(key)
    if session is None or session.busy:
        return False
    stripped = text.strip()
    if not (stripped.isascii() and stripped.isdigit()):
        return False
    num = int(stripped)
    return 0 <= num <= len(session.candidates)


def _selection_unchanged(
    owner: str, expected_profile: str | None, expected_version: int
) -> bool:
    try:
        current_profile = remote.selected.lookup(owner)
    except Exception:
        return False
    return (
        current_profile == expected_profile
        and remote.selection_version(owner) == expected_version
    )


def _load_bundle_sync(
    owner: str,
    *,
    include_activity: bool = False,
) -> tuple[str | None, int, profile_source.FetchedProfileBundle] | None:
    """Load caller's active archive (synced service or local import)."""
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
            return (
                None,
                version,
                profile_source.FetchedProfileBundle(
                    account=profile_model.normalize_local_profile(
                        local,
                        corrections=config_store.prefs_store.get_local_corrections(
                            owner
                        ),
                    ),
                    activity_view=None,
                    activity_degraded_reason=None,
                ),
            )
        bundle = profile_source.fetch_service_profile(
            owner,
            profile_id,
            cache=profile_command._query_cache,
            include_activity=include_activity,
            verify_selection=lambda: remote.selected.lookup(owner),
        )
        return profile_id, version, bundle


async def _fetch_thumbnails(
    targets: Sequence[tuple[str, int] | int],
) -> dict[tuple[str, int] | int, bytes | None]:
    normalized: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in targets:
        if isinstance(item, tuple) and len(item) == 2:
            ns, lid = item
        else:
            ns, lid = "online", item
        if isinstance(lid, int) and lid > 0 and (ns, lid) not in seen:
            seen.add((ns, lid))
            normalized.append((ns, lid))
    if not normalized:
        return {}
    images: dict[tuple[str, int] | int, bytes | None] = {}

    async def _one(namespace: str, level_id: int) -> None:
        async with _THUMB_SLOTS:
            try:
                images[official_levels.cover_key(namespace, level_id)] = (
                    await thumbnail.fetch_level_thumbnail(namespace, level_id)
                )
            except Exception as exc:
                logger.debug(
                    f"[gdprogress] cover {namespace}:{level_id}: {type(exc).__name__}"
                )

    try:
        await asyncio.wait_for(
            asyncio.gather(*(_one(ns, lid) for ns, lid in normalized)),
            _THUMB_TIMEOUT,
        )
    except asyncio.TimeoutError:
        pass
    return images


def _format_remaining(seconds: int | None) -> str:
    if seconds is None or seconds <= 0:
        return "即将开放"
    hours_total = max(1, (seconds + 3599) // 3600)
    days, hours = divmod(hours_total, 24)
    if days > 0 and hours > 0:
        return f"约 {days} 天 {hours} 小时"
    if days > 0:
        return f"约 {days} 天"
    return f"约 {hours} 小时"


_ONLINE_META_TIMEOUT = 6.0


def _fetch_online_icons_sync(
    account: profile_model.NormalizedAccountInput,
) -> dict[str, object]:
    """Fetch public GD icons when local/incomplete profile lacks cube appearance."""
    if profile_command._has_complete_icons(account.icons):
        return {}
    name = (account.username or "").strip()
    account_id = account.account_id
    if (not name or name == "游客") and not account_id:
        return {}
    try:
        user = None
        if name and name != "游客":
            cand = gdapi.get_user_by_name(name)
            if (
                cand
                and (cand.user_name or "").casefold() == name.casefold()
                and (not account_id or cand.account_id == account_id)
            ):
                user = cand
        if user is None and account_id:
            cand = gdapi.get_user_info(account_id)
            if cand and (not cand.account_id or cand.account_id == account_id):
                user = cand
        return profile_command._extract_icons(user)
    except Exception as exc:
        logger.debug(f"[gdprogress] online icon lookup skipped: {type(exc).__name__}")
        return {}


async def _fetch_online_icons(
    account: profile_model.NormalizedAccountInput,
) -> dict[str, object]:
    if profile_command._has_complete_icons(account.icons):
        return {}
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_fetch_online_icons_sync, account),
            timeout=_ONLINE_META_TIMEOUT,
        )
    except asyncio.TimeoutError:
        return {}


def _fetch_single_level_extras_sync(
    owner: str,
    profile_id: str | None,
    level: profile_model.NormalizedLevel,
) -> tuple[dict | None, list[dict] | None, int | None, str | None, str | None]:
    """Best-effort fetch of observed completion date, live PB events, coins, and author."""
    completion_item: dict | None = None
    pb_events: list[dict] | None = None
    if profile_id is not None and not level.excluded:
        level_payload = {"namespace": level.namespace, "id": level.level_id}
        if level.completed:
            try:
                resp = profile_source.service_request(
                    owner,
                    "progress",
                    timeout=profile_source.SUMMARY_TIMEOUT,
                    profile=profile_id,
                    kind="completions",
                    level=level_payload,
                    limit=5,
                )
                items = resp.get("items") if isinstance(resp, dict) else None
                if isinstance(items, list) and items and isinstance(items[0], dict):
                    completion_item = items[0]
            except Exception as exc:
                logger.debug(
                    f"[gdprogress] completions lookup skipped: {type(exc).__name__}"
                )
        try:
            resp = profile_source.service_request(
                owner,
                "progress",
                timeout=profile_source.SUMMARY_TIMEOUT,
                profile=profile_id,
                kind="events",
                level=level_payload,
                limit=256,
            )
            items = resp.get("items") if isinstance(resp, dict) else None
            if isinstance(items, list) and items:
                pb_events = [row for row in items if isinstance(row, dict)]
        except Exception as exc:
            logger.debug(
                f"[gdprogress] events lookup skipped: {type(exc).__name__}"
            )

    total_coins: int | None = None
    coin_kind: str | None = None
    online_author: str | None = None
    if level.namespace == "official":
        meta = official_levels.get_official_meta(level.level_id)
        if meta is not None:
            total_coins = meta.coins
            coin_kind = meta.coin_kind
            online_author = meta.author
        else:
            online_author = "RobTop"
    elif level.namespace == "online":
        try:
            from ...gdlevelsearch.api import cache

            cached = cache.read_json("levels", str(level.level_id))
            if isinstance(cached, dict):
                raw_coins = cached.get("coins")
                if isinstance(raw_coins, int) and not isinstance(raw_coins, bool):
                    total_coins = max(0, min(3, raw_coins))
                    coin_kind = (
                        "verified" if cached.get("verified_coins") else "unverified"
                    )
                raw_creator = cached.get("creator_name")
                if isinstance(raw_creator, str) and raw_creator.strip():
                    online_author = raw_creator.strip()
        except Exception as exc:
            logger.debug(f"[gdprogress] coin cache skipped: {type(exc).__name__}")
        # Cache miss: query GD API directly so coins & author show up even for unsearched levels.
        if total_coins is None:
            try:
                gdlevel = gdapi.get_level_by_id(level.level_id)
                if gdlevel is not None:
                    raw_coins = getattr(gdlevel, "coins", None)
                    if isinstance(raw_coins, int) and not isinstance(raw_coins, bool):
                        total_coins = max(0, min(3, raw_coins))
                        coin_kind = (
                            "verified"
                            if getattr(gdlevel, "verified_coins", False)
                            else "unverified"
                        )
                    creator = getattr(gdlevel, "creator_name", None)
                    if not online_author and isinstance(creator, str) and creator.strip():
                        online_author = creator.strip()
            except Exception as exc:
                logger.debug(
                    f"[gdprogress] online level meta skipped: {type(exc).__name__}"
                )
    return completion_item, pb_events, total_coins, coin_kind, online_author


async def _fetch_single_level_extras(
    owner: str,
    profile_id: str | None,
    level: profile_model.NormalizedLevel,
) -> tuple[dict | None, list[dict] | None, int | None, str | None, str | None]:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_fetch_single_level_extras_sync, owner, profile_id, level),
            timeout=_THUMB_TIMEOUT,
        )
    except asyncio.TimeoutError:
        return None, None, None, None, None


async def _render_single_level(
    owner: str,
    profile_id: str | None,
    version: int,
    bundle: profile_source.FetchedProfileBundle,
    candidate: config_command.HardestCandidate,
    catalog: profile_model.CatalogSnapshot,
) -> bytes | str:
    level = bundle.account.levels.get(candidate.original_key)
    if level is None:
        return "未在当前档案中找到该关卡的游玩记录。"

    thumb_targets: list[tuple[str, int]] = [(level.namespace, level.level_id)]
    extras, images, online_icons = await asyncio.gather(
        _fetch_single_level_extras(owner, profile_id, level),
        _fetch_thumbnails(thumb_targets),
        _fetch_online_icons(bundle.account),
    )
    completion_item, pb_events, total_coins, coin_kind, online_author = extras
    model = await asyncio.to_thread(
        progress_model.build_single_level_progress,
        bundle.account,
        level,
        catalog,
        author=candidate.author or online_author,
        activity_view=bundle.activity_view,
        completion_item=completion_item,
        pb_events=pb_events,
        total_coins=total_coins,
        coin_kind=coin_kind,
        icons_override=online_icons or None,
    )
    png = await asyncio.to_thread(progress_render.render_single_level, model, images)

    if not _selection_unchanged(owner, profile_id, version):
        return "档案已切换，请重新发送 *gdprogress。"
    return png


async def generate_weekly(owner: str) -> bytes | str:
    """Generate the no-arg 7-day *gdprogress digest for the caller."""
    if _slots.locked():
        return "进度周报生成中，请稍后再试。"
    async with _slots:
        try:
            loaded = await asyncio.to_thread(
                _load_bundle_sync, owner, include_activity=True
            )
            if loaded is None:
                hint = remote.unselected_hint(owner)
                return hint or "暂无个人档案，请先私聊 *gdlink 绑定同步，或 *gdimport 导入存档。"

            profile_id, version, bundle = loaded
            if profile_id is None:
                return (
                    "本地导入档暂不支持 7 日动态周报（仅同步档支持）。\n"
                    "发送 *gdprogress <关卡名或ID> 可直接查看单关进度与破纪录曲线。"
                )

            catalog = await asyncio.to_thread(
                profile_model.load_local_catalog, include_level_cache=True
            )
            model = await asyncio.to_thread(
                progress_model.build_weekly_progress,
                bundle.account,
                catalog,
                activity_view=bundle.activity_view,
                activity_degraded_reason=bundle.activity_degraded_reason,
            )

            if not model.gate.eligible:
                if model.gate.status == "warming_up_8d":
                    wait_txt = _format_remaining(model.gate.remaining_seconds)
                    return (
                        f"同步档案正在建立 8 天基线，还需{wait_txt}开放 7 日动态周报。\n"
                        "期间可先发送 *gdprogress <关卡名或ID> 查看单关进度。"
                    )
                if model.gate.status == "awaiting_first_baseline":
                    return (
                        "档案尚未完成首次有效磁盘同步，完成一次游戏内正常保存同步后开始计时（满 8 天开放 7 日动态）。\n"
                        "期间可先发送 *gdprogress <关卡名或ID> 查看单关进度。"
                    )
                return (
                    "7 日动态暂不可用，请稍后再试。\n"
                    "可先发送 *gdprogress <关卡名或ID> 查看单关进度。"
                )

            if not model.has_content:
                if (
                    model.wins_status == "insufficient_evidence"
                    or model.focus.status == "insufficient_evidence"
                ):
                    return (
                        "近 7 天采样覆盖不足，暂无可确认的活动记录。\n"
                        "可发送 *gdprogress <关卡名或ID> 查看单关进度。"
                    )
                return (
                    "近 7 天暂无可展示的通关或攻坚记录。\n"
                    "可发送 *gdprogress <关卡名或ID> 查看单关进度。"
                )

            thumb_targets: list[tuple[str, int]] = [
                (c.namespace, c.level_id) for c in model.recent_clears
            ] + [
                (c.namespace, c.level_id) for c in model.focus.cards
            ]
            images, online_icons = await asyncio.gather(
                _fetch_thumbnails(thumb_targets),
                _fetch_online_icons(bundle.account),
            )
            if online_icons:
                model = replace(model, icons=online_icons)
            png = await asyncio.to_thread(progress_render.render_weekly, model, images)

            if not _selection_unchanged(owner, profile_id, version):
                return "档案已切换，请重新发送 *gdprogress。"
            return png
        except remote.ServiceError as exc:
            return str(exc)
        except Exception as exc:
            logger.warning(f"[gdprogress] generate_weekly failed: {type(exc).__name__}: {exc}")
            return "暂时无法生成 7 日进度周报，请稍后再试。"


def _safe_echo(text: str, limit: int = 40) -> str:
    """Avoid QQ URL-filter rejections when echoing user input or level names."""
    cleaned = " ".join(text.split()).replace(".", "·")
    return cleaned[:limit] + ("…" if len(cleaned) > limit else "")


def _format_picker_prompt(
    query: str, candidates: tuple[config_command.HardestCandidate, ...]
) -> str:
    lines = [
        f"找到多个与「{_safe_echo(query)}」匹配的关卡，请回复编号（60 秒内有效，回复 0 取消）："
    ]
    for idx, item in enumerate(candidates, start=1):
        id_text = config_command._format_level_id(item.namespace, item.level_id)
        author = f" by {_safe_echo(item.author, 24)}" if item.author else ""
        mode_tag = "Plat" if item.mode == "plat" else ("Classic" if item.mode == "classic" else "未知模式")
        lines.append(
            f"{idx}. {_safe_echo(item.display_name, 36)}{author} ({id_text} · {mode_tag})"
        )
    return "\n".join(lines)


async def handle_command(
    picker_key: tuple[str, str],
    owner: str,
    raw_arg: str,
) -> bytes | str:
    """Entry point for *gdprogress (no-arg weekly digest or single-level card)."""
    close_for(picker_key)
    query = raw_arg.strip()
    if query.casefold() in ("help", "帮助"):
        return HELP_TEXT
    if not query:
        return await generate_weekly(owner)
    if _slots.locked():
        return "进度卡片生成中，请稍后再试。"

    async with _slots:
        try:
            loaded = await asyncio.to_thread(
                _load_bundle_sync, owner, include_activity=False
            )
            if loaded is None:
                hint = remote.unselected_hint(owner)
                return hint or "暂无个人档案，请先私聊 *gdlink 绑定同步，或 *gdimport 导入存档。"

            profile_id, version, bundle = loaded
            catalog = await asyncio.to_thread(
                profile_model.load_local_catalog, include_level_cache=True
            )
            pool = await asyncio.to_thread(
                config_command._collect_hardest_candidates,
                bundle.account,
                catalog,
                all_levels=True,
                query=query,
            )
            kind, matches = config_command._match_hardest_query(query, pool)
            if kind == "none":
                return (
                    f"未在当前档案中找到「{_safe_echo(query)}」的游玩记录"
                    "（仅支持查询你已游玩或通关的关卡，请检查关卡名或 ID）。"
                )
            if kind == "direct":
                enriched = await asyncio.to_thread(
                    config_command._attach_authors, [matches[0]]
                )
                return await _render_single_level(
                    owner, profile_id, version, bundle, enriched[0], catalog
                )

            candidates = await asyncio.to_thread(
                config_command._attach_authors,
                matches[: config_command.MAX_CANDIDATES],
            )
            _open_picker(picker_key, owner, profile_id, version, candidates)
            return _format_picker_prompt(query, candidates)
        except remote.ServiceError as exc:
            return str(exc)
        except Exception as exc:
            logger.warning(f"[gdprogress] handle_command failed: {type(exc).__name__}: {exc}")
            return "暂时无法查询该关卡进度，请稍后再试。"


async def handle_reply(
    picker_key: tuple[str, str],
    text: str,
) -> bytes | str | None:
    session = sessions.get(picker_key)
    if session is None or session.busy:
        return None
    stripped = text.strip()
    if not (stripped.isascii() and stripped.isdigit()):
        return None
    choice = int(stripped)
    if choice == 0:
        close(session)
        return "已取消选择。"
    if not (1 <= choice <= len(session.candidates)):
        return None

    session.busy = True
    try:
        close(session)
        if not _selection_unchanged(
            session.owner, session.profile_id, session.selection_version
        ):
            return "档案已切换，请重新发送 *gdprogress。"
        chosen = session.candidates[choice - 1]
        async with _slots:
            try:
                loaded = await asyncio.to_thread(
                    _load_bundle_sync, session.owner, include_activity=False
                )
                if loaded is None:
                    return "暂无个人档案，请先私聊 *gdlink 绑定同步，或 *gdimport 导入存档。"
                profile_id, version, bundle = loaded
                if (
                    profile_id != session.profile_id
                    or version != session.selection_version
                ):
                    return "档案已切换，请重新发送 *gdprogress。"
                catalog = await asyncio.to_thread(
                    profile_model.load_local_catalog, include_level_cache=True
                )
                return await _render_single_level(
                    session.owner, profile_id, version, bundle, chosen, catalog
                )
            except remote.ServiceError as exc:
                return str(exc)
            except Exception as exc:
                logger.warning(
                    f"[gdprogress] handle_reply failed: {type(exc).__name__}: {exc}"
                )
                return "暂时无法生成该关卡进度卡，请稍后再试。"
    finally:
        session.busy = False
