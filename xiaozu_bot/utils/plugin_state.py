"""Versioned JSON documents for plugin state."""

import json
import math
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from nonebot import logger

from .json_storage import write_json_atomic


def timed_record(value, expires_at=None):
    if expires_at is not None and (
        type(expires_at) not in (float, int) or not math.isfinite(expires_at)
    ):
        raise ValueError("Invalid expiry")
    return {"value": value, "expires_at": expires_at}


def remaining(record):
    if record is None:
        return -2
    end = record["expires_at"]
    if end is None:
        return -1
    delta = end - time.time()
    return max(1, int(delta)) if delta > 0 else -2


class PluginState:
    """Single-process store. Publish in memory only after the disk commit."""

    name: str
    sections: tuple[str, ...]
    expiring: str

    def __init__(self, path: Path) -> None:
        self.file_path = path
        self.lock = threading.RLock()
        self.read_only = False
        self.data = self.empty()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.validate(data)
            self.prune(data)
            self.data = data
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.read_only = True
            logger.exception(f"[state] {self.name} load failed, writes disabled")

    def empty(self):
        return {"schema_version": 1, "plugin": self.name, **{k: {} for k in self.sections}}

    def validate(self, data):
        if not isinstance(data, dict) or data.get("schema_version") != 1 or data.get("plugin") != self.name:
            raise ValueError("Unsupported plugin document")
        if not all(isinstance(data[key], dict) for key in self.sections):
            raise ValueError("Invalid section")
        for record in data[self.expiring].values():
            timed_record(record["value"], record["expires_at"])

    def prune(self, data):
        table = data[self.expiring]
        for key in list(table):
            if remaining(table[key]) == -2:
                del table[key]

    @contextmanager
    def change(self):
        with self.lock:
            if self.read_only:
                raise OSError(f"{self.name} state is read-only")
            draft = deepcopy(self.data)
            self.prune(draft)
            yield draft
            self.validate(draft)
            self.prune(draft)
            write_json_atomic(self.file_path, draft)
            self.data = draft

    def lookup(self, key):
        with self.lock:
            record = self.data[self.expiring].get(str(key))
            return None if remaining(record) == -2 else record["value"]

    def ttl(self, key):
        with self.lock:
            return remaining(self.data[self.expiring].get(str(key)))

    def put(self, key, value, seconds=None):
        with self.change() as data:
            data[self.expiring][str(key)] = timed_record(
                value, time.time() + seconds if seconds is not None else None
            )
