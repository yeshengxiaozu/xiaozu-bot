"""Bounded Windows save decoding. Never retain the input tree."""

import base64
import gzip
import io
import re
import time

from defusedxml import ElementTree

MAX_FILE = 32 << 20
MAX_XML = 128 << 20
STATS = {
    "stars": "6",
    "moons": "28",
    "demons": "5",
    "secret_coins": "8",
    "user_coins": "12",
    "diamonds": "13",
}
TABLES = {
    "GLM_01": "official",
    "GLM_03": "normal",
    "GLM_10": "timely",
    "GLM_16": "gauntlet",
}
XOR = bytes(i ^ 11 for i in range(256))


def number(value, maximum=2147483647):
    if (
        isinstance(value, str)
        and re.fullmatch(r"[0-9]{1,10}", value)
        and int(value) <= maximum
    ):
        return int(value)
    return None


def pairs(node):
    if node is None:
        return
    if node.tag not in ("dict", "d") or len(node) % 2:
        raise ValueError("Invalid dictionary")
    for i in range(0, len(node), 2):
        if node[i].tag not in ("k", "key"):
            raise ValueError("Invalid key")
        yield node[i].text, node[i + 1]


def fields(node):
    return {
        key: "1" if item.tag in ("t", "true") else item.text
        for key, item in pairs(node)
    }


def decode(raw):
    if not raw or len(raw) > MAX_FILE:
        raise ValueError("Invalid size")
    encoded = raw.rstrip(b"\0").translate(XOR)
    packed = base64.b64decode(
        encoded.rstrip(b"=\0\r\n") + b"=" * (-len(encoded.rstrip(b"=\0\r\n")) % 4),
        altchars=b"-_",
        validate=True,
    )
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
        xml = stream.read(MAX_XML + 1)
    if (
        len(xml) > MAX_XML
        or b"\0" in xml
        or b"<!ENTITY" in xml
        or xml.count(b"<") > 3000000
    ):
        raise ValueError("Unsafe XML")
    # Force UTF-8 before parsing to prevent alternate encodings bypassing checks.
    root = ElementTree.fromstring(xml.decode("utf-8-sig"))
    if root.tag != "plist" or len(root) != 1:
        raise ValueError("Invalid plist")
    return dict(pairs(root[0]))


def detail(row, kind, raw_id, wins):
    attempts = number(row.get("k18"))
    if not attempts:
        return None
    level = number(row.get("k1") or (raw_id if kind != "timely" else None))
    if not level or (kind == "official" and level > 22):
        return None
    namespace = "official" if kind == "official" else "online"
    source = "normal" if kind == "official" else kind
    prefix = {"normal": "c", "gauntlet": "g", "official": "n", "timely": "d"}[kind]
    lookup = level
    if kind == "timely":
        lookup = number(row.get("k74")) or number(raw_id)
        if not lookup:
            return None
        origin = (
            "event" if lookup >= 200000 else "weekly" if lookup >= 100000 else "daily"
        )
        source = f"{origin}:{lookup}"
    normal = number(row.get("k19"), 100)
    demon = {"normal": "demon", "gauntlet": "gdemon", "timely": "ddemon"}.get(kind)
    completed = (
        normal == 100
        or f"{prefix}_{lookup}" in wins
        or (bool(demon) and row.get("k25") == "1" and f"{demon}_{lookup}" in wins)
    )
    pb = row.get("k88") or ""
    deltas = None
    if pb and len(pb) <= 512 and re.fullmatch(r"[0-9]{1,3}(,[0-9]{1,3})*,?", pb):
        deltas = [int(x) for x in pb.rstrip(",").split(",")]
    return (
        f"{namespace}:{level}",
        source,
        {
            "attempts": attempts,
            "completed": completed,
            "normal_percent": normal,
            "practice_percent": number(row.get("k20"), 100),
            "progress_deltas": deltas,
        },
    )


def parse(raw):
    doc = decode(raw)

    def value(key):
        return doc[key].text if key in doc else None

    aid = number(value("GJA_003")) or None
    username = value("GJA_001") or value("playerName") or ""
    if not re.fullmatch(r"[A-Za-z0-9_ -]{0,32}", username):
        raise ValueError("Invalid username")
    stats = fields(doc.get("GS_value"))
    if (
        not any(key in stats for key in STATS.values())
        or not TABLES.keys() & doc.keys()
    ):
        raise ValueError("Missing save data")
    wins = {key for key, v in fields(doc.get("GS_completed")).items() if v == "1"}
    levels = {}
    for table, kind in TABLES.items():
        for raw_id, node in pairs(doc.get(table)):
            if node.tag not in ("d", "dict"):
                continue
            result = detail(fields(node), kind, raw_id, wins)
            if result:
                key, source, item = result
                record = levels.setdefault(key, {"sources": {}})
                record["sources"][source] = item
    for record in levels.values():
        sources = record["sources"]
        completed = sorted(
            {key.split(":")[0] for key, item in sources.items() if item["completed"]}
        )
        record.update(
            completed=bool(completed),
            completed_sources=completed,
            normal_percent=sources.get("normal", {}).get("normal_percent"),
            practice_percent=max(
                (
                    r["practice_percent"]
                    for r in sources.values()
                    if r["practice_percent"] is not None
                ),
                default=None,
            ),
        )
    return {
        "account": {
            "account_id": aid,
            "player_id": number(value("playerUserID")),
            "username": username,
        },
        "snapshot": {
            "source": "file",
            "imported_at": int(time.time()),
        },
        "stats": {name: number(stats.get(key)) for name, key in STATS.items()},
        "levels": levels,
    }
