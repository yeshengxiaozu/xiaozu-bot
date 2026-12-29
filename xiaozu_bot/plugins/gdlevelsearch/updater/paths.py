# updater/paths.py

import os
import threading
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path

from nonebot import logger

# Directory containing the gdlevelsearch plugin.
PLUGIN_DIR = Path(__file__).resolve().parent.parent

# The bot reads only complete, published snapshots from this directory.
DATA_DIR = PLUGIN_DIR / "data"

# Write the current run here first, then publish only complete files. This
# prevents a failed metadata stage from replacing the live snapshot.
STAGING_DIR = DATA_DIR / ".staging"

# Files consumed by the bot and therefore eligible for publication.
PUBLISHED_FILES = (
    "gddl_levels.json",
    "nlw_levels.json",
    "ids_levels.json",
    "lw_levels.json",
    "hds_levels.json",
    "idl.json",
    "hdl.json",
    "mdl.json",
    "edl.json",
    "plat_combined.json",
    "nong_index.json",
    "ratedplus.json",
    "rated_plat.json",
    "recent_demons.json",
    "demon_totals.json",
)


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STAGING_DIR.mkdir(parents=True, exist_ok=True)


def staged(name: str) -> Path:
    """Return the staging path for a job output."""
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    return STAGING_DIR / name


def staged_or_published(name: str) -> Path:
    """Prefer this run's output and fall back to the last published snapshot.

    The fallback lets an isolated job rerun while downstream jobs still see
    the previous snapshot for every source that was not refreshed.
    """
    candidate = STAGING_DIR / name
    return candidate if candidate.exists() else DATA_DIR / name


#: Reject a replacement when its record count falls below this ratio.
#: The threshold is intentionally loose and catches only near-empty snapshots.
MIN_KEEP_RATIO = 0.5

#: How many already-published snapshots keep their record count memoized.
_COUNT_CACHE_LIMIT = 16

# Record counts of live snapshots, keyed by (path, mtime, size). The old side
# of the comparison is unchanged between runs, while re-decoding a 10 MB
# snapshot just to take its length costs seconds; a rewritten file gets a new
# key and is parsed again. Staged files are never cached -- they were just
# written, so their count has to prove the write is actually readable.
# publish() can run on a worker thread while the manual command path publishes
# too, so the dict is guarded by a lock; the parse itself stays outside it.
_count_cache: "OrderedDict[tuple[str, int, int], int]" = OrderedDict()
_count_cache_lock = threading.Lock()


def _entry_count(path: Path) -> "int | None":
    """Count the records in a snapshot, returning ``None`` when uncountable.

    Two shapes are in use: a bare list or ``{"levels": [...]}`` for level
    snapshots, and a flat mapping (``nong_index.json``: id -> song data) whose
    keys are the entries. Rows must actually be objects -- a list of strings
    or a mapping of scalars is a parse accident, not a snapshot with N rows --
    and anything else counts as unknown so the caller refuses to publish it
    instead of trusting it.
    """
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        if "levels" in data:
            rows = data["levels"]
        else:
            return len(data) if all(isinstance(v, dict) for v in data.values()) else None
    else:
        return None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    return len(rows)


def _published_entry_count(path: Path) -> "int | None":
    """Return the record count of a live snapshot, memoized by file identity.

    Only readable snapshots are memoized: a parse that failed (locked file,
    truncated write) is retried next time, so the refusal decision stays
    exactly as strict as before.
    """
    try:
        info = path.stat()
    except OSError:
        return _entry_count(path)
    key = (str(path), info.st_mtime_ns, info.st_size)
    with _count_cache_lock:
        cached = _count_cache.get(key)
        if cached is not None:
            _count_cache.move_to_end(key)
            return cached
    count = _entry_count(path)
    if count is not None:
        with _count_cache_lock:
            _count_cache[key] = count
            _count_cache.move_to_end(key)
            while len(_count_cache) > _COUNT_CACHE_LIMIT:
                _count_cache.popitem(last=False)
    return count


def publish(allowed: Iterable[str] | None = None) -> list[str]:
    """Atomically move valid staged outputs into the live data directory.

    ``allowed`` restricts publication to the dependency closures that finished
    cleanly. Files outside it stay in staging, so the live snapshot keeps the
    previous version for a failed branch. ``None`` publishes every staged file
    (the single-job script mode).

    Each file is replaced atomically and the returned list contains the files
    that were actually published.

    Atomicity applies per file, not to the whole set. A process exit between
    replacements can leave a mixed snapshot; rerunning the updater converges
    it to a consistent state.

    A staged file whose record count cannot be determined is never published:
    that is what a truncated or mis-serialized write looks like, and replacing
    a readable snapshot with it would destroy the only good copy. When the old
    count is known, a result below ``MIN_KEEP_RATIO`` of it is rejected too.
    The staged count is always parsed for real; the live count is memoized by
    file identity, so comparing against an unchanged old snapshot is cheap.
    """
    whitelist = None if allowed is None else set(allowed)
    moved: list[str] = []
    for name in PUBLISHED_FILES:
        if whitelist is not None and name not in whitelist:
            continue
        src = STAGING_DIR / name
        if not src.exists():
            continue
        dst = DATA_DIR / name

        new_n = _entry_count(src)
        if new_n is None:
            logger.error(
                f"[UPDATER] 拒绝发布 {name}：新文件读不出条数（格式不对或写了一半）。"
                f"已保留旧数据，新文件留在 staging 里可以自己看一眼。"
            )
            continue

        old_n = _published_entry_count(dst) if dst.exists() else None
        if old_n and new_n < old_n * MIN_KEEP_RATIO:
            logger.error(
                f"[UPDATER] 拒绝发布 {name}：新数据只有 {new_n} 条，"
                f"旧数据有 {old_n} 条（不到 {MIN_KEEP_RATIO:.0%}）。"
                f"多半是上游表格改了格式导致解析失败，"
                f"已保留旧数据，新文件留在 staging 里可以自己看一眼。"
            )
            continue

        try:
            os.replace(src, dst)
        except OSError:
            # One un-replaceable file (locked by a reader on Windows, full
            # disk) must not abort the rest of the batch: the others can still
            # be published, and the rejected name is reported by the caller.
            logger.exception(f"[UPDATER] 替换 {name} 失败，保留旧快照")
            continue
        moved.append(name)
    if moved:
        logger.info(f"[UPDATER] 已发布 {len(moved)} 个文件: {', '.join(moved)}")
    else:
        logger.warning("[UPDATER] staging 里没有可发布的文件")
    return moved


def clear_staging() -> None:
    """Remove staged files before a new update run."""
    if not STAGING_DIR.exists():
        return
    for path in STAGING_DIR.iterdir():
        if path.is_file():
            path.unlink()
