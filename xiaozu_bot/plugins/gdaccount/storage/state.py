"""Personal progress snapshots (per-user sharded storage with legacy state.json compat)."""

import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import RLock

from nonebot import logger

from xiaozu_bot.utils import plugin_state
from xiaozu_bot.utils.plugin_state import PluginState, remaining, timed_record

from ..models import read_model

OFFICIAL = read_model.OFFICIAL
level_key = read_model.level_key

_SHARD_NAME_RE = re.compile(r"^[0-9a-f]{24}(?:-[0-9a-f]{16})?\.json$")
_COMPACT_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def _new_shard_filename(key: str) -> str:
    prefix = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}-{secrets.token_hex(8)}.json"


def _write_compact_atomic(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(_COMPACT_ENCODER.encode(payload))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name:
            try:
                Path(tmp_name).unlink()
            except OSError:
                pass


def _validate_profile_record(rec: object) -> None:
    if not isinstance(rec, dict) or "value" not in rec or "expires_at" not in rec:
        raise ValueError("Invalid profile record")
    timed_record(rec["value"], rec["expires_at"])
    profile = rec["value"]
    if type(profile) is not dict:
        raise ValueError("Invalid profile")
    if not all(
        isinstance(profile.get(k), dict)
        for k in ("account", "levels", "stats", "snapshot")
    ):
        raise ValueError("Invalid profile")


class Profiles(PluginState):
    """Per-user sharded profile store keeping full PluginState compatibility.

    Manifest lives at `state.json` (~200 B); each owner's profile lives in
    `profiles/<hash>.json` as compact JSON. Reads legacy monolithic `state.json`
    transparently and migrates to shards on the next write.
    """

    name = "gdaccount"
    sections = ("profiles",)
    expiring = "profiles"

    def __init__(self, path: Path) -> None:
        self.file_path = path
        self.shards_dir = path.parent / "profiles"
        self.lock = RLock()
        self.read_only = False
        self.data = self.empty()
        self._shards: dict[str, str] = {}
        self._legacy = False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.read_only = True
            logger.exception(f"[state] {self.name} load failed, writes disabled")
            return

        try:
            if isinstance(raw, dict) and raw.get("sharded") is True:
                if raw.get("schema_version") != 1 or raw.get("plugin") != self.name:
                    raise ValueError("Unsupported sharded plugin document")
                shards = raw.get("shards")
                if not isinstance(shards, dict):
                    raise ValueError("Invalid shard index")
                loaded_profiles: dict[str, dict] = {}
                loaded_shards: dict[str, str] = {}
                for owner_key, fname in shards.items():
                    if (
                        not isinstance(owner_key, str)
                        or not isinstance(fname, str)
                        or not _SHARD_NAME_RE.fullmatch(fname)
                    ):
                        raise ValueError("Invalid shard entry")
                    shard_path = self.shards_dir / fname
                    shard_doc = json.loads(shard_path.read_text(encoding="utf-8"))
                    if (
                        not isinstance(shard_doc, dict)
                        or shard_doc.get("key") != owner_key
                        or "record" not in shard_doc
                    ):
                        raise ValueError("Corrupt shard document")
                    rec = shard_doc["record"]
                    _validate_profile_record(rec)
                    if remaining(rec) != -2:
                        loaded_profiles[owner_key] = rec
                        loaded_shards[owner_key] = fname
                data = self.empty()
                data["profiles"] = loaded_profiles
                self.data = data
                self._shards = loaded_shards
                # Best-effort cleanup of unreferenced/crashed orphan shard files.
                if self.shards_dir.is_dir():
                    live_names = set(loaded_shards.values())
                    for p in self.shards_dir.iterdir():
                        if p.is_file() and _SHARD_NAME_RE.fullmatch(p.name) and p.name not in live_names:
                            try:
                                p.unlink(missing_ok=True)
                            except OSError:
                                pass
            else:
                self.validate(raw)
                self.prune(raw)
                self.data = raw
                self._legacy = True
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.read_only = True
            logger.exception(f"[state] {self.name} load failed, writes disabled")

    def validate(self, data):
        super().validate(data)
        for rec in data["profiles"].values():
            _validate_profile_record(rec)

    def _manifest(self, shards: dict[str, str]) -> dict:
        return {
            "schema_version": 1,
            "plugin": self.name,
            "sharded": True,
            "shards": shards,
        }

    def _commit_sharded(
        self,
        next_profiles: dict[str, dict],
        dirty_keys: set[str],
    ) -> None:
        # Remove expired entries before persisting.
        for key in list(next_profiles):
            if remaining(next_profiles[key]) == -2:
                del next_profiles[key]

        if self._legacy:
            dirty_keys = set(next_profiles.keys())

        next_shards: dict[str, str] = {}
        written_new_files: list[Path] = []
        try:
            for key, record in next_profiles.items():
                if key in dirty_keys or key not in self._shards:
                    # Two-phase immutable publish: always write to a brand-new versioned
                    # filename so an existing live shard is never overwritten before manifest commit.
                    fname = _new_shard_filename(key)
                    shard_path = self.shards_dir / fname
                    _write_compact_atomic(
                        shard_path, {"key": key, "record": record}
                    )
                    written_new_files.append(shard_path)
                    next_shards[key] = fname
                else:
                    next_shards[key] = self._shards[key]

            # Commit tiny manifest via plugin_state.write_json_atomic (positional args)
            # so atomic replacement & test monkeypatches preserve rollback semantics.
            plugin_state.write_json_atomic(self.file_path, self._manifest(next_shards))
        except BaseException:
            for orphan in written_new_files:
                try:
                    orphan.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        live_files = set(next_shards.values())
        removed_files = [
            self.shards_dir / fname
            for fname in self._shards.values()
            if fname not in live_files
        ]
        self.data = {**self.data, "profiles": next_profiles}
        self._shards = next_shards
        self._legacy = False
        for old_file in removed_files:
            try:
                old_file.unlink(missing_ok=True)
            except OSError:
                pass

    def put(self, key, value, seconds=None):
        skey = str(key)
        rec = timed_record(value, time.time() + seconds if seconds is not None else None)
        _validate_profile_record(rec)
        with self.lock:
            if self.read_only:
                raise OSError(f"{self.name} state is read-only")
            next_profiles = dict(self.data["profiles"])
            next_profiles[skey] = rec
            self._commit_sharded(next_profiles, {skey})

    def remove(self, key):
        skey = str(key)
        with self.lock:
            if self.read_only:
                raise OSError(f"{self.name} state is read-only")
            next_profiles = dict(self.data["profiles"])
            next_profiles.pop(skey, None)
            self._commit_sharded(next_profiles, set())

    @contextmanager
    def change(self):
        with self.lock:
            if self.read_only:
                raise OSError(f"{self.name} state is read-only")
            orig = self.data["profiles"]
            # Full deepcopy preserves exact PluginState.change() isolation for arbitrary
            # in-place mutations; hot paths use put()/remove() with zero deepcopy.
            draft = deepcopy(self.data)
            self.prune(draft)
            yield draft
            if not isinstance(draft.get("profiles"), dict):
                raise ValueError("Invalid section")  # noqa: TRY004 - invalid transaction
            final_profiles = draft["profiles"]
            dirty: set[str] = set()
            for k, rec in final_profiles.items():
                if k not in orig or rec != orig[k]:
                    _validate_profile_record(rec)
                    dirty.add(k)
            self._commit_sharded(final_profiles, dirty)


def needs_confirmation(old, new):
    if not old:
        return False
    a, b = old["account"], new["account"]
    if not a["account_id"] or a["account_id"] != b["account_id"]:
        return True
    if any((new["stats"].get(k) or 0) < (v or 0) for k, v in old["stats"].items()):
        return True
    for key, record in old["levels"].items():
        current = new["levels"].get(key, {}).get("sources", {})
        for source, item in record["sources"].items():
            if source not in current or any(
                (current[source].get(k) or 0) < (item.get(k) or 0)
                for k in ("completed", "attempts", "normal_percent", "practice_percent")
            ):
                return True
    return False


def same_local_player(old, new) -> bool:
    """Return True when two local imports belong to the same GD player."""
    if not old or not new:
        return False
    a, b = old.get("account") or {}, new.get("account") or {}
    aid_a, aid_b = a.get("account_id"), b.get("account_id")
    if aid_a or aid_b:
        return bool(aid_a and aid_b and aid_a == aid_b)
    pid_a, pid_b = a.get("player_id"), b.get("player_id")
    if pid_a or pid_b:
        return bool(pid_a and pid_b and pid_a == pid_b)
    name_a = str(a.get("username") or "").strip().casefold()
    name_b = str(b.get("username") or "").strip().casefold()
    return bool(name_a and name_b and name_a == name_b)


class AccountStore:
    def __init__(self, folder) -> None:
        self.profiles = Profiles(folder / "state.json")
        self.lock = RLock()

    def delete(self, key):
        with self.lock:
            self.profiles.remove(key)
        from ..services import remote
        from . import config_store

        config_store.prefs_store.clear_local(key)
        remote.bump_selection_version(key)

    def replace(self, key, new, *, confirmed=False):
        with self.lock:
            old = self.profiles.lookup(key)
            if not confirmed and needs_confirmation(old, new):
                return False
            if same_local_player(old, new):
                for original, record in new["levels"].items():
                    if original.startswith("online:") and not read_model.original_name(record):
                        previous = old["levels"].get(original, {})
                        if name := read_model.original_name(previous):
                            record["levelName"] = name
            self.profiles.put(key, new)
        from ..services import remote
        from . import config_store

        if old and not same_local_player(old, new):
            config_store.prefs_store.clear_local(key)
        remote.bump_selection_version(key)
        return True

    def status(self, key, level_id):
        if self.profiles.read_only:
            return None
        from . import config_store

        return read_model.status(
            self.profiles.lookup(key),
            level_id,
            corrections=config_store.prefs_store.get_local_corrections(key),
        )

    def status_and_coins(self, key, level_id):
        if self.profiles.read_only:
            return None, None
        from . import config_store

        profile = self.profiles.lookup(key)
        corrections = config_store.prefs_store.get_local_corrections(key)
        return (
            read_model.status(profile, level_id, corrections=corrections),
            read_model.level_coins(profile, level_id, corrections=corrections),
        )

    def exclusions(self, key):
        if self.profiles.read_only:
            return None
        from . import config_store

        return read_model.exclusions(
            self.profiles.lookup(key),
            corrections=config_store.prefs_store.get_local_corrections(key),
        )


store = AccountStore(Path(__file__).resolve().parents[1] / "data")
