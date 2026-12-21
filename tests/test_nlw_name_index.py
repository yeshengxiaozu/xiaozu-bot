"""nlwapi exact-name index: getlevelbyname must stay order-identical.

The index is built inside _rebuild_dicts() from the four level lists
(nlw, ids, lw, hds) and read by getlevelbyname(); these tests pin the parts
that differ from a plain dict (duplicates, non-str names, returned copies,
in-place swap on reload).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from xiaozu_bot.plugins.gdlevelsearch.api import nlwapi
from xiaozu_bot.plugins.gdlevelsearch.api.nlwapi import Nlw


def _row(level_id: int, name: Any, **over: Any) -> dict[str, Any]:
    row = {
        "name": name,
        "creator": "Creator",
        "length": "1:00",
        "checkpoints": None,
        "id": level_id,
        "description": None,
        "video": "https://youtu.be/x",
        "tier": "1",
        "skillset": "wave",
        "enjoyment": 5.0,
    }
    row.update(over)
    return row


@pytest.fixture
def nlw_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Point nlwapi at tmp_path and put the module tables back afterwards."""
    lists = (nlwapi.nlwlevels, nlwapi.idslevels, nlwapi.lwlevels, nlwapi.hdslevels)
    dicts = (
        nlwapi.nlwlevel_dict,
        nlwapi.idslevel_dict,
        nlwapi.lwlevel_dict,
        nlwapi.hdslevel_dict,
        nlwapi.namelevel_dict,
    )
    list_backup = [list(x) for x in lists]
    dict_backup = [dict(x) for x in dicts]
    monkeypatch.setattr(nlwapi, "WORK_FOLDER", tmp_path)

    def load(**sources: list[dict[str, Any]]) -> None:
        for label, filename in (
            ("nlw", "nlw_levels.json"),
            ("ids", "ids_levels.json"),
            ("lw", "lw_levels.json"),
            ("hds", "hds_levels.json"),
        ):
            payload = {"levels": sources.get(label, [])}
            (tmp_path / filename).write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        nlwapi.reload()

    try:
        yield load
    finally:
        for lst, backup in zip(lists, list_backup):
            lst[:] = backup
        for dct, backup in zip(dicts, dict_backup):
            dct.clear()
            dct.update(backup)


def test_duplicate_names_keep_concatenation_order(nlw_tables: Any) -> None:
    """Same name in all four tables keeps nlw, ids, lw, hds order."""
    nlw_tables(
        nlw=[_row(1, "Same"), _row(2, "same ")],
        ids=[_row(3, "Same")],
        lw=[_row(4, "SAME"), _row(5, "Same")],
        hds=[_row(6, "Same")],
    )

    got = Nlw.getlevelbyname(" sAmE  ")

    assert [lv.id for lv in got] == [1, 2, 3, 4, 5, 6]
    assert [lv.source for lv in got] == ["NLW", "NLW", "IDS", "LW", "LW", "HDS"]


def test_lookup_returns_a_fresh_list(nlw_tables: Any) -> None:
    """Callers may mutate the result without breaking later lookups."""
    nlw_tables(nlw=[_row(1, "Solo")])

    first = Nlw.getlevelbyname("Solo")
    first.clear()  # type: ignore[union-attr]

    assert [lv.id for lv in Nlw.getlevelbyname("Solo")] == [1]
    assert first is not Nlw.getlevelbyname("Solo")


def test_numeric_name_cell_is_indexed_as_str(nlw_tables: Any) -> None:
    """A hand-written numeric name must be searchable, like the old scan."""
    nlw_tables(nlw=[_row(1, 12345)], lw=[_row(2, 0)])

    assert [lv.id for lv in Nlw.getlevelbyname("12345")] == [1]
    # 0 is falsy, so the old scan skipped it and the index skips it too.
    assert Nlw.getlevelbyname("0") == []


def test_blank_and_missing_names_are_not_indexed(nlw_tables: Any) -> None:
    nlw_tables(ids=[_row(1, ""), _row(2, None), _row(3, "Real")])

    assert Nlw.getlevelbyname("") == []
    assert [lv.id for lv in Nlw.getlevelbyname("real")] == [3]


def test_reload_replaces_index_contents_in_place(nlw_tables: Any) -> None:
    """Other modules may hold the dict reference, so it must survive reload."""
    nlw_tables(nlw=[_row(1, "Old")])
    held = nlwapi.namelevel_dict
    assert Nlw.getlevelbyname("Old")

    nlw_tables(hds=[_row(2, "New")])

    assert nlwapi.namelevel_dict is held
    assert Nlw.getlevelbyname("Old") == []
    assert [lv.id for lv in Nlw.getlevelbyname("New")] == [2]
