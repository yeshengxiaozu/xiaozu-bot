#!/usr/bin/env python3
"""Cross-check level names in the four sheet snapshots against the live names.

Run this file from the project root::

    python scripts/audit_level_names.py
    python scripts/audit_level_names.py --check-live
    python scripts/audit_level_names.py --check-live --md temp/level_name_audit.md

Comparison rules:

1. The names already written into the JSON snapshots are compared, i.e. after
   ``FRUITY_LEVELS_*`` mapping and ``.strip()``. A new mapping key has to match
   the raw sheet cell, so look at the sheet before pasting the suggestion.
2. GDDL is the reference, but GDDL keeps the trailing spaces the Game returns
   ('gardening map ', 'Vanish  ') and the scraper strips them, so a
   whitespace-only difference is not a defect and is counted separately.
3. A row whose id is in the GDDL snapshot is paired with that exact level, so
   the reported GDDL name belongs to the same level, not just a similar string.
4. With ``--check-live`` boomlings answers only for rows the GDDL snapshot
   cannot resolve, and every answer is cached in ``temp/`` so repeated runs do
   not hit boomlings again. Asking for all 5.5k rows would get this IP rate
   limited; the snapshot already covers everything that is indexed.

Categories:

- ``match``  identical after strip     (ignored)
- ``space``  differ only in whitespace (ignored, the scraper strips it)
- ``diff``   id paired with GDDL, names differ (case-only is flagged)
- ``lag``    id not in the GDDL snapshot, GDDL name unknown
- ``no-id``  row has no id at all; the name cannot be verified by id

Only ``no-id`` and a wrong-creator ``diff`` break features. A plain spelling
difference never does: boomlings search ignores case, so the id resolves and
every render/search path uses the id afterwards.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

DEFAULT_DATA_DIRS = (
    Path("xiaozu_bot/plugins/gdlevelsearch/data"),
    Path("xiaozu-bot/xiaozu_bot/plugins/gdlevelsearch/data"),
)
CONSTANTS = Path("xiaozu_bot/plugins/gdlevelsearch/updater/jobs/constants.py")

# sheet name -> (snapshot file, FRUITY_LEVELS table in updater/jobs/constants.py)
SHEETS = (
    ("NLW", "nlw_levels.json", "FRUITY_LEVELS_NLW"),
    ("IDS", "ids_levels.json", "FRUITY_LEVELS_IDS"),
    ("HDS", "hds_levels.json", "FRUITY_LEVELS_HDS"),
    ("LW", "lw_levels.json", None),
)

LIVE_INTERVAL = 0.5
# Boomlings rate-limits hard and we share one egress IP with the bot, so every
# answer is cached forever and only ids the snapshot cannot resolve are queried.
LIVE_CACHE = Path("temp/level_name_live_cache.json")
SUGGEST_CUTOFF = 0.7
MORE_SUFFIX = re.compile(r"(?:,?\s*(?:and|&|\+)\s*more)\s*$", re.IGNORECASE)
CREATOR_SPLIT = re.compile(r"\s*(?:,|&|\+|\band\b)\s*", re.IGNORECASE)


def collapse(text: object) -> str:
    """Collapse every whitespace run; GDDL and the Game both carry stray spaces."""
    return " ".join(str(text or "").split())


def creator_parts(value: object) -> list[str]:
    text = MORE_SUFFIX.sub("", collapse(value).casefold())
    return [part for part in (p.strip() for p in CREATOR_SPLIT.split(text)) if part]


def creators_overlap(sheet_creator: object, game_creator: object) -> bool:
    for left in creator_parts(sheet_creator):
        for right in creator_parts(game_creator):
            if left == right or (len(left) >= 4 and left in right) \
                    or (len(right) >= 4 and right in left):
                return True
    return False


def resolve_data_dir(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit)
        if not path.is_dir():
            raise SystemExit(f"数据目录不存在：{path}")
        return path
    for candidate in DEFAULT_DATA_DIRS:
        if candidate.is_dir():
            return candidate
    raise SystemExit("找不到数据目录，用 --data-dir 指定")


def load_gddl(data_dir: Path):
    payload = json.loads((data_dir / "gddl_levels.json").read_text(encoding="utf-8"))
    by_id: dict[str, str] = {}
    by_name: dict[str, list[str]] = {}
    for row in payload["levels"]:
        name = row.get("name") or ""
        level_id = str(row.get("id") or "").strip()
        if level_id:
            by_id[level_id] = name
        by_name.setdefault(collapse(name), []).append(name)
    return by_id, by_name


def load_levels(data_dir: Path, filename: str) -> list[dict]:
    payload = json.loads((data_dir / filename).read_text(encoding="utf-8"))
    return payload.get("levels", payload if isinstance(payload, list) else [])


def load_fruity(path: Path) -> dict[str, dict[str, str]]:
    """Load constants.py by path to avoid the nonebot-dependent package init."""
    if not path.is_file():
        return {}
    module: dict[str, object] = {}
    # exec on a repo-local constants module: importing it normally would pull in
    # the nonebot-dependent package __init__, and this script runs standalone.
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module)  # noqa: S102
    return {name: module.get(name, {})  # type: ignore[arg-type]
            for _, _, name in SHEETS if name}


def load_live_cache() -> dict:
    if LIVE_CACHE.is_file():
        try:
            return json.loads(LIVE_CACHE.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"  ! 线上缓存读不出来（{exc}），本轮当空处理", file=sys.stderr)
    return {}


def save_live_cache(cache: dict) -> None:
    LIVE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    LIVE_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                          encoding="utf-8")


def gdapi_module():
    """Import the plugin's gdapi without running gdlevelsearch/__init__.py."""
    if "_gdapi" not in globals():
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _bootstrap

        globals()["_gdapi"] = _bootstrap.import_submodule("api.gdapi")
    return globals()["_gdapi"]


def query_by_id(level_id: str):
    try:
        level = gdapi_module().get_level_by_id(int(level_id))
    except Exception as exc:  # network / parse / block
        print(f"  ! boomlings 按 id {level_id} 查询失败：{type(exc).__name__}: {exc}",
              file=sys.stderr)
        return None
    if level is None:
        return None
    return {"name": level.level_name, "creator": level.creator_name,
            "id": str(level.level_id)}


def query_by_name(name: str) -> list[dict]:
    """What the metadata matcher would find for this row, minus the paging."""
    try:
        results = gdapi_module().search_levels_by_name(name)
    except Exception as exc:
        print(f"  ! boomlings 按名 {name!r} 查询失败：{type(exc).__name__}: {exc}",
              file=sys.stderr)
        return []
    exact = [lvl for lvl in results if collapse(lvl.level_name) == collapse(name)]
    return [{"name": lvl.level_name, "creator": lvl.creator_name,
             "id": str(lvl.level_id)} for lvl in exact]


def classify(sheet: str, level: dict, gddl_by_id, gddl_by_name) -> dict:
    name = str(level.get("name") or "")
    raw_id = level.get("id")
    # id 0 is a tombstone ("this level does not exist"), not a missing id;
    # `or ""` would swallow it because 0 is falsy.
    level_id = "" if raw_id is None or raw_id == "" else str(raw_id).strip()
    row = {"sheet": sheet, "name": name, "id": level_id,
           "creator": level.get("creator"), "gddl": "", "live": "",
           "live_creator": "", "live_id": "", "note": ""}

    if level_id == "0":
        row.update(kind="tombstone", note="墓碑 id 0，故意的")
        return row

    if not collapse(name):
        # A whitespace-only name is a real GD level name (id 123696966), not a
        # scraper bug, but nothing can ever match it by name.
        row.update(kind="blank", note="关卡名本身只有空格，线上实测如此")
        return row

    gddl_name = gddl_by_id.get(level_id) if level_id else None
    if gddl_name is not None:
        row["gddl"] = gddl_name
        if name == gddl_name:
            row["kind"] = "match"
        elif collapse(name) == collapse(gddl_name):
            row["kind"] = "space"
        else:
            row["kind"] = "diff"
            row["case_only"] = collapse(name).casefold() == collapse(gddl_name).casefold()
        return row

    if collapse(name) in gddl_by_name:
        row["kind"] = "match"
        row["gddl"] = " / ".join(gddl_by_name[collapse(name)])
        return row

    row["kind"] = "lag" if level_id else "no-id"
    matches = difflib.get_close_matches(collapse(name), list(gddl_by_name),
                                        n=3, cutoff=SUGGEST_CUTOFF)
    row["gddl"] = " / ".join(collapse(gddl_by_name[m][0]) for m in matches)
    return row


def verify_live(row: dict, cache: dict, offline: bool) -> None:
    """Fill the boomlings verdict for one row, cache first, network only on miss."""
    row["checked"] = True
    key = f"id:{row['id']}" if row["id"] else f"name:{collapse(row['name'])}"
    hit = cache.get(key)

    if hit is None:
        if offline:
            row["note"] = "缓存里没有，下次 --check-live 会补查"
            return
        if row["id"]:
            answer = query_by_id(row["id"])
            time.sleep(LIVE_INTERVAL)
            if answer is None:
                row["note"] = "线上查不到这个 id"
                return
            cache[key] = hit = answer
        else:
            answers = query_by_name(row["name"])
            time.sleep(LIVE_INTERVAL)
            hit = {"count": len(answers)}
            if answers:
                hit.update({k: answers[0][k] for k in ("name", "creator", "id")})
                if len(answers) > 1:
                    hit["others"] = answers[1:]
            cache[key] = hit

    row["live"] = hit.get("name", "")
    row["live_creator"] = hit.get("creator", "")
    row["live_id"] = hit.get("id", "") or row["id"]

    if not row["id"]:
        count = hit.get("count", 1)
        if not count:
            row["note"] = "按名字也搜不到同名恶魔关"
        elif creators_overlap(row["creator"], row["live_creator"]):
            row["note"] = f"按名字搜到 {count} 条同名，作者对得上"
        else:
            row["note"] = f"按名字搜到 {count} 条同名，作者都对不上"
        return
    if row["creator"] and row["live_creator"] \
            and not creators_overlap(row["creator"], row["live_creator"]):
        row["note"] = "**id 指向的作者对不上**"


def collect(data_dir: Path, fruity: dict[str, dict[str, str]],
            check_live: bool, offline: bool = False):
    gddl_by_id, gddl_by_name = load_gddl(data_dir)
    cache = load_live_cache() if check_live else {}
    rows: list[dict] = []
    counts: dict[str, Counter] = {}
    # name -> every real name it is attached to. Two different levels can carry
    # the same sheet name ("Sound of Infinity" vs "Sound Of Infinity"), and one
    # FRUITY key cannot map both, so those names must stay untouched.
    refs: dict[tuple[str, str], set[str]] = {}
    for sheet, filename, const_name in SHEETS:
        levels = load_levels(data_dir, filename)
        counts[sheet] = Counter()
        for level in levels:
            row = classify(sheet, level, gddl_by_id, gddl_by_name)
            counts[sheet][row["kind"]] += 1
            if row["id"] and row["id"] != "0":
                ref = gddl_by_id.get(row["id"]) \
                    or (cache.get(f"id:{row['id']}") or {}).get("name")
                if ref:
                    refs.setdefault((sheet, row["name"]), set()).add(collapse(ref))
            if row["kind"] in ("match", "space"):
                continue
            mapping = (fruity.get(const_name) or {}) if const_name else {}
            row["from_raw"] = next(
                (key for key, value in mapping.items()
                 if value.strip() == row["name"]), "")
            if check_live and row["kind"] not in ("blank", "tombstone"):
                verify_live(row, cache, offline)
            rows.append(row)
    ambiguous = {key for key, values in refs.items() if len(values) > 1}
    for row in rows:
        if (row["sheet"], row["name"]) in ambiguous:
            row["ambiguous"] = True
            row["note"] = "同名但指向不同关卡，FRUITY 区分不了"
    if check_live:
        save_live_cache(cache)
    return rows, counts


def target_name(row: dict) -> str:
    """The name this row should be mapped to, taken from the trusted source."""
    live = collapse(row["live"])
    if row.get("checked") and not live:
        return ""  # boomlings found nothing; a fuzzy GDDL guess is not evidence
    if live:
        suspicious = "作者对不上" in row["note"]
        same_ignoring_case = live.casefold() == collapse(row["name"]).casefold()
        # A renamed uploader account is not a name mismatch; only distrust the
        # live name when the id points at a level with a different name too.
        return "" if suspicious and not same_ignoring_case else live
    gddl = collapse(row["gddl"])
    return "" if "/" in gddl else gddl


def display_name(row: dict) -> str:
    if collapse(row["name"]):
        return row["name"]
    spaces = len(row["live"]) or len(row["name"])
    return f"（空白，线上是 {spaces} 个空格）"


def suggestion(row: dict) -> str:
    if row.get("ambiguous"):
        return ""
    target = target_name(row).strip()
    if not target or target == collapse(row["name"]):
        return ""
    return f"'{row['name']}': '{target}',"


def render_md(rows: list[dict], counts: dict[str, Counter], check_live: bool) -> str:
    lines: list[str] = []
    add = lines.append
    add("# Sheet 关卡名 vs 线上（boomlings / GDDL）关卡名")
    add("")
    add("按 `strip()` 后的快照名比较；GDDL 自带的首尾空格不计为差异。")
    add("")
    add("| Sheet | 总关卡 | 一致 | 仅空白差异 | 实质差异 | GDDL 未收录 | 墓碑 id 0 | 缺 id |")
    add("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for sheet, _, _ in SHEETS:
        c = counts[sheet]
        add(f"| {sheet} | {sum(c.values())} | {c['match']} | {c['space']} | "
            f"{c['diff']} | {c['lag']} | {c['tombstone']} | {c['no-id']} |")
    add("")

    for sheet, _, _ in SHEETS:
        block = sorted((r for r in rows if r["sheet"] == sheet),
                       key=lambda r: (r["kind"] != "diff", r["name"].casefold()))
        if not block:
            continue
        add(f"## {sheet}")
        add("")
        if check_live:
            add("| # | 快照名 | id | GDDL 名 | 线上名 | 线上作者 | 现有映射键 | 建议 | 备注 |")
            add("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        else:
            add("| # | 快照名 | id | GDDL 名 | 现有映射键 | 建议 | 备注 |")
            add("| --- | --- | --- | --- | --- | --- | --- |")
        for index, row in enumerate(block, 1):
            name = display_name(row)
            if row.get("case_only"):
                name += "（仅大小写）"
            cells = [f"| {index} | {name} | {row['id'] or '**无 id**'} | "
                     f"{collapse(row['gddl']) or '—'} |"]
            if check_live:
                cells.append(f" {collapse(row['live']) or '—'} | "
                             f"{row['live_creator'] or '—'} |")
            cells.append(f" {row['from_raw'] or '—'} | {suggestion(row) or '—'} | "
                         f"{row['note'] or '—'} |")
            add("".join(cells))
        add("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", help="数据目录，默认用 gdlevelsearch/data")
    parser.add_argument("--md", help="把完整报告写到这个路径")
    parser.add_argument("--json", help="把原始明细写到这个路径")
    parser.add_argument("--check-live", action="store_true",
                        help="用 boomlings 补查本地缓存里还没有的关卡名")
    parser.add_argument("--offline", action="store_true",
                        help="只读缓存，绝不发请求")
    args = parser.parse_args()

    data_dir = resolve_data_dir(args.data_dir)
    fruity = load_fruity(CONSTANTS)
    rows, counts = collect(data_dir, fruity, args.check_live, args.offline)

    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(
            json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.md:
        Path(args.md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.md).write_text(render_md(rows, counts, args.check_live),
                                 encoding="utf-8")
        print(f"报告已写入 {args.md}")

    total = sum(sum(c.values()) for c in counts.values())
    noisy = sum(c["match"] + c["space"] for c in counts.values())
    blank = sum(c["blank"] for c in counts.values())
    tomb = sum(c["tombstone"] for c in counts.values())
    print(f"{total} 关，一致/仅空白 {noisy}，需要看 {len(rows)} 条"
          f"（空名 {blank}、墓碑 {tomb}）")
    for sheet, _, _ in SHEETS:
        c = counts[sheet]
        print(f"  {sheet}: diff={c['diff']} lag={c['lag']} tombstone={c['tombstone']} "
              f"no-id={c['no-id']} space={c['space']}")
    risky = [r for r in rows
             if any(k in r["note"] for k in ("对不上", "搜不到", "缓存里没有"))]
    print(f"  有风险/待查的 {len(risky)} 条")
    for row in risky:
        print(f"    {row['sheet']} {row['name']!r} id={row['id'] or '-'} "
              f"-> {row['note']}")


if __name__ == "__main__":
    main()
