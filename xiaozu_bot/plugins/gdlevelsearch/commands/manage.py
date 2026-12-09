"""*gdsearch_manage / *gdsearch_status：手动管理更新器没自动匹配上的关卡。

未匹配清单（metadata_unmatched.json）由 updater/jobs/metadata.py 在自动匹配
「确定失败」（查无此关 / 多条候选）时写入；这里负责展示清单、手动补 id
（写回 metadata.json 缓存，下次 getmetadata 运行时自动应用到榜单）。

补 id 之后要重跑 getmetadata 并发布，这一步可能撞上定时更新（它整轮持锁，
通常好几分钟）。所以它被丢进后台任务，handler 立刻回一条「正在重建」；
结果（成功/失败）由后台任务自己补发。

两个命令都是管理员专用，公开的 *gdsearchhelp 里不列用法，只留
「*gdsearch_manage help 查看管理命令帮助」一个入口。
"""

import asyncio
import json
import time
from contextlib import suppress
from pathlib import Path

from nonebot import logger, on_command, on_message
from nonebot.adapters import Bot
from nonebot.internal.adapter import Event, Message
from nonebot.params import CommandArg
from nonebot.permission import SUPERUSER
from nonebot.rule import Rule

from xiaozu_bot.utils.gd_args import NEXT_WORDS, PREV_WORDS, STOP_WORDS
from xiaozu_bot.utils.json_storage import write_json_atomic

from .. import paths, reload_all

try:
    from ..updater import runner
    from ..updater.jobs import getmetadata
    from ..updater.paths import publish
except ImportError:
    from updater import runner
    from updater.jobs import getmetadata
    from updater.paths import publish

# 两个运行时文件都在 data/ 下（gitignore 已覆盖 *.json），不参与 staging/发布
UNMATCHED_PATH: Path = paths.DATA_DIR / "metadata_unmatched.json"
METADATA_CACHE_PATH: Path = paths.DATA_DIR / "metadata.json"

PAGE_SIZE = 10
# 会话 10 分钟没动静就失效（惰性检查，不开 asyncio 任务）
SESSION_SECONDS = 10 * 60

HELP_WORDS = {"help", "-h", "帮助"}
RELOAD_WORDS = {"reload", "重载"}

REASON_LABELS = {
    "not-found": "查无此关",
    "ambiguous": "多条候选",
}

USAGE = """*gdsearch_manage —— 手动给自动匹配失败的关卡补 id（管理员）
  不写参数：显示待匹配清单（每页 10 条，带序号）
  输入「序号 关卡id」：把 id 写进 metadata 缓存并从未匹配清单移除
  （榜单在后台重建，完成后会再发一条结果）
  n/下一页、p/上一页：翻页；结束/取消：退出会话
  reload / 重载：只重读磁盘上的本地缓存，不抓网络（读坏了就保留旧数据）
*gdsearch_status —— 查看待匹配数量、metadata 缓存、数据源状态
                    与上一次更新的失败 job 列表（管理员）"""

# session_id -> {"page": int, "expires_at": float}
manage_sessions: dict[str, dict] = {}

# 手动补 id 后的重建任务。必须自己留引用：asyncio 只持弱引用，一个正排
# 在更新器锁上的任务随时可能被 GC 掉（等待时间以分钟计）。
rebuild_tasks: set[asyncio.Task] = set()

# 还有重建任务在排队/运行中的会话。它们不能按 SESSION_SECONDS 过期：定时
# 更新持锁的时间可能比这还长，管理员会在等结果的过程中被静默踢出会话。
_pending_sessions: dict[str, int] = {}


# ---------------------------------------------------------------------------
# 文件读写
# ---------------------------------------------------------------------------
def _load_json(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        logger.warning(f"[gdsearch_manage] 读不了 {path}，当空处理")
        return []


def _save_json(path: Path, entries: list[dict]) -> None:
    # metadata.json 是跨次运行累积的匹配缓存（几百 KB）。直接 write_text 会在
    # 进程被杀 / 磁盘满时留下半截文件，而 load 那边读到坏文件是「当空处理」——
    # 等于把全部历史匹配结果悄悄丢掉。走原子写。
    write_json_atomic(path, entries, indent=4)


def load_unmatched() -> list[dict]:
    return _load_json(UNMATCHED_PATH)


def save_unmatched(entries: list[dict]) -> None:
    _save_json(UNMATCHED_PATH, entries)


def _entry_key(entry: dict) -> tuple[str, str]:
    return (entry.get("name", ""), entry.get("creator", ""))


# ---------------------------------------------------------------------------
# 会话状态（惰性过期，无 asyncio 任务）
# ---------------------------------------------------------------------------
def _session_active(session_id: str) -> bool:
    entry = manage_sessions.get(session_id)
    if entry is None:
        return False
    if session_id in _pending_sessions:
        # Waiting on the updater lock must not silently expire the session:
        # the admin is about to get a result message and may keep going.
        return True
    if time.time() > entry["expires_at"]:
        manage_sessions.pop(session_id, None)
        return False
    return True


def has_manage_session(event: Event) -> bool:
    return _session_active(event.get_session_id())


def _touch_session(session_id: str, page: int) -> None:
    manage_sessions[session_id] = {
        "page": page,
        "expires_at": time.time() + SESSION_SECONDS,
    }


def _drop_session(session_id: str) -> None:
    manage_sessions.pop(session_id, None)


# ---------------------------------------------------------------------------
# 渲染与处理
# ---------------------------------------------------------------------------
def _format_entry(index: int, entry: dict) -> str:
    reason = REASON_LABELS.get(entry.get("reason", ""), entry.get("reason", ""))
    label = f" [{reason}]" if reason else ""
    # Source sheet, so the admin knows which table to open for the right name.
    # Entries written before the field existed show nothing.
    source = str(entry.get("source") or "").strip()
    origin = f"（{source}）" if source else ""
    return f"{index}. {entry['name']} by {entry['creator']}{label}{origin}"


def _render_page(entries: list[dict], page: int, session_id: str) -> str:
    total_pages = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    _touch_session(session_id, page)
    start = (page - 1) * PAGE_SIZE
    lines = [f"待手动匹配关卡（共 {len(entries)} 条，第 {page}/{total_pages} 页）："]
    lines += [
        _format_entry(i, e)
        for i, e in enumerate(entries[start : start + PAGE_SIZE], start=start + 1)
    ]
    lines.append("发「序号 关卡id」匹配；翻页发 n/下一页、p/上一页；退出发 结束/取消")
    return "\n".join(lines)


def _apply_manual_id(entry: dict, level_id: int) -> None:
    """把手动 id 写进 metadata.json 缓存（同 key 旧条目替换）。"""
    key = _entry_key(entry)
    cache = _load_json(METADATA_CACHE_PATH)
    cache = [e for e in cache if _entry_key(e) != key]
    cache.append({"name": entry["name"], "creator": entry["creator"], "id": level_id})
    _save_json(METADATA_CACHE_PATH, cache)


def _processed_files(result: object) -> set[str]:
    """本轮 getmetadata 真正改写过的文件名。

    拿不到就返回空集：宁可这一次不发布（下一轮定时更新会带走），
    也不能把共享 staging 里别的任务留下、还没被判定的文件推上线。
    """
    if isinstance(result, dict):
        processed = result.get("processed")
        if isinstance(processed, list):
            return {str(name) for name in processed}
    logger.warning("[gdsearch_manage] getmetadata 没给出 processed 列表，跳过发布")
    return set()


def _start_rebuild(
    bot: Bot, event: Event, entry: dict, level_id: int, page: int
) -> None:
    """把一次手工补 id 的后续工作丢进后台，别让 handler 等更新器的锁。"""
    session_id = event.get_session_id()
    # 提交时先续期并标记 pending：任务可能要在锁上排十几分钟，等待期间
    # 会话不能被过期掉，否则管理员下一条消息直接落进 matcher 的空档。
    _touch_session(session_id, page)
    _pending_sessions[session_id] = _pending_sessions.get(session_id, 0) + 1
    task = asyncio.create_task(
        _rebuild_after_manual_id(bot, event, session_id, entry, level_id, page)
    )
    rebuild_tasks.add(task)
    task.add_done_callback(rebuild_tasks.discard)
    logger.info(
        f"[gdsearch_manage] 已排队重建：{entry.get('name')} -> {level_id}（后台）"
    )


async def _rebuild_after_manual_id(
    bot: Bot,
    event: Event,
    session_id: str,
    entry: dict,
    level_id: int,
    page: int,
) -> None:
    """改清单 + 重跑 getmetadata + 发布 + 重载，然后把结果回给管理员。

    整段都在 runner._lock 里：定时更新正在写同一份 staging 时插进去，会把
    还没被它确认的文件当成自己的输出去发布。锁在整个更新期间持有，所以
    这一步只能放在后台任务里，绝不能在 handler 里等。
    """
    prefix = f"已记录：{entry['name']} by {entry['creator']} -> {level_id}"
    recorded = False
    rebuilt = False
    remaining: list[dict] = []
    try:
        async with runner._lock:
            try:
                _apply_manual_id(entry, level_id)
                remaining = [
                    e for e in load_unmatched() if _entry_key(e) != _entry_key(entry)
                ]
                save_unmatched(remaining)
                recorded = True
                # from_published：只读正式快照。流水线之外的这次调用不该把
                # staging 里上一次失败留下的中间产物当成输入绕道发布。
                result = await asyncio.to_thread(getmetadata.main, from_published=True)
                processed = _processed_files(result)
                # publish() must be told which files this run rewrote: with no
                # allowed set it pushes every file in the shared staging dir.
                await asyncio.to_thread(publish, processed)
                # 手工补 id 的承诺是「立刻生效」：发布完必须重载，否则内存里
                # 还是 import 时读进来的旧榜单。
                await asyncio.to_thread(reload_all, offline=True)
                rebuilt = True
            except Exception:
                logger.exception("[gdsearch_manage] 后台重建榜单失败")
    finally:
        # Decrement refcount even on CancelledError so concurrent rebuilds
        # neither drop the session early nor leak it forever.
        pending_left = _pending_sessions.get(session_id, 0) - 1
        if pending_left > 0:
            _pending_sessions[session_id] = pending_left
        else:
            _pending_sessions.pop(session_id, None)
    if recorded and not remaining:
        _drop_session(session_id)
    elif session_id in manage_sessions:
        # 等待期间 expires_at 已经跑掉了，这里补一次：结果消息发出去之后
        # 管理员还得能接着操作。显式退出（不在 manage_sessions 里）不复活。
        _touch_session(session_id, manage_sessions[session_id].get("page", page))

    if not recorded:
        reply = "补 id 失败，详情见日志（清单没有改动）"
    else:
        reply = prefix + (
            f"（剩余 {len(remaining)} 条）"
            if remaining
            else "（没有剩余待匹配关卡了）"
        )
        if not rebuilt:
            reply += "，但重建榜单失败，详情见日志"

    # 事件可能已经失效（消息撤回、bot 重连）；回执发不出去不该把任务炸掉。
    with suppress(Exception):
        await bot.send(event, reply)


async def _process_input(event: Event, text: str, bot: Bot) -> str | None:
    """处理一次管理输入；返回要发的文本，None 表示看不懂（调用方决定怎么回）。"""
    session_id = event.get_session_id()

    lowered = text.lower()
    if lowered in STOP_WORDS:
        _drop_session(session_id)
        return "已退出管理会话"

    if lowered in HELP_WORDS:
        return USAGE

    # 必须放在 load_unmatched() 之前：待匹配清单为空时那边会提前 return，
    # 于是「清单是空的」这种最常见的时刻反而重载不了。
    if lowered in RELOAD_WORDS:
        try:
            await asyncio.to_thread(reload_all, offline=True)
        except Exception:
            logger.exception("[gdsearch_manage] 重载本地缓存失败")
            return "重载失败，详情见日志（内存里仍是旧数据）"
        return "已重载本地缓存（没有抓取网络数据）"

    entries = load_unmatched()
    if not entries:
        _drop_session(session_id)
        return "没有待手动匹配的关卡"

    parts = text.split()
    # ascii + length guard: int() accepts full-width digits and raises on
    # characters that isdigit() allows (superscripts), and Python 3.11+ refuses
    # integers longer than 4300 digits. A stray input must not crash the handler.
    if (
        len(parts) == 2
        and parts[0].isascii()
        and parts[0].isdigit()
        and parts[1].isascii()
        and parts[1].isdigit()
        and len(parts[0]) <= 6
        and len(parts[1]) <= 12
    ):
        index = int(parts[0])
        level_id = int(parts[1])
        if level_id < 0:
            return "关卡 id 应该是非负整数"
        page = manage_sessions.get(session_id, {}).get("page", 1)
        start = (page - 1) * PAGE_SIZE
        # 清单显示的是全局序号（第 2 页从 11 起），这里就按全局序号解析：
        # 以前要求 1..PAGE_SIZE 再叠一次页偏移，管理员照抄屏幕上的 11 会被
        # 判成越界，输入页面上根本没有的 1 才对应第 11 条。
        last_on_page = min(start + PAGE_SIZE, len(entries))
        if index < start + 1 or index > last_on_page:
            return "序号超出范围"
        entry = entries[index - 1]

        # 不能在请求路径上等 runner._lock：定时更新整轮持锁（十几分钟），
        # 等下去 handler 一直不返回，管理员这边看着像 bot 死了。丢后台，
        # 立刻回一句；成功/失败的结果由任务自己补发。
        _start_rebuild(bot, event, entry, level_id, page)
        return "已记录，正在后台重建榜单……（完成后会再发一条结果）"

    if lowered in NEXT_WORDS or lowered in PREV_WORDS:
        page = manage_sessions.get(session_id, {}).get("page", 1)
        page = page + 1 if lowered in NEXT_WORDS else page - 1
        return _render_page(entries, page, session_id)

    if text == "":
        return _render_page(entries, 1, session_id)

    return None


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------
gdsearchmanage = on_command("gdsearch_manage", permission=SUPERUSER, priority=1, block=True)
# priority 1 (not 100): lower numbers run first, and a session selector that
# runs after every on_command can be swallowed by any block=True matcher.
gdsearchmanage_select = on_message(
    Rule(has_manage_session), permission=SUPERUSER, priority=1, block=False
)


@gdsearchmanage.handle()
async def handle_gdsearchmanage(
    bot: Bot, event: Event, arg: Message = CommandArg()
) -> None:
    text = arg.extract_plain_text().strip()
    msg = await _process_input(event, text, bot)
    if msg is None:
        msg = USAGE
    await gdsearchmanage.finish(msg)


@gdsearchmanage_select.handle()
async def handle_gdsearchmanage_select(bot: Bot, event: Event) -> None:
    """会话期间的后续输入：序号 id / 翻页词直接处理，其他消息不吞。"""
    text = event.get_message().extract_plain_text().strip()
    msg = await _process_input(event, text, bot)
    await gdsearchmanage_select.finish(msg)


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------
def _file_count(path: Path) -> int:
    # 只想要条数，但文件是几 MB 的整份 JSON，解析是纯 CPU。调用方负责
    # 丢线程池；这里只能避免把整个列表 materialize 出来（不过 json.loads
    # 本身还是要把全文解析一遍，大头在那儿）。
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return len(data.get("levels", []))
    except Exception:
        return 0


def _file_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _fmt_time(ts: float | None) -> str:
    if ts is None:
        return "无"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


gdsearchstatus = on_command("gdsearch_status", permission=SUPERUSER, priority=1, block=True)


def _format_last_run(last: dict | None) -> list[str]:
    """Render the failed/skipped jobs recorded by the last updater run."""
    if not last:
        return ["上一次更新：无记录", "失败 job：无"]

    ts = last.get("finished_at")
    stamp = ts if isinstance(ts, (int, float)) else None
    success = last.get("success") or []
    failed = last.get("failed") or []
    skipped = last.get("skipped") or []
    published = last.get("published") or []
    lines = [
        f"上一次更新：{_fmt_time(stamp)}（成功 {len(success)}、失败 {len(failed)}、"
        f"跳过 {len(skipped)}、发布 {len(published)} 个文件）"
    ]

    if not failed:
        lines.append("失败 job：无")
    for entry in failed:
        if not isinstance(entry, dict):
            lines.append(f"失败 job：{entry}")
            continue
        error = str(entry.get("error", ""))
        lines.append(
            f"失败 job：{entry.get('job')} [{entry.get('type', '')}] {error[:60]}"
        )
    lines.extend(
        f"跳过 job：{entry.get('job')}（{entry.get('reason', '')}："
        f"{', '.join(entry.get('missing') or [])}）"
        for entry in skipped
        if isinstance(entry, dict)
    )
    return lines


def _collect_status() -> str:
    """把状态信息算出来。

    整个函数都要在线程池里跑：它要读 metadata(583KB) + nlw(971KB) +
    ids(821KB) + lw + hds(991KB) + aredl(1.35MB) + arepl，加起来接近 5MB
    的 JSON 解析，直接在事件循环上做会让 bot 停好几秒。
    """
    unmatched = load_unmatched()
    cache = _load_json(METADATA_CACHE_PATH)

    sources = ("nlw_levels.json", "ids_levels.json", "lw_levels.json", "hds_levels.json")
    counts = []
    mtimes: list[float] = []
    for name in sources:
        path = paths.DATA_DIR / name
        counts.append(f"{name.split('_')[0]}: {_file_count(path)}")
        t = _file_mtime(path)
        if t is not None:
            mtimes.append(t)

    aredl_path = paths.DATA_DIR / "aredl_levels.json"
    arepl_path = paths.DATA_DIR / "arepl_levels.json"
    aredl_mtimes = [t for t in (_file_mtime(aredl_path), _file_mtime(arepl_path)) if t is not None]

    lines = [
        f"待手动匹配关卡：{len(unmatched)}",
        f"metadata 缓存：{len(cache)} 条（最近更新 {_fmt_time(_file_mtime(METADATA_CACHE_PATH))}）",
        "榜单关卡数：" + "、".join(counts),
        # 只有存在的文件才进 mtimes，缺一份时这句就是"剩下的里面最早"
        f"榜单最后修改时间（已存在的里面最早）：{_fmt_time(min(mtimes) if mtimes else None)}",
        f"AREDL 关卡数：aredl {_file_count(aredl_path)}、arepl {_file_count(arepl_path)}",
        f"AREDL 最后修改时间（两者最早）：{_fmt_time(min(aredl_mtimes) if aredl_mtimes else None)}",
    ]

    # The updater records every run in data/.updater_last_run.json. Read it here
    # so a partial failure is visible without digging through bot logs.
    from ..updater import runner as updater_runner

    lines.extend(_format_last_run(updater_runner.load_last_run()))
    return "\n".join(lines)


@gdsearchstatus.handle()
async def handle_gdsearchstatus() -> None:
    # 近 5MB 的同步 JSON 解析，丢线程池，别堵事件循环
    report = await asyncio.to_thread(_collect_status)
    await gdsearchstatus.finish(report)
