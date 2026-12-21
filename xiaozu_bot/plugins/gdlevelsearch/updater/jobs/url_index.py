"""Shared download-and-publish path for the three URL-backed indexes.

tpl / pemonlist / sfh each download one JSON document, turn it into a
``{level id: record}`` mapping, refuse to publish an empty mapping, and write
the result into staging. Only the URL and the payload shape differ, so those
live in a :class:`UrlIndex` and the request path exists once.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.http_client import request as http_request
from xiaozu_bot.utils.json_storage import write_json_atomic

from ...constants import USER_AGENT

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged

REQUEST_TIMEOUT = 30


@dataclass(frozen=True)
class UrlIndex:
    label: str
    url: str
    output: str
    # payload -> {level id: record}; an empty result means "upstream is broken",
    # never "the list really is empty".
    build: Callable[[Any], dict[int, dict[str, Any]]]


def fetch_index(spec: UrlIndex) -> None:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }

    try:
        response = http_request("GET", spec.url, headers=headers, timeout=REQUEST_TIMEOUT)
    except Exception as exc:
        logger.error(f"[{spec.label}] 下载失败，保留旧数据: {exc}")
        return

    if response.status_code != 200:
        logger.error(f"[{spec.label}] 返回 HTTP {response.status_code}，保留旧数据")
        return

    try:
        data = response.json()
    except Exception as exc:
        logger.error(f"[{spec.label}] JSON 解析失败，保留旧数据: {exc}")
        return

    logger.info(f"[{spec.label}] 正在构建 level ID -> 记录映射...")
    mapping = spec.build(data)
    if not mapping:
        logger.error(f"[{spec.label}] 新映射为空，疑似上游数据损坏，保留旧快照")
        return
    logger.info(f"[{spec.label}] 共映射了 {len(mapping)} 条")

    output_file = staged(spec.output)
    write_json_atomic(output_file, mapping, indent=4)
    logger.info(f"[{spec.label}] 已保存到 {output_file}")
