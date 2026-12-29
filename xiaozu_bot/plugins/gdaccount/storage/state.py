"""Personal progress snapshots."""

from pathlib import Path
from threading import RLock

from xiaozu_bot.utils.plugin_state import PluginState

from ..models import read_model

OFFICIAL = read_model.OFFICIAL
level_key = read_model.level_key


class Profiles(PluginState):
    name = "gdaccount"
    sections = ("profiles",)
    expiring = "profiles"

    def validate(self, data):
        super().validate(data)
        for rec in data["profiles"].values():
            profile = rec["value"]
            if type(profile) is not dict:
                raise ValueError("Invalid profile")
            if not all(
                isinstance(profile.get(k), dict)
                for k in ("account", "levels", "stats", "snapshot")
            ):
                raise ValueError("Invalid profile")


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
        with self.lock, self.profiles.change() as draft:
            draft["profiles"].pop(key, None)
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
        return read_model.status(self.profiles.lookup(key), level_id)

    def exclusions(self, key):
        if self.profiles.read_only:
            return None
        return read_model.exclusions(self.profiles.lookup(key))


store = AccountStore(Path(__file__).resolve().parents[1] / "data")
