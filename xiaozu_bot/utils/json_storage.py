import fnmatch
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from nonebot import logger


def plugin_storage(plugin_file: str | Path, name: str = "storage.json") -> Path:
    """Return a plugin-owned storage path resolved from the plugin file.

    Callers can pass ``__file__`` directly. Resolving from the module path
    keeps storage stable when the bot is launched from another directory.
    """
    return Path(plugin_file).resolve().parent / "data" / name


def write_json_atomic(
    path: str | Path,
    payload: Any,
    *,
    indent: int | None = 2,
    ensure_ascii: bool = False,
) -> None:
    """Write JSON through a same-directory temporary file and replace.

    Readers either see the previous complete snapshot or the new complete
    snapshot; they never observe a partially serialized file.  A failed write
    leaves the existing target untouched.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_name = handle.name
            json.dump(payload, handle, ensure_ascii=ensure_ascii, indent=indent)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, target)
        temporary_name = None
    finally:
        if temporary_name:
            try:
                Path(temporary_name).unlink()
            except OSError:
                logger.warning("atomic JSON temporary cleanup failed: %s", temporary_name)


class JsonRedis:
    """Small JSON-backed subset of the Redis API used by the plugins.

    Values keep their original Python types, unlike Redis with
    ``decode_responses=True``. Supported operations include expiring values,
    hashes, glob-style key lookup, deletion, and automatic persistence.
    """

    def __init__(self, file_path: str | Path) -> None:
        self.file_path = Path(file_path)
        self.lock = threading.Lock()
        self.data: dict[str, Any] = {}
        self._write_disabled = False
        self._load()

    def _load(self) -> None:
        """Load the snapshot without breaking plugin import on bad data.

        A malformed file is moved aside with a ``.broken`` suffix and the
        store starts empty so one damaged plugin file cannot stop the bot.
        """
        try:
            if not self.file_path.exists() or self.file_path.stat().st_size == 0:
                self.data = {}
                self._save()
                return
            with self.file_path.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise TypeError("storage root must be an object")
            self.data = loaded
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
            logger.exception(f"[JsonRedis] 存储文件损坏：{self.file_path}")
            broken = self.file_path.with_suffix(self.file_path.suffix + ".broken")
            index = 1
            while broken.exists():
                broken = self.file_path.with_suffix(self.file_path.suffix + f".broken.{index}")
                index += 1
            try:
                os.replace(self.file_path, broken)
                logger.warning(f"[JsonRedis] 已把坏文件挪到 {broken}，从空的开始")
            except OSError:
                self._write_disabled = True
                logger.exception("[JsonRedis] 无法隔离坏文件，已禁止写入")
            self.data = {}
        except OSError:
            self._write_disabled = True
            self.data = {}
            logger.exception(f"[JsonRedis] 无法读取存储文件，已禁止写入：{self.file_path}")

    def _save(self) -> None:
        """Persist a complete snapshot through an atomic same-filesystem replace."""
        if self._write_disabled:
            logger.error(f"[JsonRedis] 写入已禁用：{self.file_path}")
            return
        try:
            write_json_atomic(self.file_path, self.data, indent=4)
        except OSError:
            logger.exception(f"[JsonRedis] 写入失败：{self.file_path}")

    def _clean_expired(self) -> bool:
        """Remove expired values and report whether anything was deleted."""
        now = time.time()
        to_delete = []
        for key, value in self.data.items():
            if isinstance(value, dict) and "_exp" in value and now >= value["_exp"]:
                to_delete.append(key)
        for key in to_delete:
            del self.data[key]
        return bool(to_delete)

    def get(self, key: str) -> Any | None:
        """Return a value, or ``None`` when the key is missing or expired."""
        with self.lock:
            self._clean_expired()
            value = self.data.get(key)
            if isinstance(value, dict) and "_exp" in value:
                return value["_val"]
            return value

    def set(self, key: str, value: Any, ex: int | None = None) -> None:
        """Set a value and optionally expire it after ``ex`` seconds."""
        with self.lock:
            if ex is not None:
                self.data[key] = {"_val": value, "_exp": time.time() + ex}
            else:
                self.data[key] = value
            self._save()

    def incr(self, key: str, amount: int = 1) -> int:
        """Atomically increase a counter and return the new value.

        Doing ``set(key, get(key) + 1)`` from a handler is a read-modify-write
        across two lock acquisitions, so concurrent callers silently drop
        counts. The whole update has to happen under one lock.
        """
        with self.lock:
            self._clean_expired()
            current = self.data.get(key)
            expiry = current.get("_exp") if isinstance(current, dict) else None
            if expiry is not None:
                current = current["_val"]
            try:
                value = int(current) + amount
            except (TypeError, ValueError):
                value = amount
            self.data[key] = {"_val": value, "_exp": expiry} if expiry is not None else value
            self._save()
            return value

    def hdel(self, name: str, *keys: str) -> int:
        """Delete fields from a hash and return how many were removed."""
        with self.lock:
            hash_map = self.data.get(name)
            if not isinstance(hash_map, dict) or "_exp" in hash_map:
                return 0
            removed = 0
            for key in keys:
                if key in hash_map:
                    del hash_map[key]
                    removed += 1
            if removed:
                self._save()
            return removed

    def ttl(self, key: str) -> int:
        """Return Redis-compatible remaining lifetime in seconds.

        ``-1`` means a persistent key and ``-2`` means a missing or expired
        key.
        """
        with self.lock:
            self._clean_expired()
            value = self.data.get(key)
            if value is None:
                return -2
            if isinstance(value, dict) and "_exp" in value:
                remaining = value["_exp"] - time.time()
                return int(remaining) if remaining > 0 else -2
            return -1

    def hget(self, name: str, key: str) -> Any | None:
        """Return a field from a hash, or ``None`` when it is unavailable."""
        with self.lock:
            self._clean_expired()
            hash_map = self.data.get(name)
            if isinstance(hash_map, dict):
                return hash_map.get(key)
            return None

    def hset(self, name: str, key: str, value: Any) -> None:
        """Set a field in a hash, creating the hash when needed."""
        with self.lock:
            if name not in self.data or not isinstance(self.data.get(name), dict):
                self.data[name] = {}
            self.data[name][key] = value
            self._save()

    def _as_hash(self, name: str) -> dict[str, Any]:
        """Return a hash while excluding the internal expiring-value wrapper."""
        value = self.data.get(name)
        if isinstance(value, dict) and "_exp" not in value:
            return value
        return {}

    def hkeys(self, name: str) -> list[str]:
        """Return all field names in a hash."""
        with self.lock:
            self._clean_expired()
            return list(self._as_hash(name).keys())

    def hexists(self, name: str, key: str) -> bool:
        """Return whether a hash contains a field."""
        with self.lock:
            self._clean_expired()
            return key in self._as_hash(name)

    def keys(self, pattern: str = "*") -> list[str]:
        """Return keys matching a glob pattern, like Redis ``KEYS``."""
        with self.lock:
            self._clean_expired()
            return fnmatch.filter(list(self.data.keys()), pattern)

    def exists(self, key: str) -> bool:
        """Return whether a key exists and has not expired."""
        with self.lock:
            self._clean_expired()
            return key in self.data

    def delete(self, key: str) -> None:
        """Delete a key when it exists."""
        with self.lock:
            if key in self.data:
                del self.data[key]
                self._save()
