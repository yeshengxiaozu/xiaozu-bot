"""gdlevelsearch：Geometry Dash 关卡检索插件。

目录结构：
- api/       数据源客户端（GD 服务器、GDDL、AREDL、NLW、Plat chart）
- render/    出图与本地图标渲染（draw / icons / iconrender）
- services/  跨命令共享的搜索业务（search_by_name 等）
- commands/  各命令的 matcher + handler（import 本包即完成注册）
- updater/   定时数据更新
- paths.py / constants.py  公用路径与常量
"""

import asyncio

from nonebot import get_driver, logger, require

from xiaozu_bot.utils.http_client import close_async_clients, close_sync_client

from .api import (
    aredlapi,
    demon_totals,
    gddl_store,
    listsapi,
    nlwapi,
    platapi,
    rated_plat,
    ratedplusapi,
    recent_demons,
    unratedlevels,
)
from .render import draw

# Scheduled updates are an enhancement: a missing APScheduler must not take the
# 19 matchers of this plugin down with it. load_plugin() only logs a failed
# import, so a hard require() here looks like "the bot is up but ignores you".
try:
    require("nonebot_plugin_apscheduler")
except Exception:
    logger.error(
        "[gdlevelsearch] nonebot_plugin_apscheduler 不可用，自动更新已禁用"
        "（手动命令与数据读取不受影响）"
    )


@get_driver().on_shutdown
async def _close_http_clients() -> None:
    """Release shared HTTP connection pools when NoneBot stops."""
    close_sync_client()
    await close_async_clients()


def reload_all(offline: bool = False) -> None:
    """把磁盘上的缓存重新读进内存。

    各个 api 模块都是在 import 的时候把数据读进模块级 list/dict 的，
    不主动调用这个的话，updater 半夜抓完的新数据要等到下次重启才生效。

    ``offline=True`` 用于「重载」这类管理命令：只读本地文件，不触发任何
    网络请求（aredl 的缓存过期时会自己去抓，所以单独传参）。
    """
    logger.info("[gdlevelsearch] 开始重载本地缓存")
    for name, module in (
        ("gddl", gddl_store),
        ("demon_totals", demon_totals),
        ("nlw", nlwapi),
        ("plat", platapi),
        ("aredl", aredlapi),
        ("lists", listsapi),
        ("rated_plat", rated_plat),
        ("recent_demons", recent_demons),
        ("ratedplus", ratedplusapi),
        ("unrated", unratedlevels),
        ("nong", draw),
    ):
        try:
            if name == "aredl":
                module.reload(allow_network=not offline)
            else:
                module.reload()
        except Exception:
            # 单个源挂了不影响别的，内存里保留旧数据总比清空好
            logger.exception(f"[gdlevelsearch] {name} 重载失败，保留原有数据")
    logger.info("[gdlevelsearch] 缓存重载完毕")


@get_driver().on_startup
async def _refresh_aredl_on_startup() -> None:
    """启动之后在后台把 AREDL 刷一遍。"""
    try:
        await asyncio.to_thread(aredlapi.reload)
    except Exception:
        logger.exception("[gdlevelsearch] 启动后刷新 AREDL 失败，继续用缓存")


# 关键：只 import updater，让 scheduler 注册生效。
# 必须放在 reload_all 定义之后 —— updater 的定时任务要回头调它。
from . import updater  # noqa: E402, F401, RUF100

# Import command modules for their NoneBot matcher registration side effects.
# Keep these here instead of commands/__init__.py so standalone scripts can import commands.fullsearch via _bootstrap.
from .commands import aredlrank as _cmd_aredlrank  # noqa: F401
from .commands import dailydemon as _cmd_dailydemon  # noqa: F401
from .commands import fullsearch as _cmd_fullsearch  # noqa: F401
from .commands import gdicon as _cmd_gdicon  # noqa: F401
from .commands import gdsong as _cmd_gdsong  # noqa: F401
from .commands import gduser as _cmd_gduser  # noqa: F401
from .commands import help as _cmd_help  # noqa: F401
from .commands import manage as _cmd_manage  # noqa: F401
from .commands import plat_random as _cmd_plat_random  # noqa: F401
from .commands import random as _cmd_random  # noqa: F401
from .commands import ratings as _cmd_ratings  # noqa: F401
from .commands import search as _cmd_search  # noqa: F401
