"""*gdfullsearch 的参数解析、翻页会话、文本排版和 NoneBot 命令。

会话逻辑在本文件上半部分；命令部分（matcher + handler）在下半部分。
scripts/try_search.py 要单独跑会话逻辑时，会先 init `~none` 驱动再 import 本模块。
"""

import asyncio
import itertools
from contextlib import suppress
from dataclasses import dataclass, field

from nonebot import logger, on_command, on_message
from nonebot.internal.adapter import Bot, Event, Message
from nonebot.params import CommandArg
from nonebot.rule import Rule

from xiaozu_bot.utils.args import Flag
from xiaozu_bot.utils.async_tools import await_thread_completion
from xiaozu_bot.utils.gd_args import (
    DEMON_DIFFICULTIES,
    DIFF_DEMON,
    NEXT_WORDS,
    NONDEMON_DIFFICULTIES,
    PREV_WORDS,
    STOP_WORDS,
    ArgError,
    alias_name,
    parse_demon_filter,
    parse_diff,
    parse_flags,
)

from ..api.gdapi import (
    DEMON_STARS,
    GD_PAGE_SIZE,
    GDAPIUnavailable,
    GDLevel,
    SearchPage,
    search_levels_page,
)
from ..services.search import _clear_all_sessions, send_result

# 会话多久没人动就丢掉。原来 gdsearch 是 30 秒，翻页要慢慢看，放宽一点。
SESSION_TIMEOUT = 120

USAGE = """用法：*gdfullsearch <关键词> [-a] [-d 难度] [-u 难度]
  默认只搜 rated 关卡
  -a        搜全部关卡（包括没评级的）
  -d 难度   只搜 demon。难度：1-5 或 easy/medium/hard/insane/extreme，
            写 any 就是不限难度
  -u 难度   只搜非 demon。难度：0-5 或 auto/easy/normal/hard/harder/insane
  每个开关只能写一次，-d 和 -u 不能一起用"""

FULLSEARCH_FLAGS = (
    Flag(("-a",)),
    Flag(("-d",), True, parse_demon_filter, conflicts=("-u",)),
    Flag(("-u",), True, parse_diff),
)


@dataclass
class FullSearchQuery:
    """一次 gdfullsearch 的查询条件"""

    query: str
    rated_only: bool = True
    diff: int | None = None
    demon_filter: int | None = None

    def as_api_kwargs(self) -> dict:
        """转成 search_levels_page 的参数"""
        kwargs: dict = {}
        # -a 的时候是「不传 star」而不是「传 star=0」，让服务器自己按默认来
        if self.rated_only:
            kwargs["star"] = True
        if self.diff is not None:
            kwargs["diff"] = self.diff
        if self.demon_filter is not None:
            kwargs["demon_filter"] = self.demon_filter
        return kwargs

    def describe(self) -> str:
        """给用户看的筛选条件摘要"""
        bits = ["rated" if self.rated_only else "全部关卡"]
        if self.demon_filter is not None:
            name = alias_name(DEMON_DIFFICULTIES, self.demon_filter)
            bits.append(f"{name} demon")
        elif self.diff == DIFF_DEMON:
            bits.append("demon")
        elif self.diff is not None:
            name = alias_name(NONDEMON_DIFFICULTIES, self.diff)
            bits.append(f"非 demon / {name}")
        return "、".join(bits)


def parse_args(text: str) -> FullSearchQuery:
    """解析 *gdfullsearch 后面跟的那串东西。

    -a 是开关；-d / -u 都要带一个难度值，所以它们后面那个词一定会被吃掉。
    想搜名字里带难度词的关卡时，把 -d 写在最后并写明难度，或者用 `-d any`。
    """
    tokens = text.split()
    if not tokens:
        raise ArgError("请提供要搜索的关卡名\n\n" + USAGE)

    flags, words = parse_flags(tokens, FULLSEARCH_FLAGS, USAGE)

    query = " ".join(words).strip()
    if not query:
        raise ArgError("请提供要搜索的关卡名\n\n" + USAGE)

    diff: int | None = None
    if "-d" in flags:
        diff = DIFF_DEMON
    elif "-u" in flags:
        diff = flags["-u"]

    return FullSearchQuery(
        query=query,
        rated_only="-a" not in flags,
        diff=diff,
        demon_filter=flags.get("-d"),
    )


def format_level_line(index: int, level: GDLevel) -> str:
    """列表里的一行：序号. 名字 by 作者 星数+难度 (ID: xxx)"""
    name = level.level_name or "未知关卡"
    creator = f" by {level.creator_name}" if level.creator_name else ""
    label = level.difficulty_label()

    # difficulty_label() 对非 demon 已经把星数写进去了（"8⭐insane"），
    # demon 那一支只给 "Extreme Demon"，这里补个星数前缀让两种看起来一致。
    # 但 10 星没有 demon_difficulty 时它兜底返回的是 "10⭐demon"，自己就带着星数，
    # 再补一次就成了 "10⭐10⭐demon"，所以只给还没写星数的标签补前缀。
    stars = int(level.stars or 0)
    if stars >= DEMON_STARS and "⭐" not in label and "🌙" not in label:
        sign = "🌙" if level.is_plat() else "⭐"
        label = f"{stars}{sign}{label}"

    return f"{index}. {name}{creator} {label} (ID: {level.level_id})"


@dataclass
class FullSearchSession:
    """一次 gdfullsearch 的翻页会话"""

    query: FullSearchQuery
    page: int = 0
    # 已经取回来的页，翻回去不用再请求服务器
    pages: dict[int, list[GDLevel]] = field(default_factory=dict)
    total: int = 0
    total_is_capped: bool = True
    # 已知的最后一页（翻到服务器返回 -1 才知道）
    last_page: int | None = None
    # 同一个会话的翻页必须串行：两次「下一页」并发进来时，两边都会读到同一个
    # 旧页码、取同一页，返回后各自把页码加一，最终指向一个从没取过的页。
    # 每个会话一把锁，不同会话互不影响。
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    @property
    def current_levels(self) -> list[GDLevel]:
        return self.pages.get(self.page, [])

    @property
    def known_last_page(self) -> int | None:
        """已知的最后一页页码，不知道就返回 None。

        两个来源：翻到越界（服务器回 -1）确知的，
        或者 total 没被封顶时直接算出来的。
        """
        if self.last_page is not None:
            return self.last_page
        if not self.total_is_capped and self.total > 0:
            return max(0, -(-self.total // GD_PAGE_SIZE) - 1)  # 向上取整再减一
        return None

    def fetch(self, page: int) -> list[GDLevel] | None:
        """取某一页，取过的直接用缓存；请求失败返回 None（不缓存成空页）。"""
        if page in self.pages:
            logger.debug(f"[gdfullsearch] 第 {page + 1} 页用缓存")
            return self.pages[page]

        try:
            result: SearchPage = search_levels_page(
                query=self.query.query,
                page=page,
                raise_on_request_error=True,
                **self.query.as_api_kwargs(),
            )
        except GDAPIUnavailable:
            # A transient outage is not the end of the result set: caching it
            # as an empty page told the user "已经到底了" and stopped later
            # retries in the same session.
            logger.warning(f"[gdfullsearch] 第 {page + 1} 页请求失败，不缓存")
            return None

        # total 只在第一次拿到有意义的值时记下来
        if not result.is_empty:
            self.total = result.total
            self.total_is_capped = result.total_is_capped

        self.pages[page] = result.levels
        if result.is_empty:
            # 服务器给了 -1，说明这一页已经越界了，上一页就是最后一页
            self.last_page = max(0, page - 1)
        return result.levels

    def go_next(self) -> tuple[bool, str]:
        """翻下一页。返回 (有没有翻成功, 提示语)"""
        last = self.known_last_page
        if last is not None and self.page >= last:
            return False, "已经是最后一页了"
        levels = self.fetch(self.page + 1)
        if levels is None:
            return False, "搜索服务暂时不可用，再试一次"
        if not levels:
            return False, "已经是最后一页了"
        self.page += 1
        return True, ""

    def go_prev(self) -> tuple[bool, str]:
        """翻上一页。返回 (有没有翻成功, 提示语)"""
        if self.page == 0:
            return False, "已经是第一页了"
        self.page -= 1
        return True, ""

    def render(self) -> str:
        """把当前页排版成一条消息"""
        levels = self.current_levels
        if not levels:
            return f"没有找到符合条件的关卡（{self.query.describe()}）"

        # total 封顶时（9999）那不是真实条数，别显示出来骗人
        if self.total_is_capped:
            head = f"「{self.query.query}」第 {self.page + 1} 页　[{self.query.describe()}]"
        else:
            total_pages = max(1, -(-self.total // GD_PAGE_SIZE))  # 向上取整
            head = (
                f"「{self.query.query}」共 {self.total} 条，"
                f"第 {self.page + 1}/{total_pages} 页　[{self.query.describe()}]"
            )

        lines = [format_level_line(i, lv) for i, lv in enumerate(levels, start=1)]

        last = self.known_last_page
        hints = ["回复序号选中"]
        if last is None or self.page < last:
            hints.append("n/下一页")
        if self.page > 0:
            hints.append("p/上一页")
        hints.append("结束/取消")

        return "\n".join([head, *lines, "，".join(hints)])


def start_session(text: str) -> tuple[FullSearchSession | None, str]:
    """解析参数并取第一页。

    返回 (会话, 出错时的消息)。搜不到东西时会话是 None。
    """
    query = parse_args(text)  # ArgError 由调用方接住
    session = FullSearchSession(query=query)
    levels = session.fetch(0)
    if levels is None:
        # 网络问题不是「搜不到」，别把这两种情况混成同一句提示。
        return None, "搜索服务暂时不可用，等会再试试"
    if not levels:
        return None, f"没有找到「{query.query}」相关的关卡（{query.describe()}）"
    return session, ""


# ------------------------------------------------------------------ gdfullsearch
# 直连 GD 服务器搜索，带翻页选择器。会话逻辑在上面。

gdfullsearch = on_command("gdfullsearch")

# 按 session_id 存（群里是 group_xxx_yyy，私聊是 private_yyy）。
# commands/search.py 的 search_cache 按"会话 + 用户"分键（get_user_context_id），
# 两者都不会让同一个人在两个群里的搜索互相串台。
fullsearch_sessions: dict[str, FullSearchSession] = {}
fullsearch_timeouts: dict[str, asyncio.Task] = {}

# Two *gdfullsearch messages from the same session run concurrently (on_command
# does not block events). A slow search used to publish over the newer session
# when it finally returned and, in doing so, replace the newer timeout task
# with one nobody could cancel. Same scheme as commands/search.py: every claim
# on a slot gets a generation, and only the newest claim may publish.
_session_generations: dict[str, int] = {}
_generation_seq = itertools.count(1)


def _begin_session(session_id: str) -> int:
    """Claim the next generation of session_id and return it."""
    generation = next(_generation_seq)
    _session_generations[session_id] = generation
    return generation


def _is_latest_session(session_id: str, generation: int) -> bool:
    """True while generation is still the newest claim on the key."""
    return _session_generations.get(session_id) == generation


# See commands/search.py: isdigit() accepts "²" (int() raises) and full-width
# digits (int() accepts those), so the index is checked explicitly.
MAX_CHOICE_DIGITS = 6


def _parse_choice(text: str) -> int | None:
    """Index typed by the user, or None when it is not a plain ASCII number."""
    if not (text.isascii() and text.isdigit() and len(text) <= MAX_CHOICE_DIGITS):
        return None
    return int(text)


def _drop_fullsearch(session_id: str) -> None:
    # Supersede the slot before dropping it so a handler still in flight cannot
    # republish a session the user already finished. Popping (not bumping) also
    # keeps the registry from growing per key.
    _session_generations.pop(session_id, None)
    fullsearch_sessions.pop(session_id, None)
    task = fullsearch_timeouts.pop(session_id, None)
    if task:
        task.cancel()


def has_fullsearch(event: Event) -> bool:
    return event.get_session_id() in fullsearch_sessions


# priority=1: NoneBot runs lower numbers first, and a selector behind every
# other matcher is intercepted by any block=True matcher on the same message.
# Still block=False so ordinary group chat is not swallowed.
gdfullsearchselect = on_message(Rule(has_fullsearch), priority=1, block=False)


async def clear_fullsearch(bot: Bot, event: Event, session_id: str) -> None:
    await asyncio.sleep(SESSION_TIMEOUT)
    # Only the task still registered for this slot may clear it. A newer
    # session may own the slot by now; popping unconditionally used to delete
    # the live session and send a stray timeout for the old one.
    if fullsearch_timeouts.get(session_id) is not asyncio.current_task():
        return
    fullsearch_sessions.pop(session_id, None)
    fullsearch_timeouts.pop(session_id, None)
    _session_generations.pop(session_id, None)
    with suppress(Exception):
        await bot.send(event, "搜索超时，已结束")


def _arm_timeout(bot: Bot, event: Event, session_id: str) -> None:
    old = fullsearch_timeouts.pop(session_id, None)
    if old:
        old.cancel()
    # Create first, publish second: clear_fullsearch only acts while it is the
    # task stored here, so the slot never points at a cancelled predecessor.
    task = asyncio.create_task(clear_fullsearch(bot, event, session_id))
    fullsearch_timeouts[session_id] = task


@gdfullsearch.handle()
async def handle_gdfullsearch(
    bot: Bot, event: Event, arg: Message = CommandArg()
) -> None:
    """直接问 GD 服务器要结果，默认只搜 rated"""
    session_id = event.get_session_id()
    _clear_all_sessions(event)
    # Claim a generation before the first await: a slower earlier handler that
    # returns later must not publish over this one.
    generation = _begin_session(session_id)

    try:
        # 请求和解析都是同步阻塞的，别堵在事件循环上
        session, err = await asyncio.to_thread(
            start_session, arg.extract_plain_text().strip()
        )
    except ArgError as e:
        await gdfullsearch.finish(str(e))
    except Exception:
        # Never echo the exception to the user: it can carry upstream HTML or
        # local paths. The details go to the log only (same rule as the ai
        # plugin's request handling).
        logger.exception("[gdfullsearch] 搜索失败")
        await gdfullsearch.finish("搜索出错了，请稍后再试")

    if session is None:
        await gdfullsearch.finish(err)

    # 只有一条就别让人再选一次了，和 gdsearch 的行为保持一致
    if len(session.current_levels) == 1:
        only = session.current_levels[0]
        # 这条记录本身就是官方搜索返回的完整数据，直接拿去出图
        await send_result(bot, event, int(only.level_id), only)
        await gdfullsearch.finish()

    if not _is_latest_session(session_id, generation):
        logger.debug("[gdfullsearch] 结果已被更新的搜索取代，丢弃")
        await gdfullsearch.finish()

    fullsearch_sessions[session_id] = session
    _arm_timeout(bot, event, session_id)
    await gdfullsearch.finish(session.render())


@gdfullsearchselect.handle()
async def handle_fullsearch_choice(bot: Bot, event: Event) -> None:
    """处理翻页选择器里的输入"""
    session_id = event.get_session_id()
    session = fullsearch_sessions.get(session_id)
    if session is None:
        await gdfullsearchselect.finish()

    choice = event.get_message().extract_plain_text().strip().lower()

    if choice in STOP_WORDS:
        _drop_fullsearch(session_id)
        await gdfullsearchselect.finish("已结束搜索")

    if choice in NEXT_WORDS or choice in PREV_WORDS:
        go = session.go_next if choice in NEXT_WORDS else session.go_prev
        # 锁住「翻页 + 排版」整段：两次并发输入都读到同一个旧页码时，会各取
        # 同一页、各自把页码加一，最后停在一个从没取过的页上。
        async with session.lock:
            try:
                ok, msg = await await_thread_completion(go)
            except GDAPIUnavailable:
                # 线程里抛的「服务不可用」不能变成「到底了」：见 fetch()。
                ok, msg = False, "搜索服务暂时不可用，等会再试试"
            reply = session.render() if ok else msg
        # Re-arm only while this exact session still owns the slot: a newer
        # *gdfullsearch may have replaced it while we were fetching, and
        # re-arming here would cancel the new session's timer instead.
        if fullsearch_sessions.get(session_id) is session:
            _arm_timeout(bot, event, session_id)
        await gdfullsearchselect.finish(reply)

    index = _parse_choice(choice)
    if index is None:
        # 不是给我们的消息，别吞群聊
        await gdfullsearchselect.finish()

    levels = session.current_levels
    if index < 1 or index > len(levels):
        await gdfullsearchselect.finish(f"请输入 1-{len(levels)} 之间的序号")

    level = levels[index - 1]
    _drop_fullsearch(session_id)
    await send_result(bot, event, int(level.level_id), level)
    await gdfullsearchselect.finish()
