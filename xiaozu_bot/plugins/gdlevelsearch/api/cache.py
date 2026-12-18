"""Small on-disk cache for records that are expensive to re-fetch.

Two kinds of entries live here:

``thumbnails``
    Raw image bytes keyed by levelthumbs id. Thumbnails never change for a
    level, so a hit is served without any network round trip; a cold cache
    still degrades to the stale picture instead of "No Image".

``levels``
    Serialized :class:`~.gdapi.GDLevel` records keyed by level id, used when
    both boomlings and GDBrowser are unreachable.

Writes are atomic (temp file + rename) so a killed bot never leaves a
half-written entry behind. Corrupt entries are deleted on read instead of
being retried forever.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from nonebot import logger

from ..paths import DATA_DIR

CACHE_ROOT = DATA_DIR / "cache"
# Old entries are pruned lazily on write: cache growth is bounded without a
# background job that would compete with the updater for I/O.
CACHE_MAX_ENTRIES = 2000
# Throttle mtime updates on cache hits to avoid metadata writes on hot keys.
TOUCH_INTERVAL = 3600.0


def _kind_dir(kind: str) -> Path:
    return CACHE_ROOT / kind


def _paths_for(kind: str, key: str, suffix: str) -> tuple[Path, Path]:
    directory = _kind_dir(kind)
    return directory / f"{key}{suffix}", directory


def _prune(directory: Path, keep: int | None = None) -> None:
    """Drop the least recently modified entries once the cap is exceeded."""
    limit = CACHE_MAX_ENTRIES if keep is None else keep
    file_entries: list[os.DirEntry[str]] = []
    try:
        with os.scandir(directory) as iterator:
            for entry in iterator:
                # Skip in-flight atomic write temp files.
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_file():
                        file_entries.append(entry)
                except OSError:
                    continue
    except OSError:
        return
    if len(file_entries) <= limit:
        return

    stamped: list[tuple[float, Path]] = []
    for entry in file_entries:
        try:
            stamped.append((entry.stat().st_mtime, Path(entry.path)))
        except OSError:
            continue
    overflow = len(stamped) - limit
    if overflow <= 0:
        return
    stamped.sort(key=lambda item: item[0])
    removed = 0
    for _, path in stamped[:overflow]:
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    if removed:
        logger.info(f"[cache] {directory.name}: 清理 {removed} 个旧条目")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def read_bytes(
    kind: str, key: str, suffix: str, *, touch: bool = False
) -> bytes | None:
    path, _ = _paths_for(kind, key, suffix)
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if touch:
        with suppress(OSError):
            now = time.time()
            if now - path.stat().st_mtime >= TOUCH_INTERVAL:
                os.utime(path, (now, now))
    return data


def write_bytes(kind: str, key: str, suffix: str, data: bytes) -> None:
    path, directory = _paths_for(kind, key, suffix)
    try:
        _atomic_write(path, data)
    except OSError as exc:
        logger.warning(f"[cache] 写入失败 {path}: {exc}")
        return
    _prune(directory)


def read_json(kind: str, key: str) -> dict[str, Any] | None:
    path, _ = _paths_for(kind, key, ".json")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning(f"[cache] 丢弃损坏条目 {path}: {exc}")
        try:
            path.unlink()
        except OSError:
            pass
        return None
    return payload if isinstance(payload, dict) else None


def write_json(kind: str, key: str, payload: dict[str, Any]) -> None:
    path, directory = _paths_for(kind, key, ".json")
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        _atomic_write(path, data)
    except (OSError, TypeError) as exc:
        logger.warning(f"[cache] 写入失败 {path}: {exc}")
        return
    _prune(directory)


def touch(kind: str, key: str, suffix: str) -> None:
    """Refresh an entry's mtime so a cache hit is not pruned before a miss."""
    path, _ = _paths_for(kind, key, suffix)
    try:
        os.utime(path, (time.time(), time.time()))
    except OSError:
        return
