import re
import time
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged

from . import sheet_table
from .constants import FRUITY_CREATORS_NLW as FRUITY_CREATORS
from .constants import FRUITY_LEVELS_NLW as FRUITY_LEVELS
from .constants import (
    MOONTHLIES_PREFIX,
    NLW_ID,
    NLW_PENDING_LEVELS_NAME,
    NLW_PENDING_PLATFORMER_LEVELS_NAME,
    NLW_REGULAR_LEVELS_NAME,
    NLW_REGULAR_PLATFORMER_LEVELS_NAME,
)

# "1 week = 12-14-2026" sits in the pending sheet as a dated label, not a level.
# The date is always today + 7 days, so a FRUITY_LEVELS_NLW key would go stale
# within a week and the row would come back as a "not-found" level every update.
_WEEK_MARKER = re.compile(r"^\d+\s*weeks?\s*=\s*\d{1,2}-\d{1,2}-\d{4}$", re.IGNORECASE)

SPEC = sheet_table.SheetSpec(
    sheet_id=NLW_ID,
    label="NLW",
    layouts={
        "regular": sheet_table.Layout(
            columns={
                "levels": sheet_table.Column("B"),
                "videos": sheet_table.Column("A", sheet_table.HYPERLINK),
                "creators": sheet_table.Column("C"),
                "skillsets": sheet_table.Column("E", sheet_table.NOTE),
                "enjoyments": sheet_table.Column("F"),
                "lengths": sheet_table.Column("D"),
                "descriptions": sheet_table.Column("G"),
            },
            empty=("checkpoints",),
        ),
        "platformer": sheet_table.Layout(
            columns={
                "levels": sheet_table.Column("B"),
                "videos": sheet_table.Column("A", sheet_table.HYPERLINK),
                "creators": sheet_table.Column("C"),
                "skillsets": sheet_table.Column("E", sheet_table.NOTE),
                "enjoyments": sheet_table.Column("F"),
                "checkpoints": sheet_table.Column("D"),
                "descriptions": sheet_table.Column("G", sheet_table.NOTE),
            },
            empty=("lengths",),
        ),
    },
    sheets=(
        (NLW_REGULAR_LEVELS_NAME, "regular", "regular"),
        (NLW_PENDING_LEVELS_NAME, "regular", "pending"),
        (NLW_PENDING_PLATFORMER_LEVELS_NAME, "platformer", "pending"),
        (NLW_REGULAR_PLATFORMER_LEVELS_NAME, "platformer", "platformer"),
    ),
    header=sheet_table.HeaderRule(prefix="| ", suffix=" Tier"),
    skip_tiers=frozenset({"Shortcuts"}),
    break_tiers=frozenset({"Not enough levels for you?"}),
    skip_patterns=(_WEEK_MARKER,),
    skip_names=frozenset({"None Yet!"}),
    break_name_prefixes=(
        "Can't find an extreme",
        "If you STILL can't find an extreme",
    ),
    name_map=FRUITY_LEVELS,
    creator_map=FRUITY_CREATORS,
    strip_name_prefixes=tuple(MOONTHLIES_PREFIX),
    with_enjoyment=True,
    with_checkpoints=True,
)


def _fetch_cells(service: Any, sheet_name: str, platformer: bool) -> dict[str, list]:
    layout = "platformer" if platformer else "regular"
    return sheet_table.fetch_cells(service, SPEC, layout, sheet_name)


def build_level_list(columns: dict[str, list]) -> list[dict[str, Any]]:
    return sheet_table.build_level_list(columns, SPEC)


def fetch_levels(service: Any, sheet_name: str, platformer: bool) -> list[dict[str, Any]]:
    return build_level_list(_fetch_cells(service, sheet_name, platformer))


def fetch_all_levels() -> dict[str, list[dict[str, Any]]]:
    """Return {'regular': [...], 'pending': [...], 'platformer': [...]}."""
    return sheet_table.fetch_all_levels(SPEC)


def fetch() -> None:
    logger.info('[NLW] 开始生成 NLW 数据文件')
    data = fetch_all_levels()
    output_path = staged("nlw_levels.json")
    write_json_atomic(
        output_path,
        {
            "timestamp": time.time(),
            "levels": data['regular'] + data['platformer'] + data['pending'],
        },
        indent=4,
    )
    logger.info(f"[NLW] 已保存到 {output_path}")

if __name__ == '__main__':
    fetch()
