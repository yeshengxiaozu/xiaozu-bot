import time
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged

from . import sheet_table
from .constants import LW_ID, LW_LEVELS_NAME, LW_PENDING_LEVELS_NAME

# lw writes its range sections as a bare tier name in the name column instead of
# a "| X Tier" header row.
_RANGE_TIERS = frozenset(
    {
        "Low End",
        "Low-Mid Range",
        "Mid Range",
        "Mid-High Range",
        "High End",
        "Ouchie",
        "Unknown",
    }
)

SPEC = sheet_table.SheetSpec(
    sheet_id=LW_ID,
    label="LW",
    layouts={
        "regular": sheet_table.Layout(
            columns={
                "videos": sheet_table.Column("A", sheet_table.HYPERLINK),
                "levels": sheet_table.Column("B"),
                "creators": sheet_table.Column("C"),
                "lengths": sheet_table.Column("D"),
                "skillsets": sheet_table.Column("E"),
                "enjoyments": sheet_table.Column("F"),
                "descriptions": sheet_table.Column("G"),
            },
        ),
        "pending": sheet_table.Layout(
            columns={
                "levels": sheet_table.Column("A"),
                "creators": sheet_table.Column("B"),
                "lengths": sheet_table.Column("C"),
                "skillsets": sheet_table.Column("D"),
                "enjoyments": sheet_table.Column("E"),
                "descriptions": sheet_table.Column("F"),
            },
            empty=("videos",),
        ),
    },
    sheets=(
        (LW_LEVELS_NAME, "regular", "regular"),
        (LW_PENDING_LEVELS_NAME, "pending", "pending"),
    ),
    header=sheet_table.HeaderRule(prefix="| ", suffix=" Tier", bare=_RANGE_TIERS),
    skip_tiers=frozenset({"Shortcuts"}),
    break_tiers=frozenset({"Not enough levels for you?"}),
    skip_names=frozenset({"None Yet!"}),
    break_name_prefixes=(
        "Can't find an extreme",
        "If you STILL can't find an extreme",
        "More info on pending levels here.",
    ),
    # lw has no FRUITY rename table and no checkpoints column.
    with_enjoyment=True,
)


def fetch_regular_cells(service: Any, sheet_name: str) -> dict[str, list]:
    return sheet_table.fetch_cells(service, SPEC, "regular", sheet_name)


def fetch_pending_cells(service: Any, sheet_name: str) -> dict[str, list]:
    return sheet_table.fetch_cells(service, SPEC, "pending", sheet_name)


def build_level_list(columns: dict[str, list]) -> list[dict[str, Any]]:
    return sheet_table.build_level_list(columns, SPEC)


def fetch_levels(service: Any, sheet_name: str, pending: bool) -> list[dict[str, Any]]:
    if pending:
        return build_level_list(fetch_pending_cells(service, sheet_name))
    return build_level_list(fetch_regular_cells(service, sheet_name))


def fetch_all_levels() -> dict[str, list[dict[str, Any]]]:
    """Return {'regular': [...], 'pending': [...]}."""
    return sheet_table.fetch_all_levels(SPEC)


def fetch() -> None:
    logger.info('[LW] 开始生成 LW 数据文件')
    data = fetch_all_levels()
    output_path = staged("lw_levels.json")
    write_json_atomic(
        output_path,
        {"timestamp": time.time(), "levels": data['regular'] + data['pending']},
        indent=4,
    )
    logger.info(f"[LW] 已保存到 {output_path}")

if __name__ == '__main__':
    fetch()
