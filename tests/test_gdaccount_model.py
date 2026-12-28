"""Offline service view compatibility tests."""

import pytest

from xiaozu_bot.plugins.gdaccount.models import read_model as model


def test_read_view():
    normal = "online:14:normal:0"
    weekly = "online:14:weekly:100007"
    official = "official:14:normal:0"
    view = {
        "profile": "p",
        "username": "Demo",
        "current": {
            "levels": {
                normal: {"normal": 42, "attempts": 7, "k88": "42"},
                weekly: {"normal": 100, "practice": 100},
            },
            "stats": {"stars": 11},
            "icons": {"cube": 3},
        },
        "disk": {"levels": {normal: {"normal": 21}}},
        "history": {
            normal: {"normal": 99, "won": 0},
            weekly: {"won": 1},
            official: {"won": 1},
        },
        "completed": ["official:14", "online:14"],
        "excluded": [],
        "manualHardest": None,
    }
    result = model.from_query(view, "p")
    assert model.exclusions(result) == {1, 14}
    assert model.status(result, 1) == 100
    assert model.status(result, 14) == 100
    view["excluded"] = ["online:14"]
    view["completed"] = ["official:14"]
    result = model.from_query(view, "p")
    assert model.exclusions(result) == {1}
    assert model.status(result, 14) == 99
    sources = result["levels"]["online:14"]["sources"]
    assert sources["normal"]["disk"]["normal"] == 21
    assert sources["normal"]["history"]["normal"] == 99
    assert sources["normal"]["attempts"] == 7
    assert sources["weekly:100007"]["attempts"] is None
    assert sources["weekly:100007"]["k88"] is None
    assert not sources["weekly:100007"]["completed"]
    assert result["stats"]["stars"] == 11
    assert result["icons"]["cube"] == 3
    with pytest.raises(ValueError):
        model.from_query(view, "other")
    with pytest.raises(ValueError):
        model.from_query(dict(view, schemaVersion=2), "p")
    view["display"] = {"device": None, "stats": {"stars": 123}, "icons": {"cube": 4}}
    view["history"][normal]["practice"] = 81
    assert model.from_query(view, "p")["stats"]["stars"] == 123
    assert model.from_query(view, "p")["icons"]["cube"] == 4
    view["current"] = None
    assert model.from_query(view, "p")["levels"]["online:14"]["practice_percent"] == 81
    assert model.status(model.from_query(view, "p"), 14) == 99


def test_small_responses():
    view = {"profile": "p", "schemaVersion": 1, "online": [1, 14], "official": [18]}
    assert model.service_exclusions(view, "p") == {2, 14}
    level = {"namespace": "official", "id": 14}
    row = dict(view, level=level, normal=100, completed=False)
    assert model.service_status(row, "p", 1) is None
    row["completed"] = True
    assert model.service_status(row, "p", 1) == 100
    with pytest.raises(ValueError):
        model.service_status(row, "p", 14)
    with pytest.raises(ValueError):
        model.service_exclusions(view, "q")
    with pytest.raises(ValueError):
        model.service_summary(view, "q")


def test_apply_changes():
    view = {
        "profile": "p",
        "cursor": "a",
        "active": "d",
        "completed": ["online:9"],
        "history": {},
        "disk": {"levels": {"gone": {}}},
        "current": {"levels": {"gone": {}}},
    }
    patch = {
        "profile": "p",
        "cursor": "b",
        "since": "a",
        "active": "d",
        "devices": [],
        "completed": {"online:9": False},
        "history": {"seen": {"won": 1}},
        "current": {"levels": {"gone": None, "new": {"normal": 42}}},
        "disk": None,
        "username": "test",
        "excluded": ["online:9"],
        "manualHardest": None,
    }
    result = model.apply_changes(view, patch)
    assert result["completed"] == []
    assert result["current"]["levels"] == {"new": {"normal": 42}}
    assert result["disk"] == view["disk"]
    assert view["cursor"] == "a" and "gone" in view["current"]["levels"]
    assert result["history"]["seen"]["won"] == 1
    with pytest.raises(ValueError):
        model.apply_changes(result, patch)
    with pytest.raises(ValueError):
        model.apply_changes(view, dict(patch, profile="another"))


def test_normalize_icons_wire_and_legacy_keys():
    wire = {
        "cube": 141,
        "color": 19,
        "color2": 12,
        "color3": 51,
        "glow": True,
    }
    normalized = model.normalize_icons(wire)
    assert normalized["color1"] == 19
    assert normalized["color2"] == 12
    assert normalized["glowColor"] == 51
    assert normalized["color"] == 19
    assert normalized["color3"] == 51
    assert "color1" not in wire and "glowColor" not in wire

    # Zero is a valid color index and must not be overwritten by the wire alias.
    legacy_zero = {"cube": 1, "color1": 0, "color": 19, "glowColor": 0, "color3": 51}
    assert model.normalize_icons(legacy_zero)["color1"] == 0
    assert model.normalize_icons(legacy_zero)["glowColor"] == 0

    # Wire color=0 must be copied to color1=0.
    wire_zero = {"cube": 1, "color": 0, "color2": 12, "color3": 0}
    assert model.normalize_icons(wire_zero)["color1"] == 0
    assert model.normalize_icons(wire_zero)["glowColor"] == 0

    assert model.normalize_icons(None) == {}

    summary = model.service_summary(
        {
            "profile": "p",
            "schemaVersion": 1,
            "username": "Demo",
            "stats": {"stars": 1},
            "icons": wire,
            "manualHardest": None,
        },
        "p",
    )
    assert summary["icons"]["color1"] == 19
    assert summary["icons"]["glowColor"] == 51


def test_missing_manual_hardest_field_is_tolerated():
    summary = model.service_summary(
        {
            "profile": "p",
            "schemaVersion": 1,
            "username": "Demo",
            "stats": {"stars": 1},
            "icons": {},
        },
        "p",
    )
    assert summary["manualHardest"] is None

    view = {
        "profile": "p",
        "cursor": "c1",
        "active": "d1",
        "username": "Demo",
        "current": {"levels": {}, "stats": {"stars": 1}, "icons": {}},
        "disk": {"levels": {}},
        "history": {},
        "completed": [],
        "excluded": [],
    }
    parsed = model.from_query(view, "p")
    assert parsed["manual_hardest"] is None

    patch = {
        "profile": "p",
        "cursor": "c2",
        "since": "c1",
        "active": "d1",
        "devices": [],
        "completed": {},
        "history": {},
        "current": None,
        "disk": None,
        "username": "Demo",
        "excluded": [],
    }
    merged = model.apply_changes(view, patch)
    assert merged["cursor"] == "c2"
    assert merged["manualHardest"] is None
