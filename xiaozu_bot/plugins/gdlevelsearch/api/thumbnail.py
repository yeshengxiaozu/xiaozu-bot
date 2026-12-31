"""Thumbnail lookup and retry policy, kept separate from PIL layout code."""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass

from nonebot import logger
from PIL import Image

from xiaozu_bot.utils.http_client import (
    RetryPolicy,
    async_request,
    register_proxy_host,
)

from ..constants import (
    HTTP_NOT_FOUND,
    HTTP_OK,
    HTTP_RETRY_ATTEMPTS,
    HTTP_SERVER_ERROR,
    HTTP_TIMEOUT,
    USER_AGENT,
)
from . import cache
from .official_levels import GDDL_SLOT_TO_OFFICIAL_ID, official_thumbnail_id

THUMB_RETRIES = HTTP_RETRY_ATTEMPTS
# levelthumbs fails on direct/TUN paths in production, so prefer the proxy first.
register_proxy_host("levelthumbs.prevter.me")
THUMB_BACKOFF = 0.6
THUMB_CACHE_KIND = "thumbnails"
THUMB_CACHE_SUFFIX = ".webp"
THUMB_CACHE_W = 480
THUMB_CACHE_H = 270
THUMB_WEBP_QUALITY = 88
# levelthumbs serves one object at several sizes, and its failures are per size:
# Cloudflare answers 530 with "error code: 1033" (origin tunnel down) for
# /medium and the full-size URL while /small still returns the same screenshot.
# /small is 640x360, above the 480x270 slot the card draws into, so it is a
# usable last resort instead of the grey placeholder.
THUMB_SMALL_VARIANT = "small"


@dataclass(slots=True, frozen=True)
class _Fetched:
    """One variant's outcome. ``status`` is None when no response arrived."""

    content: bytes | None
    status: int | None


async def _none() -> None:
    """Placeholder coroutine for gather branches without a thumbnail."""
    return


def _thumbnail_id_for(level_id: int | None) -> str:
    """Map the bot's official-level slots to the ids levelthumbs indexes by.

    The four lowest ids are the synthetic slots used by gdapi.OFFICIAL_LEVELS,
    and the real GD level ids behind them differ: 1 / 2 / 3 are Clubstep /
    Theory of Everything 2 / Deadlocked, which GD stores as 14 / 18 / 20.
    Slot 0 has no official level behind it and is kept only for the legacy
    table; it is the tombstone id, so search never reaches it any more.
    Everything else is passed through unchanged, including the negative ids
    used for official levels that GDDL does not carry (those have no
    thumbnail at all, so fetch_thumbnail() skips the request entirely).
    """
    if level_id is None:
        return ""
    if level_id == 0:
        return "0"
    if level_id in GDDL_SLOT_TO_OFFICIAL_ID:
        return str(GDDL_SLOT_TO_OFFICIAL_ID[level_id])
    return str(level_id)


async def _fetch_url(url: str, headers: dict[str, str]) -> _Fetched:
    """Fetch one thumbnail URL with bounded retries and a 404 fast path."""
    try:
        response = await async_request(
            "GET",
            url,
            timeout=HTTP_TIMEOUT,
            headers=headers,
            policy=RetryPolicy(attempts=THUMB_RETRIES, backoff=THUMB_BACKOFF),
            retry_if=lambda resp: resp.status_code == HTTP_OK and not resp.content,
        )
    except Exception as exc:
        logger.warning(f"[thumbnail] exhausted retries: {url}: {exc}")
        return _Fetched(None, None)

    if response.status_code == HTTP_NOT_FOUND:
        logger.info(f"[thumbnail] no thumbnail (404): {url}")
        return _Fetched(None, response.status_code)
    if response.status_code == HTTP_OK and response.content:
        return _Fetched(response.content, response.status_code)
    logger.warning(f"[thumbnail] non-retryable HTTP {response.status_code}: {url}")
    return _Fetched(None, response.status_code)


def _is_server_error(status: int | None) -> bool:
    return status is not None and status >= HTTP_SERVER_ERROR


def _is_decodable_image(content: bytes) -> bool:
    """Return True when Pillow can fully decode the payload."""
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.load()
        return True
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


async def _fetch_thumbnail(thumbnail_id: str) -> bytes | None:
    """Fetch a thumbnail, degrading to other variants on HTTP error or bad bytes.

    Both the /medium and the full-size URL can answer 5xx while the object
    itself is fine (see ``THUMB_SMALL_VARIANT``). That fallback is deliberately
    not applied to transport failures: those already burned the retry budget on
    two URLs, and a third one would only add latency.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "image/webp,image/*;q=0.8"}
    base_url = f"https://levelthumbs.prevter.me/thumbnail/{thumbnail_id}"

    medium = await _fetch_url(f"{base_url}/medium", headers)
    if medium.content is not None:
        if await asyncio.to_thread(_is_decodable_image, medium.content):
            return medium.content
        logger.warning(
            f"[thumbnail] unreadable /medium payload, retrying full size: {thumbnail_id}"
        )

    logger.info(f"[thumbnail] retrying without /medium: {thumbnail_id}")
    full = await _fetch_url(base_url, headers)
    if full.content is not None:
        if await asyncio.to_thread(_is_decodable_image, full.content):
            return full.content
        logger.warning(
            f"[thumbnail] unreadable full-size payload: {thumbnail_id}"
        )
        return None

    if _is_server_error(medium.status) and _is_server_error(full.status):
        logger.info(
            f"[thumbnail] 5xx on both sizes, trying /{THUMB_SMALL_VARIANT}: "
            f"{thumbnail_id}"
        )
        small = await _fetch_url(f"{base_url}/{THUMB_SMALL_VARIANT}", headers)
        if small.content is not None and await asyncio.to_thread(
            _is_decodable_image, small.content
        ):
            return small.content
        return None
    return None


def _read_cached_thumbnail(thumbnail_id: str) -> bytes | None:
    """Read and validate a cached thumbnail, treating corrupt files as misses.

    Avoid unlinking corrupt files here: without a per-key lock across read,
    decode, and delete, a slow reader could unlink a fresh valid file already
    written by a concurrent refetch. The refetch overwrites atomically via
    ``os.replace``.
    """
    raw = cache.read_bytes(
        THUMB_CACHE_KIND, thumbnail_id, THUMB_CACHE_SUFFIX, touch=True
    )
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        logger.warning(
            f"[thumbnail] ignoring unreadable cached thumbnail {thumbnail_id}: {exc}"
        )
        return None
    return raw


def _prepare_and_cache_thumbnail(
    thumbnail_id: str, content: bytes
) -> bytes | None:
    """Validate remote bytes, pre-scale oversized thumbnails, and persist."""
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.load()
            needs_resize = (
                image.width > THUMB_CACHE_W or image.height > THUMB_CACHE_H
            )
            rgba = image.convert("RGBA") if needs_resize else None
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        logger.warning(
            f"[thumbnail] discarding unreadable remote thumbnail {thumbnail_id}: {exc}"
        )
        return None

    prepared = content
    if rgba is not None:
        try:
            resized = rgba.resize(
                (THUMB_CACHE_W, THUMB_CACHE_H), Image.Resampling.LANCZOS
            )
            buffer = io.BytesIO()
            resized.save(buffer, format="WEBP", quality=THUMB_WEBP_QUALITY)
            prepared = buffer.getvalue()
        except (OSError, ValueError) as exc:
            logger.warning(
                f"[thumbnail] WebP transcode failed for {thumbnail_id}, "
                f"using validated original bytes: {exc}"
            )

    cache.write_bytes(
        THUMB_CACHE_KIND,
        thumbnail_id,
        THUMB_CACHE_SUFFIX,
        prepared,
    )
    return prepared


async def fetch_thumbnail(level_id: int | str) -> bytes | None:
    numeric = int(level_id)
    # Official levels are stored with negative ids and have no entry in the
    # thumbnail service, so skip the two doomed requests instead of paying a
    # 404 round trip for every official level that gets rendered.
    if numeric < 0:
        logger.info(f"[thumbnail] official level, no thumbnail: {numeric}")
        return None

    return await _fetch_by_id(_thumbnail_id_for(numeric))


async def fetch_main_level_thumbnail(number: int) -> bytes | None:
    """Main level numbers already match the thumbnail service, unlike GDDL slots."""
    thumb_id = official_thumbnail_id(number)
    if thumb_id is None:
        return None
    return await _fetch_by_id(thumb_id)


async def fetch_level_thumbnail(namespace: str, level_id: int) -> bytes | None:
    """Unified thumbnail entry point for both official and online levels."""
    if namespace == "official":
        return await fetch_main_level_thumbnail(level_id)
    return await fetch_thumbnail(level_id)


async def _fetch_by_id(thumbnail_id: str) -> bytes | None:
    # Thumbnails are effectively immutable: once a level has one it does not
    # change, so a cached copy is served without touching the network. This
    # also makes repeat searches independent of the egress node.
    cached = await asyncio.to_thread(_read_cached_thumbnail, thumbnail_id)
    if cached is not None:
        return cached

    content = await _fetch_thumbnail(thumbnail_id)
    if content is None:
        return None
    return await asyncio.to_thread(
        _prepare_and_cache_thumbnail, thumbnail_id, content
    )
