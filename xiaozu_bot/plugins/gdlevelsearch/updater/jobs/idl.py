"""Fetch the Insane Demon List (IDL) top-150 snapshot."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.http_client import request as http_request
from xiaozu_bot.utils.json_storage import write_json_atomic

from ...constants import USER_AGENT

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged


MAIN_URL = "https://insanedemonlist.com/main"
EXTENDED_URL = "https://insanedemonlist.com/extended"

EXPECTED_COUNT = 150
OUTPUT_PATH = staged("idl.json")

_REQUIRED_FIELDS = ("name", "position", "publisher")
_PROBE_FIELDS = ("name", "position", "publisher", "creator", "formerRank")

_LEVELS = re.compile(r'"levels"\s*:\s*(?=\[)')


def _undo_rsc_escaping(text: str) -> str:
    r"""Remove one JS-string escaping layer from Next.js RSC flight data.

    Other escapes (\\n, \\uXXXX, ...) are kept verbatim: json.loads still
    understands them, while decoding them here would put bare control
    characters inside JSON strings.
    """
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            following = text[index + 1]
            out.append(
                following if following in ('"', "\\", "/") else char + following
            )
            index += 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _parse_levels(text: str) -> list[dict[str, str]]:
    """Decode the levels array without depending on field order or nesting."""
    decoded = _undo_rsc_escaping(text)
    decoder = json.JSONDecoder()
    for match in _LEVELS.finditer(decoded):
        try:
            rows, _ = decoder.raw_decode(decoded, match.end())
        except json.JSONDecodeError:
            continue
        if rows and all(
            isinstance(row, dict) and all(key in row for key in _REQUIRED_FIELDS)
            for row in rows
        ):
            return _sorted(_dedup([_normalize(row) for row in rows]))

    markers = {field: decoded.count(f'"{field}"') for field in _PROBE_FIELDS}
    raise RuntimeError(f"IDL 页面缺少有效的 levels 数组，markers={markers}")


def _normalize(item: dict[str, Any]) -> dict[str, str]:
    """Keep the output shape consumed by listsapi / getmetadata."""
    try:
        position = int(item["position"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError("IDL 条目的 position 不是整数") from exc
    return {
        "position": str(position),
        "name": str(item["name"]).strip(" ⠀"),
        "creator": str(item["publisher"]).strip().lower(),
    }


def _dedup(levels: list[dict[str, str]]) -> list[dict[str, str]]:
    """Keep the first record for each position (RSC can render a prop twice)."""
    by_position: dict[str, dict[str, str]] = {}
    for item in levels:
        by_position.setdefault(item["position"], item)
    return list(by_position.values())


def _sorted(levels: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(levels, key=lambda item: int(item["position"]))


def _range(levels: list[dict[str, str]]) -> str:
    if not levels:
        return "empty"
    positions = [int(item["position"]) for item in levels]
    return f"{min(positions)}..{max(positions)}"


def _is_complete(levels: list[dict[str, str]]) -> bool:
    return len(levels) == EXPECTED_COUNT and [
        int(item["position"]) for item in levels
    ] == list(range(1, EXPECTED_COUNT + 1))


def _download(url: str, headers: dict[str, str]) -> str:
    response = http_request("GET", url, headers=headers, timeout=20)
    response.raise_for_status()
    return response.text


def fetch() -> None:
    """Fetch the IDL top 150 and write it to staging.

    The current upstream splits the ranking (1-75 on /main, 76-150 on
    /extended). /extended is requested only when /main is incomplete, which
    also covers the older "all 150 on /main" layout and the period when
    /extended 307-redirected back to /main. Merging is keyed by position, so
    a redirect or a duplicated RSC render cannot inflate the snapshot.
    """
    headers = {"User-Agent": USER_AGENT}

    levels = _parse_levels(_download(MAIN_URL, headers))
    logger.info(f"[IDL] /main entries={len(levels)} range={_range(levels)}")

    if not _is_complete(levels):
        extra = _parse_levels(_download(EXTENDED_URL, headers))
        logger.info(f"[IDL] /extended entries={len(extra)} range={_range(extra)}")
        merged = {item["position"]: item for item in levels}
        for item in extra:
            merged.setdefault(item["position"], item)
        levels = _sorted(list(merged.values()))

    # Upstream layout changes must fail loudly instead of publishing a
    # truncated or duplicated ranking.
    if not _is_complete(levels):
        raise RuntimeError(
            f"解析失败：预期连续的 {EXPECTED_COUNT} 个排名，"
            f"实际获取 {len(levels)} 个条目（{_range(levels)}）。"
        )

    write_json_atomic(
        OUTPUT_PATH,
        {"timestamp": time.time(), "levels": levels},
        ensure_ascii=False,
        indent=4,
    )


if __name__ == "__main__":
    fetch()
