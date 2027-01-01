"""Shared search helpers for gdsearch, gdrandom, and dailydemon."""

import asyncio
import os
from collections.abc import Iterable
from concurrent.futures import (
    CancelledError,
    ThreadPoolExecutor,
    as_completed,
)
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, replace
from io import BytesIO
from typing import TYPE_CHECKING

from nonebot import logger
from nonebot.adapters.qq.exception import ActionFailed as QQActionFailed
from nonebot.internal.adapter import Bot, Event

from xiaozu_bot.utils.adapter_compat import get_user_context_id, send_image

from ..api import gddlapi
from ..api.gdapi import GDLevel, get_level_by_id, search_levels_by_name
from ..api.gddlapi import Gddl, GDDLSearchEntry
from ..api.nlwapi import Nlw
from ..api.platapi import Platapi
from ..api.ratedplusapi import Ratedplus
from ..api.recent_demons import RecentDemons
from ..api.unratedlevels import UnratedLevels
from ..constants import (
    SEARCH_INDEX_WORKERS,
    SEARCH_NETWORK_WORKERS,
    SOURCE_LOOKUP_TIMEOUT,
)
from ..render.draw import create_level_card, create_level_image
from .performance import measure

if TYPE_CHECKING:
    from PIL.Image import Image

_QQ_CONTENT_REJECTED = 40034006

def _read_bool_env(name: str, *, default: bool = False) -> bool:
    """Parse a boolean environment variable, falling back to default."""
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    logger.warning(
        f"Invalid boolean value {raw!r} for {name}; defaulting to {default}"
    )
    return default


# Kill switch for the official GD server in *name* search, controlled via the
# GDAPI_NAME_SEARCH_ENABLED env var (defaults to False). While it is off,
# neither the fuzzy name endpoint nor the per-result difficulty lookup calls
# gdapi; the local indexes and GDDL stay the only sources. ID lookup
# (getlevelinfo) is deliberately not covered by it: it has no replacement
# source and rendering needs the official record anyway.
GDAPI_NAME_SEARCH_ENABLED = _read_bool_env(
    "GDAPI_NAME_SEARCH_ENABLED", default=False
)


def get_difficulty(level_id: int) -> str | None:
    """Fetch the difficulty label directly from the official GD API."""
    if not GDAPI_NAME_SEARCH_ENABLED:
        return None
    logger.info("get_difficulty got called: " + str(level_id))
    try:
        data = get_level_by_id(level_id)
    except Exception:
        return None
    return data.difficulty_label() if data else None


@dataclass
class SearchResult:
    id: int
    name: str
    creator: str | None = None
    tier: str | None = None
    difficulty: str | None = None


class SearchResults(list):
    """Name-search results plus whether any source actually answered.

    ``None`` used to mean "every source failed" and ``[]`` meant "sources
    answered, nothing matched". That distinction lived only in a comment, so a
    caller returning the wrong empty value silently turned an outage into
    "no such level". This stays a list (iteration, len, indexing, truthiness
    all unchanged) and adds ``sources_available`` on top.

    Invariant: ``sources_available`` is False only when the result is empty.
    """

    __slots__ = ("sources_available",)

    def __init__(
        self,
        results: Iterable[SearchResult] = (),
        *,
        sources_available: bool = True,
    ) -> None:
        super().__init__(results)
        self.sources_available = sources_available


#: A level id of exactly zero is the metadata cache's way of saying "this
#: level does not exist". Those rows stay in the snapshots on purpose, so the
#: search side is what has to keep them out of the results.
TOMBSTONE_LEVEL_ID = 0


def _coerce_level_id(value: object) -> int | None:
    """Return a usable source ID without letting malformed rows stop search.

    Negative ids are official levels on the plat chart (they have no GD id of
    their own); zero is the tombstone and must never reach a result; anything
    that is not an integer (None, empty text, See "X" pointers) is dropped.
    """
    try:
        level_id = int(value) if value is not None else TOMBSTONE_LEVEL_ID
    except (TypeError, ValueError):
        return None
    return level_id if level_id != TOMBSTONE_LEVEL_ID else None


def _text(value: object) -> str:
    """Coerce a source field to text.

    Upstream JSON fields are typed loosely enough that a name can arrive as
    null or a number. Calling ``.strip()`` on those raises AttributeError and,
    because the merge loop is not wrapped in a try, a single odd row used to
    take down the whole name search instead of just that one result.
    """
    if isinstance(value, str):
        return value
    return "" if value is None else str(value)


def _add_search_result(
    results: dict[int, SearchResult],
    level_id: int,
    name: str,
    creator: str | None = None,
    tier: str | None = None,
    difficulty: str | None = None,
):
    """Merge one source result into the ID-keyed result set."""
    level_id = _coerce_level_id(level_id)
    if level_id is None:
        return
    if level_id in results:
        item = results[level_id]
        if not item.creator and creator:
            item.creator = creator
        if not item.tier and tier:
            item.tier = tier
        if not item.difficulty and difficulty:
            item.difficulty = difficulty
        return
    results[level_id] = SearchResult(level_id, _text(name), creator, tier, difficulty)


# Two pools on purpose: a stalled network source must never queue an
# in-memory index lookup behind it. With one shared pool, a handful of slow
# searches occupy every worker, after which *all* sources miss the deadline
# and the caller reports a total outage even though the indexes are healthy.
_INDEX_EXECUTOR = ThreadPoolExecutor(
    max_workers=SEARCH_INDEX_WORKERS,
    thread_name_prefix="gdlevelsearch-index",
)
_NETWORK_EXECUTOR = ThreadPoolExecutor(
    max_workers=SEARCH_NETWORK_WORKERS,
    thread_name_prefix="gdlevelsearch-net",
)

def _collect_result(future, source: str, name: str):
    try:
        return future.result()
    except CancelledError:
        # concurrent.futures.CancelledError derives from BaseException, so a
        # plain `except Exception` lets it escape into the caller and surface
        # as an unhandled error instead of "this source contributed nothing".
        logger.warning(f"{source.upper()} name lookup was cancelled for {name!r}")
        return None
    except Exception as exc:
        logger.warning(f"{source.upper()} name lookup failed for {name!r}: {exc}")
        return None


def _search_gd_by_name(name: str) -> list[GDLevel]:
    """Exact-name demon hits from the official Geometry Dash server.

    The endpoint is a fuzzy one-page search with no list ranking, so only
    exact demon names survive; the rest is noise the indexes already cover.
    """
    normalized = name.strip().lower()
    if not normalized:
        return []
    found: list[GDLevel] = []
    for level in search_levels_by_name(name):
        if not level.is_demon:
            continue
        if not isinstance(level.level_name, str):
            continue
        if level.level_name.strip().lower() != normalized:
            continue
        if _coerce_level_id(level.level_id) is None:
            continue
        found.append(level)
    return found


def _lookup_sources(name: str) -> dict[str, object | None]:
    """Query all optional indexes in parallel with one shared deadline.

    A provider that raises or exceeds the deadline contributes no result and
    is left out of the mapping entirely, so ``values.get(source) is None`` is
    ambiguous between "errored", "cancelled" and "still running" - callers
    must not read it as "the provider answered with nothing".
    """
    futures = {
        "gddl": _NETWORK_EXECUTOR.submit(Gddl.getlevelsbyname, name),
        "nlw": _INDEX_EXECUTOR.submit(Nlw.getlevelbyname, name),
        "plat": _INDEX_EXECUTOR.submit(Platapi.getlevelbyname, name),
        "ratedplus": _INDEX_EXECUTOR.submit(Ratedplus.getlevelbyname, name),
        "recent_demons": _INDEX_EXECUTOR.submit(RecentDemons.getlevelbyname, name),
    }
    if GDAPI_NAME_SEARCH_ENABLED:
        futures["gd"] = _NETWORK_EXECUTOR.submit(_search_gd_by_name, name)
    source_by_future = {future: source for source, future in futures.items()}
    values: dict[str, object | None] = {}
    try:
        completed = as_completed(futures.values(), timeout=SOURCE_LOOKUP_TIMEOUT)
        for future in completed:
            source = source_by_future[future]
            values[source] = _collect_result(future, source, name)
    except FuturesTimeoutError:
        for source, future in futures.items():
            if not future.done():
                logger.warning(
                    f"{source.upper()} name lookup timed out after "
                    f"{SOURCE_LOOKUP_TIMEOUT}s for {name!r}"
                )
                # Queued work can be dropped immediately; a task already
                # running keeps unwinding in the background.
                future.cancel()
    # Futures that finished just after the deadline still get consumed so a
    # late but healthy provider is not silently discarded.
    for source, future in futures.items():
        if source not in values and future.done():
            values[source] = _collect_result(future, source, name)
    # The network worker may still be queued when the shared deadline expires.
    if values.get("gddl") is None:
        values["gddl"] = gddlapi.Gddl.snapshot_by_name(name)
    return values


def _gd_difficulty(level: GDLevel) -> str | None:
    """Difficulty label of a GD server record, tolerating odd field values."""
    try:
        return level.difficulty_label()
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def unique_local_id(name: str) -> int | None:
    """Predict only. Online search still decides what to send."""
    try:
        entries = gddlapi.Gddl.snapshot_by_name(name) or []
        ids = {_coerce_level_id(row.ID) for row in entries}
        others = [
            *Nlw.getlevelbyname(name), *Ratedplus.getlevelbyname(name),
            Platapi.getlevelbyname(name), UnratedLevels.getlevelbyname(name),
        ]
        ids.update(_coerce_level_id(row.id) for row in others if row is not None)
        ids.update(
            _coerce_level_id(level_id)
            for level_id, _entry in RecentDemons.getlevelbyname(name)
        )
    except Exception as exc:
        logger.debug(f"[gdsearch] local prediction skipped: {type(exc).__name__}")
        return None
    ids.discard(None)
    return ids.pop() if len(ids) == 1 else None


def search_by_name(name: str) -> SearchResults:
    """Exact-name search across every optional source.

    Always returns ``SearchResults``. ``sources_available`` is False when no
    provider answered at all (an outage, not a miss), which is the only case
    the caller should report as "data sources unavailable".
    """
    normalized = name.strip().lower()
    results: dict[int, SearchResult] = {}

    source_values = _lookup_sources(name)

    # Each provider is best-effort: one transient failure must not hide
    # matches returned by the other providers.
    gddl_candidates = source_values.get("gddl") or []
    for level in gddl_candidates:
        if not level:
            continue
        if not isinstance(level, GDDLSearchEntry):
            logger.error(f"level isnt search entry:{getattr(level,'id','None')}")
            continue
        source_id = _coerce_level_id(getattr(level, "ID", None))
        if source_id is None:
            continue
        if _text(getattr(level, "Name", "")).strip().lower() == normalized:
            # difficulty is "Extreme Demon" / "Extreme Pemon"; without a
            # difficulty string the bare " Demon" suffix is noise, so leave
            # the field empty and let the list omit it.
            gddl_difficulty = _text(getattr(level, "Difficulty", "")).strip()
            gddl_difficulty = (
                f"{gddl_difficulty}{' Pemon' if level.is_pemon() else ' Demon'}"
                if gddl_difficulty
                else None
            )
            _add_search_result(
                results,
                source_id,
                level.Name,
                level.PublisherName,
                str(round(level.Rating, 2)) if level.Rating else None,
                gddl_difficulty,
            )
            logger.info(
                f"Find a result in GDDL: tier {getattr(level, 'Rating', None) or 'Na'}"
            )
    # AREDL entries are included in GDDL, so no separate lookup is needed.

    # NLW exact matches.
    nlw_candidates = source_values.get("nlw") or []
    for level in nlw_candidates:
        source_id = _coerce_level_id(getattr(level, "id", None))
        if source_id is None:
            continue
        _add_search_result(
            results,
            source_id,
            level.name,
            getattr(level, "creator", None),
            None,
        )
        logger.info(f"Find a result in {level.source}: {level.tier or 'Unknown'} Tier")

    # Platform chart exact matches.
    plat_info = source_values.get("plat")
    plat_id = _coerce_level_id(getattr(plat_info, "id", None)) if plat_info else None
    if plat_info and plat_id is not None:
        _add_search_result(
            results,
            plat_id,
            plat_info.name,
            plat_info.creator,
            plat_info.tier,
            None,
        )

    # pointercrate listed demons: every record with this name is kept, rated or
    # not, because two different levels can share a name and both must stay
    # selectable. The list position is logged instead of stored in the tier
    # field, which belongs to the GDDL rating scale.
    for level in source_values.get("ratedplus") or []:
        _add_search_result(
            results,
            getattr(level, "id", None),
            level.name,
            getattr(level, "creator", None),
        )
        position = getattr(level, "position", None) or "?"
        mark = "" if getattr(level, "rated", True) else " (unrated)"
        logger.info(f"Find a result in RATEDPLUS: #{position}{mark}")

    # Recently awarded demons from the local Boomlings snapshot cover newly
    # rated levels before GDDL or the chart indexes pick them up.
    for level_id, entry in source_values.get("recent_demons") or []:
        source_id = _coerce_level_id(level_id)
        if source_id is None:
            continue
        difficulty_text = _text(getattr(entry, "difficulty", "")).strip()
        suffix = " Pemon" if getattr(entry, "mode", None) == "plat" else " Demon"
        difficulty = f"{difficulty_text}{suffix}" if difficulty_text else None
        creator = _text(getattr(entry, "creator_name", "")).strip() or None
        _add_search_result(
            results,
            source_id,
            entry.name,
            creator,
            None,
            difficulty,
        )
        logger.info(
            f"Find a result in RECENT_DEMONS: {difficulty or 'Unknown'} ({source_id})"
        )

    # some randomly decided unrated level whitelist
    unrated_result = UnratedLevels.getlevelbyname(name)
    if unrated_result is not None:
        _add_search_result(
            results,
            unrated_result.id,
            unrated_result.name,
            unrated_result.creator
        )
        logger.info(f"Find a result in UnratedLevels: {unrated_result.name}({unrated_result.id})")

    # The GD server goes last: it knows no ranking, so it only fills gaps.
    for level in source_values.get("gd") or []:
        difficulty = _gd_difficulty(level)
        _add_search_result(
            results,
            getattr(level, "level_id", None),
            level.level_name,
            getattr(level, "creator_name", None),
            None,
            difficulty,
        )
        logger.info(f"Find a result in GD server: {difficulty or 'Unknown'}")

    if results:
        return SearchResults(results.values())

    # Nothing matched. A healthy search that simply found nothing must report
    # an empty result set, otherwise every typo looks like an outage - and
    # GDDL was the usual suspect simply because it is the slowest source and
    # the first to miss the shared deadline.
    if any(value is not None for value in source_values.values()):
        return SearchResults()
    logger.warning(f"Every name lookup source was unavailable for {name!r}")
    return SearchResults(sources_available=False)


def getlevelinfo(level_id: int) -> GDLevel | None:
    """Return the official GD level record for an ID."""
    return get_level_by_id(level_id)


def account_read(method, bot, event, *args):
    from nonebot import get_plugin

    plugin = get_plugin("gdaccount")
    if plugin:
        try:
            return getattr(plugin.module, method)(bot, event, *args)
        except Exception:
            logger.warning("[gdsearch] Account data unavailable")
    return None


async def send_result(
    bot: Bot,
    event: Event,
    level_id: int,
    gdlevel: GDLevel | None = None,
    *,
    personal: int | None = None,
    personal_coins: int | None = None,
) -> None:
    """Render a level and send its PNG through the adapter compatibility layer.

    ``gdlevel`` is forwarded to the renderer so callers that already hold the
    official record do not pay for a second boomlings request.
    """
    card_kwargs: dict[str, object] = {"personal": personal}
    if personal_coins is not None:
        card_kwargs["personal_coins"] = personal_coins
    image, data = await measure(
        "card", create_level_card(level_id, gdlevel, **card_kwargs)
    )
    try:
        await _send_card_png(bot, event, image)
    except QQActionFailed as exc:
        if exc.code != _QQ_CONTENT_REJECTED or not data.thumb_bytes:
            raise
        logger.warning(
            "[gdsearch] QQ rejected card for level {} ({}); sending placeholder",
            level_id,
            exc.code,
        )
    else:
        return

    placeholder = replace(data, thumb_bytes=None)
    image = await measure("draw", asyncio.to_thread(create_level_image, placeholder))
    await _send_card_png(bot, event, image)


async def _send_card_png(bot: Bot, event: Event, image: "Image") -> None:
    buffer = BytesIO()
    # PNG encoding of a full-size card is another few hundred milliseconds of
    # pure CPU; keep it off the event loop too.
    await measure("png", asyncio.to_thread(image.save, buffer, format="PNG", compress_level=2))
    await measure("send", send_image(bot, event, buffer))


def _clear_all_sessions(event: Event) -> None:
    """Cancel every level-search session belonging to the current event."""
    from ..commands.fullsearch import _drop_fullsearch
    from ..commands.ratings import _drop_ratings
    from ..commands.search import _drop_search

    _drop_fullsearch(event.get_session_id())
    _drop_ratings(event.get_session_id())
    # Keyed by chat *and* user so neither another chat nor another member of
    # the same chat can pick up this session.
    _drop_search(get_user_context_id(event))
