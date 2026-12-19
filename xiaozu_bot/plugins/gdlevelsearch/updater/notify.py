# updater/notify.py

import asyncio
import queue
import time
import traceback

from nonebot import get_bot, logger
from nonebot.adapters.qq import Bot as QQBot

from xiaozu_bot.utils.adapter_compat import send_private

_last_error_key = None


def _private_target(admin: str, *, qq: bool) -> str:
    """把 SUPERUSERS 里的账号翻译成 send_private 认的私聊目标。

    QQ 适配器只认 `qq:c2c:` / `qq:dms:` 前缀，裸 openid 会直接抛
    AdapterFeatureUnsupported。原来 ADMIN_ID 就是一串裸 openid，所以每次
    「上报」都在这里失败、只剩一行异常日志 —— 这就是一直没收到私聊的原因。
    """
    if ":" in admin:
        return admin
    if qq:
        return f"qq:c2c:{admin}"
    return admin


def _error_key(err: Exception) -> str:
    return f"{type(err).__name__}:{err!s}"


async def _send_to_any_admin(
    bot,
    admins: list[str],
    msg: str,
    *,
    success_label: str,
    failure_fallback: str,
) -> bool:
    """Try each configured admin in turn; succeed once any recipient accepts it."""
    qq = isinstance(bot, QQBot)
    failures: list[str] = []
    for admin in admins:
        try:
            await send_private(bot, _private_target(admin, qq=qq), msg)
        except Exception as exc:
            # SUPERUSERS may mix IDs across adapters (e.g. OneBot QQ number and
            # QQ official openid); only log an error if every recipient fails.
            failures.append(f"{admin}: {type(exc).__name__}: {exc}")
            logger.debug(
                f"[NOTIFY] send to {admin} failed ({type(exc).__name__}: {exc}); "
                "trying next admin"
            )
            continue
        logger.info(f"[NOTIFY] {success_label} sent to {admin}")
        return True

    detail = "; ".join(failures)
    logger.error(f"[NOTIFY] 所有 SUPERUSERS 发送失败 ({detail})，{failure_fallback}")
    return False


async def report_error(title: str, err: Exception, context: dict | None = None):
    """
    统一错误上报函数
    """

    if context is None:
        context = {}
    global _last_error_key

    # ---- 防重复刷屏 ----
    # 放在拿 bot 之前：拿不到 bot 的时候也要照样更新这个键，
    # 否则「没连上 bot 的那几次」不算数，等真连上了又会把老错误重报一遍。
    key = _error_key(err)
    if key == _last_error_key:
        logger.warning("[NOTIFY] duplicate error ignored")
        return
    _last_error_key = key

    # ---- traceback ----
    tb = traceback.format_exc()
    if tb.strip() == "NoneType: None":
        # Partial failures report a reconstructed error outside except; keep
        # its cause chain so a 429 does not arrive as a bare "NoneType: None".
        tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))

    # ---- context ----
    context_str = ""
    if context:
        context_str = "\n".join([f"{k}: {v}" for k, v in context.items()])

    msg = f"""
[数据更新异常]

标题: {title}

类型: {type(err).__name__}
错误: {err!s}

上下文:
{context_str or "None"}

--- traceback ---
{tb[-1200:]}
"""

    # get_bot() 必须也在 try 里面。
    #
    # 这个函数是从 daily_update_job 的 except 分支里调的，也就是说调用它的时候
    # **已经有一个真正的错误在手上了**。而 get_bot() 在没有任何 bot 连着的时候
    # 抛 ValueError("There are no bots to get.")。以前它写在 try 外面，于是：
    # 定时任务在没连 QQ 的时候跑失败 -> 想上报 -> get_bot 抛 ValueError ->
    # 这个 ValueError 从 except 分支里冒出去，把原始错误顶掉，
    # apscheduler 日志里只剩一句莫名其妙的 "There are no bots to get."，
    # 真正挂在哪一步反而看不见了。
    #
    # 现在拿不到 bot 就把整份报告打进日志，函数正常返回 —— 上报失败不该
    # 变成第二个异常，更不该盖掉第一个。
    try:
        bot = get_bot()
    except Exception:
        logger.error(f"[NOTIFY] 没有可用的 bot，错误报告只能写进日志：\n{msg}")
        return

    # 收件人就是 SUPERUSERS —— 不再单维护一个 ADMIN_ID。
    # 可能有多个人（另一个适配器/小号），逐个试，第一个成功就够。
    admins = [str(admin) for admin in bot.config.superusers]
    if not admins:
        logger.error(f"[NOTIFY] 没有配置 SUPERUSERS，错误报告只能写进日志：\n{msg}")
        return

    await _send_to_any_admin(
        bot,
        admins,
        msg,
        success_label="error",
        failure_fallback=f"错误报告只能写进日志：\n{msg}",
    )

# ---------------------------------------------------------------------------
# GD API 403 (usually a blocked egress node)
# ---------------------------------------------------------------------------
# The HTTP layer calls flag_gd_forbidden() from worker threads. Keep that path
# lock-free: the watcher task is the only consumer and does the sending.
_forbidden_queue: queue.Queue[str] = queue.Queue(maxsize=1)
FORBIDDEN_ALERT_COOLDOWN = 10 * 60
_last_forbidden_alert = -float(FORBIDDEN_ALERT_COOLDOWN)


def flag_gd_forbidden(request: str) -> None:
    """Enqueue one boomlings 403 without blocking the requesting thread."""
    logger.error(f"[NOTIFY] GD API 403: {request}")
    try:
        _forbidden_queue.put_nowait(request)
    except queue.Full:
        # Keep the newest request; the old one is already stale.
        try:
            _forbidden_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            _forbidden_queue.put_nowait(request)
        except queue.Full:
            pass


async def _send_forbidden_alert(request: str) -> bool:
    """Send the 403 alert to SUPERUSERS. Returns False when nobody was told."""
    msg = (
        "[GD API 403]\n\n"
        f"请求: {request}\n\n"
        "这通常是被 Cloudflare / 节点风控了。换节点后重试；"
        "在恢复之前，依赖 GD 官方接口的搜索和 metadata 匹配都会失败。"
    )
    try:
        bot = get_bot()
    except Exception:
        logger.error(f"[NOTIFY] 没有可用的 bot，GD API 403 只能写进日志：{request}")
        return False

    admins = [str(admin) for admin in bot.config.superusers]
    if not admins:
        logger.error(f"[NOTIFY] 没有配置 SUPERUSERS，GD API 403 只能写进日志：{request}")
        return False

    return await _send_to_any_admin(
        bot,
        admins,
        msg,
        success_label="GD API 403 alert",
        failure_fallback=f"GD API 403 通知只能写进日志：{request}",
    )


async def watch_gd_forbidden() -> None:
    """Consume 403 notifications and forward at most one per cooldown window."""
    global _last_forbidden_alert
    while True:
        request = await asyncio.to_thread(_forbidden_queue.get)
        now = time.monotonic()
        if now - _last_forbidden_alert < FORBIDDEN_ALERT_COOLDOWN:
            logger.warning("[NOTIFY] duplicate GD API 403 ignored")
            continue
        _last_forbidden_alert = now
        try:
            await _send_forbidden_alert(request)
        except Exception:
            logger.exception("[NOTIFY] 发送 GD API 403 通知失败")
