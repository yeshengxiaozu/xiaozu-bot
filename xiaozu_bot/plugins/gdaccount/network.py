"""Read-only account transport. Never log request or response data."""

import time
from http.client import HTTPSConnection
from urllib.parse import urlencode, urlsplit

from .save import MAX_FILE, parse

DATABASE = "https://www.boomlings.com/database"


def request(url, form=None, limit=4096):
    parts = urlsplit(url)
    deadline = time.monotonic() + 45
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
            if len(chunks) + len(chunk) > limit:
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
    return parse(request(url, limit=MAX_FILE))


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
