
import time
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

from .googlesheetapi import SheetAPI

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged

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


# ------------------------------
# 数据抓取函数（现在接收 sheet_name 而非 sheet_id）
# ------------------------------
def fetch_regular_cells(service, sheet_name: str) -> dict[str, list]:
    # "THE List" columns: A spacer, B level, C video, D creator, E length,
    # F skillset, G FUN, H description, I level id. Only five of them are
    # consumed here; G/I are skipped, so skillset/description must come from
    # F/H or the card shows the FUN score and the id in their place.
    levels = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'B')
    videos = SheetAPI.get_hyperlink_column(service, HDS_ID, sheet_name, 'C')
    creators = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'D')
    lengths = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'E')
    skillsets = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'F')
    descriptions = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'H')

    return {
        'levels': levels,
        'creators': creators,
        'lengths': lengths,
        'checkpoints': [None] * len(levels),
        'skillsets': skillsets,
        'descriptions': descriptions,
        'videos': videos,
    }

def fetch_platformer_cells(service, sheet_name: str) -> dict[str, list]:
    levels = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'A')
    videos = SheetAPI.get_hyperlink_column(service, HDS_ID, sheet_name, 'B')
    creators = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'C')
    checkpoints = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'D')
    skillsets = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'E')
    descriptions = SheetAPI.get_column_values(service, HDS_ID, sheet_name, 'F')

    return {
        'levels': levels,
        'creators': creators,
        'lengths': [None] * len(levels),
        'checkpoints': checkpoints,
        'skillsets': skillsets,
        'descriptions': descriptions,
        'videos': videos,
    }

def build_level_list(columns: dict[str, list]) -> list[dict[str, Any]]:
    levels = columns['levels']
    creators = columns['creators']
    lengths = columns['lengths']
    checkpoints = columns['checkpoints']
    skillsets = columns['skillsets']
    descriptions = columns['descriptions']
    videos = columns['videos']

    level_objs = []
    last_tier = None

    for i in range(len(levels)):
        lvl = levels[i] if i < len(levels) else ''
        creator = creators[i] if i < len(creators) else ''
        length = lengths[i] if i < len(lengths) else ''
        checkpoint = checkpoints[i] if i < len(checkpoints) else ''
        skillset = skillsets[i] if i < len(skillsets) else ''
        desc = descriptions[i] if i < len(descriptions) else ''
        video = videos[i] if i < len(videos) else None

        # Empty or whitespace-only name cells are spacers, not the end of the
        # table: breaking here used to hide every level below the first gap
        # (see nlw.py).
        if not lvl.strip():
            continue
        if lvl.startswith('↓'):
            last_tier = lvl[2:-2].strip()
            continue
        # Markers inside a section (the Graveyard list). Rewriting the sticky
        # last_tier here still only covers that section: the next tier header
        # row resets it before the next level is read, so the label cannot leak
        # into the sections below. "Plegacy" is the same section rename.
        if lvl in {"Demoted", "Promoted"}:
            last_tier = "Legacy"
            continue

        if not last_tier or last_tier == "Plending":
            continue # 干什么。。'。
        if last_tier == "Plegacy":
            last_tier = "Legacy"

        name = FRUITY_LEVELS.get(lvl, lvl).strip()
        creator_clean = FRUITY_CREATORS.get(creator, creator)

        if checkpoint == "∞":
            checkpoint = "INF"
        checkpoint_clean = checkpoint.strip() if checkpoint else None

        if skillset == "<<<<<<<<<<<<<<<<<<<<<<<<<<<<":
            skillset = "NERVE CONTROL"

        level_objs.append({
            'sheetIndex': i,
            'tier': last_tier,
            'name': name,
            'creator': creator_clean,
            'length': length,
            'skillset': skillset.strip(),
            'description': desc.strip(),
            'checkpoints': checkpoint_clean,
            'video': video,
        })

    return level_objs

def fetch_levels(service, sheet_name: str, platformer: bool) -> list[dict[str, Any]]:
    if platformer:
        cols = fetch_platformer_cells(service, sheet_name)
    else:
        cols = fetch_regular_cells(service, sheet_name)
    return build_level_list(cols)

# ------------------------------
# 公开接口
# ------------------------------
def fetch_all_levels() -> dict[str, list[dict[str, Any]]]:
    """
    返回全部已整理关卡数据。
    返回值:
      {
        'regular': [...],
        'pending': [...],
        'platformer': [...]
      }
    """
    service = SheetAPI.get_service()

    # 获取各工作表名称
    reg_name = HDS_LEVELS_NAME
    plat_name = HDS_PLATFORMER_LEVELS_NAME

    logger.info('[HDS] Fetching HDS levels...')
    regular = fetch_levels(service, reg_name, platformer=False)
    platformer = fetch_levels(service, plat_name, platformer=True)

    return {
        'regular': regular,
        'platformer': platformer,
    }

def fetch():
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
