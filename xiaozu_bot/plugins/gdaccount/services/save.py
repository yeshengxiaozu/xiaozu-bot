"""Bounded Windows save decoding. Never retain the input tree."""

import base64
import codecs
import gzip
import io
import re
import time
from xml.parsers import expat

from defusedxml import ElementTree
from defusedxml.common import EntitiesForbidden, ExternalReferenceForbidden

from ..models.read_model import clean_level_name, original_name

# Generous caps sized for a 16 GB host: streaming XOR/base64/gzip/Expat keeps
# parser working set tiny so transient peak is ~1x MAX_FILE (the download buffer).
MAX_FILE = 128 << 20
MAX_XML = 1 << 30
# XML 1.0 forbids C0 controls (except tab/LF/CR) and noncharacters U+FFFE/U+FFFF.
_ILLEGAL_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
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
# Pre-XOR byte values that decode to b"=\0\r\n" so trailing trim stays zero-copy.
_TRIM_PRE_XOR = frozenset(b ^ 11 for b in b"=\0\r\n")
_LEVEL_FIELDS = frozenset(
    {"k1", "k2", "k18", "k19", "k20", "k23", "k25", "k26", "k74", "k76", "k88"}
)
_DEMON_DIFF_CODES = {
    0: "Hard",
    3: "Easy",
    4: "Medium",
    5: "Insane",
    6: "Extreme",
}
_DOC_FIELDS = frozenset({"GJA_001", "GJA_003", "playerName", "playerUserID"})
_SELECTED_SECTIONS = frozenset(
    TABLES.keys() | {"GS_value", "GS_completed", "GS_3", "GS_4", "GS_8"}
)
_USER_COIN_KEY = re.compile(r"^([1-9][0-9]{0,9})_([1-3])(?:_(g|[1-9][0-9]{0,9}))?$")
_SECRET_COIN_KEY = re.compile(r"^unique_([1-9][0-9]?)_([1-3])$")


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
            if self.remaining < 0:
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


class _XorBase64Stream(io.RawIOBase):
    """Stream XOR(11) + URL-safe base64 decoding in fixed chunks without full copies."""

    def __init__(self, raw) -> None:
        self._view = memoryview(raw)
        end = len(self._view)
        while end > 0 and self._view[end - 1] == 0:
            end -= 1
        while end > 0 and self._view[end - 1] in _TRIM_PRE_XOR:
            end -= 1
        self._end = end
        self._pos = 0
        self._buf = bytearray()

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = 65536
        while len(self._buf) < size and self._pos < self._end:
            # 65536 is divisible by 4 so non-final chunks decode without carryover.
            step = min(65536, self._end - self._pos)
            chunk = bytes(self._view[self._pos : self._pos + step]).translate(XOR)
            self._pos += step
            if b"=" in chunk:
                raise ValueError("Invalid base64 padding")
            if self._pos == self._end and len(chunk) % 4:
                chunk += b"=" * (-len(chunk) % 4)
            self._buf.extend(base64.b64decode(chunk, altchars=b"-_", validate=True))
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def close(self) -> None:
        if not self.closed:
            self._buf.clear()
            self._view.release()
            super().close()


def _entries(stream):
    """Stream top-level scalars and selected tables directly via Expat.

    Avoids building ElementTree nodes and skips character data for unneeded
    blobs such as k4 (level string), k128/k131 (platformer saves), and death
    tracker logs.
    """
    stack = []
    root_seen = False
    section = None
    key = None
    in_level_dict = False
    row = None
    field_key = None
    field_count = 0
    capture = False
    buf = []
    out = []

    def start(tag, _attrs):
        nonlocal root_seen, in_level_dict, row, field_key, field_count, capture
        stack.append(tag)
        depth = len(stack)
        if depth > 128:
            raise ValueError("Excessive XML nesting")
        if depth == 1:
            if tag != "plist":
                raise ValueError("Invalid plist")
            return
        if depth == 2:
            if root_seen or tag not in ("dict", "d"):
                raise ValueError("Invalid root dictionary")
            root_seen = True
            return
        if depth == 3:
            if section is None:
                if tag not in ("k", "key"):
                    raise ValueError("Invalid key")
                capture = True
                buf.clear()
            elif section in _DOC_FIELDS:
                capture = True
                buf.clear()
            else:
                capture = False
            return
        if depth == 4 and section in _SELECTED_SECTIONS:
            if key is None:
                if tag not in ("k", "key"):
                    raise ValueError("Invalid table key")
                capture = True
                buf.clear()
            elif section in TABLES:
                if tag in ("d", "dict"):
                    in_level_dict = True
                    row = {}
                    field_key = None
                    field_count = 0
                else:
                    in_level_dict = False
                capture = False
            else:
                capture = True
                buf.clear()
            return
        if depth == 5 and in_level_dict:
            if field_count % 2 == 0:
                if tag not in ("k", "key"):
                    raise ValueError("Invalid key")
                capture = True
                buf.clear()
            elif field_key in _LEVEL_FIELDS:
                capture = True
                buf.clear()
            else:
                capture = False
            return
        capture = False

    def chars(data):
        if capture:
            buf.append(data)

    def end(tag):
        nonlocal section, key, in_level_dict, row, field_key, field_count, capture
        depth = len(stack)
        stack.pop()
        if depth == 5 and in_level_dict:
            text = "".join(buf) if buf else None
            capture = False
            buf.clear()
            if field_count % 2 == 0:
                field_key = text
            else:
                if field_key == "k2":
                    if tag in ("s", "string"):
                        row[field_key] = clean_level_name(text)
                elif field_key in _LEVEL_FIELDS:
                    row[field_key] = "1" if tag in ("t", "true") else text
                field_key = None
            field_count += 1
            return
        if depth == 4 and section in _SELECTED_SECTIONS:
            text = "".join(buf) if buf else None
            capture = False
            buf.clear()
            if key is None:
                if not text:
                    raise ValueError("Invalid table key")
                key = text
            else:
                if section in TABLES:
                    if in_level_dict:
                        if field_count % 2:
                            raise ValueError("Invalid dictionary")
                        out.append((section, key, row))
                    in_level_dict = False
                    row = None
                    field_key = None
                    field_count = 0
                else:
                    out.append((section, key, "1" if tag in ("t", "true") else text))
                key = None
            return
        if depth == 3:
            text = "".join(buf) if buf else None
            capture = False
            buf.clear()
            if section is None:
                if not text:
                    raise ValueError("Invalid key")
                section = text
            else:
                if section in _SELECTED_SECTIONS:
                    if key is not None or tag not in ("d", "dict"):
                        raise ValueError("Invalid table")
                    out.append((section, None, None))
                elif section in _DOC_FIELDS:
                    out.append((None, section, "1" if tag in ("t", "true") else text))
                section = None

    def forbid_entity(
        name, is_parameter_entity, value, base, sysid, pubid, notation_name
    ):
        raise EntitiesForbidden(name, value, base, sysid, pubid, notation_name)

    def forbid_unparsed(name, base, sysid, pubid, notation_name):
        raise EntitiesForbidden(name, None, base, sysid, pubid, notation_name)

    def forbid_external(context, base, sysid, pubid):
        raise ExternalReferenceForbidden(context, base, sysid, pubid)

    parser = expat.ParserCreate("utf-8")
    parser.buffer_text = True
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    parser.EntityDeclHandler = forbid_entity
    parser.UnparsedEntityDeclHandler = forbid_unparsed
    parser.ExternalEntityRefHandler = forbid_external

    bounded = _BoundedXML(stream)
    try:
        while True:
            chunk = bounded.read(65536)
            parser.Parse(chunk, not chunk)
            if out:
                yield from out
                out.clear()
            if not chunk:
                break
    except expat.ExpatError as exc:
        err = ElementTree.ParseError(str(exc))
        err.code = exc.code
        err.position = (exc.lineno, exc.offset)
        raise err from exc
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
        with (
            _XorBase64Stream(raw) as b64_stream,
            gzip.GzipFile(fileobj=b64_stream) as stream,
        ):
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
    with (
        _XorBase64Stream(raw) as b64_stream,
        gzip.GzipFile(fileobj=b64_stream) as stream,
    ):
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
    stars = number(row.get("k26"), 255)
    demon_diff = None
    if row.get("k25") == "1" and stars == 10:
        raw_k76 = row.get("k76")
        if raw_k76 is None:
            # GD's DS_Dictionary omits k76 when m_demonDifficulty == 0 (Hard Demon).
            demon_diff = "Hard"
        else:
            code = number(raw_k76, 10)
            demon_diff = _DEMON_DIFF_CODES.get(code)
    return (
        f"{namespace}:{level}",
        source,
        {
            "attempts": attempts,
            "levelName": row.get("k2") if namespace == "online" else None,
            "checks": checks,
            "normal_percent": normal,
            "practice_percent": number(row.get("k20"), 100),
            "progress_deltas": deltas,
            "stars": stars,
            "length": number(row.get("k23"), 5),
            "demon_difficulty": demon_diff,
        },
    )


def _timely_source(slot: int) -> str:
    origin = "event" if slot >= 200000 else "weekly" if slot >= 100000 else "daily"
    return f"{origin}:{slot}"


def _record_user_coin(bucket: dict, key: str | None, value: str | None) -> None:
    if value != "1" or not key:
        return
    match = _USER_COIN_KEY.fullmatch(key)
    if not match:
        return
    level_id = int(match.group(1))
    coin_idx = int(match.group(2))
    suffix = match.group(3)
    if suffix is None:
        source = "normal"
    elif suffix == "g":
        source = "gauntlet"
    else:
        source = _timely_source(int(suffix))
    bucket.setdefault(f"online:{level_id}", {}).setdefault(source, set()).add(coin_idx)


def parse(raw):
    doc = {}
    stats = {}
    wins = set()
    unverified_coins: dict[str, dict[str, set[int]]] = {}
    verified_coins: dict[str, dict[str, set[int]]] = {}
    secret_coins: dict[str, set[int]] = {}
    levels = {}
    cached_names = {}
    has_table = False
    for section, key, value in decode(raw):
        if section is None:
            doc[key] = value

        elif section == "GS_completed":
            if (
                value == "1"
                and key
                and re.fullmatch(r"(?:[cndg]|[gd]?demon)_[0-9]{1,10}", key)
            ):
                wins.add(key)
        elif section == "GS_3":
            _record_user_coin(unverified_coins, key, value)
        elif section == "GS_4":
            _record_user_coin(verified_coins, key, value)
        elif section in ("GS_value", "GS_8"):
            if section == "GS_value" and key in STATS.values():
                stats[key] = value
            if value == "1" and key:
                match = _SECRET_COIN_KEY.fullmatch(key)
                if match:
                    level_num = int(match.group(1))
                    if level_num <= 22:
                        secret_coins.setdefault(f"official:{level_num}", set()).add(
                            int(match.group(2))
                        )
        else:
            has_table = True
            if key is None:
                continue
            kind = TABLES[section]
            result = detail(value, kind, key)
            if not result and kind != "official" and value.get("k2"):
                # A cached row may supply text, never progress or a timely identity.
                original = number(value.get("k1") or (key if kind != "timely" else None))
                if original:
                    cached_names.setdefault(f"online:{original}", value["k2"])
            if result:
                level, source, item = result
                levels.setdefault(level, {"sources": {}})["sources"][source] = item

    if "\ufffd" in (doc.get("GJA_003") or ""):
        raise ValueError("Damaged account ID")
    aid = number(doc.get("GJA_003")) or None
    username = doc.get("GJA_001") or doc.get("playerName") or ""
    if not re.fullmatch(r"[A-Za-z0-9_ -]{0,32}", username):
        raise ValueError("Invalid username")
    if not stats or not has_table:
        raise ValueError("Missing save data")

    # GS_completed and coin tables can occur after any level table.
    for original_key, record in levels.items():
        sources = record["sources"]
        lvl_verified_by_src = verified_coins.get(original_key, {})
        lvl_unverified_by_src = unverified_coins.get(original_key, {})
        lvl_secret = secret_coins.get(original_key, set())
        all_slots: set[int] = set(lvl_secret)
        verified_slots: set[int] = set(lvl_secret)
        for src_key, item in sources.items():
            item["completed"] = (
                not wins.isdisjoint(item.pop("checks")) or item["normal_percent"] == 100
            )
            if original_key.startswith("official:"):
                src_verified = lvl_secret
                src_all = lvl_secret
            else:
                src_verified = lvl_verified_by_src.get(src_key, set())
                src_unverified = lvl_unverified_by_src.get(src_key, set())
                src_all = src_verified | src_unverified
            item["coins"] = len(src_all)
            item["verified_coins"] = len(src_verified)
        for slots in lvl_verified_by_src.values():
            verified_slots.update(slots)
            all_slots.update(slots)
        for slots in lvl_unverified_by_src.values():
            all_slots.update(slots)
        completed = sorted(
            {key.split(":")[0] for key, item in sources.items() if item["completed"]}
        )
        ordered = sorted(
            sources.items(), key=lambda pair: (pair[0] != "normal", pair[0])
        )
        record.update(
            levelName=original_name(record) or cached_names.get(original_key),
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
            coins=len(all_slots),
            verified_coins=len(verified_slots),
            # Prefer normal source metadata while keeping missing values as None.
            stars=next(
                (r["stars"] for _, r in ordered if r["stars"] is not None),
                None,
            ),
            length=next(
                (r["length"] for _, r in ordered if r["length"] is not None),
                None,
            ),
            demon_difficulty=next(
                (
                    r["demon_difficulty"]
                    for _, r in ordered
                    if r.get("demon_difficulty") is not None
                ),
                None,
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
