"""合并 TPL、Pemon List、platdiff 三路榜单数据并生成 plat_combined.json。"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable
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
    # 标记错误的id手动修复
    "112363390": "112603907",
    # 无效关卡id统一处理为0，最后由 batch_process 丢掉
    "104683046": "0",
    "127566338": "0",
    "Pending Removal": "0",
    # 还没出的占位行：id / creator / tags 三列都是 "---"
    "---": "0",
    # 官方关：没有实体 id，用负数表示（-4 = 官方关第 4 关）。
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
    derived_from: str | None = None  # 如果是附属词条，指向主词条的名称
    derived_levels: list[str] = field(default_factory=list)  # 这个词条的所有附属词条

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "id": self.id,
            "tier": self.tier,
            "tpl": self.tpl,
            "pemonlist": self.pemonlist,
            "creator": self.creator,
            "tags": self.tags,
            "enjoyment": self.enjoyment,
            "video": self.video,
            "weight": self.weight,
            "section": self.section,
            "derived_from": self.derived_from,
            "derived_levels": self.derived_levels,
        }


def _load_json_source(filename: str, default: Any) -> Any:
    """从 staged/published 读取上游 JSON，缺失时记 warning 并回退到 default。"""
    try:
        with staged_or_published(filename).open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        logger.warning(f"[PLATBATCH] {filename} not found, skip")
        return default


def _normalize_id(raw_id: Any) -> str | None:
    """把 None / 空串 / 纯空白统一归一化为 None，其余返回去空白后的字符串。"""
    text = str(raw_id).strip() if raw_id is not None else ""
    return text or None


def _normalize_tags(raw_tags: Any) -> list[str]:
    """把逗号分隔字符串或列表统一规整为非空标签列表。"""
    if isinstance(raw_tags, str):
        return [tag.strip() for tag in raw_tags.split(",") if tag.strip()]
    if isinstance(raw_tags, list):
        return [str(tag).strip() for tag in raw_tags if str(tag).strip()]
    return []


def _index_by_id(raw: object, label: str) -> dict[str, dict]:
    """Index a ``{position: entry}`` payload by the entry's ``id`` field."""
    by_id: dict[str, dict] = {}
    if isinstance(raw, dict):
        for item in raw.values():
            if not isinstance(item, dict):
                continue
            # An empty string is a missing id, not the key "". Indexing it
            # would make every id-less row overwrite the previous one.
            key = _normalize_id(item.get("id"))
            if key:
                by_id[key] = item
    logger.info(f"[PLATBATCH] loaded {len(by_id)} {label} levels")
    return by_id


def _build_plat_level(
    item: dict[str, Any],
    tpl_by_id: dict[str, dict],
    pemon_by_id: dict[str, dict],
) -> tuple[PlatLevel, bool, bool] | None:
    """从单条 platdiff 记录构建 PlatLevel 并按 ID 挂接 TPL / Pemon 排名。"""
    name = str(item.get("name", "")).strip()
    if not name:
        return None

    # platdiff's parser writes a missing cell as "", so an "absent" id can
    # arrive as "", "   " or None. Normalizing all of them to None keeps
    # id-less variants from colliding on the "" key.
    level_id = _normalize_id(item.get("id"))
    level = PlatLevel(
        name=name,
        id=level_id,
        tier=item.get("tier"),
        creator=item.get("creator"),
        tags=_normalize_tags(item.get("tags")),
        enjoyment=item.get("enjoyment"),
        video=item.get("video"),
    )

    tpl_matched = False
    pemon_matched = False
    if level_id is not None:
        tpl_item = tpl_by_id.get(level_id)
        if tpl_item is not None:
            if tpl_item.get("position") is not None:
                level.tpl = str(tpl_item["position"])
            tpl_matched = True

        pemon_item = pemon_by_id.get(level_id)
        if pemon_item is not None:
            if pemon_item.get("position") is not None:
                level.pemonlist = str(pemon_item["position"])
            pemon_matched = True

    return level, tpl_matched, pemon_matched


def _store_no_id_level(merged_by_id: dict[str, PlatLevel], level: PlatLevel) -> None:
    """把无 ID 词条写入临时槽位，避免多个无 ID 词条互相覆盖。"""
    base_key = f"__no_id__:{level.name}"
    key = base_key
    suffix = 2
    while key in merged_by_id:
        key = f"{base_key}:{suffix}"
        suffix += 1
    merged_by_id[key] = level


def _dedupe_by_name(levels: Iterable[PlatLevel]) -> dict[str, PlatLevel]:
    """按关卡名收敛：同名冲突时绝不让无有效 ID 的行覆盖已有有效 ID 的行。"""
    merged: dict[str, PlatLevel] = {}
    for level in levels:
        existing = merged.get(level.name)
        if existing is not None:
            logger.warning(
                f"[PLATBATCH] duplicate level name: {level.name!r}, ID={level.id}"
            )
            if _id_number(existing.id) is not None and _id_number(level.id) is None:
                continue
        merged[level.name] = level
    return merged


def extract_base_name(name: str) -> tuple[str, str | None]:
    """
    提取基础名称和附属词条
    例如：
    - "Null (Deathless)" -> ("Null", "Deathless")
    - "Moongrinder (Coin)" -> ("Moongrinder", "Coin")
    - "Normal Level" -> ("Normal Level", None)
    返回：(base_name, suffix)
    """
    if "(" in name and ")" in name:
        parts = name.rsplit("(", 1)
        if len(parts) == 2:
            base = parts[0].strip()
            suffix = parts[1].rstrip(")").strip()
            if base and suffix:
                return base, suffix
    return name, None


def merge_plat_data() -> dict[str, PlatLevel]:
    """合并来自 TPL、Pemon List、platdiff 的数据。

    platdiff 是最终关卡全集；TPL / Pemon List 通过 level ID 为其补充榜单排名。
    platdiff 中没有 id 的派生词条（如 "Null (Deathless)"）也会保留，后续由
    process_derived_levels() 从主词条继承 ID。
    """
    logger.info("[PLATBATCH] loading tpl, pemonlist and platdiff...")
    tpl_raw = _load_json_source("tpl.json", {})
    pemonlist_raw = _load_json_source("pemonlist.json", {})
    platdiff_payload = _load_json_source("platdiff.json", {})
    platdiff_raw = (
        platdiff_payload.get("entries", [])
        if isinstance(platdiff_payload, dict)
        else []
    )

    tpl_by_id = _index_by_id(tpl_raw, "TPL")
    pemon_by_id = _index_by_id(pemonlist_raw, "Pemon")

    merged_by_id: dict[str, PlatLevel] = {}
    tpl_matched = 0
    pemon_matched = 0
    no_id_count = 0

    for item in platdiff_raw:
        if not isinstance(item, dict):
            continue
        built = _build_plat_level(item, tpl_by_id, pemon_by_id)
        if built is None:
            continue
        level, matched_tpl, matched_pemon = built
        tpl_matched += int(matched_tpl)
        pemon_matched += int(matched_pemon)

        if level.id is not None:
            merged_by_id[level.id] = level
        else:
            no_id_count += 1
            _store_no_id_level(merged_by_id, level)

    logger.info(f"[PLATBATCH] platdiff levels: {len(merged_by_id)}")
    logger.info(
        f"[PLATBATCH] TPL matched: {tpl_matched}, "
        f"Pemon matched: {pemon_matched}, "
        f"no-id entries: {no_id_count}"
    )

    return _dedupe_by_name(merged_by_id.values())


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
    for name in list(merged.keys()):
        base_name, suffix = extract_base_name(name)
        if not (suffix and base_name in merged):
            continue

        base_level = merged[base_name]
        derived_level = merged[name]
        derived_level.derived_from = base_name
        if base_level.id:
            derived_level.id = base_level.id
        if name not in base_level.derived_levels:
            base_level.derived_levels.append(name)

    return merged


def clean_level_data(level: PlatLevel) -> None:
    """
    清理数据中的无效值：
    1. TPL 和 Pemonlist 中的 "-" 转为 None
    2. 从 Tags 中移除占位符 "---"，但保持为列表（即使为空）
    3. 确认关卡内容是否在 ID_FIX 中，若在其中则替换
    """
    if level.tpl == "-":
        level.tpl = None
    if level.pemonlist == "-":
        level.pemonlist = None
    if level.tags:
        level.tags = [tag for tag in level.tags if tag != "---"]
    if level.id in ID_FIX:
        level.id = ID_FIX[level.id]


def _filter_publishable(merged: dict[str, PlatLevel]) -> dict[str, PlatLevel]:
    """只保留带可用 ID（非 0 整数）的条目，丢弃占位符与未解析指针。"""
    publishable: dict[str, PlatLevel] = {}
    for name, level in merged.items():
        if _id_number(level.id) is None:
            logger.warning(f"[PLATBATCH] drop {name}: unusable id {level.id!r}")
            continue
        publishable[name] = level
    return publishable


def batch_process() -> dict[str, PlatLevel]:
    """主函数：合并数据、关联附属词条、清理并写出 staged/plat_combined.json。

    The runner schedules this job only when all three upstreams wrote fresh
    staging files. A partial input set must never be merged or published.
    """
    merged = merge_plat_data()
    logger.info(f"[PLATBATCH] merged: {len(merged)} levels")

    merged = process_derived_levels(merged)
    resolved = resolve_see_id_references(merged)

    derived_count = sum(1 for level in merged.values() if level.derived_from)
    base_count = sum(1 for level in merged.values() if level.derived_levels)
    logger.info(f"[PLATBATCH] linked {derived_count} levels to {base_count} base levels")
    logger.info(f"[PLATBATCH] resolved {resolved} See-pointer ids")

    for level in merged.values():
        clean_level_data(level)

    merged = _filter_publishable(merged)

    output_data = {
        "timestamp": time.time(),
        "levels": [
            level.to_dict()
            for level in sorted(merged.values(), key=lambda x: x.name)
        ],
    }
    output_path = staged("plat_combined.json")
    write_json_atomic(output_path, output_data, indent=4)
    logger.info(f"[PLATBATCH] saved to {output_path}")

    return merged


if __name__ == "__main__":
    batch_process()
