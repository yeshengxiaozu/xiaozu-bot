"""Generate static homepages for the caller or a specified user without blocking."""

import asyncio
import os
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from nonebot import logger

from xiaozu_bot.utils.plugin_state import remaining

from ...gdlevelsearch.api import gdapi
from ...gdlevelsearch.render.icons import FORMS
from ..models import profile_model, read_model
from ..models.profile_model import (
    DEMON_DIFFICULTIES,
    NON_DEMON_BUCKETS,
    EntryCountItem,
    NonDemonSplitRow,
)
from ..render import profile_render
from ..services import profile_source, remote
from ..storage import config_store
from ..storage.state import store
from . import b50

_slots = asyncio.Semaphore(2)
_PROGRESS_STAT_KEYS: tuple[str, ...] = (
    "stars",
    "moons",
    "demons",
    "secret_coins",
    "user_coins",
    "diamonds",
)
_REMOTE_SCAN_WORKERS = 4
_INDEX_STALE_SECONDS = 6 * 3600
_query_cache = profile_source.QueryViewCache(
    max_entries=profile_source.DEFAULT_CACHE_SIZE,
    persist_dir=Path(__file__).resolve().parents[1] / "data" / "query_cache",
    max_disk_entries=profile_source.DEFAULT_DISK_CACHE_SIZE,
)


def _evict_query_cache(owner: str, profile_id: str) -> None:
    _query_cache.evict(profile_source._current_env_url(), owner, profile_id)


remote.register_cache_evictor(_evict_query_cache)


@dataclass(frozen=True)
class _Candidate:
    kind: str  # "local" | "remote"
    owner: str
    profile_id: str | None
    stats: Mapping[str, object]
    timestamp: float
    completed_count: int | None
    local_profile: dict | None = None
    device: str | None = None


def _non_neg_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _positive_int(value) -> int | None:
    num = _non_neg_int(value)
    return num if num is not None and num > 0 else None


def _parse_timestamp(value) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if value >= 0 else 0.0
    if isinstance(value, str) and value.strip():
        try:
            return max(0.0, datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return 0.0
    return 0.0


def _local_completed_count(profile: Mapping[str, object]) -> int:
    levels = profile.get("levels")
    if not isinstance(levels, Mapping):
        return 0
    return sum(
        1 for rec in levels.values() if isinstance(rec, Mapping) and rec.get("completed")
    )


def _dominates(stats_a: Mapping[str, object], stats_b: Mapping[str, object]) -> bool:
    """Return True if stats_a is >= stats_b on all 6 stats and strictly > on at least 1."""
    strictly_greater = False
    for key in _PROGRESS_STAT_KEYS:
        va = _non_neg_int(stats_a.get(key)) if isinstance(stats_a, Mapping) else None
        vb = _non_neg_int(stats_b.get(key)) if isinstance(stats_b, Mapping) else None
        if va is None and vb is None:
            continue
        if va is None or (vb is not None and va < vb):
            return False
        if vb is None or va > vb:
            strictly_greater = True
    return strictly_greater


def _pick_latest(candidates: list[_Candidate]) -> _Candidate:
    """Choose the latest candidate via dominance, then timestamp, then completed count."""
    if len(candidates) == 1:
        return candidates[0]
    maximal = [
        item
        for item in candidates
        if not any(_dominates(other.stats, item.stats) for other in candidates if other is not item)
    ]
    pool = maximal or candidates
    if len(pool) > 1:
        max_ts = max(item.timestamp for item in pool)
        ts_tied = [item for item in pool if item.timestamp == max_ts]
        if len(ts_tied) > 1 and any(item.completed_count is None for item in ts_tied):
            resolved = []
            for item in ts_tied:
                if item.completed_count is None and item.kind == "remote" and item.profile_id:
                    try:
                        view = profile_source.service_request(
                            item.owner, "query", profile=item.profile_id
                        )
                        completed = len(set(view.get("completed") or ()) - set(view.get("excluded") or ()))
                        resolved.append(replace(item, completed_count=completed))
                        continue
                    except Exception as exc:
                        logger.debug(
                            f"[gdprofile] tiebreak query skipped: {type(exc).__name__}"
                        )
                resolved.append(item)
            pool = resolved
    return max(pool, key=lambda item: (item.timestamp, item.completed_count or 0, item.owner))


def _remote_configured() -> bool:
    url = os.getenv("GD_PROFILE_URL", "").rstrip("/")
    token = os.getenv("GD_BOT_TOKEN", "")
    return url in (remote.LOCAL_URL, remote.TUNNEL_URL) and len(token) >= 32 and token.isascii()


def _snapshot_local_profiles() -> list[tuple[str, dict]]:
    if store.profiles.read_only:
        return []
    with store.profiles.lock:
        table = store.profiles.data["profiles"]
        return [
            (key, rec["value"])
            for key, rec in table.items()
            if remaining(rec) != -2 and isinstance(rec.get("value"), dict)
        ]


def _snapshot_remote_selections() -> list[tuple[str, str]]:
    if remote.selected.read_only:
        return []
    with remote.selected.lock:
        table = remote.selected.data["selected"]
        return [
            (key, rec["value"])
            for key, rec in table.items()
            if remaining(rec) != -2 and isinstance(rec.get("value"), str)
        ]


def _selection(owner):
    if remote.selected.read_only:
        raise remote.ServiceError(remote.UNAVAILABLE)
    key = remote.selected.lookup(owner)
    if key is not None:
        return key, None
    if store.profiles.read_only:
        raise remote.ServiceError("导入档暂不可用，请稍后再试。")
    return None, store.profiles.lookup(owner)


def _snapshot_remote_index() -> dict[str, dict]:
    if remote.index.read_only:
        return {}
    with remote.index.lock:
        table = remote.index.data["index"]
        return {
            key: dict(rec["value"])
            for key, rec in table.items()
            if remaining(rec) != -2 and isinstance(rec.get("value"), dict)
        }


def _record_index_from_bundle(owner: str, selection, bundle):
    profile_id, _ = selection
    if not profile_id:
        return
    account = bundle.account
    remote.record_index(
        owner,
        profile_id,
        {
            "username": account.username,
            "accountId": account.account_id,
            "stats": account.stats,
        },
        preserve_existing=True,
    )


def _build_view_with_prefs(
    owner: str,
    profile_id: str | None,
    bundle: profile_source.FetchedProfileBundle,
) -> profile_model.ProfileViewModel:
    pref_key = config_store.profile_key(owner, profile_id)
    prefs = config_store.prefs_store.get(pref_key)
    model = profile_source.build_view(
        bundle, include_level_cache=True, preferences=prefs
    )
    if model.top.excluded_manual_hardest:
        config_store.prefs_store.clear_hardest_if_matches(
            pref_key, model.top.excluded_manual_hardest
        )
    return model


def _load(owner):
    with remote._locks[hash(owner) % len(remote._locks)]:
        selection = _selection(owner)
        version = remote.selection_version(owner)
        bundle = profile_source.load_profile_bundle(
            owner, include_activity=False, cache=_query_cache
        )
    if bundle is None:
        return None
    _record_index_from_bundle(owner, selection, bundle)
    return (
        owner,
        selection,
        version,
        _build_view_with_prefs(owner, selection[0], bundle),
    )


def _matches_gd_target(username: str | None, target: str) -> bool:
    name = (username or "").strip()
    return bool(name) and name.casefold() == target.casefold()


def _fetch_remote_summary(item: tuple[str, str]):
    owner, profile_id = item
    try:
        view = profile_source.service_request(
            owner,
            "summary",
            timeout=profile_source.SUMMARY_TIMEOUT,
            profile=profile_id,
        )
        if view.get("schemaVersion", 1) != 1 or view.get("profile") != profile_id:
            return owner, profile_id, None, False
        remote.record_index(owner, profile_id, view)
        return owner, profile_id, view, False
    except remote.Missing:
        remote.drop_index(owner)
        return owner, profile_id, None, False
    except Exception as exc:
        logger.debug(f"[gdprofile] remote scan skipped: {type(exc).__name__}")
        return owner, profile_id, None, True


def _load_candidate(candidate: _Candidate):
    if candidate.kind == "local":
        bundle = profile_source.FetchedProfileBundle(
            account=profile_model.normalize_local_profile(
                candidate.local_profile,
                corrections=config_store.prefs_store.get_local_corrections(
                    candidate.owner
                ),
            ),
            activity_view=None,
            activity_degraded_reason=None,
        )
        selection = (None, candidate.local_profile)
        version = remote.selection_version(candidate.owner)
        return (
            candidate.owner,
            selection,
            version,
            _build_view_with_prefs(candidate.owner, None, bundle),
        )
    owner = candidate.owner
    profile_id = candidate.profile_id
    with remote._locks[hash(owner) % len(remote._locks)]:
        if remote.selected.read_only or remote.selected.lookup(owner) != profile_id:
            raise remote.ServiceError("当前档案已切换，请重新发送 *gdprofile。")
        version = remote.selection_version(owner)
        bundle = profile_source.fetch_service_profile(
            owner,
            profile_id,
            cache=_query_cache,
            include_activity=False,
            verify_selection=lambda: remote.selected.lookup(owner),
        )
        selection = (profile_id, None)
    _record_index_from_bundle(owner, selection, bundle)
    return (
        owner,
        selection,
        version,
        _build_view_with_prefs(owner, profile_id, bundle),
    )


def _load_by_owner_id(caller_owner: str, target_user_id: str):
    """Resolve an owner by QQ user_id (preferring caller's adapter and bot)."""
    prefix = caller_owner.rsplit(":", 1)[0] + ":"
    exact_owner = prefix + target_user_id

    if not remote.selected.read_only and remote.selected.lookup(exact_owner) is not None:
        return _load(exact_owner), False
    if not store.profiles.read_only:
        exact_local = store.profiles.lookup(exact_owner)
        if exact_local is not None:
            return (
                _load_candidate(
                    _Candidate(
                        kind="local",
                        owner=exact_owner,
                        profile_id=None,
                        stats=exact_local.get("stats") or {},
                        timestamp=_parse_timestamp(
                            (exact_local.get("snapshot") or {}).get("imported_at")
                        ),
                        completed_count=_local_completed_count(exact_local),
                        local_profile=exact_local,
                    )
                ),
                False,
            )

    candidates: list[_Candidate] = []
    for owner, profile in _snapshot_local_profiles():
        if owner.rsplit(":", 1)[-1] == target_user_id:
            candidates.append(
                _Candidate(
                    kind="local",
                    owner=owner,
                    profile_id=None,
                    stats=profile.get("stats") or {},
                    timestamp=_parse_timestamp((profile.get("snapshot") or {}).get("imported_at")),
                    completed_count=_local_completed_count(profile),
                    local_profile=profile,
                )
            )
    remote_failed = False
    if _remote_configured():
        for owner, profile_id in _snapshot_remote_selections():
            if owner.rsplit(":", 1)[-1] != target_user_id:
                continue
            _, _, view, failed = _fetch_remote_summary((owner, profile_id))
            remote_failed = remote_failed or failed
            if view is None:
                continue
            candidates.append(
                _Candidate(
                    kind="remote",
                    owner=owner,
                    profile_id=profile_id,
                    stats=view.get("stats") or {},
                    timestamp=_parse_timestamp(view.get("lastDiskAt")),
                    completed_count=None,
                    device=view.get("device"),
                )
            )
    if not candidates:
        return None, remote_failed
    return _load_candidate(_pick_latest(candidates)), remote_failed


def _load_target(caller_owner: str, target: str, *, is_mention: bool = False):
    """Resolve a target by @mention, QQ user_id, or GD username."""
    target = target.strip()
    if not target:
        return _load(caller_owner), False

    if is_mention:
        return _load_by_owner_id(caller_owner, target)

    if target.isascii() and target.isdigit():
        loaded_val, remote_failed_owner = _load_by_owner_id(caller_owner, target)
        if loaded_val is not None:
            return loaded_val, remote_failed_owner
    else:
        remote_failed_owner = False

    candidates: list[_Candidate] = []
    for owner, profile in _snapshot_local_profiles():
        account = profile.get("account") or {}
        if _matches_gd_target(account.get("username"), target):
            candidates.append(
                _Candidate(
                    kind="local",
                    owner=owner,
                    profile_id=None,
                    stats=profile.get("stats") or {},
                    timestamp=_parse_timestamp((profile.get("snapshot") or {}).get("imported_at")),
                    completed_count=_local_completed_count(profile),
                    local_profile=profile,
                )
            )

    remote_failed = remote_failed_owner
    selections = _snapshot_remote_selections()
    active_by_owner = dict(selections)
    idx_snapshot = _snapshot_remote_index()
    now_ts = datetime.now().timestamp()

    # Check the local remote index first; only scan unindexed/stale entries on miss.
    seen_remote_profiles: set[str] = set()
    for owner, entry in idx_snapshot.items():
        profile_id = entry.get("profile")
        if not profile_id or active_by_owner.get(owner) != profile_id:
            remote.drop_index(owner)
            continue
        if _matches_gd_target(entry.get("username"), target):
            if profile_id in seen_remote_profiles:
                continue
            seen_remote_profiles.add(profile_id)
            candidates.append(
                _Candidate(
                    kind="remote",
                    owner=owner,
                    profile_id=profile_id,
                    stats=entry.get("stats") or {},
                    timestamp=_parse_timestamp(entry.get("last_disk_at")),
                    completed_count=None,
                )
            )

    if _remote_configured() and selections:
        to_scan: list[tuple[str, str]] = []
        seen_scan_profiles: set[str] = set(seen_remote_profiles)
        for owner, profile_id in selections:
            if profile_id in seen_scan_profiles:
                continue
            entry = idx_snapshot.get(owner)
            fresh = (
                entry is not None
                and entry.get("profile") == profile_id
                and bool(entry.get("username"))
                and (now_ts - _parse_timestamp(entry.get("updated_at"))) < _INDEX_STALE_SECONDS
            )
            if fresh and candidates:
                continue
            if fresh and not candidates:
                # Re-check stale or empty-name entries only; skip already-fresh misses
                # so repeated unknown lookups do not hammer the service.
                continue
            seen_scan_profiles.add(profile_id)
            to_scan.append((owner, profile_id))
        if to_scan:
            workers = min(_REMOTE_SCAN_WORKERS, len(to_scan))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(_fetch_remote_summary, to_scan))
            for owner, profile_id, view, failed in results:
                remote_failed = remote_failed or failed
                if view is None:
                    continue
                if _matches_gd_target(view.get("username"), target):
                    candidates.append(
                        _Candidate(
                            kind="remote",
                            owner=owner,
                            profile_id=profile_id,
                            stats=view.get("stats") or {},
                            timestamp=_parse_timestamp(view.get("lastDiskAt")),
                            completed_count=None,
                            device=view.get("device"),
                        )
                    )

    if not candidates:
        return None, remote_failed
    return _load_candidate(_pick_latest(candidates)), remote_failed


def _unchanged(owner, selection, version):
    # Recheck local selection and activation version without an extra summary RPC.
    with remote._locks[hash(owner) % len(remote._locks)]:
        return (
            _selection(owner) == selection
            and remote.selection_version(owner) == version
        )


def _online_user(header):
    name = (header.username or "").strip()
    account_id = _positive_int(header.account_id)
    try:
        if name and name != "游客":
            user = gdapi.get_user_by_name(name)
            if (
                user
                and (user.user_name or "").casefold() == name.casefold()
                and (not account_id or user.account_id == account_id)
            ):
                return user
        if account_id:
            user = gdapi.get_user_info(account_id)
            if user and (not user.account_id or user.account_id == account_id):
                return user
        return None
    except Exception as exc:
        logger.debug(f"[gdprofile] online user unavailable: {type(exc).__name__}")
        return None


def _has_complete_icons(icons) -> bool:
    normalized = read_model.normalize_icons(icons)
    return (
        all(normalized.get(form.key) for form in FORMS)
        and _non_neg_int(normalized.get("color1")) is not None
        and _non_neg_int(normalized.get("color2")) is not None
    )


def _needs_online_stats(header) -> bool:
    return any(getattr(header, field) is None for field in ("stars", "moons", "demons"))


def _extract_icons(user):
    if user is None or user.color is None or user.color2 is None:
        return {}
    icons = {form.key: max(1, getattr(user, form.attr, 1) or 1) for form in FORMS}
    icons.update(color1=user.color, color2=user.color2,
                 glow=bool(user.acc_glow), glowColor=user.color3)
    return icons


def _apply_online_header(header, user):
    if _has_complete_icons(header.icons):
        icons = read_model.normalize_icons(header.icons)
    else:
        icons = _extract_icons(user)
    if user is None:
        return replace(header, icons=icons)
    username = header.username
    if (not username or username.strip() == "游客") and getattr(user, "user_name", None):
        username = user.user_name
    account_id = header.account_id or _positive_int(getattr(user, "account_id", None))
    stats = dict(header.stats)
    updates = {}
    for field, attr in (("stars", "stars"), ("moons", "moons"), ("demons", "demons_count")):
        if getattr(header, field) is None:
            val = _non_neg_int(getattr(user, attr, None))
            if val is not None:
                updates[field] = val
                stats[field] = val
    for field, attr in (
        ("secret_coins", "secret_coins"),
        ("user_coins", "user_coins"),
        ("diamonds", "diamonds"),
    ):
        if stats.get(field) is None:
            val = _non_neg_int(getattr(user, attr, None))
            if val is not None:
                stats[field] = val
    for field, attr, positive in (
        ("global_rank", "global_rank", True),
        ("followers", "follower_count", True),
        ("creator_points", "creator_points", True),
        ("mod_level", "modlevel", True),
    ):
        if getattr(header, field) is None:
            raw_val = getattr(user, attr, None)
            val = _positive_int(raw_val) if positive else _non_neg_int(raw_val)
            if field == "mod_level" and val not in (1, 2, 3):
                val = None
            if val is not None:
                updates[field] = val
    return replace(header, username=username, account_id=account_id, icons=icons, stats=stats, **updates)


def _valid_counts(values, min_len):
    return (
        isinstance(values, list)
        and len(values) >= min_len
        and all(type(v) is int and v >= 0 for v in values[:min_len])
    )


def _entry_count(key: str, count: int) -> EntryCountItem:
    return EntryCountItem(
        key=key,
        count=count,
        resolved_count=count,
        unresolved_count=0,
        verifiable=True,
        visible=count > 0,
    )


def _should_fetch_online(header) -> bool:
    name = (header.username or "").strip()
    return bool((name and name != "游客") or _positive_int(header.account_id))


def _needs_online_demon_modes(model) -> tuple[bool, bool]:
    if model.has_exclusions:
        return False, False
    split = model.demon_split
    shared_need = (
        split.unknown_mode_demons > 0
        or model.diagnostics.unknown_level_count > 0
        or model.diagnostics.conflict_level_count > 0
        or (
            split.classic.all == 0
            and split.plat.all == 0
            and (model.header.demons or 0) > 0
        )
    )
    return (
        split.classic.unclassified > 0 or shared_need,
        split.plat.unclassified > 0 or shared_need,
    )


def _needs_online_demon(model) -> bool:
    need_classic, need_plat = _needs_online_demon_modes(model)
    return need_classic or need_plat


def _apply_online_demon(
    section,
    user,
    *,
    apply_classic: bool = True,
    apply_plat: bool = True,
    classic_floor: int = 0,
    plat_floor: int = 0,
    guard_regression: bool = False,
):
    """Fill Demon Split from Boomlings field 55 without altering Collection.

    When guard_regression is True, reject stale cloud-save totals that would
    regress confirmed local counts or drop below GDDL Tier Split totals.
    """
    if user is None or (not apply_classic and not apply_plat):
        return section
    raw = getattr(user, "demons_breakdown", None)
    n = len(DEMON_DIFFICULTIES)
    if not _valid_counts(raw, n * 2 + 2):
        return section
    classic_counts = dict(zip(DEMON_DIFFICULTIES, raw[:n], strict=True))
    plat_counts = dict(zip(DEMON_DIFFICULTIES, raw[n : n * 2], strict=True))
    classic_total = sum(classic_counts.values())
    plat_total = sum(plat_counts.values())

    if guard_regression:
        local_combined = section.classic.all + section.plat.all + section.unknown_mode_demons
        if classic_total + plat_total < local_combined:
            return section
        c_floor = max(section.classic.all, classic_floor)
        p_floor = max(section.plat.all, plat_floor)
        use_classic = apply_classic and classic_total >= c_floor
        use_plat = apply_plat and plat_total >= p_floor
        if not use_classic and not use_plat:
            return section
    else:
        use_classic = apply_classic
        use_plat = apply_plat

    new_classic = (
        replace(
            section.classic,
            counts=classic_counts,
            unclassified=0,
            classified_total=classic_total,
            all=classic_total,
            deltas=None,
            unclassified_delta=None,
            all_delta=None,
        )
        if use_classic
        else section.classic
    )
    new_plat = (
        replace(
            section.plat,
            counts=plat_counts,
            unclassified=0,
            classified_total=plat_total,
            all=plat_total,
            deltas=None,
            unclassified_delta=None,
            all_delta=None,
        )
        if use_plat
        else section.plat
    )
    unknown_mode = 0 if (use_classic and use_plat) else section.unknown_mode_demons
    online_weekly = raw[n * 2]
    online_gauntlet = raw[n * 2 + 1]
    weekly = (
        _entry_count("weekly", online_weekly)
        if (not guard_regression or not section.weekly.verifiable or online_weekly >= (section.weekly.count or 0))
        else section.weekly
    )
    gauntlet = (
        _entry_count("gauntlet", online_gauntlet)
        if (not guard_regression or not section.gauntlet.verifiable or online_gauntlet >= (section.gauntlet.count or 0))
        else section.gauntlet
    )
    return replace(
        section,
        visible=True,
        classic=new_classic,
        plat=new_plat,
        unknown_mode_demons=unknown_mode,
        weekly=weekly,
        gauntlet=gauntlet,
        delta_status="unavailable",
        delta_visible=False,
        delta_reason=None,
    )


def _needs_online_non_demon(section) -> bool:
    return not section.visible or not section.metadata_complete


def _apply_online_non_demon(section, user):
    if user is None:
        return section
    n = len(NON_DEMON_BUCKETS)
    classic_raw = getattr(user, "classic_levels", None)
    plat_raw = getattr(user, "platformer_levels", None)
    has_classic = _valid_counts(classic_raw, n)
    has_plat = _valid_counts(plat_raw, n)
    if not has_classic and not has_plat:
        return section
    if has_classic and has_plat:
        classic_values, plat_values = classic_raw[:n], plat_raw[:n]
    elif has_classic and plat_raw in (None, []):
        classic_values, plat_values = classic_raw[:n], [0] * n
    elif has_plat and classic_raw in (None, []):
        classic_values, plat_values = [0] * n, plat_raw[:n]
    else:
        return section

    classic_counts = dict(zip(NON_DEMON_BUCKETS, classic_values, strict=True))
    plat_counts = dict(zip(NON_DEMON_BUCKETS, plat_values, strict=True))
    # Boomlings field 56 appends daily (index 6) and gauntlet (index 7).
    has_classic_extra = _valid_counts(classic_raw, n + 2)
    daily = _entry_count("daily", classic_raw[n]) if has_classic_extra else section.daily
    gauntlet = (
        _entry_count("gauntlet", classic_raw[n + 1]) if has_classic_extra else section.gauntlet
    )
    return replace(
        section,
        visible=True,
        hidden_reason=None,
        metadata_complete=True,
        classic=NonDemonSplitRow(
            mode="classic",
            counts=classic_counts,
            all=sum(classic_counts.values()),
            deltas=None,
            all_delta=None,
        ),
        plat=NonDemonSplitRow(
            mode="plat",
            counts=plat_counts,
            all=sum(plat_counts.values()),
            deltas=None,
            all_delta=None,
        ),
        unknown_mode_non_demons=0,
        daily=daily,
        gauntlet=gauntlet,
        delta_status="unavailable",
        delta_visible=False,
        delta_total=None,
        delta_reason=None,
    )


def _online_icons(header):
    return _extract_icons(_online_user(header))


async def _fetch_online_user(header):
    try:
        return await asyncio.wait_for(asyncio.to_thread(_online_user, header), timeout=10)
    except asyncio.TimeoutError:
        return None


async def _avatar(header):
    return _extract_icons(await _fetch_online_user(header))


def _fetch_online_target(query: str):
    """Fetch a public GD user profile by username when no archive matches."""
    return gdapi.get_user_by_name(query)


def _build_online_model(user):
    """Build a static profile model from public Boomlings/GDBrowser user data."""
    from ...gdlevelsearch.api import demon_totals

    username = (getattr(user, "user_name", None) or "").strip() or "GD Player"
    account = profile_model.NormalizedAccountInput(
        source_kind="online",
        profile_mode="online",
        username=username,
        stats={
            "stars": _non_neg_int(getattr(user, "stars", None)),
            "moons": _non_neg_int(getattr(user, "moons", None)),
            "demons": _non_neg_int(getattr(user, "demons_count", None)),
            "secret_coins": _non_neg_int(getattr(user, "secret_coins", None)),
            "user_coins": _non_neg_int(getattr(user, "user_coins", None)),
            "diamonds": _non_neg_int(getattr(user, "diamonds", None)),
        },
        icons=_extract_icons(user),
        levels={},
        excluded=frozenset(),
        manual_hardest=None,
        account_id=_positive_int(getattr(user, "account_id", None)),
    )
    totals = demon_totals.snapshot()
    denominators = (
        profile_model.DemonDenominators(
            classic=totals.classic, plat=totals.plat, as_of=totals.as_of
        )
        if totals is not None
        else None
    )
    model = profile_model.build_profile_model(
        account, profile_model.CatalogSnapshot(), denominators=denominators
    )
    has_demon = _valid_counts(
        getattr(user, "demons_breakdown", None), len(DEMON_DIFFICULTIES) * 2 + 2
    )
    demon_split = (
        _apply_online_demon(model.demon_split, user)
        if has_demon
        else replace(model.demon_split, visible=False)
    )
    non_demon_split = _apply_online_non_demon(model.non_demon_split, user)
    if non_demon_split is model.non_demon_split:
        non_demon_split = replace(non_demon_split, visible=False)
    collection = model.collection
    if has_demon and denominators is not None:
        # Both numerator (field 55) and denominator come from Boomlings.
        collection = profile_model._build_collection(
            {"classic": demon_split.classic.counts, "plat": demon_split.plat.counts},
            denominators,
            gddl_available=True,
            incomplete_modes=set(),
        )
    return replace(
        model,
        header=_apply_online_header(model.header, user),
        demon_split=demon_split,
        non_demon_split=non_demon_split,
        collection=collection,
    )


async def generate(
    owner: str,
    target: str | None = None,
    *,
    is_mention: bool = False,
) -> bytes | str:
    if _slots.locked():
        return "主页生成中，请稍后再试。"
    async with _slots:
        try:
            query = (target or "").strip()
            if query:
                loaded, remote_failed = await asyncio.to_thread(
                    _load_target, owner, query, is_mention=is_mention
                )
                if loaded is None:
                    if not is_mention:
                        try:
                            online_user = await asyncio.wait_for(
                                asyncio.to_thread(_fetch_online_target, query),
                                timeout=10,
                            )
                        except gdapi.GDAPIBlocked:
                            return "GD 服务器返回 1005（当前 IP 被拦截），请换网络或稍后再试"
                        except asyncio.TimeoutError:
                            online_user = None
                        except Exception as exc:
                            logger.debug(
                                f"[gdprofile] online target unavailable: {type(exc).__name__}"
                            )
                            online_user = None
                        if online_user is not None:
                            model = await asyncio.to_thread(
                                _build_online_model, online_user
                            )
                            return await asyncio.to_thread(profile_render.render, model)
                    hint = (
                        "（同步服务暂不可用，仅检索了本地导入档）"
                        if remote_failed
                        else ""
                    )
                    label = "该用户" if is_mention else query
                    return f"未找到 {label} 的档案，可能不存在或尚未导入/同步。{hint}"
            else:
                loaded = await asyncio.to_thread(_load, owner)
                if loaded is None:
                    return "暂无个人档案，请私聊 *gdlink 绑定或 *gdimport 导入。"

            target_owner, selection, version, model = loaded
            entries = [
                entry
                for section in (model.top.classic, model.top.plat)
                if section.visible
                for entry in section.entries
                if entry.namespace in ("online", "official")
            ]
            # Always fetch online user for non-guest profiles to populate header
            # extended fields (rank, followers, CP, mod level) alongside covers.
            if _should_fetch_online(model.header):
                images, user = await asyncio.gather(
                    b50.covers(entries), _fetch_online_user(model.header)
                )
            else:
                images = await b50.covers(entries)
                user = None
            header = _apply_online_header(model.header, user)
            demon_split = model.demon_split
            need_classic, need_plat = _needs_online_demon_modes(model)
            if need_classic or need_plat:
                demon_split = _apply_online_demon(
                    demon_split,
                    user,
                    apply_classic=need_classic,
                    apply_plat=need_plat,
                    classic_floor=model.gddl_tier_split.tiered_total,
                    guard_regression=True,
                )
            non_demon_split = model.non_demon_split
            if not model.has_exclusions and _needs_online_non_demon(non_demon_split):
                non_demon_split = _apply_online_non_demon(non_demon_split, user)
            model = replace(
                model,
                header=header,
                demon_split=demon_split,
                non_demon_split=non_demon_split,
            )
            image = await asyncio.to_thread(profile_render.render, model, images)
            if not await asyncio.to_thread(_unchanged, target_owner, selection, version):
                return "当前档案已切换，请重新发送 *gdprofile。"
            return image
        except remote.ServiceError as exc:
            return str(exc)
        except Exception as exc:
            logger.warning(f"[gdprofile] generation failed: {type(exc).__name__}")
            return "暂时无法生成主页，请稍后再试。"
