
import time
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged

from . import sheet_table
from .constants import (
    FRUITY_CREATORS_HDS as FRUITY_CREATORS,
)
from .constants import (
    FRUITY_LEVELS_HDS as FRUITY_LEVELS,
)
from .constants import (
    HDS_ID,
    HDS_LEVELS_NAME,
    HDS_PLATFORMER_LEVELS_NAME,
)

SPEC = sheet_table.SheetSpec(
    sheet_id=HDS_ID,
    label="HDS",
    layouts={
        # "THE List" columns: A spacer, B level, C video, D creator, E length,
        # F skillset, G FUN, H description, I level id. Only five of the value
        # columns are consumed; G/I are skipped, so skillset/description must
        # come from F/H or the card shows the FUN score and the id instead.
        "regular": sheet_table.Layout(
            columns={
                "levels": sheet_table.Column("B"),
                "videos": sheet_table.Column("C", sheet_table.HYPERLINK),
                "creators": sheet_table.Column("D"),
                "lengths": sheet_table.Column("E"),
                "skillsets": sheet_table.Column("F"),
                "descriptions": sheet_table.Column("H"),
            },
            empty=("checkpoints",),
        ),
        "platformer": sheet_table.Layout(
            columns={
                "levels": sheet_table.Column("A"),
                "videos": sheet_table.Column("B", sheet_table.HYPERLINK),
                "creators": sheet_table.Column("C"),
                "checkpoints": sheet_table.Column("D"),
                "skillsets": sheet_table.Column("E"),
                "descriptions": sheet_table.Column("F"),
            },
            empty=("lengths",),
        ),
    },
    sheets=(
        (HDS_LEVELS_NAME, "regular", "regular"),
        (HDS_PLATFORMER_LEVELS_NAME, "platformer", "platformer"),
    ),
    header=sheet_table.HeaderRule(prefix="↓", suffix="↓"),
    # "Plending" is the pending section, which this table does not publish.
    skip_tiers=frozenset({"Plending"}),
    tier_remap={"Plegacy": "Legacy"},
    # Markers inside the Graveyard list. Rewriting last_tier here still only
    # covers that section: the next tier header resets it.
    section_markers={"Demoted": "Legacy", "Promoted": "Legacy"},
    name_map=FRUITY_LEVELS,
    creator_map=FRUITY_CREATORS,
    with_checkpoints=True,
    checkpoint_fixes={"∞": "INF"},
    skillset_fixes={"<" * 28: "NERVE CONTROL"},
)


def fetch_regular_cells(service: Any, sheet_name: str) -> dict[str, list]:
    return sheet_table.fetch_cells(service, SPEC, "regular", sheet_name)


def fetch_platformer_cells(service: Any, sheet_name: str) -> dict[str, list]:
    return sheet_table.fetch_cells(service, SPEC, "platformer", sheet_name)


def build_level_list(columns: dict[str, list]) -> list[dict[str, Any]]:
    return sheet_table.build_level_list(columns, SPEC)


def fetch_levels(service: Any, sheet_name: str, platformer: bool) -> list[dict[str, Any]]:
    if platformer:
        return build_level_list(fetch_platformer_cells(service, sheet_name))
    return build_level_list(fetch_regular_cells(service, sheet_name))


def fetch_all_levels() -> dict[str, list[dict[str, Any]]]:
    """Return {'regular': [...], 'platformer': [...]}."""
    return sheet_table.fetch_all_levels(SPEC)


def fetch() -> None:
    logger.info('[HDS] 开始生成 HDS 数据文件')
    data = fetch_all_levels()
    output_path = staged("hds_levels.json")
    write_json_atomic(
        output_path,
        {"timestamp": time.time(), "levels": data['regular'] + data['platformer']},
        indent=4,
    )
    logger.info(f"[HDS] 已保存到 {output_path}")

if __name__ == '__main__':
    fetch()
