"""Private account sessions and read-only search integration."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from xml.parsers.expat import errors as expat_errors

from nonebot import get_driver, logger, on_command, on_message
from nonebot.internal.adapter import Bot, Event, Message
from nonebot.params import CommandArg, CommandWhitespace
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule
from nonebot.typing import T_State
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

from .commands import config_command, pairing, progress_command
from .services import network, remote
from .storage.state import store

_backfill_task: asyncio.Task | None = None


async def _backfill_pins() -> None:
    try:
        count = await asyncio.to_thread(config_command.backfill_hardest_names)
        if count:
            logger.info(f"[gdaccount] 已补全 {count} 条手选 Hardest 关卡名")
    except Exception as exc:
        logger.warning(f"[gdaccount] Hardest 补全失败: {type(exc).__name__}")


@get_driver().on_startup
async def _start_backfill() -> None:
    global _backfill_task
    _backfill_task = asyncio.create_task(_backfill_pins())


class Config(BaseModel):
    pass


__plugin_meta__ = PluginMetadata(
    name="GD 个人档案",
    description="私聊管理个人存档",
    usage="*gdlink（别名 *gdbind、*gdpair） / *gdprofiles / *gduse / *gdunlink / *gdimport / *gdaccinfo / *gdlogout / *gdb50 / *gdprofile / *gdprogress / *gdconfig",
    config=Config,
)

async def _gdprofile_boundary(
    arg: Message = CommandArg(),
    whitespace: str | None = CommandWhitespace(),
) -> bool:
    if not arg or whitespace is not None:
        return True
    # Allow QQ/OneBot @mentions glued directly after *gdprofile while rejecting *gdprofileextra.
    return getattr(arg[0], "type", None) in ("at", "mention_user")


gdpair = on_command(
    "gdlink", aliases={"gdbind", "gdpair"}, force_whitespace=True, block=True
)
gdprofile = on_command(
    "gdprofile", rule=Rule(_gdprofile_boundary), block=True
)
gdprogress = on_command("gdprogress", force_whitespace=True, block=True)
gdconfig = on_command("gdconfig", force_whitespace=True, block=True)
gdprofiles = on_command("gdprofiles", force_whitespace=True, block=True)
gduse = on_command("gduse", force_whitespace=True, block=True)
gdunlink = on_command("gdunlink", force_whitespace=True, block=True)
gdimport = on_command("gdimport", force_whitespace=True, block=True)
gdaccinfo = on_command("gdaccinfo", force_whitespace=True, block=True)
gdlogout = on_command("gdlogout", force_whitespace=True, block=True)
gdb50 = on_command("gdb50", force_whitespace=True, block=True)

register_sensitive_upload_rule(
    exact_filenames=("CCGameManager.dat",),
    redact_suffixes=(".dat",),
    redact_element_terms=("ccgamemanager.dat",),
)

PRIVATE_ONLY = "这条指令仅限私聊使用。"

NOTICE = (
    "QQ 平台及客户端可能保留私聊和文件，原存档可能含登录凭据。Bot 仅保存账号标识、导入时间、六项统计、关卡来源、通关、普通及练习进度、尝试次数、进度增量、星月数和长度。"
    "本人群聊搜关会显示个人状态，随机推关 -u 可排除已通关。存档不证明账号归属。用 *gdlogout 删除本地导入档。"
)


def prepare_command(bot, event):
    if is_group_event(event):
        return PRIVATE_ONLY
    if not isinstance(event, QQC2CMessageCreateEvent) or not isinstance(
        bot.adapter, SanitizingQQAdapter
    ):
        return "此版本仅支持 QQ 官方机器人好友私聊。"
    key = session_key(bot, event)
    previous = sessions.get(key)
    if previous and previous.stage == "writing":
        return "正在保存，请稍后再试。"
    close(previous)
    config_command.close_for(key)
    return None


async def manage(matcher, operation, bot, event, arg):
    if error := prepare_command(bot, event):
        await matcher.finish(error)
        return
    text = arg.extract_plain_text().strip()
    reply = await asyncio.to_thread(remote.run, owner(bot, event), operation, text)
    await matcher.finish(reply)


@gdpair.handle()
async def handle_gdpair(bot: Bot, event: Event, arg: Message = CommandArg()):
    if error := prepare_command(bot, event):
        await gdpair.finish(error)
        return
    result = await pairing.handle(owner(bot, event), bot, event, arg.extract_plain_text().strip())
    if result:
        await gdpair.finish(result)


async def is_pair_reply(bot: Bot, event: Event, state: T_State) -> bool:
    if not isinstance(event, QQC2CMessageCreateEvent) or not isinstance(bot.adapter, SanitizingQQAdapter):
        return False
    if event.get_plaintext().strip() not in ("确认", "拒绝"):
        return False
    key = owner(bot, event)
    item = pairing.pending.get(key)
    if not pairing.current(key, item) or not item.reviewed:
        return False
    state["pair_request"] = item
    return True


pair_reply = on_message(rule=is_pair_reply, priority=1, block=True)


@pair_reply.handle()
async def handle_pair_reply(bot: Bot, event: Event, state: T_State):
    result = await pairing.handle(
        owner(bot, event), bot, event, event.get_plaintext().strip(), state["pair_request"]
    )
    if result:
        await pair_reply.finish(result)


@gdprofiles.handle()
async def handle_gdprofiles(bot: Bot, event: Event, arg: Message = CommandArg()):
    await manage(gdprofiles, remote.profiles, bot, event, arg)


@gdconfig.handle()
async def handle_gdconfig(bot: Bot, event: Event, arg: Message = CommandArg()):
    if error := prepare_command(bot, event):
        await gdconfig.finish(error)
        return
    reply = await config_command.handle_command(
        session_key(bot, event), owner(bot, event), arg.extract_plain_text()
    )
    if reply:
        chunks = _config_chunks(reply)
        for part in chunks[:-1]:
            await gdconfig.send(part)
        await gdconfig.finish(chunks[-1])


def _config_chunks(reply, limit=1400):
    parts = []
    while len(reply) > limit:
        cut = reply.rfind("\n", 0, limit + 1)
        if cut <= 0:
            cut = limit
        parts.append(reply[:cut])
        reply = reply[cut:].removeprefix("\n")
    return [*parts, reply]


async def is_config_reply(bot: Bot, event: Event) -> bool:
    if not isinstance(event, QQC2CMessageCreateEvent) or not isinstance(
        bot.adapter, SanitizingQQAdapter
    ):
        return False
    return config_command.matches_reply(
        session_key(bot, event), event.get_plaintext()
    )


config_reply = on_message(rule=is_config_reply, priority=1, block=True)


@config_reply.handle()
async def handle_config_reply(bot: Bot, event: Event):
    reply = await config_command.handle_reply(
        session_key(bot, event), event.get_plaintext()
    )
    if reply:
        await config_reply.finish(reply)


@gduse.handle()
async def handle_gduse(bot: Bot, event: Event, arg: Message = CommandArg()):
    await manage(gduse, remote.choose, bot, event, arg)


@gdunlink.handle()
async def handle_gdunlink(bot: Bot, event: Event, arg: Message = CommandArg()):
    await manage(gdunlink, remote.unlink, bot, event, arg)


@gdimport.handle()
async def handle_gdimport(bot: Bot, event: Event):
    if error := prepare_command(bot, event):
        await gdimport.finish(error)
        return
    begin(session_key(bot, event), "consent")
    await gdimport.finish(
        NOTICE
        + "正常导入原文件不落盘；若解析失败，仅私密暂存原文件最多 24 小时（上限 3 份）供排查，不提取登录凭据。回复「同意」开始，或「取消」。"
    )


def _account_info_reply(user: str, summary: str, *, local: bool = False) -> str:
    lines = [summary, "", "发送 *gdprofile 查看个人主页图。"]
    if "*gdprofiles" not in summary:
        fallback = (
            "已绑定 Mod 但仍显示本地档？用 *gdprofiles 检查同步状态。"
            if local else remote.CHECK_PROFILES
        )
        lines.append(remote.unselected_hint(user) or fallback)
    return "\n".join(lines)


@gdaccinfo.handle()
async def handle_gdaccinfo(bot: Bot, event: Event):
    if error := prepare_command(bot, event):
        await gdaccinfo.finish(error)
        return
    user = owner(bot, event)
    reply = await asyncio.to_thread(remote.run, user, remote.summary)
    if reply is not None:
        await gdaccinfo.finish(_account_info_reply(user, reply))
        return
    profile = await asyncio.to_thread(store.profiles.lookup, user)
    if not profile:
        await gdaccinfo.finish(
            f"{remote.no_profile_hint(user)}\n档案就绪后，发送 *gdprofile 查看个人主页图。"
        )
        return
    stats = profile["stats"]
    when = (
        datetime.fromtimestamp(profile["snapshot"]["imported_at"], timezone.utc)
        .astimezone()
        .strftime("%Y-%m-%d %H:%M")
    )
    result = await asyncio.to_thread(network.compare, profile)
    summary = (
        f"{profile['account']['username'] or '未命名'} · 本地导入档\n导入时间 {when}\n"
        f"Stars {stats['stars']} / Moons {stats['moons']} / Demon {stats['demons']}\n和线上数据比对：{result}"
    )
    await gdaccinfo.finish(_account_info_reply(user, summary, local=True))


@gdlogout.handle()
async def handle_gdlogout(bot: Bot, event: Event):
    if error := prepare_command(bot, event):
        await gdlogout.finish(error)
        return
    begin(session_key(bot, event), "delete")
    await gdlogout.finish("回复「确认删除」仅删除本地导入档案（不影响同步设备），或回复「取消」。")


def owner(bot, event):
    return f"{bot.adapter.get_name()}:{bot.self_id}:{event.get_user_id()}"


def status(bot, event, level_id):
    return remote.read(owner(bot, event), store.status, level_id)


def status_and_coins(bot, event, level_id):
    return remote.read_status_and_coins(
        owner(bot, event), store.status_and_coins, level_id
    )


def exclusions(bot, event):
    return remote.read(owner(bot, event), store.exclusions)


def _extract_profile_target(bot, arg):
    if isinstance(arg, str):
        return arg.strip(), False
    bot_id = str(getattr(bot, "self_id", ""))
    for seg in arg:
        seg_type = getattr(seg, "type", None)
        data = getattr(seg, "data", None) or {}
        if seg_type == "at":
            qq = str(data.get("qq") or "").strip()
            if qq and qq not in ("all", bot_id):
                return qq, True
        elif seg_type == "mention_user":
            uid = str(data.get("user_id") or "").strip()
            if uid and uid != bot_id:
                return uid, True
    return arg.extract_plain_text().strip(), False


@gdprofile.handle()
async def handle_gdprofile(bot: Bot, event: Event, arg: Message = CommandArg()):
    from .commands.profile_command import generate

    target, is_mention = _extract_profile_target(bot, arg)
    if not is_mention and target.casefold() in ("help", "帮助"):
        await gdprofile.finish(
            "发送 *gdprofile 查看本人当前档案，或 *gdprofile <GD用户名/QQ号/@用户> 查询指定用户。"
            "群内可见昵称、外观和成绩。私聊 *gdprofiles 管理档案。"
        )
        return
    result = await generate(
        owner(bot, event),
        target=target or None,
        is_mention=is_mention,
    )
    if isinstance(result, str):
        await gdprofile.finish(result)
        return
    await send_image(bot, event, result)


def _progress_picker_key(bot: Bot, event: Event) -> tuple[str, str]:
    try:
        scope = event.get_session_id()
    except Exception:
        scope = event.get_user_id()
    return (owner(bot, event), scope)


@gdprogress.handle()
async def handle_gdprogress(bot: Bot, event: Event, arg: Message = CommandArg()):
    result = await progress_command.handle_command(
        _progress_picker_key(bot, event),
        owner(bot, event),
        arg.extract_plain_text(),
    )
    if isinstance(result, str):
        await gdprogress.finish(result)
        return
    await send_image(bot, event, result)


async def is_progress_reply(bot: Bot, event: Event) -> bool:
    return progress_command.matches_reply(
        _progress_picker_key(bot, event), event.get_plaintext()
    )


progress_reply = on_message(rule=is_progress_reply, priority=1, block=False)


@progress_reply.handle()
async def handle_progress_reply(bot: Bot, event: Event):
    result = await progress_command.handle_reply(
        _progress_picker_key(bot, event), event.get_plaintext()
    )
    if result is None:
        return
    if isinstance(result, str):
        await progress_reply.finish(result)
        return
    await send_image(bot, event, result)


@gdb50.handle()
async def handle_gdb50(bot: Bot, event: Event):
    from .commands import b50, profile_command

    user = owner(bot, event)

    def load_with_selection(user, session):
        remote.resolve_selected(user)
        selection = profile_command._selection(user)
        version = remote.selection_version(user)
        data = b50.profile(user, session)
        return (selection, version, data) if data is not None else None

    data = await asyncio.to_thread(remote.run, user, load_with_selection)
    if isinstance(data, str):
        await gdb50.finish(data)
        return
    if data is None:
        await gdb50.finish(remote.no_profile_hint(user))
        return
    selection, version, payload = data
    result = await b50.generate(*payload)
    try:
        unchanged = await asyncio.to_thread(profile_command._unchanged, user, selection, version)
    except remote.ServiceError:
        unchanged = False
    if not unchanged:
        await gdb50.finish("错误：用户在中途修改了档案")
        return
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


def advance(session, stage, timeout=180):
    if session.timer:
        session.timer.cancel()
    session.stage = stage
    session.timer = asyncio.get_running_loop().call_later(timeout, close, session)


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
    return "本地导入档已更新。用 *gdaccinfo 核对当前档案，若仍显示同步档，可用 *gduse 0 切回本地档。"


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
        return "本地导入档已删除。"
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
        # Keep the session alive past the download deadline plus streaming parse time.
        advance(s, "downloading", timeout=network.DOWNLOAD_DEADLINE + 60)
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
    download_s = getattr(exc, "_gdaccount_download_s", None)
    if isinstance(download_s, (int, float)) and download_s >= 0:
        fields.append(f"download_s={download_s:.2f}")
    for name, attr in (
        ("parse_line", "_gdaccount_parse_line"),
        ("parse_col", "_gdaccount_parse_col"),
        ("parse_code", "_gdaccount_parse_code"),
    ):
        position = getattr(exc, attr, None)
        if isinstance(position, int) and position >= 0:
            fields.append(f"{name}={position}")
    parse_code = getattr(exc, "_gdaccount_parse_code", None)
    if isinstance(parse_code, int) and parse_code in expat_errors.messages:
        fields.append(f"parse_msg={expat_errors.messages[parse_code]!r}")
    parse_shape = getattr(exc, "_gdaccount_parse_shape", None)
    if isinstance(parse_shape, str):
        fields.append(f"parse_shape={parse_shape!r}")
    failed_file = getattr(exc, "_gdaccount_failed_file", None)
    if isinstance(failed_file, str):
        fields.append(f"failed_file={failed_file}")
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
