import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from nonebot import logger

from xiaozu_bot.utils.json_storage import write_json_atomic

try:
    from .. import paths as updater_paths
    from ..paths import staged, staged_or_published
except ImportError:
    import updater.paths as updater_paths
    from updater.paths import staged, staged_or_published

# Manual id repairs for cells the sheet maintainer cannot express as a number.
#
# Three id states are in use, and every consumer relies on them:
#   0        -- the level does not exist (tombstone; dropped before publishing)
#   negative -- an official level, which has no GD level id of its own
#   positive -- a real GD level id
ID_FIX = {
    #标记错误的id手动修复
    "112363390": "112603907",
    #无效关卡id统一处理为0，最后由 batch_process 丢掉
    "104683046": "0",
    "127566338": "0",
    "Pending Removal": "0",
    #还没出的占位行：id / creator / tags 三列都是 "---"
    "---": "0",
    #官方关：没有实体 id，用负数表示（-4 = 官方关第 4 关）。
    # 卡片会直接用 plat 数据渲染，不会去 boomlings 查这个 id。
    "Main Level": "-4",
}

# platdiff 用 id 列当指针：写成 See "Third Axis" 时指向主词条。
_SEE_ID_PATTERN = re.compile(r'^\s*See\s+"(?P<name>.+?)"\s*$', re.IGNORECASE)


def _id_number(value: object) -> int | None:
    """Parse a usable level id, or None for placeholders and tombstones.

    Accepts negative ids (official levels) and positive ids (real levels);
    0, empty text, None and pointers such as See "X" are all unusable.
    """
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    body = text.removeprefix("-")
    if not (body.isascii() and body.isdigit() and len(body) <= 12):
        return None
    number = int(text)
    return number if number != 0 else None

@dataclass
class PlatLevel:
    """平台难度关卡数据类"""
    name: str
    id: str | None = None
    tier: str | None = None
    tpl: str | None = None
    pemonlist: str | None = None
    creator: str | None = None
    tags: list[str] = field(default_factory=list)
    enjoyment: float | None = None
    video: str | None = None
    weight: str | None = None
    section: str | None = None
    # platdata_tier: Optional[str] = None 重复词条无须保存
    derived_from: str | None = None  # 如果是附属词条，指向主词条的名称
    derived_levels: list[str] = field(default_factory=list)  # 这个词条的所有附属词条

    def to_dict(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'id': self.id,
            'tier': self.tier,
            'tpl': self.tpl,
            'pemonlist': self.pemonlist,
            'creator': self.creator,
            'tags': self.tags,
            'enjoyment': self.enjoyment,
            'video': self.video,
            'weight': self.weight,
            'section': self.section,
            'derived_from': self.derived_from,
            'derived_levels': self.derived_levels,
        }


def _index_by_id(raw: object, label: str) -> dict[str, dict]:
    """Index a ``{position: entry}`` payload by the entry's ``id`` field."""
    by_id: dict[str, dict] = {}
    if isinstance(raw, dict):
        for item in raw.values():
            if not isinstance(item, dict):
                continue
            level_id = item.get("id")
            # An empty string is a missing id, not the key "". Indexing it
            # would make every id-less row overwrite the previous one.
            key = str(level_id).strip() if level_id is not None else ""
            if key:
                by_id[key] = item
    logger.info(f"[PLATBATCH] loaded {len(by_id)} {label} levels")
    return by_id


def extract_base_name(name: str) -> tuple:
    """
    提取基础名称和附属词条
    例如：
    - "Null (Deathless)" -> ("Null", "Deathless")
    - "Moongrinder (Coin)" -> ("Moongrinder", "Coin")
    - "Normal Level" -> ("Normal Level", None)
    返回：(base_name, suffix)
    """
    if '(' in name and ')' in name:
        parts = name.rsplit('(', 1)
        if len(parts) == 2:
            base = parts[0].strip()
            suffix = parts[1].rstrip(')').strip()
            if base and suffix:  # 两部分都不能为空
                return base, suffix
    return name, None


def merge_plat_data() -> dict[str, PlatLevel]:
    """
    合并来自 TPL、Pemon List、platdiff 的数据。

    platdiff 是最终关卡全集。
    TPL / Pemon List 通过 level ID 为 platdiff 中的关卡
    补充对应榜单排名。

    数据来源：

    tpl.json:
        id       -> 匹配 level.id
        name     -> 备用名称
        position -> level.tpl

    pemonlist.json:
        id       -> 匹配 level.id
        name     -> 备用名称
        position -> level.pemonlist

    platdiff.json:
        id        -> level.id
        name      -> level.name
        tier      -> level.tier
        creator   -> level.creator
        tags      -> level.tags
        enjoyment -> level.enjoyment
        video     -> level.video

    注意：
        platdiff 中没有 id 的词条也必须保留。
        例如 "Null (Deathless)" 这类派生词条可能没有自己的 ID，
        后续由 process_derived_levels() 从主词条继承 ID。
    """

    # =========================================================
    # 1. 加载 TPL
    # =========================================================

    logger.info("[PLATBATCH] loading tpl...")

    try:
        with staged_or_published("tpl.json").open(
            "r",
            encoding="utf-8",
        ) as f:
            tpl_raw = json.load(f)
    except FileNotFoundError:
        logger.warning("[PLATBATCH] tpl.json not found, skip")
        tpl_raw = {}

    # =========================================================
    # 2. 加载 Pemon List
    # =========================================================

    logger.info("[PLATBATCH] loading pemonlist...")

    try:
        with staged_or_published("pemonlist.json").open(
            "r",
            encoding="utf-8",
        ) as f:
            pemonlist_raw = json.load(f)
    except FileNotFoundError:
        logger.warning("[PLATBATCH] pemonlist.json not found, skip")
        pemonlist_raw = {}

    # =========================================================
    # 3. 加载 platdiff
    # =========================================================

    logger.info("[PLATBATCH] loading platdiff...")

    try:
        with staged_or_published("platdiff.json").open(
            "r",
            encoding="utf-8",
        ) as f:
            platdiff_raw = json.load(f).get("entries", [])
    except FileNotFoundError:
        logger.warning("[PLATBATCH] platdiff.json not found, skip")
        platdiff_raw = []

    # =========================================================
    # 4. 建立 TPL ID 索引
    # =========================================================

    tpl_by_id = _index_by_id(tpl_raw, "TPL")
    pemon_by_id = _index_by_id(pemonlist_raw, "Pemon")

    # =========================================================
    # 6. 以 platdiff 为全集
    # =========================================================

    merged_by_id: dict[str, PlatLevel] = {}

    tpl_matched = 0
    pemon_matched = 0
    no_id_count = 0

    for item in platdiff_raw:
        if not isinstance(item, dict):
            continue

        # platdiff's parser writes a missing cell as "", so an "absent" id can
        # arrive as "", "   " or None. Only None used to count as absent, and
        # every empty-id variant then landed on the same "" key below, where
        # all but the last one were lost before they could inherit a real id.
        raw_id = item.get("id")
        level_id = str(raw_id).strip() if raw_id is not None else ""
        level_id = level_id or None
        name = str(item.get("name", "")).strip()

        if not name:
            continue

        # -----------------------------------------------------
        # 基础数据来自 platdiff
        # -----------------------------------------------------

        level = PlatLevel(
            name=name,
            id=level_id,
        )

        # Tier
        level.tier = item.get("tier")

        # Creator
        level.creator = item.get("creator")

        # Tags
        if "tags" in item:
            tags = item.get("tags")

            if isinstance(tags, str):
                tags = tags.strip()

                if tags:
                    level.tags = [
                        tag.strip()
                        for tag in tags.split(",")
                        if tag.strip()
                    ]
                else:
                    level.tags = []

            elif isinstance(tags, list):
                level.tags = [
                    str(tag).strip()
                    for tag in tags
                    if str(tag).strip()
                ]

        # Enjoyment
        level.enjoyment = item.get("enjoyment")

        # Video
        level.video = item.get("video")

        # -----------------------------------------------------
        # 有 ID：匹配 TPL / Pemon
        # -----------------------------------------------------

        if level_id is not None:
            level_id = str(level_id)

            # TPL
            tpl_item = tpl_by_id.get(level_id)

            if tpl_item is not None:
                if tpl_item.get("position") is not None:
                    level.tpl = str(tpl_item["position"])

                tpl_matched += 1

            # Pemon List
            pemon_item = pemon_by_id.get(level_id)

            if pemon_item is not None:
                if pemon_item.get("position") is not None:
                    level.pemonlist = str(
                        pemon_item["position"]
                    )

                pemon_matched += 1

            merged_by_id[level_id] = level

        # -----------------------------------------------------
        # 没有 ID：仍然保留
        #
        # 典型情况：
        #     Null (Deathless)
        #
        # 后续 process_derived_levels() 会从主词条
        # 继承 ID。
        # -----------------------------------------------------

        else:
            no_id_count += 1

            # ID 缺失时不能使用 None 作为唯一 key，
            # 否则多个无 ID 词条会互相覆盖。
            #
            # 使用 name 构造一个内部临时 key。
            temporary_key = f"__no_id__:{name}"

            # 极端情况下同名无 ID 条目仍然避免覆盖
            if temporary_key in merged_by_id:
                suffix = 2

                while f"{temporary_key}:{suffix}" in merged_by_id:
                    suffix += 1

                temporary_key = f"{temporary_key}:{suffix}"

            merged_by_id[temporary_key] = level

    logger.info(
        f"[PLATBATCH] platdiff levels: {len(merged_by_id)}"
    )

    logger.info(
        f"[PLATBATCH] TPL matched: {tpl_matched}, "
        f"Pemon matched: {pemon_matched}, "
        f"no-id entries: {no_id_count}"
    )

    # =========================================================
    # 7. 最终转换为 name -> PlatLevel
    # =========================================================

    merged: dict[str, PlatLevel] = {}

    for level in merged_by_id.values():
        existing = merged.get(level.name)
        if existing is not None:
            logger.warning(
                f"[PLATBATCH] duplicate level name: "
                f"{level.name!r}, ID={level.id}"
            )
            # A duplicate row is usually the same level listed twice, once with
            # its id filled in and once without. Never let the id-less copy hide
            # the one that can actually be looked up; otherwise last one wins.
            if _id_number(existing.id) is not None and _id_number(level.id) is None:
                continue

        merged[level.name] = level

    return merged

def load_level_name_index() -> dict[str, str]:
    """Map lowercased level name to a real GD id from the GDDL snapshot.

    Only used as a fallback: platdiff occasionally lists a coin / deathless
    variant whose base row is not on the plat chart, so the pointer in the id
    cell cannot be resolved from the chart itself. Reading the published
    snapshot keeps this offline and independent of the api modules.
    """
    # Resolve at call time: tests (and the standalone script) redirect
    # updater.paths.DATA_DIR, and a module-level snapshot would ignore that.
    path = updater_paths.DATA_DIR / "gddl_levels.json"
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        logger.warning(
            '[PLATBATCH] GDDL 快照读不到，See "X" 只能靠榜单内的主词条'
        )
        return {}

    levels = payload.get("levels") if isinstance(payload, dict) else None
    index: dict[str, str] = {}
    for level in levels or []:
        if not isinstance(level, dict):
            continue
        name = str(level.get("name") or "").strip().lower()
        number = _id_number(level.get("id"))
        if name and number is not None and number > 0:
            index.setdefault(name, str(number))
    return index


def resolve_see_id_references(
    merged: dict[str, PlatLevel], name_index: dict[str, str] | None = None
) -> int:
    """Fill in ids that platdiff writes as a pointer to another entry.

    process_derived_levels() copies the base id when the base row is on the
    chart; when it is not, the pointer is resolved by name against the GDDL
    snapshot and the entry is left untouched (with a warning) if the base is
    unknown there too. Returns how many ids were filled in.
    """
    pending = [
        level
        for level in merged.values()
        if _id_number(level.id) is None
        and _SEE_ID_PATTERN.match(str(level.id or ""))
    ]
    if not pending:
        return 0
    if name_index is None:
        name_index = load_level_name_index()

    resolved = 0
    for level in pending:
        match = _SEE_ID_PATTERN.match(str(level.id))
        if match is None:  # pragma: no cover - guarded by the list above
            continue
        base_name = match.group("name").strip()
        base = merged.get(base_name)
        base_number = _id_number(base.id) if base is not None else None
        if base_number is not None:
            level.id = str(base_number)
            resolved += 1
            continue
        found = name_index.get(base_name.lower())
        if found is not None:
            level.id = found
            resolved += 1
            logger.info(
                f"[PLATBATCH] {level.name} 的 id 按名字从 GDDL 快照补上: "
                f"{base_name!r} -> {found}"
            )
            continue
        logger.warning(
            f"[PLATBATCH] {level.name} 指向的 {base_name!r} 在榜单和 GDDL 快照里都没有，"
            f"id 保持 {level.id!r}"
        )
    return resolved


def process_derived_levels(merged: dict[str, PlatLevel]) -> dict[str, PlatLevel]:
    """
    处理附属词条：
    1. 识别形如 "Null (Deathless)" 的词条
    2. 找到对应的主词条 "Null"
    3. 从主词条复制 id 到附属词条
    4. 在主词条中添加对附属词条的引用
    """
    # 先识别所有的附属词条
    derived_records: list[tuple] = []  # (derived_name, base_name)

    for name in list(merged.keys()):
        base_name, suffix = extract_base_name(name)

        if suffix and base_name in merged:
            # 这是一个附属词条，且找到了对应的主词条
            derived_records.append((name, base_name))
            merged[name].derived_from = base_name

            # 从主词条复制 id
            if merged[base_name].id:
                merged[name].id = merged[base_name].id

            # 在主词条中添加对附属词条的引用
            if name not in merged[base_name].derived_levels:
                merged[base_name].derived_levels.append(name)

    return merged


def clean_level_data(level: PlatLevel) -> None:
    """
    清理数据中的无效值：
    1. TPL 和 Pemonlist 中的 "-" 转为 None
    2. 从 Tags 中移除占位符 "---"，但保持为列表（即使为空）
    3. 确认关卡内容是否在ID_FIX中，若在其中则替换
    """
    # 清理 TPL
    if level.tpl == "-":
        level.tpl = None

    # 清理 Pemonlist
    if level.pemonlist == "-":
        level.pemonlist = None

    # 清理 Tags：移除占位符 "---"，但保持为列表类型（空列表也保留）
    if level.tags:
        level.tags = [tag for tag in level.tags if tag != "---"]

    if level.id in ID_FIX:
        level.id = ID_FIX[level.id]


def batch_process():
    """
    主函数：合并数据并处理附属词条

    The runner schedules this job only when all three upstreams wrote fresh
    staging files. A partial input set must never be merged or published.
    """

    # 合并数据
    merged = merge_plat_data()
    logger.info(f"[PLATBATCH] merged: {len(merged)} levels")

    # 处理附属词条
    merged = process_derived_levels(merged)

    # 主词条不在榜单里的派生词条（id 列写的是 See "X"），按名字去 GDDL 快照兜底
    resolved = resolve_see_id_references(merged)

    # 统计附属词条
    derived_count = sum(1 for level in merged.values() if level.derived_from)
    base_count = sum(1 for level in merged.values() if level.derived_levels)

    logger.info(f"[PLATBATCH] linked {derived_count} levels to {base_count} base levels")
    logger.info(f"[PLATBATCH] resolved {resolved} See-pointer ids")

    # 清理数据
    for level in merged.values():
        clean_level_data(level)

    # 只发布带可用 id 的条目：0（不存在）、空、以及仍然是指针或占位文本的
    # 条目，在搜索和出图里都取不到任何东西，留着只会污染快照。
    publishable: dict[str, PlatLevel] = {}
    for name, level in merged.items():
        if _id_number(level.id) is None:
            logger.warning(f"[PLATBATCH] drop {name}: unusable id {level.id!r}")
            continue
        publishable[name] = level
    merged = publishable

    # 保存结果
    output_data = {
        "timestamp": time.time(),
        "levels": [level.to_dict() for level in sorted(merged.values(), key=lambda x: x.name)]
    }

    output_path = staged("plat_combined.json")
    write_json_atomic(output_path, output_data, indent=4)

    logger.info(f"[PLATBATCH] saved to {output_path}")

    return merged


if __name__ == "__main__":
    batch_process()
