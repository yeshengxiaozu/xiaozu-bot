"""Private account sessions and read-only search integration."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

from nonebot import logger, on_command, on_message
from nonebot.internal.adapter import Bot, Event
from nonebot.plugin import PluginMetadata
from pydantic import BaseModel

from xiaozu_bot.utils.adapter_compat import (
    QQC2CMessageCreateEvent,
    is_group_event,
    send_image,
)
from xiaozu_bot.utils.qq_ingress import (
    FILE_MARKER,
    SanitizingQQAdapter,
    discard_uploads,
    expect_upload,
    register_sensitive_upload_rule,
    take_upload,
)

from . import network
from .state import store


class Config(BaseModel):
    pass


__plugin_meta__ = PluginMetadata(
    name="GD 个人档案",
    description="私聊管理个人存档",
    usage="*gdimport / *gdaccinfo / *gdlogout / *gdb50",
    config=Config,
)

gdimport = on_command("gdimport", force_whitespace=True, block=True)
gdaccinfo = on_command("gdaccinfo", force_whitespace=True, block=True)
gdlogout = on_command("gdlogout", force_whitespace=True, block=True)
gdb50 = on_command("gdb50", force_whitespace=True, block=True)

register_sensitive_upload_rule(
    exact_filenames=("CCGameManager.dat",),
    redact_suffixes=(".dat",),
    redact_element_terms=("ccgamemanager.dat",),
)

PRIVATE_ONLY = "这条指令只能私聊使用，记得别把存档发到群里哦。"

NOTICE = (
    "QQ 平台及客户端可能保留私聊和文件，原存档可能含登录凭据。Bot 仅保存账号标识、导入时间、六项统计、关卡来源、通关、普通及练习进度、尝试次数和进度增量。"
    "本人群聊搜关会显示个人状态，随机推关 -u 可排除已通关。存档不证明账号归属。用 *gdlogout 删除。"
)


def prepare_command(bot, event):
    if is_group_event(event):
        return PRIVATE_ONLY
    if not isinstance(event, QQC2CMessageCreateEvent) or not isinstance(
        bot.adapter, SanitizingQQAdapter
    ):
        return "此版本仅支持 QQ 官方机器人好友私聊。请勿发送存档。"
    previous = sessions.get(session_key(bot, event))
    if previous and previous.stage == "writing":
        return "正在保存，请稍后再试。"
    close(previous)
    return None


@gdimport.handle()
async def handle_gdimport(bot: Bot, event: Event):
    if error := prepare_command(bot, event):
        await gdimport.finish(error)
        return
    begin(session_key(bot, event), "consent")
    await gdimport.finish(
        NOTICE + "原文件不落盘，不提取登录凭据。回复「同意」开始，或「取消」。"
    )


@gdaccinfo.handle()
async def handle_gdaccinfo(bot: Bot, event: Event):
    if error := prepare_command(bot, event):
        await gdaccinfo.finish(error)
        return
    profile = await asyncio.to_thread(store.profiles.lookup, owner(bot, event))
    if not profile:
        await gdaccinfo.finish("暂无档案，请先 *gdimport。")
        return
    stats = profile["stats"]
    when = (
        datetime.fromtimestamp(profile["snapshot"]["imported_at"], timezone.utc)
        .astimezone()
        .strftime("%Y-%m-%d %H:%M")
    )
    result = await asyncio.to_thread(network.compare, profile)
    await gdaccinfo.finish(
        f"{profile['account']['username'] or '未命名'} · {when}\n"
        f"Stars {stats['stars']} / Moons {stats['moons']} / Demon {stats['demons']}\n和线上数据比对：{result}"
    )


@gdlogout.handle()
async def handle_gdlogout(bot: Bot, event: Event):
    if error := prepare_command(bot, event):
        await gdlogout.finish(error)
        return
    begin(session_key(bot, event), "delete")
    await gdlogout.finish("回复「确认删除」删除个人进度档案，或回复「取消」。")


def owner(bot, event):
    return f"{bot.adapter.get_name()}:{bot.self_id}:{event.get_user_id()}"


def status(bot, event, level_id):
    return store.status(owner(bot, event), level_id)


def exclusions(bot, event):
    return store.exclusions(owner(bot, event))


@gdb50.handle()
async def handle_gdb50(bot: Bot, event: Event):
    from . import b50

    data = await asyncio.to_thread(b50.profile, owner(bot, event))
    if isinstance(data, str):
        await gdb50.finish(data)
        return
    if data is None:
        await gdb50.finish("当前档案不可用。请私聊 *gdimport 导入。")
        return
    result = await b50.generate(*data)
    if isinstance(result, str):
        await gdb50.finish(result)
        return
    await send_image(bot, event, result)


@dataclass(eq=False, repr=False)
class Session:
    key: tuple
    stage: str
    started: float
    timer: asyncio.TimerHandle | None = None
    profile: dict | None = None


sessions: dict[tuple[str, str], Session] = {}


def close(session):
    if session and sessions.get(session.key) is session:
        sessions.pop(session.key)
        if session.timer:
            session.timer.cancel()
        session.profile = None
        discard_uploads(session.key, session)


def begin(key, stage):
    session = Session(key, stage, datetime.now().timestamp())
    sessions[key] = session
    advance(session, stage)
    return session


def advance(session, stage):
    if session.timer:
        session.timer.cancel()
    session.stage = stage
    session.timer = asyncio.get_running_loop().call_later(180, close, session)


def current(s):
    return sessions.get(s.key) is s


def session_key(bot, event):
    return (str(bot.self_id), event.get_user_id())


async def is_account_reply(bot: Bot, event: Event):
    if not isinstance(event, QQC2CMessageCreateEvent):
        return False
    text = event.get_plaintext().strip()
    if text == FILE_MARKER:
        return True
    return session_key(bot, event) in sessions and text in (
        "同意",
        "确认删除",
        "确认替换",
        "取消",
        "结束",
    )


account_reply = on_message(rule=is_account_reply, priority=1, block=True)


async def commit(s, key, confirmed=False):
    s.stage = "writing"
    if s.timer:
        s.timer.cancel()
    if not await asyncio.to_thread(store.replace, key, s.profile, confirmed=confirmed):
        if current(s):
            advance(s, "replace")
            return (
                "账号变化或存档可能回退。回复「确认替换」覆盖旧档案，或回复「取消」。"
            )
        return None
    if not current(s):
        return None
    close(s)
    return "个人档案已更新。"


async def process_reply(s, key, event, text):
    if s.stage == "writing":
        return "正在保存，请稍后再试。"
    if text in ("取消", "结束"):
        close(s)
        return "已取消。"
    if s.stage == "delete":
        if text != "确认删除":
            return "请按提示确认或回复「取消」。"
        s.stage = "writing"
        if s.timer:
            s.timer.cancel()
        await asyncio.to_thread(store.delete, key)
        close(s)
        return "个人档案已删除。"
    if s.stage == "consent" and text == "同意":
        advance(s, "file")
        s.started = datetime.now().timestamp()
        expect_upload(s.key, s)
        return r"Windows 按 Win+R，输入 %LOCALAPPDATA%\GeometryDash，180 秒内私聊发送 CCGameManager.dat。"
    if s.stage == "file" and text == FILE_MARKER:
        url = take_upload(s.key, event.id, s)
        if not url or datetime.fromisoformat(
            event.timestamp.replace("Z", "+00:00")
        ).timestamp() < int(s.started):
            logger.warning(
                "[gdaccount] import rejected reason="
                + ("missing_upload" if not url else "stale_upload")
            )
            return "未收到有效输入，请重新发送或取消。"
        discard_uploads(s.key, s)
        advance(s, "downloading")
        profile = await asyncio.to_thread(network.download, url)
        if current(s):
            s.profile = profile
            return await commit(s, key)
        return None
    if s.stage == "replace" and text == "确认替换":
        return await commit(s, key, True)
    return "请按上一步提示操作或回复「取消」。"


_SAFE_REASONS = frozenset(
    {
        "Invalid XML size or encoding",
        "Invalid dictionary",
        "Invalid key",
        "Excessive XML nesting",
        "Invalid plist",
        "Invalid root dictionary",
        "Invalid table key",
        "Invalid table",
        "Invalid size",
        "Invalid username",
        "Missing save data",
        "Invalid response",
        "Response deadline exceeded",
        "Response exceeds limit",
        "Unknown attachment origin",
    }
)


def _log_import_failure(session, exc):
    """Log only structural metadata; never save content, URLs, or identifiers."""
    fields = [f"stage={session.stage}"]
    phase = getattr(exc, "_gdaccount_phase", None)
    if isinstance(phase, str):
        fields.append(f"phase={phase}")
    fields.append(f"error={type(exc).__name__}")
    reason = str(exc)
    if type(exc) in (ValueError, TimeoutError) and reason in _SAFE_REASONS:
        fields.append(f"reason={reason}")
    size = getattr(exc, "_gdaccount_encoded_bytes", None)
    if isinstance(size, int) and size >= 0:
        fields.append(f"encoded_bytes={size}")
    for name, attr in (
        ("parse_line", "_gdaccount_parse_line"),
        ("parse_col", "_gdaccount_parse_col"),
    ):
        position = getattr(exc, attr, None)
        if isinstance(position, int) and position >= 0:
            fields.append(f"{name}={position}")
    levels = session.profile.get("levels") if session.profile else None
    if isinstance(levels, dict):
        fields.append(f"levels={len(levels)}")
    logger.warning("[gdaccount] import failed " + " ".join(fields))


@account_reply.handle()
async def handle_account_reply(bot: Bot, event: Event):
    session = sessions.get(session_key(bot, event))
    if not session:
        await account_reply.finish("请先私聊 *gdimport 并同意导入。")
        return
    try:
        reply = await process_reply(
            session, owner(bot, event), event, event.get_plaintext().strip()
        )
    except Exception as exc:
        if not current(session):
            return
        _log_import_failure(session, exc)
        close(session)
        reply = "操作失败，请检查文件、网络或存储状态，使用 *gdaccinfo 核对档案。"
    if reply:
        await account_reply.finish(reply)
