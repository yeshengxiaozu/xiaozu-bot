"""GDBrowser fallback source for GD records.

boomlings is the only authoritative source, but it rejects datacenter and
mainland-China egress IPs, takes the whole lookup path down when it does, and
is generally flaky. GDBrowser mirrors the same records behind a community
host, so it is used as a second source when the official endpoint fails.

Covered here: level records by id, and user profiles by *either* username or
account id. GDBrowser's old ``/api/user/`` endpoint is gone (it answers
``404 -1`` even for RobTop); ``/api/profile/`` is the one that still resolves
names, which is what makes the user path replaceable at all.
"""

from __future__ import annotations

from typing import Any

import httpx
from nonebot import logger

from xiaozu_bot.utils.http_client import RetryPolicy, TransportMode
from xiaozu_bot.utils.http_client import request as http_request

GDBROWSER_BASE = "https://gdbrowser.com"
GDBROWSER_TIMEOUT = 8
GDBROWSER_POLICY = RetryPolicy(attempts=2, backoff=0.4)


def _fetch_json(path: str, label: str) -> dict[str, Any] | None:
    """GET one GDBrowser endpoint and return its JSON object.

    Every failure returns None: callers keep their own not-found handling, and
    a fallback source raising would just replace one outage with another.
    """
    url = f"{GDBROWSER_BASE}{path}"
    try:
        response = http_request(
            "GET",
            url,
            timeout=GDBROWSER_TIMEOUT,
            policy=GDBROWSER_POLICY,
            mode=TransportMode.AUTO,
        )
    except httpx.HTTPError as exc:
        logger.warning(f"[gdbrowser] {label} 请求失败: {exc}")
        return None

    if response.status_code != 200:
        logger.warning(f"[gdbrowser] {label} 返回 HTTP {response.status_code}")
        return None
    try:
        payload = response.json()
    except ValueError:
        logger.warning(f"[gdbrowser] {label} 返回的不是 JSON")
        return None
    if not isinstance(payload, dict) or not payload:
        logger.warning(f"[gdbrowser] {label} 记录不完整")
        return None
    return payload


def fetch_level_payload(level_id: int) -> dict[str, Any] | None:
    """GDBrowser's JSON record for one level, or None."""
    payload = _fetch_json(f"/api/level/{level_id}", f"level {level_id}")
    if payload is None or not payload.get("id"):
        return None
    return payload


def fetch_profile_payload(user_name: str) -> dict[str, Any] | None:
    """GDBrowser's profile record for a username, or None.

    Used only as a boomlings fallback, so the username must match exactly:
    GDBrowser resolves names case-insensitively but a fuzzy hit would render
    another player's stats under the requested name.
    """
    payload = _fetch_json(f"/api/profile/{user_name}", f"profile {user_name}")
    if payload is None or not payload.get("accountID"):
        return None
    resolved = str(payload.get("username") or "")
    if resolved.casefold() != user_name.casefold():
        logger.warning(
            f"[gdbrowser] profile 用户名不匹配: 期望 {user_name!r}, 实际 {resolved!r}"
        )
        return None
    return payload
