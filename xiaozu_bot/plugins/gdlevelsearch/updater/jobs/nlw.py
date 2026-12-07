import contextlib
import re
import time
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

from .googlesheetapi import SheetAPI

try:
    from ..paths import staged
except ImportError:
    from updater.paths import staged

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


# ------------------------------
# 数据抓取函数（现在接收 sheet_name 而非 sheet_id）
# ------------------------------
def _fetch_cells(service, sheet_name: str, platformer: bool) -> dict[str, list]:
    levels = SheetAPI.get_column_values(service, NLW_ID, sheet_name, 'B')
    videos = SheetAPI.get_hyperlink_column(service, NLW_ID, sheet_name, 'A')
    creators = SheetAPI.get_column_values(service, NLW_ID, sheet_name, 'C')
    skillsets = SheetAPI.get_column_values_with_note(service, NLW_ID, sheet_name, 'E')
    enjoyments = SheetAPI.get_column_values(service, NLW_ID, sheet_name, 'F')
    if platformer:
        checkpoints = SheetAPI.get_column_values(service, NLW_ID, sheet_name, 'D')
        lengths = [None] * len(levels)
        descriptions = SheetAPI.get_column_values_with_note(
            service, NLW_ID, sheet_name, 'G'
        )
    else:
        checkpoints = [None] * len(levels)
        lengths = SheetAPI.get_column_values(service, NLW_ID, sheet_name, 'D')
        descriptions = SheetAPI.get_column_values(service, NLW_ID, sheet_name, 'G')

    return {
        'levels': levels,
        'creators': creators,
        'checkpoints': checkpoints,
        'lengths': lengths,
        'skillsets': skillsets,
        'enjoyments': enjoyments,
        'descriptions': descriptions,
        'videos': videos,
    }

def build_level_list(columns: dict[str, list]) -> list[dict[str, Any]]:
    levels = columns['levels']
    creators = columns['creators']
    checkpoints = columns['checkpoints']
    lengths = columns['lengths']
    skillsets = columns['skillsets']
    enjoyments = columns['enjoyments']
    descriptions = columns['descriptions']
    videos = columns['videos']

    level_objs = []
    last_tier = None

    for i in range(len(levels)):
        lvl = levels[i] if i < len(levels) else ''
        creator = creators[i] if i < len(creators) else ''
        checkpoint = checkpoints[i] if i < len(checkpoints) else ''
        length = lengths[i] if i < len(lengths) else ''
        skillset = skillsets[i] if i < len(skillsets) else ''
        enjoyment = enjoyments[i] if i < len(enjoyments) else ''
        desc = descriptions[i] if i < len(descriptions) else ''
        video = videos[i] if i < len(videos) else None

        # get_column_values turns an empty name cell into "": a spacer row, a
        # cleared row or a formula that has not filled in yet. Skipping is safe;
        # breaking here used to drop every level below the first gap, and the
        # 50% floor in publish() cannot notice a table that lost 40% of its
        # rows. Whitespace-only cells are the same kind of gap, and keeping
        # them would emit an entry with an empty name. Only the sentinel rows
        # below really end the list.
        if not lvl.strip():
            continue

        if _WEEK_MARKER.match(lvl.strip()):
            continue

        if lvl.startswith('| '):
            last_tier = lvl[2:].replace(' Tier', '').strip()
            continue

        if not last_tier or last_tier == "Shortcuts":
            continue
        if last_tier == 'Not enough levels for you?':
            break

        enjoyment_value = None
        if enjoyment:
            with contextlib.suppress(ValueError):
                enjoyment_value = float(enjoyment)

        name = FRUITY_LEVELS.get(lvl, lvl).strip()
        if name == 'None Yet!':
            continue
        if name.startswith("Can't find an extreme") or name.startswith("If you STILL can't find an extreme"):
            break

        for moon in MOONTHLIES_PREFIX:
            if name.startswith(moon):
                name = name.removeprefix(moon)

        creator_clean = FRUITY_CREATORS.get(creator, creator)
        checkpoint_clean = checkpoint.strip() if checkpoint else None

        level_objs.append({
            'sheetIndex': i,
            'tier': last_tier,
            'name': name,
            'creator': creator_clean,
            'length': length,
            'skillset': skillset.strip(),
            'enjoyment': enjoyment_value,
            'description': desc.strip(),
            'checkpoints': checkpoint_clean,
            'video': video,
        })

    return level_objs

def fetch_levels(service, sheet_name: str, platformer: bool) -> list[dict[str, Any]]:
    return build_level_list(_fetch_cells(service, sheet_name, platformer))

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
    reg_name = NLW_REGULAR_LEVELS_NAME
    pend_name = NLW_PENDING_LEVELS_NAME
    plat_name = NLW_REGULAR_PLATFORMER_LEVELS_NAME
    pend_plat_name = NLW_PENDING_PLATFORMER_LEVELS_NAME

    logger.info('[NLW] Fetching NLW levels...')
    regular = fetch_levels(service, reg_name, platformer=False)
    pending1 = fetch_levels(service, pend_name, platformer=False)
    pending2 = fetch_levels(service, pend_plat_name, platformer=True)
    platformer = fetch_levels(service, plat_name, platformer=True)

    return {
        'regular': regular,
        'pending': pending1 + pending2,
        'platformer': platformer,
    }

def fetch():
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
