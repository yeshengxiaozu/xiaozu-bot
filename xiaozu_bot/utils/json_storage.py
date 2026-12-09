import fnmatch
import json
import os
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from nonebot import logger

# Expiry sweep cadence in seconds. Reads enforce expiry for the keys they
# touch, so the full scan only has to collect garbage periodically.
_SWEEP_INTERVAL = 1.0


def _monotonic() -> float:
    """Return the duration clock that paces the expiry sweep.

    ``time.monotonic`` measures elapsed time, unlike the wall clock used by
    ``_exp``. Tests replace the module-level ``time`` name with a stub that
    only implements ``time()``, so fall back to it.
    """
    clock = getattr(time, "monotonic", None)
    return clock() if clock is not None else time.time()


def _is_expired(value: Any, now: float) -> bool:
    """Report whether a stored value is an expired ``_exp`` wrapper."""
    return isinstance(value, dict) and "_exp" in value and now >= value["_exp"]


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
                logger.warning("atomic JSON temporary cleanup failed: {}", temporary_name)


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
        # Set when the file exists but could not be read or moved aside. Writes
        # stay off in that case so a transient lock cannot be answered by
        # saving an empty snapshot over a file we never managed to read.
        self._write_disabled = False
        # Monotonic deadline of the next full expiry scan; 0 forces one on the
        # first read. Reads check the keys they report themselves.
        self._next_sweep: float = 0.0
        # Nesting depth of batch() blocks and whether a write was deferred
        # inside one. A command that touches four keys used to serialize and
        # fsync the whole store four times; batching makes it one.
        self._batch_depth = 0
        self._pending_write = False
        self._load()

    def _load(self) -> None:
        """Load the snapshot without breaking plugin import on bad data.

        Corrupt snapshots (bad encoding, invalid JSON, or a JSON value that is
        not an object) are moved aside with a ``.broken`` suffix and the store
        starts empty, so one damaged plugin file cannot stop the bot. An
        *unreadable* file (``OSError``: locked, permission, transient I/O) is
        not corruption and must not be replaced by an empty snapshot, so the
        store keeps running with writes disabled instead of raising: raising
        here fails plugin import, which is the outage this class exists to
        avoid.
        """
        try:
            if not (self.file_path.exists() and self.file_path.stat().st_size > 0):
                self.data = {}
                self._save()
                return
            with self.file_path.open("r", encoding="utf-8") as f:
                payload = json.load(f)
        except UnicodeDecodeError:
            self._quarantine("not valid UTF-8")
            return
        except json.JSONDecodeError:
            self._quarantine("not valid JSON")
            return
        except OSError:
            self._write_disabled = True
            self.data = {}
            logger.exception(
                f"[JsonRedis] 存储文件读不了，本次运行只读不写：{self.file_path}"
            )
            return

        if not isinstance(payload, dict):
            self._quarantine(f"top-level {type(payload).__name__} is not an object")
            return
        self.data = payload

    def _quarantine(self, reason: str) -> None:
        """Move an unusable snapshot aside and continue with an empty store.

        The backup name must stay unique: overwriting the previous ``.broken``
        file would destroy the only copy of data that is already known bad.
        """
        broken = self.file_path.with_suffix(self.file_path.suffix + ".broken")
        index = 1
        while broken.exists():
            broken = self.file_path.with_suffix(
                f"{self.file_path.suffix}.broken{index}"
            )
            index += 1
        try:
            os.replace(self.file_path, broken)
            logger.warning(
                f"[JsonRedis] 存储文件不可用（{reason}），已挪到 {broken}，从空的开始"
            )
        except OSError:
            self._write_disabled = True
            logger.exception("[JsonRedis] 连坏文件都挪不走，本次运行只读不写")
        self.data = {}

    def _save(self, *, force: bool = False) -> None:
        """Persist a complete snapshot through an atomic same-filesystem replace.

        Inside a :meth:`batch` block the write is deferred: memory is already
        updated and the lock is held by the caller, so the only thing waiting
        is the disk snapshot. ``force`` is how the outermost batch writes it.
        """
        if self._write_disabled:
            logger.error(f"[JsonRedis] 已禁止写入（文件读不了或隔离失败）：{self.file_path}")
            return
        if self._batch_depth and not force:
            self._pending_write = True
            return
        self._pending_write = False
        try:
            write_json_atomic(self.file_path, self.data, indent=4)
        except OSError:
            logger.exception(f"[JsonRedis] 写入失败：{self.file_path}")

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Coalesce every write made inside the block into one snapshot write.

        Callers that touch several keys in one command (guess writes a cooldown
        plus three hash fields per question) otherwise pay a full serialize and
        ``fsync`` per field. The block may raise: memory has already changed, so
        the deferred write still happens on the way out.
        """
        with self.lock:
            self._batch_depth += 1
        try:
            yield
        finally:
            with self.lock:
                self._batch_depth -= 1
                if self._batch_depth == 0 and self._pending_write:
                    self._save(force=True)

    def _clean_expired(self) -> bool:
        """Remove expired values and report whether anything was deleted.

        Reads hide expired values for the keys they report, so this sweep is
        garbage collection only. Its cost grows with the total key count, so
        it runs at most once per ``_SWEEP_INTERVAL`` instead of on every read.
        """
        started = _monotonic()
        if started < self._next_sweep:
            return False
        now = time.time()
        to_delete = [
            key for key, value in self.data.items() if _is_expired(value, now)
        ]
        for key in to_delete:
            del self.data[key]
        # Arm the deadline only after a complete scan: a scan that raises
        # (e.g. on a non-numeric ``_exp``) must not be treated as done.
        self._next_sweep = started + _SWEEP_INTERVAL
        return bool(to_delete)

    def get(self, key: str) -> Any | None:
        """Return a value, or ``None`` when the key is missing or expired."""
        with self.lock:
            self._clean_expired()
            value = self.data.get(key)
            if isinstance(value, dict) and "_exp" in value:
                if _is_expired(value, time.time()):
                    # An expired wrapper may linger until the next sweep.
                    return None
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

    def set_many(
        self, items: Iterable[tuple[str, Any, int | None]]
    ) -> None:
        """Apply several keys through one snapshot write.

        ``items`` yields ``(key, value, ttl_seconds)``; ``None`` means a
        persistent key. A plain dict value is stored as a hash, so migration
        code can hand over whole hash tables without per-field writes.

        Unlike :meth:`set`, a failed write raises ``OSError`` instead of only
        logging it: callers that report success to a human (the Redis
        migration script) must not claim data landed when it did not. A
        non-positive ``ttl`` raises as well, because "0 seconds left" is a
        value about to disappear, not a request to make it permanent.
        """
        with self.lock:
            if self._write_disabled:
                raise OSError(f"JsonRedis writes are disabled: {self.file_path}")
            now = time.time()
            staged: dict[str, Any] = {}
            for key, value, ttl in items:
                if ttl is not None and ttl <= 0:
                    raise ValueError(f"{key}: ttl must be positive or None, got {ttl}")
                if ttl is not None:
                    staged[key] = {"_val": value, "_exp": now + ttl}
                else:
                    staged[key] = value
            # Stage into a copy first so validation or disk errors never
            # leave in-memory state partially mutated.
            updated = {**self.data, **staged}
            write_json_atomic(self.file_path, updated, indent=4)
            self.data = updated

    def incr(self, key: str, amount: int = 1) -> int:
        """Atomically increase a counter and return the new value.

        Doing ``set(key, get(key) + 1)`` from a handler is a read-modify-write
        across two lock acquisitions, so concurrent callers silently drop
        counts. The whole update has to happen under one lock.

        An already expired key counts as missing: the result starts from
        ``amount`` and is persistent, like Redis ``INCR`` on a dead key. A live
        key keeps its original deadline instead of being made permanent.
        """
        with self.lock:
            now = time.time()
            current = self.data.get(key)
            expires: float | None = None
            if isinstance(current, dict) and "_exp" in current:
                expires = current["_exp"]
                current = current["_val"] if now < expires else None
                if expires <= now:
                    # Expired: Redis would have deleted it, so the new counter
                    # starts without a TTL.
                    expires = None
            try:
                value = int(current) + amount
            except (TypeError, ValueError):
                value = amount
            if expires is not None:
                self.data[key] = {"_val": value, "_exp": expires}
            else:
                self.data[key] = value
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
        """Return a field from a hash, or ``None`` when it is unavailable.

        A ``{_val, _exp}`` wrapper is an expiring value, not a hash, so the
        internal fields of a wrapper are never exposed here.
        """
        with self.lock:
            self._clean_expired()
            return self._as_hash(name).get(key)

    def hset(self, name: str, key: str, value: Any) -> None:
        """Set a field in a hash, creating the hash when needed.

        An expiring value wrapper at ``name`` is not a hash: the whole
        wrapper is dropped and replaced by a fresh hash. Like Redis, writing a
        hash field over a string discards that string (and its TTL).
        """
        with self.lock:
            hash_map = self.data.get(name)
            if not isinstance(hash_map, dict) or "_exp" in hash_map:
                if isinstance(hash_map, dict):
                    logger.debug(
                        f"[JsonRedis] hset({name!r}) 丢弃了该键上的过期包装"
                        f"（旧值与过期时间），改建为哈希表"
                    )
                hash_map = {}
                self.data[name] = hash_map
            hash_map[key] = value
            self._save()

    def _as_hash(self, name: str) -> dict[str, Any]:
        """Return a hash while excluding the internal expiring-value wrapper.

        Wrappers are hidden whether or not their ``_exp`` has passed, so
        hash reads stay consistent between sweeps.
        """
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
            now = time.time()
            live = [
                key
                for key, value in self.data.items()
                if not _is_expired(value, now)
            ]
            return fnmatch.filter(live, pattern)

    def exists(self, key: str) -> bool:
        """Return whether a key exists and has not expired."""
        with self.lock:
            self._clean_expired()
            if key not in self.data:
                return False
            return not _is_expired(self.data[key], time.time())

    def delete(self, key: str) -> None:
        """Delete a key when it exists."""
        with self.lock:
            if key in self.data:
                del self.data[key]
                self._save()
