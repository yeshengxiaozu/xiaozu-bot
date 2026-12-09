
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
    FRUITY_CREATORS_IDS as FRUITY_CREATORS,
)
from .constants import (
    FRUITY_LEVELS_IDS as FRUITY_LEVELS,
)
from .constants import (
    IDS_ID,
    IDS_LEVELS_NAME,
    IDS_PLATFORMER_LEVELS_NAME,
)

SPEC = sheet_table.SheetSpec(
    sheet_id=IDS_ID,
    label="IDS",
    layouts={
        "regular": sheet_table.Layout(
            columns={
                "levels": sheet_table.Column("A"),
                "videos": sheet_table.Column("B", sheet_table.HYPERLINK),
                "creators": sheet_table.Column("C"),
                "lengths": sheet_table.Column("D"),
                "skillsets": sheet_table.Column("E"),
                "descriptions": sheet_table.Column("F"),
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
        (IDS_LEVELS_NAME, "regular", "regular"),
        (IDS_PLATFORMER_LEVELS_NAME, "platformer", "platformer"),
    ),
    header=sheet_table.HeaderRule(prefix="↓", suffix="↓"),
    # "Other" and "Spreadsheet Fakes (Legacy)" are sheet-side sections, not
    # tiers anything is listed under.
    skip_tiers=frozenset({"Other", "Spreadsheet Fakes (Legacy)"}),
    # A whole rerated section is Legacy; the next header row resets last_tier,
    # so the label never leaks below it.
    tier_remap={"Hard Demon/Extreme Demon Rerates": "Legacy"},
    name_map=FRUITY_LEVELS,
    creator_map=FRUITY_CREATORS,
    with_checkpoints=True,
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
    logger.info('[IDS] 开始生成 IDS 数据文件')
    data = fetch_all_levels()
    output_path = staged("ids_levels.json")
    write_json_atomic(
        output_path,
        {"timestamp": time.time(), "levels": data['regular'] + data['platformer']},
        indent=4,
    )
    logger.info(f"[IDS] 已保存到 {output_path}")

if __name__ == '__main__':
    fetch()
