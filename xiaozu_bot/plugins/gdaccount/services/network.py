"""Read-only account transport. Never log request or response data."""

import os
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from defusedxml import ElementTree
from nonebot import logger

from .save import MAX_FILE, parse, parse_error_summary

DATABASE = "https://www.boomlings.com/database"
DOWNLOAD_DEADLINE = 180
FAILED_IMPORTS_DIR = Path(__file__).resolve().parents[1] / "data" / "failed_imports"
FAILED_IMPORTS_MAX = 3
FAILED_IMPORTS_TTL_SECONDS = 24 * 3600


def _prune_failed_imports(directory: Path, now: float) -> None:
    entries = []
    try:
        with os.scandir(directory) as iterator:
            for entry in iterator:
                if entry.name.startswith(".") or not entry.name.endswith(".dat"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                if now - mtime > FAILED_IMPORTS_TTL_SECONDS:
                    with suppress(OSError):
                        Path(entry.path).unlink()
                else:
                    entries.append((mtime, Path(entry.path)))
    except OSError:
        return
    if len(entries) <= FAILED_IMPORTS_MAX:
        return
    entries.sort(key=lambda item: item[0])
    for _, path in entries[:-FAILED_IMPORTS_MAX]:
        with suppress(OSError):
            path.unlink()


def _cache_failed_import(raw: bytes) -> str | None:
    """Persist a failed raw save temporarily with owner-only permissions.

    Used so users do not need to re-upload during parser debugging. Filenames
    are opaque (timestamp + random hex) to avoid storing user identifiers.
    """
    try:
        FAILED_IMPORTS_DIR.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            FAILED_IMPORTS_DIR.chmod(0o700)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        name = f"{stamp}-{uuid.uuid4().hex[:8]}.dat"
        target = FAILED_IMPORTS_DIR / name
        tmp = FAILED_IMPORTS_DIR / f".{name}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
            os.replace(tmp, target)
            with suppress(OSError):
                target.chmod(0o600)
        finally:
            if tmp.exists():
                with suppress(OSError):
                    tmp.unlink()
        _prune_failed_imports(FAILED_IMPORTS_DIR, time.time())
        return name
    except OSError as exc:
        logger.warning(f"[gdaccount] failed import cache write error={type(exc).__name__}")
        return None


def request(url, form=None, limit=4096, deadline_seconds=45, *, as_bytearray=False):
    parts = urlsplit(url)
    deadline = time.monotonic() + deadline_seconds
    client = HTTPSConnection(parts.hostname, timeout=10)
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "",
        "Accept-Encoding": "identity",
    }
    try:
        path = parts.path + ("?" + parts.query if parts.query else "")
        client.request(
            "POST" if form else "GET",
            path,
            urlencode(form) if form else None,
            headers,
        )
        response = client.getresponse()
        if (
            response.status != 200
            or response.getheader("Content-Encoding", "identity") != "identity"
        ):
            raise ValueError("Invalid response")
        content_length = response.getheader("Content-Length")
        if limit is not None and content_length is not None:
            try:
                if int(content_length) > limit:
                    raise ValueError("Response exceeds limit")
            except ValueError as exc:
                if str(exc) == "Response exceeds limit":
                    raise
        chunks = bytearray()
        while chunk := response.read(65536):
            if time.monotonic() > deadline:
                raise TimeoutError("Response deadline exceeded")
            if limit is not None and len(chunks) + len(chunk) > limit:
                raise ValueError("Response exceeds limit")
            chunks.extend(chunk)
        return chunks if as_bytearray else bytes(chunks)
    finally:
        client.close()


def download(url):
    # QQ sometimes omits the scheme before the adapter builds its Attachment.
    if url.startswith("grouptalk.c2c.qq.com/"):
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "grouptalk.c2c.qq.com" or "\\" in url:
        raise ValueError("Unknown attachment origin")
    started = time.monotonic()
    try:
        raw = request(
            url, limit=MAX_FILE, deadline_seconds=DOWNLOAD_DEADLINE, as_bytearray=True
        )
    except Exception as exc:
        exc._gdaccount_phase = "download"
        exc._gdaccount_download_s = round(time.monotonic() - started, 2)
        raise
    download_s = time.monotonic() - started
    encoded_bytes = len(raw)
    parse_started = time.monotonic()
    try:
        profile = parse(raw)
    except Exception as exc:
        exc._gdaccount_phase = "parse"
        exc._gdaccount_encoded_bytes = encoded_bytes
        exc._gdaccount_download_s = round(download_s, 2)
        position = getattr(exc, "position", None)
        if isinstance(position, tuple) and len(position) == 2:
            exc._gdaccount_parse_line = position[0]
            exc._gdaccount_parse_col = position[1]
        code = getattr(exc, "code", None)
        if type(code) is int:
            exc._gdaccount_parse_code = code
        if (
            isinstance(exc, ElementTree.ParseError)
            and isinstance(position, tuple)
            and len(position) == 2
        ):
            shape = parse_error_summary(raw, position[0], position[1])
            if shape:
                exc._gdaccount_parse_shape = shape
        failed_file = _cache_failed_import(raw)
        if failed_file:
            exc._gdaccount_failed_file = failed_file
        raise
    finally:
        # Release the download buffer promptly so large saves do not linger in RSS.
        if isinstance(raw, bytearray):
            raw.clear()
    parse_s = time.monotonic() - parse_started
    logger.info(
        f"[gdaccount] import processed encoded_bytes={encoded_bytes} "
        f"download_s={download_s:.2f} parse_s={parse_s:.2f} "
        f"levels={len(profile['levels'])}"
    )
    return profile


def compare(profile):
    aid = profile["account"]["account_id"]
    if not aid:
        return "无法对账"
    try:
        raw = request(
            DATABASE + "/getGJUserInfo20.php",
            {"targetAccountID": aid, "secret": "Wmfd2893gb7"},
            65536,
        )
        parts = raw.decode().split(":")
        data = dict(zip(parts[::2], parts[1::2], strict=True))
        if int(data["16"]) != aid:
            return "无法对账"
        keys = {
            "stars": "3",
            "moons": "52",
            "demons": "4",
            "secret_coins": "13",
            "user_coins": "17",
            "diamonds": "46",
        }
        diff = [profile["stats"][key] - int(data[idx]) for key, idx in keys.items()]
    except Exception:
        return "无法对账"
    if min(diff) < 0 < max(diff):
        return "混合"
    if min(diff) < 0:
        return "落后"
    if max(diff) > 0:
        return "领先"
    return "一致（不代表存档最新）"
