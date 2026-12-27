"""Read-only account transport. Never log request or response data."""

import time
from http.client import HTTPSConnection
from urllib.parse import urlencode, urlsplit

from nonebot import logger

from .save import MAX_FILE, parse

DATABASE = "https://www.boomlings.com/database"
DOWNLOAD_DEADLINE = 180


def request(url, form=None, limit=4096, deadline_seconds=45):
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
        chunks = bytearray()
        while chunk := response.read(65536):
            if time.monotonic() > deadline:
                raise TimeoutError("Response deadline exceeded")
            if limit is not None and len(chunks) + len(chunk) > limit:
                raise ValueError("Response exceeds limit")
            chunks.extend(chunk)
        return bytes(chunks)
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
        raw = request(url, limit=MAX_FILE, deadline_seconds=DOWNLOAD_DEADLINE)
    except Exception as exc:
        exc._gdaccount_phase = "download"
        exc._gdaccount_download_s = round(time.monotonic() - started, 2)
        raise
    download_s = time.monotonic() - started
    parse_started = time.monotonic()
    try:
        profile = parse(raw)
    except Exception as exc:
        exc._gdaccount_phase = "parse"
        exc._gdaccount_encoded_bytes = len(raw)
        exc._gdaccount_download_s = round(download_s, 2)
        position = getattr(exc, "position", None)
        if isinstance(position, tuple) and len(position) == 2:
            exc._gdaccount_parse_line = position[0]
            exc._gdaccount_parse_col = position[1]
        raise
    parse_s = time.monotonic() - parse_started
    logger.info(
        f"[gdaccount] import processed encoded_bytes={len(raw)} "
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
