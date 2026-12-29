"""Shared read operations for local imports and authorized service responses."""

import re
from collections.abc import Mapping

OFFICIAL = {1: 14, 2: 18, 3: 20}
SOURCE = re.compile(
    r"(official|online):([1-9][0-9]*):(normal|gauntlet|daily|weekly|event):([0-9]+)"
)


def clean_level_name(value):
    if not isinstance(value, str) or len(value) > 128:
        return None
    if not value.isprintable() or "\ufffd" in value or len(value.encode()) > 128:
        return None
    return value.strip() or None


def original_name(record):
    sources = record.get("sources") or {}
    for source in sorted(sources, key=lambda key: (key != "normal", key)):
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


def service_status(view, expected_profile, level_id):
    _check_view(view, expected_profile)
    level = view["level"]
    if level_id <= 0 or level_key(level_id) != f"{level['namespace']}:{level['id']}":
        raise ValueError("Unexpected level")
    return _status(view["completed"], view["normal"])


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


def status(profile, level_id):
    if not profile or level_id <= 0:
        return None
    item = profile["levels"].get(level_key(level_id))
    if not item:
        return None
    return _status(item["completed"], item["normal_percent"])


def exclusions(profile):
    if not profile:
        return None
    result = {
        i
        for i, n in OFFICIAL.items()
        if profile["levels"].get(f"official:{n}", {}).get("completed")
    }
    for name, item in profile["levels"].items():
        if name.startswith("online:") and item["completed"]:
            level = int(name.split(":")[1])
            if level > 3:
                result.add(level)
    return frozenset(result)


def _source(key):
    match = SOURCE.fullmatch(key)
    if not match:
        raise ValueError("Invalid service level")
    namespace, level, origin, slot = match.groups()
    timely = origin in {"daily", "weekly", "event"}
    if (namespace == "official" and origin != "normal") or timely != (int(slot) > 0):
        raise ValueError("Invalid service source")
    return f"{namespace}:{level}", f"{origin}:{slot}" if timely else origin


def _peak(sources, field):
    return max(
        (row[field] for row in sources.values() if row.get(field) is not None),
        default=None,
    )


def from_query(view, expected_profile):
    """Build a read view only. Never replace a file import with this result."""
    _check_view(view, expected_profile)
    current = view["current"] or {}
    display = view.get("display", current)
    live = current.get("levels", {})
    history = view["history"]
    disk = (view["disk"] or {}).get("levels", {})
    completed = set(view["completed"]) - set(view["excluded"])
    levels = {}
    for key in live.keys() | history.keys() | disk.keys():
        original, source = _source(key)
        row = live.get(key, {})
        best = history.get(key, {})
        rec = levels.setdefault(
            original, {"sources": {}, "completed": original in completed}
        )
        rec["sources"][source] = {
            "normal_percent": best.get("normal") if best.get("normal") is not None else row.get("normal"),
            "practice_percent": best.get("practice") if best.get("practice") is not None else row.get("practice"),
            "attempts": row.get("attempts"),
            "k88": row.get("k88"),
            "completed": rec["completed"] and bool(best.get("won")),
            "levelName": (
                clean_level_name(best.get("levelName"))
                or clean_level_name(row.get("levelName"))
                or clean_level_name((disk.get(key) or {}).get("levelName"))
            ),
            "history": best,
            "disk": disk.get(key),
        }
    corrections = view.get("corrections", {})
    excluded = set(view["excluded"])
    for key, rec in levels.items():
        sources = rec["sources"]
        rec["levelName"] = original_name(rec) if key.startswith("online:") else None
        rec["normal_percent"] = sources.get("normal", {}).get("normal_percent")
        rec["practice_percent"] = _peak(sources, "practice_percent")
        correction = corrections.get(key, {})
        if not rec["completed"] and correction.get("normal") is not None:
            rec["normal_percent"] = correction["normal"]
        elif key in excluded and rec["normal_percent"] == 100:
            rec["normal_percent"] = None
        if correction.get("practice") is not None:
            rec["practice_percent"] = correction["practice"]
        rec["completed_sources"] = sorted(
            {k.split(":")[0] for k, row in sources.items() if row["completed"]}
        )
    return {
        "profile": expected_profile,
        "username": view["username"],
        "levels": levels,
        "stats": display.get("stats", {}),
        "icons": normalize_icons(display.get("icons", {})),
        "unresolved_slots": current.get("unresolvedSlots", []),
        "excluded": view["excluded"],
        "solo_levels": frozenset(k for k in completed if corrections.get(k, {}).get("solo")),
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
