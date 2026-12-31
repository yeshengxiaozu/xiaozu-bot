"""Shared read operations for local imports and authorized service responses."""

import re
from collections.abc import Mapping

from ...gdlevelsearch.api.official_levels import GDDL_SLOT_TO_OFFICIAL_ID

OFFICIAL = dict(GDDL_SLOT_TO_OFFICIAL_ID)
SOURCE = re.compile(
    r"(official|online):([1-9][0-9]*):(normal|gauntlet|daily|weekly|event):([0-9]+)"
)


_VALID_ORIGINS = frozenset({"normal", "gauntlet", "daily", "weekly", "event"})
_TIMELY_ORIGINS = frozenset({"daily", "weekly", "event"})


def clean_level_name(value):
    if not isinstance(value, str) or len(value) > 128:
        return None
    if value.isascii():
        if not value.isprintable():
            return None
        return value.strip() or None
    if not value.isprintable() or "\ufffd" in value or len(value.encode()) > 128:
        return None
    return value.strip() or None


def original_name(record):
    sources = record.get("sources")
    if sources:
        if len(sources) == 1:
            row = next(iter(sources.values()))
            name = clean_level_name(row.get("levelName"))
            if name:
                return name
        else:
            normal = sources.get("normal")
            if normal is not None:
                name = clean_level_name(normal.get("levelName"))
                if name:
                    return name
            for source in sorted(sources):
                if source == "normal":
                    continue
                name = clean_level_name(sources[source].get("levelName"))
                if name:
                    return name
    return clean_level_name(record.get("levelName"))


def level_key(level_id):
    return (
        f"official:{OFFICIAL[level_id]}"
        if level_id in OFFICIAL
        else f"online:{level_id}"
    )


def _check_view(view, expected_profile):
    if view.get("schemaVersion", 1) != 1 or view["profile"] != expected_profile:
        raise ValueError("Unexpected profile or version")


def _valid_coins(value):
    return value if type(value) is int and 0 <= value <= 3 else None


def service_status(view, expected_profile, level_id):
    _check_view(view, expected_profile)
    level = view["level"]
    if level_id <= 0 or level_key(level_id) != f"{level['namespace']}:{level['id']}":
        raise ValueError("Unexpected level")
    return _status(view["completed"], view["normal"])


def service_level_coins(view, expected_profile, level_id):
    _check_view(view, expected_profile)
    level = view["level"]
    if level_id <= 0 or level_key(level_id) != f"{level['namespace']}:{level['id']}":
        raise ValueError("Unexpected level")
    if view.get("excluded"):
        return None
    return _valid_coins(view.get("collectedCoins"))


def service_exclusions(view, expected_profile):
    _check_view(view, expected_profile)
    official = set(view["official"])
    result = {i for i, n in OFFICIAL.items() if n in official}
    result.update(i for i in view["online"] if i > 3)
    return frozenset(result)


def service_completed(view, expected_profile):
    ids = service_exclusions(view, expected_profile)
    keys = {level_key(i) for i in ids}
    return ids, frozenset(view.get("solo", ())) & keys


def normalize_icons(icons):
    """Copy an icons dict, filling legacy color1/glowColor aliases from wire color/color3."""
    if not isinstance(icons, Mapping):
        return {}
    out = dict(icons)
    if out.get("color1") is None and out.get("color") is not None:
        out["color1"] = out["color"]
    if out.get("glowColor") is None and out.get("color3") is not None:
        out["glowColor"] = out["color3"]
    return out


def service_summary(view, expected_profile):
    _check_view(view, expected_profile)
    return {
        "username": view["username"],
        "stats": view["stats"],
        "icons": normalize_icons(view["icons"]),
        "manualHardest": view.get("manualHardest"),
    }


def _status(completed, percent):
    if completed:
        return 100
    return percent if percent is not None and 0 <= percent < 100 else None


def local_correction_effect(raw_completed, raw_normal, correction):
    """Apply a local level correction with the same precedence as the sync server."""
    if not isinstance(correction, Mapping):
        return bool(raw_completed), False, raw_normal, False
    excluded = bool(correction.get("excluded"))
    completed = bool(raw_completed) and not excluded
    corr_normal = correction.get("normal")
    if type(corr_normal) is not int or not (0 <= corr_normal <= 99):
        corr_normal = None
    if not completed and corr_normal is not None:
        effective_normal = corr_normal
    elif excluded and raw_normal == 100:
        effective_normal = None
    else:
        effective_normal = raw_normal
    solo = bool(correction.get("solo")) and completed
    return completed, excluded, effective_normal, solo


def status(profile, level_id, *, corrections=None):
    if not profile or level_id <= 0:
        return None
    key = level_key(level_id)
    item = profile["levels"].get(key)
    if not item:
        return None
    corr = corrections.get(key) if isinstance(corrections, Mapping) else None
    completed, _, effective_normal, _ = local_correction_effect(
        item["completed"], item["normal_percent"], corr
    )
    return _status(completed, effective_normal)


def level_coins(profile, level_id, *, corrections=None):
    if not profile or level_id <= 0:
        return None
    key = level_key(level_id)
    item = profile["levels"].get(key)
    if not item:
        return None
    corr = corrections.get(key) if isinstance(corrections, Mapping) else None
    if isinstance(corr, Mapping) and corr.get("excluded"):
        return None
    coins = _valid_coins(item.get("coins"))
    if coins is not None:
        return coins
    sources = item.get("sources")
    if isinstance(sources, Mapping):
        best = None
        for src in sources.values():
            if isinstance(src, Mapping):
                val = _valid_coins(src.get("coins"))
                if val is not None and (best is None or val > best):
                    best = val
        return best
    return None


def exclusions(profile, *, corrections=None):
    if not profile:
        return None
    blocked = (
        {k for k, v in corrections.items() if isinstance(v, Mapping) and v.get("excluded")}
        if isinstance(corrections, Mapping)
        else set()
    )
    result = {
        i
        for i, n in OFFICIAL.items()
        if f"official:{n}" not in blocked
        and profile["levels"].get(f"official:{n}", {}).get("completed")
    }
    for name, item in profile["levels"].items():
        if name.startswith("online:") and item["completed"] and name not in blocked:
            level = int(name.split(":")[1])
            if level > 3:
                result.add(level)
    return frozenset(result)


def local_completed(profile, *, corrections=None):
    ids = exclusions(profile, corrections=corrections)
    if ids is None:
        return None, frozenset()
    if not isinstance(corrections, Mapping):
        return ids, frozenset()
    keys = {level_key(i) for i in ids}
    solo = frozenset(
        k
        for k in keys
        if isinstance(corrections.get(k), Mapping) and corrections[k].get("solo")
    )
    return ids, solo


def _source(key):
    if not isinstance(key, str):
        raise ValueError("Invalid service level")  # noqa: TRY004 - protocol validation error
    parts = key.split(":")
    if len(parts) != 4:
        raise ValueError("Invalid service level")
    namespace, level, origin, slot = parts
    if (
        (namespace not in {"online", "official"})
        or origin not in _VALID_ORIGINS
        or not level
        or level[0] == "0"
        or not (level.isascii() and level.isdigit())
        or not slot
        or not (slot.isascii() and slot.isdigit())
    ):
        raise ValueError("Invalid service level")
    timely = origin in _TIMELY_ORIGINS
    slot_pos = slot != "0" and int(slot) > 0
    if (namespace == "official" and origin != "normal") or timely != slot_pos:
        raise ValueError("Invalid service source")
    return f"{namespace}:{level}", f"{origin}:{slot}" if timely else origin


def _peak(sources, field):
    best = None
    for row in sources.values():
        val = row.get(field)
        if val is not None and (best is None or val > best):
            best = val
    return best


def from_query(view, expected_profile):
    """Build a read view only. Never replace a file import with this result."""
    _check_view(view, expected_profile)
    current = view["current"] or {}
    display = view.get("display", current)
    live = current.get("levels", {})
    history = view["history"]
    disk = (view["disk"] or {}).get("levels", {})
    excluded_raw = view["excluded"]
    excluded = set(excluded_raw)
    completed = set(view["completed"]) - excluded
    levels = {}
    empty = {}
    all_keys = live.keys() | history.keys() | disk.keys()
    for key in all_keys:
        original, source = _source(key)
        row = live.get(key, empty)
        best = history.get(key, empty)
        disk_row = disk.get(key)
        rec = levels.get(original)
        if rec is None:
            is_comp = original in completed
            rec = {"sources": {}, "completed": is_comp}
            levels[original] = rec
        else:
            is_comp = rec["completed"]
        bn = best.get("normal")
        bp = best.get("practice")
        lname = clean_level_name(best.get("levelName"))
        if lname is None and row:
            lname = clean_level_name(row.get("levelName"))
        if lname is None and disk_row:
            lname = clean_level_name(disk_row.get("levelName"))
        src_coins = _valid_coins(row.get("collectedCoins"))
        if src_coins is None and isinstance(disk_row, Mapping):
            src_coins = _valid_coins(disk_row.get("collectedCoins"))
        rec["sources"][source] = {
            "normal_percent": bn if bn is not None else row.get("normal"),
            "practice_percent": bp if bp is not None else row.get("practice"),
            "attempts": row.get("attempts"),
            "k88": row.get("k88"),
            "coins": src_coins,
            "completed": is_comp and bool(best.get("won")),
            "levelName": lname,
            "history": best,
            "disk": disk_row,
        }
    corrections = view.get("corrections", empty)
    for key, rec in levels.items():
        sources = rec["sources"]
        rec["levelName"] = original_name(rec) if key.startswith("online:") else None
        normal_src = sources.get("normal")
        npct = normal_src["normal_percent"] if normal_src is not None else None
        ppct = _peak(sources, "practice_percent")
        correction = corrections.get(key)
        if correction:
            cn = correction.get("normal")
            if not rec["completed"] and cn is not None:
                npct = cn
            elif key in excluded and npct == 100:
                npct = None
            cp = correction.get("practice")
            if cp is not None:
                ppct = cp
        elif key in excluded and npct == 100:
            npct = None
        rec["normal_percent"] = npct
        rec["practice_percent"] = ppct
        rec["coins"] = None if key in excluded else _peak(sources, "coins")
        if len(sources) == 1:
            k0, r0 = next(iter(sources.items()))
            rec["completed_sources"] = [k0.split(":", 1)[0]] if r0["completed"] else []
        else:
            rec["completed_sources"] = sorted(
                {k.split(":", 1)[0] for k, row in sources.items() if row["completed"]}
            )
    return {
        "profile": expected_profile,
        "username": view["username"],
        "levels": levels,
        "stats": display.get("stats", {}),
        "icons": normalize_icons(display.get("icons", {})),
        "unresolved_slots": current.get("unresolvedSlots", []),
        "excluded": excluded_raw,
        "solo_levels": frozenset(k for k in completed if corrections.get(k, empty).get("solo")),
        "manual_hardest": view.get("manualHardest"),
    }


def _patch_snapshot(previous, patch):
    if patch is None:
        return previous
    levels = (previous or {}).get("levels", {}).copy()
    for key, row in patch["levels"].items():
        if row is None:
            levels.pop(key, None)
        else:
            levels[key] = row
    return {**patch, "levels": levels}


def apply_changes(view, patch):
    """Return a new full service view without changing the caller's baseline."""
    _check_view(patch, view["profile"])
    if not view.get("cursor") or patch["since"] != view["cursor"]:
        raise ValueError("Mismatched baseline")
    if patch["cursor"] == view["cursor"]:
        return view
    if patch["active"] != view["active"]:
        raise ValueError("Device changed")
    result = view.copy()
    result["corrections"] = patch.get("corrections", {})
    if "display" in patch:
        result["display"] = patch["display"]
    for key in ("cursor", "username", "devices", "excluded"):
        result[key] = patch[key]
    if "manualHardest" in patch:
        result["manualHardest"] = patch["manualHardest"]
    else:
        result.setdefault("manualHardest", None)
    for key in ("current", "disk"):
        result[key] = _patch_snapshot(view[key], patch[key])
    result["history"] = view["history"] | patch["history"]
    wins = set(view["completed"])
    for original, completed in patch["completed"].items():
        if completed:
            wins.add(original)
        else:
            wins.discard(original)
    result["completed"] = sorted(wins)
    return result
