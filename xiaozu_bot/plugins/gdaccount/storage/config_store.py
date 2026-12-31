"""Bot-local display preferences for *gdprofile (display mode and manual Hardest)."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from threading import RLock
from typing import Any

from xiaozu_bot.utils.plugin_state import PluginState

from ..models import profile_model
from ..services import remote

STORE_UNAVAILABLE = "本地展示偏好存储暂不可用，请稍后再试。"


def _validate_hardest_value(value: object) -> None:
    if value is None:
        return
    if not isinstance(value, str) or profile_model.parse_original_key(value) is None:
        raise ValueError("Invalid hardest level key")


def _validate_corrections(value: object) -> None:
    if value is None:
        return
    if type(value) is not dict:
        raise ValueError("Invalid corrections map")
    for orig_key, item in value.items():
        if (
            not isinstance(orig_key, str)
            or profile_model.parse_original_key(orig_key) is None
        ):
            raise ValueError("Invalid correction level key")
        if type(item) is not dict:
            raise ValueError("Invalid correction entry")
        if "excluded" in item and type(item["excluded"]) is not bool:
            raise ValueError("Invalid correction excluded flag")
        if "solo" in item and type(item["solo"]) is not bool:
            raise ValueError("Invalid correction solo flag")
        if "normal" in item:
            normal = item["normal"]
            if normal is not None and (type(normal) is not int or not (0 <= normal <= 99)):
                raise ValueError("Invalid correction normal percent")


class ProfilePrefs(PluginState):
    name = "gdaccount"
    sections = ("prefs",)
    expiring = "prefs"

    def validate(self, data):
        super().validate(data)
        for record in data["prefs"].values():
            entry = record["value"]
            if type(entry) is not dict:
                raise ValueError("Invalid preference entry")
            mode = entry.get("mode", profile_model.DEFAULT_DISPLAY_MODE)
            if not isinstance(mode, str) or mode not in profile_model.VALID_DISPLAY_MODES:
                raise ValueError("Invalid display mode")
            _validate_hardest_value(entry.get("classic_hardest"))
            _validate_hardest_value(entry.get("plat_hardest"))
            _validate_corrections(entry.get("corrections"))
            if "hidden" in entry and type(entry["hidden"]) is not bool:
                raise ValueError("Invalid hidden flag")


def prefs_path(folder: Path) -> Path:
    url = os.getenv("GD_PROFILE_URL", "").rstrip("/")
    filename = (
        "profile_prefs-remote.json" if url == remote.TUNNEL_URL else "profile_prefs.json"
    )
    return folder / filename


def profile_key(owner: str, profile_id: str | None) -> str:
    """Return the stable preference key for a synced profile or local import."""
    if profile_id:
        return f"profile:{profile_id}"
    return f"local:{owner}"


def owner_key(owner: str) -> str:
    """Return the stable owner-scoped preference key (shared across local & synced)."""
    return f"owner:{owner}"


def _saved_face(value: object) -> int | None:
    return value if type(value) is int and 1 <= value <= 15 else None


def _saved_name(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _entry_to_prefs(entry: object) -> profile_model.DisplayPreferences:
    if not isinstance(entry, dict):
        return profile_model.DisplayPreferences()
    raw_mode = entry.get("mode")
    mode = (
        raw_mode
        if isinstance(raw_mode, str) and raw_mode in profile_model.VALID_DISPLAY_MODES
        else profile_model.DEFAULT_DISPLAY_MODE
    )
    classic = entry.get("classic_hardest")
    if not isinstance(classic, str) or profile_model.parse_original_key(classic) is None:
        classic = None
    plat = entry.get("plat_hardest")
    if not isinstance(plat, str) or profile_model.parse_original_key(plat) is None:
        plat = None
    return profile_model.DisplayPreferences(
        mode=mode,
        classic_hardest=classic,
        plat_hardest=plat,
        classic_hardest_name=_saved_name(entry.get("classic_hardest_name")) if classic else None,
        classic_hardest_face=_saved_face(entry.get("classic_hardest_face")) if classic else None,
        plat_hardest_name=_saved_name(entry.get("plat_hardest_name")) if plat else None,
        plat_hardest_face=_saved_face(entry.get("plat_hardest_face")) if plat else None,
    )


def _prefs_to_entry(prefs: profile_model.DisplayPreferences) -> dict[str, str | int | None]:
    return {
        "mode": prefs.mode,
        "classic_hardest": prefs.classic_hardest,
        "plat_hardest": prefs.plat_hardest,
        "classic_hardest_name": prefs.classic_hardest_name,
        "classic_hardest_face": prefs.classic_hardest_face,
        "plat_hardest_name": prefs.plat_hardest_name,
        "plat_hardest_face": prefs.plat_hardest_face,
    }


def _is_default(prefs: profile_model.DisplayPreferences) -> bool:
    return (
        prefs.mode == profile_model.DEFAULT_DISPLAY_MODE
        and prefs.classic_hardest is None
        and prefs.plat_hardest is None
    )


def _extract_corrections(entry: object) -> dict[str, dict[str, Any]]:
    if not isinstance(entry, Mapping):
        return {}
    raw = entry.get("corrections")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for orig_key, item in raw.items():
        if (
            not isinstance(orig_key, str)
            or profile_model.parse_original_key(orig_key) is None
            or not isinstance(item, Mapping)
        ):
            continue
        excluded = bool(item.get("excluded"))
        solo = bool(item.get("solo"))
        normal = item.get("normal")
        if type(normal) is not int or not (0 <= normal <= 99):
            normal = None
        if not excluded and normal is None and not solo:
            continue
        out[orig_key] = {"excluded": excluded, "normal": normal, "solo": solo}
    return out


class PreferenceStore:
    """Thread-safe wrapper around ProfilePrefs PluginState."""

    def __init__(self, path: Path) -> None:
        self.state = ProfilePrefs(path)
        self.lock = RLock()

    def get(self, key: str | None) -> profile_model.DisplayPreferences:
        if not key or self.state.read_only:
            return profile_model.DisplayPreferences()
        with self.lock:
            return _entry_to_prefs(self.state.lookup(key))

    def get_corrections(self, key: str | None) -> dict[str, dict[str, Any]]:
        if not key or self.state.read_only:
            return {}
        with self.lock:
            return _extract_corrections(self.state.lookup(key))

    def get_local_corrections(self, owner: str) -> dict[str, dict[str, Any]]:
        return self.get_corrections(profile_key(owner, None))

    def is_hidden(self, owner: str | None) -> bool:
        if not owner or self.state.read_only:
            return False
        with self.lock:
            entry = self.state.lookup(owner_key(owner))
            return isinstance(entry, Mapping) and entry.get("hidden") is True

    def set_hidden(self, owner: str, hidden: bool) -> bool:
        """Set owner-level archive hide switch. Returns the previous hidden state."""
        if not isinstance(hidden, bool):
            raise TypeError("Invalid hidden flag")
        key = owner_key(owner)
        with self.lock:
            if self.state.read_only:
                raise remote.ServiceError(STORE_UNAVAILABLE)
            entry = self.state.lookup(key)
            previous = isinstance(entry, Mapping) and entry.get("hidden") is True
            if hidden:
                self.state.put(key, {"hidden": True})
            else:
                with self.state.change() as draft:
                    draft["prefs"].pop(key, None)
            return previous

    def _write(
        self,
        key: str,
        prefs: profile_model.DisplayPreferences,
        corrections: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        kept = (
            _extract_corrections(self.state.lookup(key))
            if corrections is None
            else corrections
        )
        if _is_default(prefs) and not kept:
            with self.state.change() as draft:
                draft["prefs"].pop(key, None)
        else:
            entry: dict[str, Any] = _prefs_to_entry(prefs)
            if kept:
                entry["corrections"] = kept
            self.state.put(key, entry)

    def set_level_correction(
        self,
        key: str,
        original_key: str,
        *,
        excluded: bool,
        normal: int | None,
        solo: bool,
    ) -> dict[str, dict[str, Any]]:
        if profile_model.parse_original_key(original_key) is None:
            raise ValueError(f"Invalid original key: {original_key}")
        if normal is not None and (type(normal) is not int or not (0 <= normal <= 99)):
            raise ValueError(f"Invalid normal percent: {normal}")
        with self.lock:
            if self.state.read_only:
                raise remote.ServiceError(STORE_UNAVAILABLE)
            raw_entry = self.state.lookup(key)
            current = _entry_to_prefs(raw_entry)
            updated = _extract_corrections(raw_entry)
            if not excluded and normal is None and not solo:
                updated.pop(original_key, None)
            else:
                updated[original_key] = {
                    "excluded": bool(excluded),
                    "normal": normal,
                    "solo": bool(solo),
                }
            self._write(key, current, corrections=updated)
            return {k: dict(v) for k, v in updated.items()}

    def set_mode(self, key: str, mode: str) -> profile_model.DisplayPreferences:
        normalized = mode.strip().casefold()
        if normalized not in profile_model.VALID_DISPLAY_MODES:
            raise ValueError(f"Unsupported display mode: {mode}")
        with self.lock:
            if self.state.read_only:
                raise remote.ServiceError(STORE_UNAVAILABLE)
            current = _entry_to_prefs(self.state.lookup(key))
            updated = replace(current, mode=normalized)
            self._write(key, updated)
            return updated

    def set_hardest(
        self, key: str, side: str, original_key: str | None, name: str | None = None,
        face: int | None = None,
    ) -> profile_model.DisplayPreferences:
        if side not in ("classic", "plat"):
            raise ValueError(f"Unsupported mode side: {side}")
        if original_key is not None and profile_model.parse_original_key(original_key) is None:
            raise ValueError(f"Invalid original key: {original_key}")
        with self.lock:
            if self.state.read_only:
                raise remote.ServiceError(STORE_UNAVAILABLE)
            current = _entry_to_prefs(self.state.lookup(key))
            field = f"{side}_hardest"
            if original_key and not name and getattr(current, field) == original_key:
                name = getattr(current, field + "_name")
            if original_key and face is None and getattr(current, field) == original_key:
                face = getattr(current, field + "_face")
            updated = replace(current, **{
                field + "_face": _saved_face(face) if original_key else None,
                field: original_key,
                field + "_name": _saved_name(name) if original_key else None,
            })
            self._write(key, updated)
            return updated

    def missing_names(self):
        with self.lock:
            pending = []
            for key in list(self.state.data["prefs"]):
                prefs = self.get(key)
                for side in ("classic", "plat"):
                    pin = getattr(prefs, f"{side}_hardest")
                    if pin and not getattr(prefs, f"{side}_hardest_name"):
                        pending.append((key, side, pin))
            return pending

    def fill_name(self, key: str, side: str, pin: str, name: str) -> bool:
        with self.lock:
            prefs = self.get(key)
            field = f"{side}_hardest"
            if getattr(prefs, field) != pin or getattr(prefs, field + "_name"):
                return False
            self.set_hardest(key, side, pin, name)
            return True

    def clear_hardest_if_matches(
        self, key: str | None, pairs: Iterable[tuple[str, str]]
    ) -> bool:
        """Clear pinned Hardest entries confirmed to be excluded without clobbering newer edits."""
        targets = tuple(pairs)
        if not key or not targets or self.state.read_only:
            return False
        with self.lock:
            current = _entry_to_prefs(self.state.lookup(key))
            classic = current.classic_hardest
            plat = current.plat_hardest
            changed = False
            for side, original_key in targets:
                if side == "classic" and classic == original_key:
                    classic = None
                    changed = True
                elif side == "plat" and plat == original_key:
                    plat = None
                    changed = True
            if not changed:
                return False
            updated = profile_model.DisplayPreferences(
                mode=current.mode,
                classic_hardest=classic,
                plat_hardest=plat,
                classic_hardest_name=current.classic_hardest_name if classic else None,
                classic_hardest_face=current.classic_hardest_face if classic else None,
                plat_hardest_name=current.plat_hardest_name if plat else None,
                plat_hardest_face=current.plat_hardest_face if plat else None,
            )
            try:
                self._write(key, updated)
            except Exception:
                return False
            return True

    def clear(self, key: str | None) -> None:
        if not key or self.state.read_only:
            return
        with self.lock:
            try:
                with self.state.change() as draft:
                    draft["prefs"].pop(key, None)
            except Exception:
                return

    def clear_local(self, owner: str) -> None:
        self.clear(profile_key(owner, None))


prefs_store = PreferenceStore(prefs_path(Path(__file__).resolve().parents[1] / "data"))
