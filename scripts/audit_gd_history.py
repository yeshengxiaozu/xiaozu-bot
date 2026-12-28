"""Offline Windows save audit. Only aggregate counters are printed."""

import argparse
import base64
import binascii
import re
import sys
import zlib
from collections import Counter
from pathlib import Path

# Use the standalone streaming reader without initializing NoneBot.
sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "xiaozu_bot/plugins/gdaccount/services"),
)
import save

SESSION = re.compile(rb"([0-9]{1,10}):([0-9x,]+)::[0-9]+:[0-9]+")
TOKEN = re.compile(rb"([0-9]{1,3})(?:x([0-9]{1,9}))?")
LIMIT = 256 * 1024


def history(row):
    if row.get("k133") != "2" or len(row["k146"]) > 2 * LIMIT:
        raise ValueError
    packed = base64.b64decode(
        row["k146"] + "=" * (-len(row["k146"]) % 4), altchars=b"-_", validate=True
    )
    decoder = zlib.decompressobj(31)
    raw = decoder.decompress(packed, LIMIT + 1)
    if len(raw) > LIMIT or not decoder.eof or decoder.unused_data:
        raise ValueError
    starts = []
    wins = 0
    for part in raw.split(b"|"):
        match = SESSION.fullmatch(part)
        if not match:
            raise ValueError
        starts.append(int(match[1]))
        for token in match[2].split(b","):
            item = TOKEN.fullmatch(token)
            if not item or int(item[1]) > 100 or int(item[2] or 1) == 0:
                raise ValueError
            if int(item[1]) == 100:
                wins += int(item[2] or 1)
    return starts, wins


def audit(path):
    if path.stat().st_size > save.MAX_FILE:
        raise ValueError("Save too large")
    counts = Counter()
    save._LEVEL_FIELDS |= {"k133", "k136", "k138", "k139", "k145", "k146"}
    for table, key, row in save.decode(path.read_bytes()):
        if (
            table in ("GS_3", "GS_4")
            and row == "1"
            and save._USER_COIN_KEY.fullmatch(key or "")
        ):
            counts[table] += 1
        if table in ("GS_value", "GS_8") and row == "1":
            match = save._SECRET_COIN_KEY.fullmatch(key or "")
            if match and 1 <= int(match[1]) <= 22:
                counts[table + "_main_slots"] += 1
        if table not in save.TABLES or not row or not row.get("k146"):
            continue
        counts["rows"] += 1
        try:
            starts, wins = history(row)
            total = int(row.get("k145") or 0)
            end = int(row.get("k139") or 0)
        except (ValueError, binascii.Error, zlib.error):
            counts["unsupported"] += 1
            continue
        counts["sessions"] += len(starts)
        if len(starts) > 1:
            counts["multi_session"] += 1
            if starts == sorted(starts, reverse=True):
                counts["newest_first"] += 1
        if not 10**9 <= min(starts) <= max(starts) <= end:
            counts["bad_bounds"] += 1
        if wins != total:
            counts["partial" if wins else "missing"] += 1
        elif wins:
            counts["count_match"] += 1
            if row.get("k23") == "5":
                counts["platform_match"] += 1
            if (min(starts) + 28800) // 86400 == (end + 28800) // 86400:
                counts["same_day_match"] += 1
        else:
            counts["no_marker"] += 1
    return dict(sorted(counts.items()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("save_file", type=Path)
    print(audit(parser.parse_args().save_file))
