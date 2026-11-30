import json
import threading
import time
from typing import Any

from nonebot import logger

from ..paths import DATA_DIR as WORK_FOLDER


class Level:
    source: str = "IDK"
    name: str
    creator: str | None = None
    length: str | None = None
    checkpoints: str | None = None
    id: str | None = None
    description: str | None = None
    video: str | None = None
    tier: str | None = None  # for elimate the red lines
    skillset: str | None = None  # for elimate the red lines

    def __init__(self, jsondict: dict[str, Any]) -> None:
        self.name = jsondict["name"]
        self.creator = jsondict["creator"]
        self.length = jsondict.get("length")
        self.checkpoints = jsondict.get("checkpoints")
        self.id = jsondict.get("id")
        self.description = jsondict.get("description")
        self.video = jsondict["video"]

class NLWlevel(Level):
    tier: str | None = None
    skillset: str | None = None
    enjoyment: float | None = None

    def __init__(self, jsondict: dict[str, Any]) -> None:
        super().__init__(jsondict)
        self.source = "NLW"
        self.tier = jsondict["tier"]
        self.skillset = jsondict["skillset"]
        self.enjoyment = jsondict["enjoyment"]


class IDSlevel(Level):
    tier: str | None = None
    skillset: str | None = None

    def __init__(self, jsondict: dict[str, Any]) -> None:
        super().__init__(jsondict)
        self.source = "IDS"
        self.tier = jsondict["tier"]
        self.skillset = jsondict["skillset"]


class HDSlevel(Level):
    tier: str | None = None
    skillset: str | None = None

    def __init__(self, jsondict: dict[str, Any]) -> None:
        super().__init__(jsondict)
        self.source = "HDS"
        self.tier = jsondict["tier"]
        self.skillset = jsondict["skillset"]


class LWlevel(Level):
    tier: str | None = None
    skillset: str | None = None

    def __init__(self, jsondict: dict[str, Any]) -> None:
        super().__init__(jsondict)
        self.source = "LW"
        self.tier = jsondict["tier"]
        self.skillset = jsondict["skillset"]
        self.enjoyment = jsondict["enjoyment"]


def _usable_id(value: object) -> bool:
    """Real GD level ids are positive; 0/None/empty mean "no id for this row".

    A row without a usable id is a tombstone or a placeholder and must never
    turn up in a name or id lookup.
    """
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return False


nlwlevels = []
idslevels = []
lwlevels = []
hdslevels = []

# 为了方便以及优化查询，直接创建一个可以通过id查询的字典
nlwlevel_dict = {}
idslevel_dict = {}
lwlevel_dict = {}
hdslevel_dict = {}

# Exact-name index for getlevelbyname: name.strip().lower() -> levels in
# concatenation order (nlw, ids, lw, hds). Duplicate names across the four
# tables are real, so every value is a list that keeps that walk's order.
namelevel_dict: dict[str, list[Level]] = {}

# 读侧在搜索/出图线程上跑，写侧是 updater 的 reload()。重建必须是
# 「先在外面把新表建好，再在锁里一次性换掉」，否则读者会看到空表或半张表。
_lock = threading.RLock()


# 数据目录。以前写的是相对当前工作目录的 "xiaozu_bot/plugins/..."，
# 换个目录启动就读不到；改成相对本文件。

# 四个数据源长得一模一样，列出来循环处理就行
_SOURCES = (
    ("nlw_levels.json", "NLW", NLWlevel, nlwlevels),
    ("ids_levels.json", "IDS", IDSlevel, idslevels),
    ("lw_levels.json", "LW", LWlevel, lwlevels),
    ("hds_levels.json", "HDS", HDSlevel, hdslevels),
)

STALE_AFTER = 7 * 24 * 3600


# 抓取逻辑现在统一由 updater/jobs/{nlw,ids,lw,hds}.py 负责，这里只负责读缓存。
def _load_sources() -> dict[str, list[Level]]:
    """从各路 json 里读数据，返回全新的表，不改动正在用的模块级 list。

    每个源单独判断存在、单独 try —— 以前是只判断 nlw 一个文件存在就
    无条件打开另外三个，而且四个 json.load 都没有保护：
    任何一个文件损坏或缺失都会让异常冒到插件加载器，
    整个 gdlevelsearch（包括跟这些文件无关的命令）一起下线。
    """
    built: dict[str, list[Level]] = {label: [] for _, label, _, _ in _SOURCES}
    for filename, label, cls, _target in _SOURCES:
        path = WORK_FOLDER / filename
        target = built[label]
        if not path.exists():
            logger.warning(f"[nlwapi] {label} 缓存不存在，跳过: {path}")
            continue
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            logger.exception(f"[nlwapi] {label} 缓存读不了，跳过: {path}")
            continue

        for level_data in data.get("levels", []):
            try:
                target.append(cls(level_data))
            except (KeyError, TypeError):
                logger.exception(f"[nlwapi] {label} 有一条数据格式不对，跳过这条")

        logger.info(f"[nlwapi] {label} 载入 {len(target)} 条（{filename}）")

        timestamp = data.get("timestamp")
        if timestamp and time.time() - timestamp > STALE_AFTER:
            logger.warning(f"{label}本地缓存已经使用超过一周，建议再次fetch获取关卡")
    return built


def _rebuild_dicts() -> None:
    """Rebuild the id tables and the exact-name index.

    The fresh index is built first and swapped in place under _lock
    (re-entrant, so reload() holding it is fine): callers may hold a
    reference to the module-level dicts, and readers must never observe a
    half-filled table.
    """
    fresh_names: dict[str, list[Level]] = {}
    for levels in (nlwlevels, idslevels, lwlevels, hdslevels):
        for level in levels:
            # Same rows the old linear scan skipped. A hand-maintained name
            # cell may not be a str, so index str(level.name) like it did.
            if not level or not getattr(level, "name", None):
                continue
            # Rows whose id is 0 are tombstones ("this level does not exist");
            # rows without an id cannot be rendered at all. Keeping them out of
            # the index is cheaper than filtering on every lookup, and the four
            # id tables below stay untouched (getlevelbyid short-circuits on its
            # own argument).
            if not _usable_id(getattr(level, "id", None)):
                continue
            fresh_names.setdefault(str(level.name).strip().lower(), []).append(level)

    with _lock:
        for dct, levels in (
            (nlwlevel_dict, nlwlevels),
            (idslevel_dict, idslevels),
            (lwlevel_dict, lwlevels),
            (hdslevel_dict, hdslevels),
        ):
            dct.clear()
            for level in levels:
                dct[level.id] = level
        namelevel_dict.clear()
        namelevel_dict.update(fresh_names)


def reload() -> None:
    """重新从本地缓存加载 NLW/IDS/LW/HDS 数据。

    新数据先在局部变量里完整读好，再在锁内原地替换模块级 list ——
    原地替换是因为别的模块可能拿着 `nlwapi.nlwlevels` 的引用；
    锁则保证读者不会在 clear 和填充之间看到空表或半张表。
    """
    built = _load_sources()
    with _lock:
        nlwlevels[:] = built["NLW"]
        idslevels[:] = built["IDS"]
        lwlevels[:] = built["LW"]
        hdslevels[:] = built["HDS"]
        _rebuild_dicts()


reload()


class Nlw:
    """nlwapi的接口类"""
    @staticmethod
    def nlw_query_level(level_id: str | int) -> NLWlevel | None:
        """从NLW表格中查询指定id的关卡"""
        with _lock:
            return nlwlevel_dict.get(level_id)

    @staticmethod
    def ids_query_level(level_id: str | int) -> IDSlevel | None:
        """从IDS表格中查询指定id的关卡"""
        with _lock:
            return idslevel_dict.get(level_id)

    @staticmethod
    def lw_query_level(level_id: str | int) -> LWlevel | None:
        """从LW表格中查询指定id的关卡"""
        with _lock:
            return lwlevel_dict.get(level_id)

    @staticmethod
    def hds_query_level(level_id: str | int) -> HDSlevel | None:
        """从HDS表格中查询指定id的关卡"""
        with _lock:
            return hdslevel_dict.get(level_id)

    @staticmethod
    def getlevelbyname(name: str) -> list[Level]:
        """从所有表格中查询指定名称的关卡"""
        normalized = name.strip().lower()
        with _lock:
            # Copy: the indexed list is shared module state, callers own the
            # result and may mutate it.
            matches = namelevel_dict.get(normalized)
            return list(matches) if matches else []

    @staticmethod
    def getlevelbyid(level_id: str | int) -> Level | None:
        """从所有表格中查询指定id的关卡，总是尝试获取最佳匹配"""
        if not _usable_id(level_id):
            return None
        level = Nlw.nlw_query_level(level_id)
        if level:
            logger.trace(f"find the level as NLW {level.tier} Tier")
            return level
        level = Nlw.lw_query_level(level_id)
        if level:
            logger.trace(f"find the level as LW {level.tier} Tier")
            return level
        leveli = Nlw.ids_query_level(level_id)
        levelh = Nlw.hds_query_level(level_id)
        level = None
        if leveli and levelh:
            if leveli.tier != "Legacy":
                logger.trace(f"find the level as IDS {leveli.tier} Tier")
                level = leveli
            elif levelh.description and levelh.tier != "Legacy":
                logger.trace(f"find the level as HDS {levelh.tier} Tier")
                level = levelh
            else:
                logger.trace(f"find the level as IDS {leveli.tier} Tier")
                level = leveli

        elif leveli:
            logger.trace(f"find the level as IDS {leveli.tier} Tier")
            level = leveli
        elif levelh:
            logger.trace(f"find the level as HDS {levelh.tier} Tier")
            level = levelh
        return level
