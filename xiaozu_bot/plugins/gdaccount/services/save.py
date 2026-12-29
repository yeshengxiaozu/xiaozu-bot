"""Bounded Windows save decoding. Never retain the input tree."""

import base64
import codecs
import gzip
import io
import re
import time
import zlib
from html import unescape as _xml_unescape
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


_WIN_PREFIXES = frozenset({"c", "n", "d", "g", "demon", "gdemon", "ddemon"})
_CLEAN_XML_BYTES_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x80-\xff]|&#|&$")


def number(value, maximum=2147483647):
    if (
        type(value) is str
        and 0 < len(value) <= 10
        and value.isascii()
        and value.isdigit()
    ):
        num = int(value)
        if num <= maximum:
            return num
    return None


class _BoundedXML:
    """Limit decompression and tolerate stray non-UTF-8 bytes in text."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.remaining = MAX_XML
        self.decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
        self.tail = ""
        self._first = True

    def read(self, size):
        while True:
            chunk = self.stream.read(min(size, self.remaining + 1))
            self.remaining -= len(chunk)
            if self.remaining < 0:
                raise ValueError("Invalid XML size or encoding")
            final = not chunk
            # Fast path: pure clean ASCII chunk with no numeric refs or pending state.
            if (
                chunk
                and not self._first
                and not self.tail
                and self.decoder.getstate() == (b"", 0)
                and _CLEAN_XML_BYTES_RE.search(chunk) is None
            ):
                return chunk
            self._first = False
            text = self.tail + self.decoder.decode(chunk, final=final)
            self.tail = ""
            if not final and "&" in text[-12:]:
                trailing = _TRAILING_NUM_REF.search(text)
                if trailing:
                    self.tail = trailing.group(0)
                    text = text[: trailing.start()]
            if not text and not final:
                continue
            if _ILLEGAL_XML_CHARS.search(text) is not None:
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
        self._buf_pos = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = 65536
        avail = len(self._buf) - self._buf_pos
        while avail < size and self._pos < self._end:
            if self._buf_pos >= len(self._buf):
                self._buf.clear()
                self._buf_pos = 0
            elif self._buf_pos >= 65536:
                del self._buf[: self._buf_pos]
                self._buf_pos = 0
            # 131072 is divisible by 4 so non-final chunks decode without carryover.
            step = min(131072, self._end - self._pos)
            chunk = bytes(self._view[self._pos : self._pos + step]).translate(XOR)
            self._pos += step
            if b"=" in chunk:
                raise ValueError("Invalid base64 padding")
            if self._pos == self._end and len(chunk) % 4:
                chunk += b"=" * (-len(chunk) % 4)
            decoded = base64.b64decode(chunk, altchars=b"-_", validate=True)
            self._buf.extend(decoded)
            avail += len(decoded)
        start = self._buf_pos
        stop = min(len(self._buf), start + size)
        out = bytes(self._buf[start:stop])
        self._buf_pos = stop
        if self._buf_pos >= len(self._buf):
            self._buf.clear()
            self._buf_pos = 0
        return out

    def close(self) -> None:
        if not self.closed:
            self._buf.clear()
            self._buf_pos = 0
            self._view.release()
            super().close()


def _entries(stream):
    """Stream top-level scalars and selected tables directly via Expat.

    Avoids building ElementTree nodes and skips character data for unneeded
    blobs such as k4 (level string), k128/k131 (platformer saves), and death
    tracker logs.
    """
    depth = 0
    root_seen = False
    section = None
    in_selected = False
    in_table = False
    key = None
    in_level_dict = False
    row = None
    field_key = None
    field_count = 0
    capture = False
    acc = ""
    out = []

    selected_sections = _SELECTED_SECTIONS
    tables = TABLES
    doc_fields = _DOC_FIELDS
    level_fields = _LEVEL_FIELDS

    def start(tag, _attrs):
        nonlocal depth, root_seen, in_level_dict, row, field_key, field_count, capture, acc
        depth += 1
        if depth > 128:
            raise ValueError("Excessive XML nesting")
        if depth == 5:
            if in_level_dict:
                if field_count & 1 == 0:
                    if tag not in {"k", "key"}:
                        raise ValueError("Invalid key")
                    capture = True
                    acc = ""
                elif field_key in level_fields:
                    capture = True
                    acc = ""
                else:
                    capture = False
            else:
                capture = False
            return
        if depth == 4:
            if in_selected:
                if key is None:
                    if tag not in {"k", "key"}:
                        raise ValueError("Invalid table key")
                    capture = True
                    acc = ""
                elif in_table:
                    if tag in {"d", "dict"}:
                        in_level_dict = True
                        row = {}
                        field_key = None
                        field_count = 0
                    else:
                        in_level_dict = False
                    capture = False
                else:
                    capture = True
                    acc = ""
            else:
                capture = False
            return
        if depth == 3:
            if section is None:
                if tag not in {"k", "key"}:
                    raise ValueError("Invalid key")
                capture = True
                acc = ""
            elif section in doc_fields:
                capture = True
                acc = ""
            else:
                capture = False
            return
        if depth == 2:
            if root_seen or (tag not in {"dict", "d"}):
                raise ValueError("Invalid root dictionary")
            root_seen = True
            return
        if depth == 1:
            if tag != "plist":
                raise ValueError("Invalid plist")
            return
        capture = False

    def chars(data):
        nonlocal acc
        if capture:
            acc = data if not acc else acc + data

    def end(tag):
        nonlocal depth, section, in_selected, in_table, key, in_level_dict, row, field_key, field_count, capture, acc
        d = depth
        depth = d - 1
        if d == 5:
            if in_level_dict:
                text = acc or None
                capture = False
                acc = ""
                if field_count & 1 == 0:
                    field_key = text
                else:
                    fk = field_key
                    if fk == "k2":
                        if tag in {"s", "string"}:
                            row[fk] = clean_level_name(text)
                    elif fk in level_fields:
                        row[fk] = "1" if (tag in {"t", "true"}) else text
                    field_key = None
                field_count += 1
            return
        if d == 4:
            if in_selected:
                text = acc or None
                capture = False
                acc = ""
                if key is None:
                    if not text:
                        raise ValueError("Invalid table key")
                    key = text
                else:
                    if in_table:
                        if in_level_dict:
                            if field_count & 1:
                                raise ValueError("Invalid dictionary")
                            out.append((section, key, row))
                        in_level_dict = False
                        row = None
                        field_key = None
                        field_count = 0
                    else:
                        out.append((section, key, "1" if (tag in {"t", "true"}) else text))
                    key = None
            return
        if d == 3:
            text = acc or None
            capture = False
            acc = ""
            if section is None:
                if not text:
                    raise ValueError("Invalid key")
                section = text
                in_selected = text in selected_sections
                in_table = text in tables
            else:
                if in_selected:
                    if key is not None or (tag not in {"d", "dict"}):
                        raise ValueError("Invalid table")
                    out.append((section, None, None))
                elif section in doc_fields:
                    out.append((None, section, "1" if (tag in {"t", "true"}) else text))
                section = None
                in_selected = False
                in_table = False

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


# Bounded memory cap for one-shot fast path (covers ~80+ MiB 2.209 saves on a 16 GB host
# while capping extreme gzip-bomb expansion; larger XMLs stream via Expat at ~64 KiB working set).
_FAST_MAX_RAW = 128 << 20
_FAST_MAX_XML = 384 << 20
_FAST_TAG_RE = re.compile(r"<(/?)([A-Za-z_][A-Za-z0-9_:-]*)(\s*/?)>")
_FAST_PLIST_OPEN_RE = re.compile(r"<plist(?:\s+[A-Za-z0-9_:-]+=\"[^\"]*\")*\s*>")
_FAST_KV_FLAT_RE = re.compile(
    r"<(k|key)>([^<&]+)</\1>\s*"
    r"(?:<(t|true|f|false|s|string|i|integer|r|real)\s*/>|"
    r"<(s|string|i|integer|r|real|t|true|f|false)>([^<]*)</\4>)"
)
_FAST_STRICT_LEVEL_PAIR_RE = re.compile(
    r"\s*<(k|key)>([^<&]+)</\1>\s*"
    r"(?:<(t|true|f|false|s|string|i|integer|r|real)\s*/>|"
    r"<(s|string|i|integer|r|real|t|true|f|false)>([^<]*)</\4>)"
)
_FAST_SIMPLE_ENTITY_RE = re.compile(r"&(?:amp|lt|gt|quot|apos);")


def _fast_unescape(val: str) -> str | None:
    if "&" not in val:
        return val
    # Reject numeric refs or unknown entities -> fall back to Expat.
    if "&#" in val:
        return None
    cleaned = _FAST_SIMPLE_ENTITY_RE.sub("", val)
    if "&" in cleaned:
        return None
    return _xml_unescape(val)


def _skip_fast_element(text: str, pos: int) -> int | None:
    """Advance past one balanced XML element starting at pos; return end offset or None."""
    start = pos
    m = _FAST_TAG_RE.match(text, pos)
    if m is None or m.group(1) == "/":
        return None
    if m.group(3).rstrip().endswith("/"):
        return m.end()
    depth = 1
    cur = m.end()
    stack = [m.group(2)]
    while depth > 0:
        nxt = text.find("<", cur)
        if nxt < 0:
            return None
        tm = _FAST_TAG_RE.match(text, nxt)
        if tm is None:
            return None
        cur = tm.end()
        if tm.group(1) == "/":
            if not stack or stack[-1] != tm.group(2):
                return None
            stack.pop()
            depth -= 1
        elif not tm.group(3).rstrip().endswith("/"):
            depth += 1
            if depth > 120:
                return None
            stack.append(tm.group(2))
    # Any unescaped '&' inside skipped text must be validated by Expat.
    if "&" in text[start:cur] and _fast_unescape(text[start:cur]) is None:
        return None
    return cur


def _try_fast_parse_xml(xml_bytes: bytes):
    """C-regex fast-path for clean standard GD plist XML.

    Returns list of (section, key, value) entries identical to _entries(), or None
    to fall back to streaming Expat on any malformed, non-UTF-8, entity, or edge-case XML.
    """
    if not xml_bytes or len(xml_bytes) > MAX_XML:
        return None
    if b"<!" in xml_bytes or b"&#" in xml_bytes:
        return None
    if _CLEAN_XML_BYTES_RE.search(xml_bytes) is not None:
        # Allow valid UTF-8 without C0 controls / noncharacters, else fall back to Expat.
        try:
            text = xml_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
        if _ILLEGAL_XML_CHARS.search(text) is not None:
            return None
    else:
        text = xml_bytes.decode("ascii")

    n = len(text)
    pos = 0
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    if text.startswith("<?", pos):
        end_pi = text.find("?>", pos + 2)
        if end_pi < 0:
            return None
        pos = end_pi + 2
        while pos < n and text[pos] in " \t\r\n":
            pos += 1

    m_plist = _FAST_PLIST_OPEN_RE.match(text, pos)
    if m_plist is None:
        return None
    pos = m_plist.end()
    while pos < n and text[pos] in " \t\r\n":
        pos += 1

    m_root = _FAST_TAG_RE.match(text, pos)
    if m_root is None or m_root.group(1) or m_root.group(2) not in ("dict", "d") or m_root.group(3).rstrip().endswith("/"):
        return None
    root_tag = m_root.group(2)
    pos = m_root.end()

    out = []
    selected_sections = _SELECTED_SECTIONS
    tables = TABLES
    doc_fields = _DOC_FIELDS
    level_fields = _LEVEL_FIELDS
    fast_tag_match = _FAST_TAG_RE.match
    kv_flat_match = _FAST_KV_FLAT_RE.match
    strict_pair_match = _FAST_STRICT_LEVEL_PAIR_RE.match

    while pos < n:
        while pos < n and text[pos] in " \t\r\n":
            pos += 1
        if text.startswith("</", pos):
            cm = fast_tag_match(text, pos)
            if cm is None or cm.group(2) != root_tag:
                return None
            pos = cm.end()
            break
        # Read top-level <k>...</k>
        km = fast_tag_match(text, pos)
        if km is None or km.group(1) or km.group(2) not in ("k", "key") or km.group(3).rstrip().endswith("/"):
            return None
        k_end = text.find("<", km.end())
        if k_end < 0:
            return None
        sec = text[km.end() : k_end]
        if not sec or "&" in sec:
            return None
        kclose = fast_tag_match(text, k_end)
        if kclose is None or not kclose.group(1) or kclose.group(2) != km.group(2):
            return None
        pos = kclose.end()
        while pos < n and text[pos] in " \t\r\n":
            pos += 1

        if sec in doc_fields:
            vm = fast_tag_match(text, pos)
            if vm is None or vm.group(1):
                return None
            vtag = vm.group(2)
            if vm.group(3).rstrip().endswith("/"):
                pos = vm.end()
                out.append((None, sec, "1" if vtag in ("t", "true") else None))
            else:
                if vtag in ("d", "dict", "a", "array"):
                    return None
                v_end = text.find("<", vm.end())
                if v_end < 0:
                    return None
                vraw = text[vm.end() : v_end]
                vclose = fast_tag_match(text, v_end)
                if vclose is None or not vclose.group(1) or vclose.group(2) != vtag:
                    return None
                pos = vclose.end()
                val = _fast_unescape(vraw)
                if val is None:
                    return None
                out.append((None, sec, "1" if vtag in ("t", "true") else (val or None)))
            continue

        if sec not in selected_sections:
            nxt = _skip_fast_element(text, pos)
            if nxt is None:
                return None
            pos = nxt
            continue

        # Selected table: must be <d> or <dict>
        tm = fast_tag_match(text, pos)
        if tm is None or tm.group(1) or tm.group(2) not in ("d", "dict"):
            return None
        tbl_tag = tm.group(2)
        if tm.group(3).rstrip().endswith("/"):
            pos = tm.end()
            out.append((sec, None, None))
            continue
        pos = tm.end()

        if sec not in tables:
            # Flat table: GS_value, GS_completed, GS_3, GS_4, GS_8
            while pos < n:
                while pos < n and text[pos] in " \t\r\n":
                    pos += 1
                if text.startswith("</", pos):
                    ct = fast_tag_match(text, pos)
                    if ct is None or ct.group(2) != tbl_tag:
                        return None
                    pos = ct.end()
                    break
                fm = kv_flat_match(text, pos)
                if fm is None:
                    return None
                pos = fm.end()
                fk = fm.group(2)
                st = fm.group(3)
                if st is not None:
                    out.append((sec, fk, "1" if st in ("t", "true") else None))
                else:
                    vt = fm.group(4)
                    vv = _fast_unescape(fm.group(5))
                    if vv is None:
                        return None
                    out.append((sec, fk, "1" if vt in ("t", "true") else (vv or None)))
            out.append((sec, None, None))
            continue

        # Level table: GLM_01, GLM_03, GLM_10, GLM_16
        while pos < n:
            while pos < n and text[pos] in " \t\r\n":
                pos += 1
            if text.startswith("</", pos):
                ct = fast_tag_match(text, pos)
                if ct is None or ct.group(2) != tbl_tag:
                    return None
                pos = ct.end()
                break
            lk = fast_tag_match(text, pos)
            if lk is None or lk.group(1) or lk.group(2) not in ("k", "key") or lk.group(3).rstrip().endswith("/"):
                return None
            lk_end = text.find("<", lk.end())
            if lk_end < 0:
                return None
            raw_id = text[lk.end() : lk_end]
            if not raw_id or "&" in raw_id:
                return None
            lkc = fast_tag_match(text, lk_end)
            if lkc is None or not lkc.group(1) or lkc.group(2) != lk.group(2):
                return None
            pos = lkc.end()
            while pos < n and text[pos] in " \t\r\n":
                pos += 1

            rm = fast_tag_match(text, pos)
            if rm is None or rm.group(1):
                return None
            rtag = rm.group(2)
            if rtag not in ("d", "dict"):
                nxt = _skip_fast_element(text, pos)
                if nxt is None:
                    return None
                pos = nxt
                continue
            if rm.group(3).rstrip().endswith("/"):
                pos = rm.end()
                out.append((sec, raw_id, {}))
                continue
            # Find matching closing </d> or </dict> (level dicts rarely contain nested dicts;
            # if a nested <d>/<dict> appears, fall back to _skip_fast_element).
            body_start = rm.end()
            close_marker = f"</{rtag}>"
            body_end = text.find(close_marker, body_start)
            if body_end < 0:
                return None
            if (
                text.find("<d", body_start, body_end) >= 0
                or text.find("<a", body_start, body_end) >= 0
            ):
                # Nested dict/array inside level entry -> fall back to Expat for exact depth/pairing checks.
                return None
            pos = body_end + len(close_marker)
            row = {}
            # Strictly consume every <k>..</k><val>..</val> pair from body_start..body_end;
            # any malformed tag, mismatched close tag, attribute, or bare '&' falls back to Expat.
            bpos = body_start
            while bpos < body_end:
                fm = strict_pair_match(text, bpos, body_end)
                if fm is None:
                    while bpos < body_end and text[bpos] in " \t\r\n":
                        bpos += 1
                    if bpos == body_end:
                        break
                    return None
                bpos = fm.end()
                fk = fm.group(2)
                st = fm.group(3)
                if st is not None:
                    if fk in level_fields and fk != "k2":
                        row[fk] = "1" if st in ("t", "true") else None
                else:
                    vraw = fm.group(5)
                    if "&" in vraw:
                        vv = _fast_unescape(vraw)
                        if vv is None:
                            return None
                    else:
                        vv = vraw
                    if fk == "k2":
                        if fm.group(4) in ("s", "string"):
                            row[fk] = clean_level_name(vv or None)
                    elif fk in level_fields:
                        row[fk] = "1" if fm.group(4) in ("t", "true") else (vv or None)
            out.append((sec, raw_id, row))
        out.append((sec, None, None))

    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    cp = fast_tag_match(text, pos)
    if cp is None or not cp.group(1) or cp.group(2) != "plist":
        return None
    pos = cp.end()
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    if pos != n:
        return None
    return out


def _decompress_bounded(raw: bytes) -> bytes | None:
    """Fast one-shot XOR+Base64+gzip decode for saves within _FAST_MAX_RAW / _FAST_MAX_XML."""
    if len(raw) > _FAST_MAX_RAW:
        return None
    view = memoryview(raw)
    end = len(view)
    while end > 0 and view[end - 1] == 0:
        end -= 1
    while end > 0 and view[end - 1] in _TRIM_PRE_XOR:
        end -= 1
    if end == 0:
        return None
    # Peek first 4096 base64 chars (~3 KiB compressed) so DOCTYPE/ENTITY saves
    # stream directly via Expat without allocating full uncompressed XML.
    peek_len = min(4096, end)
    peek_b64 = bytes(view[:peek_len]).translate(XOR)
    if b"=" in peek_b64:
        raise ValueError("Invalid base64 padding")
    if peek_len == end and len(peek_b64) % 4:
        peek_b64 += b"=" * (-len(peek_b64) % 4)
    peek_gz = base64.b64decode(peek_b64, altchars=b"-_", validate=True)
    peek_inf = zlib.decompressobj(31)
    peek_xml = peek_inf.decompress(peek_gz, 65536)
    if b"<!" in peek_xml or b"&#" in peek_xml:
        return None
    if peek_len == end and peek_inf.eof and not peek_inf.unused_data and not peek_inf.unconsumed_tail:
        return peek_xml
    del peek_b64, peek_gz, peek_inf, peek_xml

    xored = bytes(view[:end]).translate(XOR)
    view.release()
    if b"=" in xored:
        raise ValueError("Invalid base64 padding")
    if len(xored) % 4:
        xored += b"=" * (-len(xored) % 4)
    compressed = base64.b64decode(xored, altchars=b"-_", validate=True)
    del xored
    fast_cap = min(MAX_XML, _FAST_MAX_XML)
    inflater = zlib.decompressobj(31)
    xml_bytes = inflater.decompress(compressed, fast_cap + 1)
    del compressed
    if len(xml_bytes) > fast_cap:
        # Exceeds fast-path memory cap (or MAX_XML): stream via bounded Expat instead.
        return None
    if not inflater.eof or inflater.unused_data:
        return None
    return xml_bytes


def decode(raw):
    if not raw or len(raw) > MAX_FILE:
        raise ValueError("Invalid size")
    try:
        xml_bytes = _decompress_bounded(raw)
    except (ValueError, zlib.error):
        xml_bytes = None
    if xml_bytes is not None:
        fast = _try_fast_parse_xml(xml_bytes)
        if fast is not None:
            yield from fast
            return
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
    pb = row.get("k88")
    deltas = None
    if pb and len(pb) <= 512:
        trimmed = pb[:-1] if pb[-1] == "," else pb
        if trimmed:
            parts = trimmed.split(",")
            ok = True
            parsed_deltas = []
            for tok in parts:
                if not (0 < len(tok) <= 3 and tok.isascii() and tok.isdigit()):
                    ok = False
                    break
                parsed_deltas.append(int(tok))
            if ok:
                deltas = parsed_deltas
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
    parts = key.split("_")
    nparts = len(parts)
    if nparts not in {2, 3}:
        return
    p0, p1 = parts[0], parts[1]
    if (
        not (0 < len(p0) <= 10 and p0[0] != "0" and p0.isascii() and p0.isdigit())
        or p1 not in ("1", "2", "3")
    ):
        return
    if nparts == 2:
        source = "normal"
    else:
        p2 = parts[2]
        if p2 == "g":
            source = "gauntlet"
        elif 0 < len(p2) <= 10 and p2[0] != "0" and p2.isascii() and p2.isdigit():
            source = _timely_source(int(p2))
        else:
            return
    bucket.setdefault(f"online:{int(p0)}", {}).setdefault(source, set()).add(int(p1))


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
            if value == "1" and key:
                sep = key.find("_")
                if sep > 0:
                    pref = key[:sep]
                    rest = key[sep + 1 :]
                    if (
                        pref in _WIN_PREFIXES
                        and 0 < len(rest) <= 10
                        and rest.isascii()
                        and rest.isdigit()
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
