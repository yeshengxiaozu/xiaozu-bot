"""Personal progress snapshots."""

from pathlib import Path
from threading import RLock

from xiaozu_bot.utils.plugin_state import PluginState

from . import read_model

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


class AccountStore:
    def __init__(self, folder) -> None:
        self.profiles = Profiles(folder / "state.json")
        self.lock = RLock()

    def delete(self, key):
        with self.lock, self.profiles.change() as draft:
            draft["profiles"].pop(key, None)

    def replace(self, key, new, *, confirmed=False):
        with self.lock:
            old = self.profiles.lookup(key)
            if not confirmed and needs_confirmation(old, new):
                return False
            self.profiles.put(key, new)
            return True

    def status(self, key, level_id):
        if self.profiles.read_only:
            return None
        return read_model.status(self.profiles.lookup(key), level_id)

    def exclusions(self, key):
        if self.profiles.read_only:
            return None
        return read_model.exclusions(self.profiles.lookup(key))


store = AccountStore(Path(__file__).parent / "data")
