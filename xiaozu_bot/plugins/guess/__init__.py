import asyncio
import os
import random
import shutil
import uuid
from contextlib import suppress
from pathlib import Path

from nonebot import logger, on_command
from nonebot.internal.adapter import Bot, Event, Message
from nonebot.matcher import Matcher
from nonebot.params import CommandArg
from nonebot.permission import SUPERUSER
from nonebot.plugin import PluginMetadata
from PIL import Image, ImageDraw, ImageStat

from xiaozu_bot.utils.adapter_compat import (
    get_group_id,
    get_user_id,
    is_group_event,
    is_private_event,
    is_qq,
    react,
    send_image,
    send_private_for_event,
    send_with_keyboard,
)
from xiaozu_bot.utils.async_tools import await_thread_completion
from xiaozu_bot.utils.json_storage import JsonRedis, plugin_storage

from .config import Config
from .data import maps

# 相对本文件，不是相对当前工作目录 —— 换个地方启动 bot 也能找到题库
_PLUGIN_DIR = Path(__file__).resolve().parent
DATA_DIR = _PLUGIN_DIR / "data"
PICTURES_DIR = _PLUGIN_DIR / "pictures"
COOLDOWN_PREFIX = "guess_cooldown_"
ANSWER_KEY = "guess_answer"
ANSWER_POSITION_KEY = "guess_answer_position"
ANSWER_ORI_KEY = "guess_ori"
TOTAL_TRIES_KEY = "guess_total_tries"
TOTAL_RIGHT_KEY = "guess_total_right"
NOTHING_ANSWER = "NOTHING"
NOISE_THRESHOLD = 300
MAX_CROP_RETRIES = 20
ANSWER_JPEG_QUALITY = 88

r = JsonRedis(plugin_storage(__file__))

__plugin_meta__ = PluginMetadata(
    name="guess",
    description="",
    usage="",
    config=Config,
)

guess_test = on_command("guess_test", permission=SUPERUSER)
guess_start = on_command("guess_start")
guess_start_hard = on_command("guess_start_hard")
guess_start_ultra = on_command("guess_start_ultra")
guess = on_command("guess")
guess_giveup = on_command("guess_giveup")
guess_removecooldown = on_command("guess_rc", permission=SUPERUSER)
guess_cheat = on_command("guess_cheat", permission=SUPERUSER)
guess_count = on_command("guess_count")

crop_width = 256
crop_height = 256


def _button(
    button_id: str,
    label: str,
    data: str,
    *,
    enter: bool,
) -> dict:
    return {
        "id": button_id,
        "render_data": {"label": label, "style": 1},
        "action": {
            "type": 2,
            "permission": {"type": 2},
            "data": data,
            "enter": enter,
        },
    }


GUESS_KEYBOARD = {
    "content": {
        "rows": [
            {
                "buttons": [
                    _button(
                        "guess_answer",
                        "猜测",
                        "*guess ",
                        enter=False,
                    )
                ]
            }
        ]
    }
}
RETRY_OR_GIVEUP_KEYBOARD = {
    "content": {
        "rows": [
            {
                "buttons": [
                    _button(
                        "guess_retry",
                        "再猜一次",
                        "*guess ",
                        enter=False,
                    ),
                    _button(
                        "guess_giveup",
                        "放弃",
                        "*guess_giveup",
                        enter=True,
                    ),
                ]
            }
        ]
    }
}
PLAY_AGAIN_KEYBOARD = {
    "content": {
        "rows": [
            {
                "buttons": [
                    _button(
                        "guess_play_again",
                        "再来一次",
                        "*guess_start",
                        enter=True,
                    )
                ]
            }
        ]
    }
}


def formalize(str: str) -> str:
    str = str.lower()  # noqa: A001
    for s in [
        " ",
        ".",
        ",",
        "-",
        "'",
        "!",
        "，",
        "！",
        "…",
        "。",
        ":",
        "：",
        "+",
        "_",
        """
""",
    ]:
        str = str.replace(s, "")  # noqa: A001
    return str


# 答案 -> 所有能算对的写法（都归一化过）
accepted: dict[str, set[str]] = {}

for map_info in maps:
    # 别名表以前是原样存的，而输入是归一化之后再去比的，
    # 所以别名里只要带大写或空格就永远匹配不上（比如 VVVVVV）。
    # 这里两边都归一化。顺带把完整答案名也收进去，写全名也能算对。
    accepted[map_info["answer"]] = {
        formalize(map_info["answer"]),
        *(formalize(a) for a in map_info["alias"]),
    }


def getid(event: Event) -> str:
    if is_private_event(event):
        return get_user_id(event)
    return "g" + get_group_id(event)


# 出题要跨好几个 await（抽图、裁图、写答案）。同群两个人同时发 *guess 时，
# 双方都能通过 can_start() 的检查，后写的那次会把先出的题的答案覆盖掉——
# 群里看到两张题图，只有一个答案，先出的那张永远答不出来。
# 事件循环是单线程的，"检查 + 占位"之间不 await 就是原子的；占位在 finally
# 里释放，出题中途失败也不会把这个会话永久锁死。
OPEN_QUESTION_MESSAGE = "请先输入*guess_giveup结束目前的题目！"
_starting: set[str] = set()


class _SessionLock:
    """One session's mutex plus a user count so idle entries can be dropped."""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


# Serializes "read the answer, judge it, redraw/send, clear" against "start a
# new question" within one session. Both paths rewrite PICTURES_DIR/<session>.png
# and the three answer fields, so interleaving them can pair one question's
# answer with another question's picture. Per session on purpose: a send_image
# can take seconds, and a global lock would freeze every other group.
# Reference counted so the registry does not keep a lock per group forever.
_session_locks: dict[str, _SessionLock] = {}


async def _lock_session(session_id: str) -> _SessionLock:
    """Serialize one session's question state; returns the entry to release."""
    entry = _session_locks.get(session_id)
    if entry is None:
        entry = _SessionLock()
        _session_locks[session_id] = entry
    # No await between the lookup above and this increment, so the event loop
    # cannot start another waiter in between and drop the entry under it.
    entry.users += 1
    try:
        await entry.lock.acquire()
    except BaseException:
        _forget_session_lock(session_id, entry)
        raise
    return entry


def _forget_session_lock(session_id: str, entry: _SessionLock) -> None:
    """Drop one user; the entry goes away when no holder or waiter is left."""
    entry.users -= 1
    # Only the last user removes the entry: a waiter keeps users above zero.
    if entry.users == 0 and _session_locks.get(session_id) is entry:
        del _session_locks[session_id]


def _release_session_lock(session_id: str, entry: _SessionLock) -> None:
    entry.lock.release()
    _forget_session_lock(session_id, entry)


def get_variance(image) -> tuple[float, float, float]:
    # 原来是 image.getdata() 逐像素手算 E[x²]-E[x]²。Pillow 12 把 getdata()
    # 标成了废弃（Pillow 14 移除），而 pytest 那边配了
    # `error::DeprecationWarning:xiaozu_bot`，于是一升 Pillow 就全挂。
    # ImageStat 从 Pillow 1.x 就有，走的是 C 实现的直方图，算的是同一个方差；
    # 实测在插件真正会喂进来的裁剪块（边长 64/128/256，像素数是 2 的幂）上
    # 两种算法逐位相等。前三个波段就是 RGB，RGBA 的 alpha 和以前一样忽略。
    red, green, blue = ImageStat.Stat(image).var[:3]
    return (red, green, blue)


# 只认这些后缀：目录里混进 storage.json / 缩略图之类的非图片文件时，
# 随机抽中它送进 Image.open 会抛 UnidentifiedImageError，整条出题路径就废了。
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})


async def _list_files(folder_path: Path) -> list[str]:
    """异步获取文件夹下所有图片文件的名称列表"""

    def sync_list():
        if not folder_path.exists():
            return []
        return [
            f.name
            for f in folder_path.iterdir()
            if f.is_file() and f.suffix.lower() in _IMAGE_SUFFIXES
        ]

    return await asyncio.to_thread(sync_list)


async def _pick_random_shot(matcher: Matcher | type[Matcher]) -> tuple[dict, Path]:
    """随机挑一张题图，返回 (那一条 map 记录, 图片完整路径)。

    **无放回**地过一遍 maps：抽中的目录空着就换下一条，122 条全都空才算题库是空的。

    原来是 `while not file_names` 无限重试，题库整个空着（干净 clone 就是这个状态）
    时就是个死循环 —— 循环体里只 await 了 to_thread，不抛异常也不超时，
    *guess_start 会把整个事件循环拖住。
    但改成「有放回地抽固定次数」同样不行：那样只是把死循环换成了概率性误判，
    122 条里只剩少数几条有图时会把「没抽中」当成「题库是空的」报出去
    （只剩 1 条时误报率 (121/122)**50 ≈ 66%，只剩 5 条也还有 12%），
    而题库是一张一张截出来的，「只填了一部分」恰恰是它平时的状态。
    无放回就没有这个问题：报出去的「空」是真的空，最坏情况也只是多几毫秒 iterdir。
    """
    # 目录不存在和目录空着在 _list_files 里都是返回 []，这里一视同仁
    for map_info in random.sample(maps, len(maps)):
        folder_path = DATA_DIR / map_info["file_path"]
        file_names = await _list_files(folder_path)
        if file_names:
            return map_info, folder_path / random.choice(file_names)

    await matcher.finish(
        "题库是空的！xiaozu_bot/plugins/guess/data/ 下一张截图都没有，先把题库补上再来。"
    )
    # finish() 必定抛 FinishedException，正常走不到这行。
    # 写出来是让「要么返回二元组、要么抛异常」对静态检查和两个调用方都成立
    # ——否则哪天 finish 被 stub 成不抛异常，调用方会在解包处炸得莫名其妙。
    raise AssertionError("matcher.finish() 应该已经抛出 FinishedException")


def isnonsense(image: Image.Image) -> bool:
    return sum(get_variance(image)) < NOISE_THRESHOLD


async def can_start(
    matcher: Matcher, event: Event
) -> None:
    # The 45s key only gates "give up right after a new question" now
    # (see guessstart / handle_guess_giveup). Starting is no longer throttled:
    # rate limiting happens on the official API side.
    session_id = getid(event)
    answer = r.hget(ANSWER_KEY, session_id)
    if answer is not None and answer != NOTHING_ANSWER and is_group_event(event):
        await matcher.finish(OPEN_QUESTION_MESSAGE, at_sender=True)


def _crop_and_save(
    image_path: Path, crop_width: int, crop_height: int, out_path: Path
) -> tuple[int, int, int, int]:
    """随机裁一块出来存成文件，返回裁剪坐标。

    会跳过纯色/没信息的区域，最多试 MAX_CROP_RETRIES 次；
    实在都很糊就用最后一次的结果。
    这函数是同步的，调用方负责丢线程池。
    """
    # 用 with 兜住句柄：不关的话 Windows 上源截图会一直被占用，
    # 而 CPython 什么时候回收是不确定的。
    with Image.open(image_path) as image:
        width, height = image.size

        box = (0, 0, crop_width, crop_height)
        for _ in range(MAX_CROP_RETRIES):
            left = random.randint(0, max(0, width - crop_width))
            top = random.randint(0, max(0, height - crop_height))
            box = (left, top, left + crop_width, top + crop_height)
            cropped = image.crop(box)
            if not isnonsense(cropped):
                break
        else:
            cropped = image.crop(box)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    cropped.save(out_path)
    return box


def _draw_answer_box(
    image_path: Path, position: str | None, out_path: Path
) -> None:
    """Draw the red answer rectangle on the full screenshot and save as JPEG.

    Full-resolution screenshots (e.g. 2560x1440) take ~430 ms and ~3.7 MB as
    default PNGs, whereas JPEG q=88 takes ~30 ms and ~325 KB. Must run on a
    worker thread to keep the event loop responsive.
    """
    box = _parse_position(position)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(image_path) as image:
        rgb = image.convert("RGB")
    if box is not None:
        ImageDraw.Draw(rgb).rectangle(
            box, fill=None, outline="red", width=4
        )
    rgb.save(out_path, format="JPEG", quality=ANSWER_JPEG_QUALITY)


def _parse_position(position: str | None) -> list[tuple[int, int]] | None:
    """把存下来的 "left top right bottom" 解析成 Pillow 的矩形。

    存的值可能被手工改过、或者三个 hash 字段写入不完整，所以这里全部按
    「拿不到就退化成不画框」处理，不能让一次坏数据把命令整条打挂。
    """
    if not position:
        return None
    try:
        values = [int(value) for value in position.split()]
    except ValueError:
        logger.warning("guess: 裁剪坐标不是整数，跳过画框: {!r}", position)
        return None
    if len(values) != 4:
        logger.warning("guess: 裁剪坐标不是 4 个数，跳过画框: {!r}", position)
        return None
    left, top, right, bottom = values
    return [(left, top), (right, bottom)]


def _safe_hget(name: str, key: str) -> str | None:
    """hget 拿到 None 时统一当「没这个字段」，别让调用方对 None 解引用。"""
    value = r.hget(name, key)
    return value if isinstance(value, str) else None


def _clear_session(session_id: str) -> None:
    """结束/放弃时把三个字段真正删掉。

    之前只是把答案改成 NOTHING，字段永远留着，于是每个玩过的群都会永久
    占一条记录，storage.json 只增不减。
    """
    with r.batch():
        r.hdel(ANSWER_KEY, session_id)
        r.hdel(ANSWER_ORI_KEY, session_id)
        r.hdel(ANSWER_POSITION_KEY, session_id)


def _unlink_quietly(path: Path | None) -> None:
    """Remove a temporary image file without masking caller exceptions."""
    if path is None:
        return
    with suppress(OSError):
        path.unlink(missing_ok=True)


def _snapshot_picture(picture_path: Path) -> Path | None:
    """Copy an active question's small crop before replacing it.

    Keeping ``picture_path`` in place until ``os.replace(staged_crop, ...)``
    avoids any crash window where the active question has an answer in storage
    but no crop file on disk. Raises OSError on failure so the caller aborts
    before overwriting the active question's answer or image.
    """
    if not picture_path.exists():
        return None
    backup = picture_path.with_name(picture_path.name + ".prev")
    try:
        shutil.copyfile(picture_path, backup)
    except OSError:
        _unlink_quietly(backup)
        raise
    return backup


def _restore_picture(
    picture_path: Path, backup: Path | None, *, keep_existing: bool = False
) -> None:
    """Restore the previous crop on rollback, or drop an unsent new crop."""
    try:
        if backup is not None:
            os.replace(backup, picture_path)
        elif not keep_existing:
            picture_path.unlink(missing_ok=True)
    except OSError:
        logger.exception("guess: 恢复上一题的图片失败")


def _discard_picture_backup(backup: Path | None) -> None:
    """The picture went out, so the snapshot of the previous one is obsolete."""
    if backup is None:
        return
    try:
        backup.unlink(missing_ok=True)
    except OSError:
        logger.exception("guess: 删除图片备份失败")


def _cleanup_stale_backups() -> int:
    """Delete orphan *.prev, *_answer.jpg, and staged crop files on startup.

    A .prev or staged file only exists during an in-flight start, and an
    *_answer.jpg file only exists during an in-flight reveal. At process
    startup none of them can belong to a live handler. PICTURES_DIR is read
    through the module global so tests can repoint it and call this directly.
    """
    removed = 0
    if not PICTURES_DIR.exists():
        return 0
    try:
        orphans: list[Path] = []
        for pattern in ("*.prev", "*_answer.jpg", ".*.crop.png"):
            orphans.extend(PICTURES_DIR.glob(pattern))
    except OSError:
        logger.exception("guess: 扫描残留图片备份失败")
        return 0
    for path in orphans:
        if path.name.endswith(".png.prev"):
            target = path.with_name(path.name[: -len(".prev")])
            active_answer = r.hget(ANSWER_KEY, target.stem)
            if (
                not target.exists()
                and active_answer is not None
                and active_answer != NOTHING_ANSWER
            ):
                try:
                    os.replace(path, target)
                    continue
                except OSError:
                    logger.exception("guess: 恢复残留题目图片失败")
                    continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            logger.exception("guess: 清理残留图片备份失败")
    return removed


_cleanup_stale_backups()


async def guessstart(
    bot: Bot,
    crop_size: tuple[int, int],
    matcher: Matcher,
    event: Event,
) -> None:
    session_id = getid(event)
    crop_width, crop_height = crop_size

    map_info, image_path = await _pick_random_shot(matcher)
    answer = map_info["answer"]

    # Whatever was registered before this round has to come back if the image
    # never reaches the group: a send failure would otherwise leave a question
    # nobody saw, plus a 45s cooldown that blocks the next *guess_start.
    # Private chats allow replacing an open question, so the old answer may be
    # a real one and is restored rather than dropped.
    cooldown_key = f"{COOLDOWN_PREFIX}{session_id}"
    previous = {
        "cooldown": r.get(cooldown_key),
        "cooldown_ttl": r.ttl(cooldown_key),
        ANSWER_KEY: r.hget(ANSWER_KEY, session_id),
        ANSWER_POSITION_KEY: r.hget(ANSWER_POSITION_KEY, session_id),
        ANSWER_ORI_KEY: r.hget(ANSWER_ORI_KEY, session_id),
    }

    # Render the new crop into a per-attempt staging file first: a crop failure
    # or cancellation never touches an active question's picture on disk, and
    # await_thread_completion keeps the worker inside the session lock.
    cropped_path = PICTURES_DIR / f"{session_id}.png"
    staged_crop = (
        PICTURES_DIR / f".{session_id}.{os.getpid()}.{uuid.uuid4().hex}.crop.png"
    )
    has_active_previous = (
        previous[ANSWER_KEY] is not None
        and previous[ANSWER_KEY] != NOTHING_ANSWER
    )
    picture_backup: Path | None = None
    picture_replaced = False
    try:
        left, top, right, bottom = await await_thread_completion(
            lambda: _crop_and_save(image_path, crop_width, crop_height, staged_crop)
        )
        # Back up the previous crop only when replacing an active open question
        # (private chat). Stale leftovers from finished rounds need no backup.
        if has_active_previous:
            picture_backup = _snapshot_picture(cropped_path)
        os.replace(staged_crop, cropped_path)
        picture_replaced = True

        # can_start() only blocks a new question in groups, so a private chat may
        # replace one. Drop the old registration before writing the new one so a
        # later failure can never mix fields of the two questions; the snapshot
        # above restores it when the picture does not go out.
        if previous[ANSWER_KEY] is not None:
            _clear_session(session_id)
        # One snapshot write for the cooldown and the three hash fields.
        with r.batch():
            r.set(cooldown_key, answer, ex=45)
            r.hset(ANSWER_KEY, session_id, answer)
            r.hset(
                ANSWER_POSITION_KEY,
                session_id,
                f"{left} {top} {right} {bottom}",
            )
            r.hset(ANSWER_ORI_KEY, session_id, str(image_path))

        await send_image(
            bot,
            event,
            cropped_path,
            after="这个截图是出自哪张图呢？\n输入*guess 你的答案 以回答",
            at_sender=True,
            keyboard=GUESS_KEYBOARD,
        )
    except BaseException:
        _restore_guess_state(session_id, previous)
        _restore_picture(
            cropped_path,
            picture_backup,
            keep_existing=has_active_previous and not picture_replaced,
        )
        raise
    finally:
        _unlink_quietly(staged_crop)
    _discard_picture_backup(picture_backup)


def _restore_guess_state(session_id: str, previous: dict) -> None:
    """把开题前的答案/冷却放回去（send_image 失败时用）。"""
    try:
        with r.batch():
            for name in (ANSWER_KEY, ANSWER_POSITION_KEY, ANSWER_ORI_KEY):
                value = previous.get(name)
                if isinstance(value, str):
                    r.hset(name, session_id, value)
                else:
                    r.hdel(name, session_id)
            cooldown_key = f"{COOLDOWN_PREFIX}{session_id}"
            ttl = previous.get("cooldown_ttl")
            value = previous.get("cooldown")
            if isinstance(value, str) and isinstance(ttl, int) and ttl > 0:
                r.set(cooldown_key, value, ex=ttl)
            elif isinstance(value, str) and ttl == -1:
                r.set(cooldown_key, value)
            else:
                r.delete(cooldown_key)
    except Exception:
        logger.exception("guess: 恢复开题前的状态失败")


def _guess_start_handler(matcher: Matcher, size: tuple[int, int]):
    async def handler(bot: Bot, event: Event) -> None:
        # 占位必须和检查连着做：can_start 之后有几个 await，两个并发的出题
        # 都能通过检查，后写的那次会覆盖先出的题的答案。
        session_id = getid(event)
        if session_id in _starting:
            await matcher.finish(OPEN_QUESTION_MESSAGE, at_sender=True)
        _starting.add(session_id)
        try:
            # The session lock also spans can_start: a giveup/guess that was
            # already running must finish before this round decides that no
            # question is open.
            lock = await _lock_session(session_id)
            try:
                await can_start(matcher, event)
                await guessstart(bot, size, matcher, event)
            finally:
                _release_session_lock(session_id, lock)
        finally:
            _starting.discard(session_id)
        await matcher.finish()

    return handler


for _matcher, _size in (
    (guess_start, (256, 256)),
    (guess_start_hard, (128, 128)),
    (guess_start_ultra, (64, 64)),
):
    _matcher.handle()(_guess_start_handler(_matcher, _size))


@guess_giveup.handle()
async def handle_guess_giveup(
    bot: Bot, event: Event
) -> None:
    session_id = getid(event)
    # Same lock as *guess_start: answer, position and the cropped picture are
    # rewritten as one set, so a start must not slip in between the read and
    # the redraw/send below.
    lock = await _lock_session(session_id)
    try:
        if r.ttl(f"{COOLDOWN_PREFIX}{session_id}") > 0:
            if is_qq(bot):
                await bot.send(event, "不急嘛……让其他人再猜猜？")
            else:
                await react(bot, event, "424")
            await guess_giveup.finish()

        answer = r.hget(ANSWER_KEY, session_id)
        if answer is None or answer == NOTHING_ANSWER:
            if is_qq(bot):
                await send_with_keyboard(
                    bot,
                    event,
                    "现在没有在进行的题目！",
                    keyboard=PLAY_AGAIN_KEYBOARD,
                )
            else:
                await react(bot, event, "10068")
            await guess_giveup.finish()

        original_path = _safe_hget(ANSWER_ORI_KEY, session_id)
        position = _safe_hget(ANSWER_POSITION_KEY, session_id)
        _clear_session(session_id)
        cropped_path = PICTURES_DIR / f"{session_id}.png"
        answer_path = PICTURES_DIR / f"{session_id}_answer.jpg"
        try:
            if original_path is None:
                logger.warning("guess: 会话 {} 缺原图路径，跳过画框", session_id)
                await send_with_keyboard(
                    bot,
                    event,
                    f"你放弃了！答案是：{answer}。",
                    keyboard=PLAY_AGAIN_KEYBOARD,
                )
                await guess_giveup.finish()
            await await_thread_completion(
                lambda: _draw_answer_box(Path(original_path), position, answer_path)
            )
            await send_image(
                bot,
                event,
                answer_path,
                before=f"你放弃了！答案是：{answer}。",
                at_sender=True,
                keyboard=PLAY_AGAIN_KEYBOARD,
            )
        finally:
            _unlink_quietly(answer_path)
            _unlink_quietly(cropped_path)
        await guess_giveup.finish()
    finally:
        _release_session_lock(session_id, lock)


@guess.handle()
async def handle_guess(
    bot: Bot,
    event: Event,
    arg: Message = CommandArg(),
) -> None:
    session_id = getid(event)
    guess_input = formalize(str(arg))
    # Held across the judgement, the redraw and the send: clearing the answer
    # before the picture is rewritten leaves a window where *guess_start could
    # pair its new question with the old answer.
    lock = await _lock_session(session_id)
    try:
        answer = r.hget(ANSWER_KEY, session_id)
        if answer is None or answer == NOTHING_ANSWER:
            if is_qq(bot):
                await send_with_keyboard(
                    bot,
                    event,
                    "现在没有在进行的题目！",
                    keyboard=PLAY_AGAIN_KEYBOARD,
                )
            else:
                await react(bot, event, "10068")
            await guess.finish()

        if guess_input in accepted.get(answer, set()):
            guess_input = answer

        r.incr(TOTAL_TRIES_KEY)

        if guess_input != answer:
            await react(bot, event, "424")
            if random.randint(1, 10) <= 1:
                cropped_path = PICTURES_DIR / f"{session_id}.png"
                await send_image(
                    bot,
                    event,
                    cropped_path,
                    before="你的猜测是错误的！你的题目是",
                    at_sender=True,
                    keyboard=RETRY_OR_GIVEUP_KEYBOARD,
                )
                await guess.finish()
            await send_with_keyboard(
                bot,
                event,
                "你的猜测是错误的！",
                keyboard=RETRY_OR_GIVEUP_KEYBOARD,
            )
            await guess.finish()

        original_path = _safe_hget(ANSWER_ORI_KEY, session_id)
        position = _safe_hget(ANSWER_POSITION_KEY, session_id)
        _clear_session(session_id)
        cropped_path = PICTURES_DIR / f"{session_id}.png"
        answer_path = PICTURES_DIR / f"{session_id}_answer.jpg"
        try:
            if original_path is None:
                logger.warning("guess: 会话 {} 缺原图路径，跳过画框", session_id)
                r.incr(TOTAL_RIGHT_KEY)
                await send_with_keyboard(
                    bot,
                    event,
                    f"你猜对了！答案是：{answer}。",
                    keyboard=PLAY_AGAIN_KEYBOARD,
                )
            else:
                await await_thread_completion(
                    lambda: _draw_answer_box(
                        Path(original_path), position, answer_path
                    )
                )
                r.incr(TOTAL_RIGHT_KEY)
                await send_image(
                    bot,
                    event,
                    answer_path,
                    before=f"你猜对了！答案是：{answer}。",
                    at_sender=True,
                    keyboard=PLAY_AGAIN_KEYBOARD,
                )
        finally:
            _unlink_quietly(answer_path)
            _unlink_quietly(cropped_path)
        await guess.finish()
    finally:
        _release_session_lock(session_id, lock)


@guess_count.handle()
async def handle_guess_count() -> None:
    # 第一次用的时候这两个键还不存在，直接把 None 打进句子里就成了
    # 「全服总共进行了None次猜测」。
    t1 = r.get(TOTAL_TRIES_KEY) or 0
    t2 = r.get(TOTAL_RIGHT_KEY) or 0
    await guess_count.finish(f"全服总共进行了{t1}次猜测，猜对了{t2}道题。")


@guess_test.handle()
async def handle_guess_test(bot: Bot, event: Event) -> None:
    for _ in range(5):
        _, image_path = await _pick_random_shot(guess_test)
        # 和 _crop_and_save 一样用 with 兜住句柄，否则 Windows 上源图会被锁住。
        with Image.open(image_path) as image:
            width, height = image.size
            left = random.randint(0, max(0, width - crop_width))
            top = random.randint(0, max(0, height - crop_height))
            right = left + crop_width
            bottom = top + crop_height
            cropped_image = image.crop((left, top, right, bottom))

        PICTURES_DIR.mkdir(parents=True, exist_ok=True)
        cropped_path = PICTURES_DIR / "test.png"
        cropped_image.save(cropped_path)
        await send_image(
            bot,
            event,
            cropped_path,
            after=str(get_variance(cropped_image)),
        )
    await guess_test.finish()


@guess_removecooldown.handle()
async def handle_guess_removecooldown(
    event: Event,
) -> None:
    session_id = getid(event)
    r.set(f"{COOLDOWN_PREFIX}{session_id}", "removed", ex=1)
    await guess_removecooldown.finish("已经移除你（或你所在群）的生成题目cd！")


@guess_cheat.handle()
async def handle_guess_cheat(
    bot: Bot, event: Event
) -> None:
    session_id = getid(event)
    answer = r.hget(ANSWER_KEY, session_id)
    await send_private_for_event(bot, event, str(session_id) + str(answer))
    await guess_cheat.finish()
