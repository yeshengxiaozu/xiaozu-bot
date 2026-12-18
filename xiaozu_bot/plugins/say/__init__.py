import asyncio
import gc
import os
import re
import threading
import time
import uuid
import wave
from contextlib import suppress
from pathlib import Path

from nonebot import get_driver, logger, on_command
from nonebot.internal.adapter import Bot, Event, Message
from nonebot.matcher import Matcher
from nonebot.params import CommandArg
from nonebot.permission import SUPERUSER
from nonebot.plugin import PluginMetadata

from xiaozu_bot.utils.adapter_compat import (
    get_group_id,
    is_group_event,
    react,
    send_audio,
)
from xiaozu_bot.utils.async_tools import await_thread_completion
from xiaozu_bot.utils.config import PROHIBITED_GROUPS

from .config import Config

__plugin_meta__ = PluginMetadata(
    name="say",
    description="",
    usage="",
    config=Config,
)


say = on_command("say")
say_instructed = on_command("say_i")

# mlx_audio 只在 Apple Silicon 上装得了，所以延迟到真正要用的时候再 import。
# 这样在没装它的机器上，say 插件本身还是能正常加载，只是 say 指令用不了。
_MODEL = None
# 加载模型必须加锁：推理时只读只保证推理安全，不保证**初始化**安全。
# 两个用户同时第一次触发 *say 时都会看到 _MODEL is None，然后各加载一份
# 1.7B 的 bf16 模型（数 GB），后写的覆盖先写的。
_MODEL_LOCK = threading.Lock()
# TTS 是重 CPU 活，一次推理要好几秒。不设上限的话几个人连发 *say 就会把
# 默认线程池占满，连 guess 的 `asyncio.to_thread` 裁图都跟着排队卡住。
_TTS_SEMAPHORE = asyncio.Semaphore(1)
# 单次合成的硬超时。超时只是不再等结果，**推理线程还在跑**，所以名额必须由
# 那个线程自己放开（见 _synthesize）：否则下一句会和旧推理并行抢 CPU，
# 而那份迟到的 WAV 没有任何调用方拿到路径，也就没人删得掉。
TTS_TIMEOUT = 120
TTS_CHUNK_LENGTH = 200
MODEL_IDLE_TTL = 20 * 60
_TTS_BREAKS = re.compile(r"(?<=[。！？.!?；;，,\n ])")
_last_used: float = 0.0
_idle_timer: asyncio.TimerHandle | None = None
_idle_unload_task: asyncio.Task[None] | None = None


def split_text(text: str, max_length: int = TTS_CHUNK_LENGTH) -> list[str]:
    """Split text without dropping characters, preferring natural breaks."""
    if max_length <= 0:
        raise ValueError("max_length must be positive")

    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + max_length, len(text))
        if end < len(text):
            candidates = list(_TTS_BREAKS.finditer(text[start:end]))
            if candidates:
                end = start + candidates[-1].end()
        chunks.append(text[start:end])
        start = end
    return chunks


def _clock() -> float:
    """High-resolution monotonic clock (avoids 15.6 ms tick steps on Windows)."""
    return time.perf_counter()


def _get_tts_semaphore() -> asyncio.Semaphore:
    """Return the TTS semaphore, rebinding only if a previous test loop closed."""
    global _TTS_SEMAPHORE
    bound_loop = getattr(_TTS_SEMAPHORE, "_loop", None)
    if (
        bound_loop is not None
        and bound_loop.is_closed()
        and not _TTS_SEMAPHORE.locked()
    ):
        _TTS_SEMAPHORE = asyncio.Semaphore(1)
    return _TTS_SEMAPHORE


def _clear_mlx_cache() -> None:
    """Return unused MLX / Metal buffers to unified memory when available."""
    try:
        import mlx.core as mx
    except ImportError:
        return
    clear = getattr(mx, "clear_cache", None) or getattr(
        getattr(mx, "metal", None), "clear_cache", None
    )
    if callable(clear):
        with suppress(Exception):
            clear()


def get_model():
    global _MODEL, _last_used
    # 双检锁：第一次加载要走网络/磁盘，几秒钟，期间别的线程也会进来。
    with _MODEL_LOCK:
        if _MODEL is None:
            from mlx_audio.tts.utils import load_model

            _MODEL = load_model(
                "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-bf16"
            )
        _last_used = _clock()
        return _MODEL


def _generated_path(
    result: object, output_dir: Path, file_prefix: str
) -> Path:
    """Resolve the WAV path produced by mlx_audio."""
    expected = output_dir / f"{file_prefix}.wav"
    if expected.exists():
        return expected
    if isinstance(result, (str, Path)):
        returned = Path(result)
        if returned.exists():
            return returned
    matches = sorted(output_dir.glob(f"{file_prefix}*.wav"))
    if len(matches) == 1:
        return matches[0]
    raise FileNotFoundError(f"mlx_audio did not create {expected}")


def _join_wav_files(parts: list[Path], output: Path) -> None:
    """Concatenate PCM WAV files and reject incompatible audio formats."""
    with wave.open(str(parts[0]), "rb") as first:
        params = first.getparams()
        format_signature = (
            first.getnchannels(),
            first.getsampwidth(),
            first.getframerate(),
            first.getcomptype(),
        )
        with wave.open(str(output), "wb") as joined:
            joined.setparams(params)
            joined.writeframes(first.readframes(first.getnframes()))
            for part in parts[1:]:
                with wave.open(str(part), "rb") as current:
                    current_signature = (
                        current.getnchannels(),
                        current.getsampwidth(),
                        current.getframerate(),
                        current.getcomptype(),
                    )
                    if current_signature != format_signature:
                        raise ValueError("mlx_audio returned incompatible WAV files")
                    joined.writeframes(current.readframes(current.getnframes()))


def sync_generate_audio(text: str, instruct: str | None, output_dir: str) -> str:
    """Generate all text chunks and return one concatenated WAV path."""
    from mlx_audio.tts.generate import generate_audio

    output = Path(output_dir)
    # 不能用 id(text)：那是字符串对象的内存地址，对象被回收后地址会被新对象
    # 复用，长文本切块时会一次派生出多个文件，撞名就把上一段覆盖掉了。
    base_name = f"audio_{os.getpid()}_{uuid.uuid4().hex}"
    parts: list[Path] = []
    final_path = output / f"{base_name}.wav"
    chunks = split_text(text)
    try:
        for index, chunk in enumerate(chunks):
            prefix = base_name if len(chunks) == 1 else f"{base_name}_{index}"
            result = generate_audio(
                model=get_model(),
                text=chunk,
                instruct=instruct,
                file_prefix=prefix,
                path=str(output),
                join_audio=True,
            )
            parts.append(_generated_path(result, output, prefix))

        if len(parts) > 1:
            _join_wav_files(parts, final_path)
        return str(parts[0] if len(parts) == 1 else final_path)
    except Exception:
        with suppress(OSError):
            final_path.unlink()
        raise
    finally:
        for part in parts:
            if part != final_path:
                with suppress(OSError):
                    part.unlink()
        _clear_mlx_cache()


class _TTSJob:
    """One inference run plus whoever is still waiting for its result.

    ``wait_for`` only stops waiting; the worker thread keeps going. This object
    is the hand-off between the two: whoever abandons the job marks it, and
    whichever side ends up owning the audio deletes it instead of leaving it on
    disk with no owner.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.abandoned = False
        self.path: str | None = None
        self.error: Exception | None = None

    def abandon(self) -> None:
        with self.lock:
            self.abandoned = True
            # finish() may have accepted the result between the wait_for timeout
            # and this call. Those two steps are not atomic, so the path can
            # already be stored here with nobody left to remove the file.
            path = self.path
            self.path = None
        if path is not None:
            with suppress(OSError):
                os.remove(path)

    def finish(self, path: str | None, error: Exception | None) -> None:
        with self.lock:
            if self.abandoned:
                if path is not None:
                    with suppress(OSError):
                        os.remove(path)
                return
            self.path = path
            self.error = error


def _run_tts_job(job: _TTSJob, text: str, instruct: str | None) -> None:
    """Run one blocking inference and always hand the result to the job."""
    global _last_used
    try:
        path = sync_generate_audio(text, instruct, os.getcwd())
    except Exception as exc:  # reported to the awaiting coroutine
        job.finish(None, exc)
        return
    finally:
        with _MODEL_LOCK:
            _last_used = _clock()
    job.finish(path, None)


def _unload_model_sync() -> bool:
    """Drop the cached TTS model and reclaim memory on a worker thread."""
    global _MODEL
    with _MODEL_LOCK:
        if _MODEL is None:
            return False
        if _clock() - _last_used < MODEL_IDLE_TTL:
            return False
        _MODEL = None
    gc.collect()
    _clear_mlx_cache()
    return True


def _schedule_idle_unload(delay: float | None = None) -> None:
    """Arm or reset the event-loop timer that unloads an idle TTS model."""
    global _idle_timer
    if _idle_timer is not None:
        _idle_timer.cancel()
        _idle_timer = None
    with _MODEL_LOCK:
        if _MODEL is None:
            return
        remaining = MODEL_IDLE_TTL - (_clock() - _last_used)
    raw_wait = remaining if delay is None else delay
    with suppress(RuntimeError):
        loop = asyncio.get_running_loop()
        # Pad by loop clock resolution so Windows 15.6 ms timer quantization
        # does not wake before _clock() reaches MODEL_IDLE_TTL.
        resolution = getattr(loop, "_clock_resolution", 0.0) or 0.0
        wait = max(0.0, raw_wait) + resolution
        _idle_timer = loop.call_later(wait, _spawn_idle_unload)


def _spawn_idle_unload() -> None:
    """Timer callback: start the async unload task without blocking the loop."""
    global _idle_timer, _idle_unload_task
    _idle_timer = None
    sem = _get_tts_semaphore()
    if _MODEL is None or sem.locked():
        return
    if _idle_unload_task is not None and not _idle_unload_task.done():
        return
    _idle_unload_task = asyncio.create_task(_unload_if_idle())


async def _unload_if_idle() -> None:
    """Acquire the TTS slot, recheck idle expiry, and unload off-loop."""
    global _idle_unload_task
    sem = _get_tts_semaphore()
    await sem.acquire()
    reschedule: float | None = None
    try:
        with _MODEL_LOCK:
            has_model = _MODEL is not None
            remaining = MODEL_IDLE_TTL - (_clock() - _last_used)
        if has_model:
            if remaining > 0:
                reschedule = remaining
            else:
                unloaded = await await_thread_completion(_unload_model_sync)
                if unloaded:
                    logger.info(
                        "say: TTS 模型空闲超过 {} 秒，已卸载释放内存",
                        MODEL_IDLE_TTL,
                    )
                else:
                    with _MODEL_LOCK:
                        if _MODEL is not None:
                            reschedule = max(
                                0.0, MODEL_IDLE_TTL - (_clock() - _last_used)
                            )
    finally:
        if _idle_unload_task is asyncio.current_task():
            _idle_unload_task = None
        sem.release()
    if reschedule is not None:
        _schedule_idle_unload(reschedule)


async def _cancel_idle_unload() -> None:
    """Cancel any pending idle-unload timer or task when NoneBot stops."""
    global _idle_timer, _idle_unload_task
    if _idle_timer is not None:
        _idle_timer.cancel()
        _idle_timer = None
    task = _idle_unload_task
    _idle_unload_task = None
    if task is not None and not task.done():
        with suppress(RuntimeError):
            if task.get_loop() is asyncio.get_running_loop():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


try:
    get_driver().on_shutdown(_cancel_idle_unload)
except ValueError:
    pass


def _make_slot_releaser(sem: asyncio.Semaphore):
    def _release_slot(task: "asyncio.Task[None]") -> None:
        """Free the TTS slot only once the inference really ended."""
        sem.release()
        _schedule_idle_unload()
        if not task.cancelled() and task.exception() is not None:  # pragma: no cover
            logger.error("say: 后台推理线程异常退出")

    return _release_slot


async def _synthesize(text: str, instruct: str | None) -> str:
    """Synthesize one reply, or raise ``TimeoutError`` after TTS_TIMEOUT."""
    sem = _get_tts_semaphore()
    await sem.acquire()
    job = _TTSJob()
    worker = asyncio.create_task(
        asyncio.to_thread(_run_tts_job, job, text, instruct)
    )
    worker.add_done_callback(_make_slot_releaser(sem))

    try:
        # shield: a timeout must not cancel the inference itself, only the wait.
        await asyncio.wait_for(asyncio.shield(worker), TTS_TIMEOUT)
    except asyncio.TimeoutError:
        job.abandon()
        logger.warning(
            "say: 合成超过 {} 秒，放弃等待（后台推理结束时自己删音频）", TTS_TIMEOUT
        )
        raise
    except asyncio.CancelledError:
        job.abandon()
        raise

    if job.error is not None:
        raise job.error
    if job.path is None:
        raise RuntimeError("TTS finished without producing an audio file")
    return job.path


async def _speak(
    matcher: Matcher, bot: Bot, event: Event, text: str, instruct: str | None
) -> None:
    """合成一段语音并发出去，中间产物无论成败都清掉。

    三个容易踩的点都在这里收口：
    - TTS 是重 CPU 活，用信号量 + 超时卡住，否则几个人连发 *say 就会把默认
      线程池占满，连 guess 的裁图都跟着排队。超时只停止等待，名额和音频
      交给 _synthesize 收尾。
    - file_path 先初始化成 None。下面每个提前退出的分支都靠 finish() 抛
      FinishedException 离开，一旦它不抛（比如被桩掉），就会带着未绑定的
      名字走到 finally 里，把真正的错误盖成一个 UnboundLocalError。
    - 给用户看的文案里不带 {e}：异常信息里有机器的绝对路径，不该发到群里，
      细节一律只进日志。
    """
    file_path: str | None = None
    try:
        file_path = await _synthesize(text, instruct)
    except asyncio.TimeoutError:
        await matcher.finish("合成超时了，换短一点再试试")
    except Exception:
        logger.exception("say: 生成音频失败")
        await matcher.finish("生成音频失败，请稍后再试")
    try:
        await send_audio(bot, event, file_path)
    except Exception:
        logger.exception("say: 发送音频失败")
        await matcher.finish("发送音频失败，请稍后再试")
    finally:
        if file_path:
            with suppress(OSError):
                os.remove(file_path)


@say.handle()
async def handle_function(
    bot: Bot,
    event: Event,
    arg: Message = CommandArg(),
):
    # Same list as ai / joy; it lives in xiaozu_bot.utils.config.
    if is_group_event(event) and get_group_id(event) in PROHIBITED_GROUPS:
        await react(bot, event, "424")
        await say.finish()
    text = arg.extract_plain_text().strip()
    if len(text) == 0:
        await say.finish("你得在say后面加点东西……")
    # 主人号不再写死成 QQ 号：QQ 适配器下 get_user_id() 是 openid，
    # 数字串对不上，主人自己反而会被 500 字限制拦住。
    if len(text) > 500 and not await SUPERUSER(bot, event):
        await react(bot, event, "424")
        await say.finish("请善待小小卒！")
    # 准备参数
    instruct = "体现稚嫩撒娇的少女声线，说话有点含糊有点夹子音，音色有点沙有点糊，语速较快而有活力，营造刻意卖萌又有点搞怪的听觉效果。"

    await _speak(say, bot, event, text, instruct)
    await say.finish()


@say_instructed.handle()
async def handle_function(
    bot: Bot,
    event: Event,
    arg: Message = CommandArg(),
):
    if not await SUPERUSER(bot, event):
        await react(bot, event, "424")
        return
    # 把指令参数转换成文本和指令参数分开
    parts = arg.extract_plain_text().strip().split(maxsplit=1)
    text = parts[1] if len(parts) > 1 else ""
    instruct = parts[0] if len(parts) > 0 else ""
    if len(text) == 0:
        await say_instructed.finish(
            "两个参数，第一个参数是指令参数，第二个参数是文本内容哦！"
        )
    if len(text) > 1000:
        await react(bot, event, "424")
        await say_instructed.finish("请善待小小卒！")
    await _speak(say_instructed, bot, event, text, instruct)
    await say_instructed.finish()
