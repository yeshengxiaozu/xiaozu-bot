"""Bounded Windows save decoding. Never retain the input tree."""

import base64
import codecs
import gzip
import io
import re
import time

from defusedxml import ElementTree

# Generous caps sized for a 16 GB host: raw decode peaks ~3-4x MAX_FILE, while XML is streamed.
MAX_FILE = 128 << 20
MAX_XML = 1 << 30
# XML 1.0 forbids C0 controls (except tab/LF/CR) and noncharacters U+FFFE/U+FFFF.
_ILLEGAL_XML_CHARS = re.compile(r"[\x01-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_INVALID_NUM_REF = re.compile(r"&#(x[0-9a-fA-F]+|[0-9]+);")
# Hold back an incomplete numeric reference across read() boundaries.
_TRAILING_NUM_REF = re.compile(r"&(?:#(?:x[0-9a-fA-F]{0,8}|[0-9]{0,10})?)?$")


def _replace_invalid_num_ref(match):
    token = match.group(1)
    try:
        cp = int(token[1:], 16) if token.startswith(("x", "X")) else int(token, 10)
    except ValueError:
        return "\ufffd"
    if (
        cp in (0x09, 0x0A, 0x0D)
        or 0x20 <= cp <= 0xD7FF
        or 0xE000 <= cp <= 0xFFFD
        or 0x10000 <= cp <= 0x10FFFF
    ):
        return match.group(0)
    return "\ufffd"
_XML_SYNTAX_CHARS = frozenset('<>/&;="\'\x09\x0a\x0d#?!')
_KEY_TAG = re.compile(r"<(?:k|key)>([A-Za-z0-9_]{1,32})</(?:k|key)>")
_SAFE_DEBUG_KEY = re.compile(r"k[0-9]{1,3}|[A-Za-z]+_[0-9]{1,3}")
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


class _BoundedXML:
    """Limit decompression and tolerate stray non-UTF-8 bytes in text."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.remaining = MAX_XML
        self.decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
        self.tail = ""

    def read(self, size):
        while True:
            chunk = self.stream.read(min(size, self.remaining + 1))
            self.remaining -= len(chunk)
            if self.remaining < 0 or b"\0" in chunk:
                raise ValueError("Invalid XML size or encoding")
            final = not chunk
            text = self.tail + self.decoder.decode(chunk, final=final)
            self.tail = ""
            if not final:
                trailing = _TRAILING_NUM_REF.search(text)
                if trailing:
                    self.tail = trailing.group(0)
                    text = text[: trailing.start()]
            if not text and not final:
                continue
            text = _ILLEGAL_XML_CHARS.sub("\ufffd", text)
            if "&#" in text:
                text = _INVALID_NUM_REF.sub(_replace_invalid_num_ref, text)
            return text.encode("utf-8")


def _value(node):
    return "1" if node.tag in ("t", "true") else node.text


def _fields(node):
    if len(node) % 2:
        raise ValueError("Invalid dictionary")
    row = {}
    for i in range(0, len(node), 2):
        if node[i].tag not in ("k", "key"):
            raise ValueError("Invalid key")
        field = node[i].text
        if field in ("k1", "k18", "k19", "k20", "k25", "k74", "k88"):
            row[field] = _value(node[i + 1])
    return row


def _entries(stream):
    """Yield top-level scalars and one child at a time from selected tables."""
    stack = []
    section = key = None
    root_seen = False
    selected = TABLES.keys() | {"GS_value", "GS_completed"}
    for event, node in ElementTree.iterparse(
        _BoundedXML(stream), events=("start", "end")
    ):
        if event == "start":
            stack.append(node)
            if len(stack) > 128:
                raise ValueError("Excessive XML nesting")
            if len(stack) == 1 and node.tag != "plist":
                raise ValueError("Invalid plist")
            if len(stack) == 2:
                if root_seen or node.tag not in ("dict", "d"):
                    raise ValueError("Invalid root dictionary")
                root_seen = True
            continue
        depth = len(stack)
        stack.pop()
        # Retain only the direct fields of the current level until its end.
        if depth == 5 and section in TABLES:
            continue
        if depth == 4 and section in selected:
            if key is None:
                if node.tag not in ("k", "key") or not node.text:
                    raise ValueError("Invalid table key")
                key = node.text
            else:
                if section in TABLES:
                    if node.tag in ("d", "dict"):
                        yield section, key, _fields(node)
                else:
                    yield section, key, _value(node)
                key = None
        elif depth == 3:
            if section is None:
                if node.tag not in ("k", "key") or not node.text:
                    raise ValueError("Invalid key")
                section = node.text
            else:
                if section in selected:
                    if key is not None or node.tag not in ("d", "dict"):
                        raise ValueError("Invalid table")
                    yield section, None, None
                elif section in ("GJA_001", "GJA_003", "playerName", "playerUserID"):
                    yield None, section, _value(node)
                section = None
        if stack:
            stack[-1].remove(node)
        node.clear()
    if not root_seen or section is not None:
        raise ValueError("Invalid plist")


def _mask_xml_char(ch):
    if ch in _XML_SYNTAX_CHARS:
        return {"\t": "\\t", "\n": "\\n", "\r": "\\r"}.get(ch, ch)
    if ch == " ":
        return "_"
    code = ord(ch)
    if code < 0x20 or code >= 0x7F:
        return f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}"
    if "0" <= ch <= "9":
        return "0"
    if ch.isalpha():
        return "a"
    return ch


def parse_error_summary(raw, line, col, radius=16):
    """Return a masked structural window around an XML ParseError position.

    Never returns raw user text or credential fields; masks letters/digits and
    withholds the window entirely when the preceding key looks like an account field.
    """
    if (
        not raw
        or len(raw) > MAX_FILE
        or type(line) is not int
        or type(col) is not int
        or line < 1
        or col < 0
    ):
        return None
    try:
        encoded = raw.rstrip(b"\0").translate(XOR).rstrip(b"=\0\r\n")
        packed = base64.b64decode(
            encoded + b"=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        )
        with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
            bounded = _BoundedXML(stream)
            cur_line = 1
            cur_col = 0
            recent = ""
            start_col = max(0, col - radius)
            end_col = col + radius + 1
            window = []
            while cur_line <= line and cur_col < end_col:
                chunk = bounded.read(65536)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                pos = 0
                if cur_line < line:
                    while cur_line < line:
                        nl = text.find("\n", pos)
                        if nl == -1:
                            recent = (recent + text[pos:])[-2048:]
                            pos = len(text)
                            break
                        recent = (recent + text[pos : nl + 1])[-2048:]
                        pos = nl + 1
                        cur_line += 1
                        cur_col = 0
                if cur_line == line and pos < len(text):
                    seg = text[pos:]
                    nl = seg.find("\n")
                    if nl != -1:
                        seg = seg[: nl + 1]
                    seg_start = cur_col
                    seg_end = cur_col + len(seg)
                    if seg_end > start_col and seg_start < end_col:
                        lo = max(0, start_col - seg_start)
                        hi = min(len(seg), end_col - seg_start)
                        window.append(seg[lo:hi])
                    # Track keys up to the error column so short values right after
                    # a sensitive key (e.g. GJA_002) are still recognized and redacted.
                    prefix_end = max(0, min(len(seg), col - seg_start))
                    recent = (recent + seg[:prefix_end])[-2048:]
                    cur_col = seg_end
            keys = _KEY_TAG.findall(recent)
            last_key = keys[-1] if keys else None
            if last_key and last_key.startswith("GJA_"):
                return f"key={last_key} window=redacted"
            key_label = (
                last_key if last_key and _SAFE_DEBUG_KEY.fullmatch(last_key) else "?"
            )
            joined = "".join(window)
            caret = col - start_col
            masked = []
            for idx, ch in enumerate(joined):
                token = _mask_xml_char(ch)
                masked.append(f"[{token}]" if idx == caret else token)
            if caret >= len(joined):
                masked.append("[EOF]")
            return f"key={key_label} window={''.join(masked)}"
    except Exception:
        return None


def decode(raw):
    if not raw or len(raw) > MAX_FILE:
        raise ValueError("Invalid size")
    encoded = raw.rstrip(b"\0").translate(XOR).rstrip(b"=\0\r\n")
    packed = base64.b64decode(
        encoded + b"=" * (-len(encoded) % 4), altchars=b"-_", validate=True
    )
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
        yield from _entries(stream)


def detail(row, kind, raw_id):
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
    checks = [f"{prefix}_{lookup}"]
    if demon and row.get("k25") == "1":
        checks.append(f"{demon}_{lookup}")
    pb = row.get("k88") or ""
    deltas = None
    if pb and len(pb) <= 512 and re.fullmatch(r"[0-9]{1,3}(,[0-9]{1,3})*,?", pb):
        deltas = [int(x) for x in pb.rstrip(",").split(",")]
    return (
        f"{namespace}:{level}",
        source,
        {
            "attempts": attempts,
            "checks": checks,
            "normal_percent": normal,
            "practice_percent": number(row.get("k20"), 100),
            "progress_deltas": deltas,
        },
    )


def parse(raw):
    doc = {}
    stats = {}
    wins = set()
    levels = {}
    has_table = False
    for section, key, value in decode(raw):
        if section is None:
            doc[key] = value
        elif section == "GS_value":
            if key in STATS.values():
                stats[key] = value
        elif section == "GS_completed":
            if (
                value == "1"
                and key
                and re.fullmatch(r"(?:[cndg]|[gd]?demon)_[0-9]{1,10}", key)
            ):
                wins.add(key)
        else:
            has_table = True
            if key is None:
                continue
            kind = TABLES[section]
            result = detail(value, kind, key)
            if result:
                level, source, item = result
                levels.setdefault(level, {"sources": {}})["sources"][source] = item

    aid = number(doc.get("GJA_003")) or None
    username = doc.get("GJA_001") or doc.get("playerName") or ""
    if not re.fullmatch(r"[A-Za-z0-9_ -]{0,32}", username):
        raise ValueError("Invalid username")
    if not stats or not has_table:
        raise ValueError("Missing save data")

    # GS_completed can occur after any level table.
    for record in levels.values():
        sources = record["sources"]
        for item in sources.values():
            item["completed"] = (
                not wins.isdisjoint(item.pop("checks")) or item["normal_percent"] == 100
            )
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
            "player_id": number(doc.get("playerUserID")),
            "username": username,
        },
        "snapshot": {
            "source": "file",
            "imported_at": int(time.time()),
        },
        "stats": {name: number(stats.get(key)) for name, key in STATS.items()},
        "levels": levels,
    }
