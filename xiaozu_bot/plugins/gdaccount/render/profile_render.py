"""B2 profile card. Call render() on a worker thread."""

from __future__ import annotations

from functools import lru_cache
from io import BytesIO
from math import ceil, isqrt
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

from ...gdlevelsearch.api import official_levels
from ...gdlevelsearch.render import iconrender
from ...gdlevelsearch.render.icons import FORMS
from ...gdlevelsearch.render.theme import DEMON_DIFFICULTY, RES_DIR
from ..models import read_model
from ..models.profile_model import (
    DEMON_DIFFICULTIES,
    NON_DEMON_BUCKETS,
    FocusLevelCard,
    ProfileViewModel,
    log_bar_width,
)

WIDTH = 1440
INK = "#19161b"
MUTED = "#55505a"
GREEN = "#007c5d"
ACTIVITY_HEIGHT = 214
PINK = "#fa769f"
BG = "#ffebf2"
MARGIN = 28
GAP = 22
INNER = WIDTH - 2 * MARGIN
HALF = (INNER - 20) // 2
RESAMPLE = Image.Resampling.LANCZOS


@lru_cache(maxsize=96)
def _font(size, display, cjk):
    if cjk:
        for path in ("C:/Windows/Fonts/msyh.ttc", "/System/Library/Fonts/PingFang.ttc",
                     "/System/Library/Fonts/STHeiti Medium.ttc",
                     "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
            if Path(path).is_file():
                return ImageFont.truetype(path, size)
    return ImageFont.truetype(str(RES_DIR / ("PUSAB.TTF" if display else "ARIAL.TTF")), size)


def _draw_outlined_text(draw, x, y, text, font, color, anchor, outline):
    """Rasterize text once on a tight bbox and dilate with an exact circular kernel."""
    bbox = draw.textbbox((0, 0), text, font=font, anchor=anchor)
    x0, y0, x1, y1 = bbox
    bw = max(1, x1 - x0)
    bh = max(1, y1 - y0)
    glyph = Image.new("L", (bw, bh), 0)
    ImageDraw.Draw(glyph).text((-x0, -y0), text, fill=255, anchor=anchor, font=font)

    # Build 1D horizontal dilations h[0..outline] in O(outline) steps.
    pad_w = bw + 2 * outline
    base_row = Image.new("L", (pad_w, bh), 0)
    base_row.paste(glyph, (outline, 0))
    h_dilated = [base_row]
    for step in range(1, outline + 1):
        prev = h_dilated[-1]
        shifted = Image.new("L", (pad_w, bh), 0)
        shifted.paste(base_row, (-step, 0))
        cur = ImageChops.lighter(prev, shifted)
        shifted2 = Image.new("L", (pad_w, bh), 0)
        shifted2.paste(base_row, (step, 0))
        h_dilated.append(ImageChops.lighter(cur, shifted2))

    # Combine rows vertically with circular radius hx = isqrt(r^2 - dy^2).
    out_h = bh + 2 * outline
    out_mask = Image.new("L", (pad_w, out_h), 0)
    r2 = outline * outline
    for dy in range(-outline, outline + 1):
        hx = isqrt(r2 - dy * dy)
        ty = outline + dy
        row_band = out_mask.crop((0, ty, pad_w, ty + bh))
        out_mask.paste(ImageChops.lighter(row_band, h_dilated[hx]), (0, ty))

    draw.bitmap((x + x0 - outline, y + y0 - outline), out_mask, fill=INK)
    draw.bitmap((x + x0, y + y0), glyph, fill=color)


def _label(draw, x, y, text, size, width, color=INK, anchor="lm", display=True, outline=0):
    text = " ".join(str(text).split())[:180] or "--"
    cjk = any(ord(ch) > 255 for ch in text)
    display = display and text.isascii()
    for pt in range(size, min(20, size) - 1, -1):
        font = _font(pt, display, cjk)
        if font.getlength(text) <= width:
            break
    if font.getlength(text) > width:
        while text and font.getlength(text + "...") > width:
            text = text[:-1]
        text += "..."
    if outline:
        _draw_outlined_text(draw, x, y, text, font, color, anchor, outline)
    else:
        stroke = 0 if display else 1
        draw.text((x, y), text, fill=color, anchor=anchor, font=font,
                  stroke_width=stroke, stroke_fill=color)


@lru_cache(maxsize=256)
def _rounded_mask(w: int, h: int, radius: int) -> Image.Image:
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, 255)
    return mask


@lru_cache(maxsize=256)
def _vehicle_icon(resource: str, icon_id: int, c1, c2, glow, gc, w: int, h: int):
    src = iconrender.get_icon_from_cols(resource, icon_id, c1, c2, glow, gc)
    if src is None:
        return None
    bbox = src.getbbox()
    if not bbox:
        return None
    return ImageOps.contain(src.crop(bbox), (w, h), RESAMPLE)


def _paste(canvas, src, x, y, w, h):
    icon = ImageOps.contain(src, (w, h), RESAMPLE)
    canvas.paste(icon, (round(x - icon.width / 2), round(y - icon.height / 2)), icon)


@lru_cache(maxsize=256)
def _asset_scaled(name: str, w: int, h: int) -> Image.Image:
    return ImageOps.contain(_asset(name), (w, h), RESAMPLE)


@lru_cache(maxsize=64)
def _local_icon_scaled(name: str, w: int, h: int) -> Image.Image:
    return ImageOps.contain(_local_icon(name), (w, h), RESAMPLE)


def _paste_cached(canvas, icon: Image.Image, x, y) -> None:
    canvas.paste(icon, (round(x - icon.width / 2), round(y - icon.height / 2)), icon)


@lru_cache(maxsize=64)
def _asset(name):
    with Image.open(RES_DIR / name) as src:
        image = src.convert("RGBA")
    if name.startswith("diffIcon/"):
        image = image.crop((0, 0, image.width, 235))
    return image.crop(image.getbbox())


def _face(index):
    return _asset(f"diffIcon/diffIcon_{index}.png")


@lru_cache(maxsize=16)
def _local_icon(name: str):
    path = Path(__file__).resolve().parents[1] / "resources" / name
    with Image.open(path) as src:
        image = src.convert("RGBA")
    bbox = image.getbbox()
    return image.crop(bbox) if bbox else image


def _star():
    return _local_icon("GJ_bigStar_noShadow_001.png")


def _subtitle_items(player) -> list[tuple[str, str]]:
    """Build ordered (icon_file, label) pairs for the header subtitle row."""
    items: list[tuple[str, str]] = []
    if player.global_rank and player.global_rank > 0:
        items.append(("rank.png", f"#{player.global_rank:,}"))
    stats = player.stats or {}
    for key, icon in (
        ("secret_coins", "secret_coin.png"),
        ("user_coins", "user_coin.png"),
        ("diamonds", "diamond.png"),
    ):
        value = stats.get(key)
        if value is not None:
            items.append((icon, f"{value:,}"))
    if player.followers and player.followers > 0:
        items.append(("followers.png", f"{player.followers:,}"))
    if player.creator_points and player.creator_points > 0:
        items.append(("creator_points.png", f"{player.creator_points:,}"))
    return items


def _mode(canvas, x, y, mode, size=48):
    icon = _asset_scaled("moon.png", size, size) if mode == "plat" else _local_icon_scaled("GJ_bigStar_noShadow_001.png", size, size)
    _paste_cached(canvas, icon, x, y)


def _panel(draw, x, y, w, h):
    draw.rounded_rectangle((x, y + 6, x + w, y + h + 6), 32, "#efcfdd")
    draw.rounded_rectangle((x, y, x + w, y + h), 32, "#fffdfd", "#f9d9e6", 3)


def _title(draw, y, title, hint=""):
    draw.rounded_rectangle((60, y + 22, 70, y + 54), 5, PINK)
    _label(draw, 86, y + 38, title, 28, 482)
    if hint:
        _label(draw, 1374, y + 38, hint, 24, 780, MUTED, "rm", False)


def _header(canvas, draw, player, height):
    _panel(draw, MARGIN, 24, INNER, height)
    sub_items = _subtitle_items(player)
    has_sub = bool(sub_items)
    top_cy = 78 if has_sub else 86
    x = 1377
    stats = [(key, str(value) if value is not None else "--") for key, value in
             (("demons", player.demons), ("moons", player.moons), ("stars", player.stars))]
    size = 40
    # Reserve room for per-stat icon/gap columns (90px each) and the username.
    max_stats_text = max(200, INNER - 90 * len(stats) - 460)
    while size > 22 and sum(_font(size, True, False).getlength(n) for _, n in stats) > max_stats_text:
        size -= 1
    for key, number in stats:
        if key == "demons":
            _paste(canvas, _face(10), x - 27, top_cy, 53, 53)
        else:
            _mode(canvas, x - 27, top_cy, "plat" if key == "moons" else "classic", 51)
        num_w = ceil(_font(size, True, False).getlength(number))
        _label(draw, x - 68, top_cy, number, size, max(num_w + 4, 80), INK, "rm")
        x -= 90 + num_w
    name_x = 65
    if player.mod_level in (1, 2, 3):
        _paste(canvas, _local_icon(f"mod_{player.mod_level}.png"), name_x + 25, top_cy, 50, 50)
        name_x += 62
    name_w = x - 20 - name_x
    if name_w > 0:
        _label(draw, name_x, top_cy - 2, player.username or "GD Player", 54, name_w, "white", outline=6)
    if has_sub:
        sub_cy = 130
        icon_size = 30
        icon_gap = 8
        item_gap = 28
        sub_pt = 23
        max_sub_w = INNER - 78
        while sub_pt > 18:
            font = _font(sub_pt, False, False)
            total_w = sum(icon_size + icon_gap + font.getlength(text) for _, text in sub_items)
            total_w += item_gap * (len(sub_items) - 1)
            if total_w <= max_sub_w:
                break
            sub_pt -= 1
        font = _font(sub_pt, False, False)
        sx = 66
        for icon_name, text in sub_items:
            _paste(canvas, _local_icon(icon_name), sx + icon_size / 2, sub_cy, icon_size, icon_size)
            tw = ceil(font.getlength(text)) + 2
            _label(draw, sx + icon_size + icon_gap, sub_cy, text, sub_pt, tw, MUTED, display=False)
            sx += icon_size + icon_gap + tw + item_gap
    icons = read_model.normalize_icons(player.icons)
    if height < 200:
        return
    icon_cy = 204 if has_sub else 175
    for i, form in enumerate(FORMS):
        cx = 112 + i * 152
        if icons.get(form.key):
            try:
                img = _vehicle_icon(
                    form.resource, icons[form.key], icons.get("color1"), icons.get("color2"),
                    icons.get("glow"), icons.get("glowColor"), 120, 84,
                )
                if img is not None:
                    _paste_cached(canvas, img, cx, icon_cy)
                    continue
            except (KeyError, ValueError, TypeError, OSError, RuntimeError):
                pass
        _label(draw, cx, icon_cy, "--", 24, 90, "#bcadba", "mm")


def _cover(canvas, images, entry, x, y, w, h, face_dy=None):
    key = official_levels.cover_key(entry.namespace, entry.level_id)
    data = images.get(key)
    thumb = None
    if data:
        try:
            with Image.open(BytesIO(data)) as src:
                thumb = ImageOps.fit(src.convert("RGB"), (w, h), RESAMPLE)
        except (OSError, ValueError):
            pass
    if thumb is None and isinstance(entry, FocusLevelCard):
        thumb = ImageOps.fit(_asset("noThumb.png").convert("RGB"), (w, h), RESAMPLE)
    if thumb is None:
        thumb = Image.new("RGB", (w, h), "#f2e9f3")
        size = round(h * 0.58)
        face = entry.face_index
        if face is None:
            face = 10 + DEMON_DIFFICULTY.get(entry.demon_difficulty, 0)
        _paste(thumb, _face(face),
               w // 2, h // 2 + ((15 if h > 100 else 0) if face_dy is None else face_dy), size, size)
    mask = _rounded_mask(w, h, 18)
    canvas.paste(thumb, (x, y), mask)
    return mask


def _scrim(canvas, mask, x, y, depth=130, peak=200):
    """Darken the bottom of a pasted cover so overlaid text stays readable."""
    w, h = mask.size
    depth = min(depth, h)
    ramp = Image.linear_gradient("L").resize((w, depth)).point(lambda v: v * peak // 255)
    alpha = ImageChops.multiply(ramp, mask.crop((0, h - depth, w, h)))
    canvas.paste(Image.new("RGB", (w, depth), INK), (x, y + h - depth), alpha)


def _row(draw, entry, left, right, cy, large):
    rank = entry.rank_display or ""
    if rank:
        size = 28 if large else 23
        span = min(round((right - left) * 0.47), ceil(_font(size, False, False).getlength(rank)) + 3)
        _label(draw, right, cy, rank, size, span, MUTED, "rm", False)
        right -= span + 18
    _label(draw, left, cy, entry.display_name, 40 if large else 26, right - left)


def _overlay_row(draw, entry, left, right, cy):
    """Hero name row drawn on top of a darkened cover."""
    rank = entry.rank_display or ""
    if rank:
        span = min(round((right - left) * 0.47), ceil(_font(28, False, False).getlength(rank)) + 3)
        _label(draw, right, cy, rank, 28, span, "#ffe3ee", "rm", False, outline=3)
        right -= span + 18
    _label(draw, left, cy, entry.display_name, 40, right - left, "white", outline=5)


# Hardest panel geometry. Offsets are relative to the panel origin and are
# shared by _tops_height() and _tops() so the two cannot drift apart.
TOP_PAD = 13            # cover inset from the panel edge
TOP_EMPTY_H = 80        # "No ranked clears yet" placeholder panel
TOP_MIN_H = 315         # solo panel height and side-layout minimum
TOP_DUAL_COVER_H = 280  # dual hero cover height (about 2.3:1 at half width)
TOP_LIST_GAP = 24       # gap between the dual hero cover and its list
TOP_LIST_STEP = 80      # pitch between ranked list rows
TOP_THUMB_W, TOP_THUMB_H = 126, 70
TOP_NAME_LIFT = 39      # overlaid name row center, measured up from cover bottom


def _tops_height(sections) -> int:
    if not sections:
        return TOP_EMPTY_H
    rows = max(len(s.entries) for s in sections) - 1
    if len(sections) == 2:
        list_h = TOP_LIST_GAP + rows * TOP_LIST_STEP - (TOP_LIST_STEP - TOP_THUMB_H) if rows else 0
        return 2 * TOP_PAD + TOP_DUAL_COVER_H + list_h
    if rows == 0:
        return TOP_MIN_H
    return max(TOP_MIN_H, rows * TOP_LIST_STEP + 2 * TOP_PAD)


def _tag(draw, x, y, mode):
    """Mode pill in the cover's top-left corner, sized to its text."""
    tag = "Classic Hardest" if mode == "classic" else "Plat Hardest"
    text_w = ceil(_font(21, True, False).getlength(tag))
    draw.rounded_rectangle((x + 28, y + 26, x + 56 + text_w, y + 75), 16, "#fff6f9")
    _label(draw, x + 42, y + 50, tag, 21, text_w + 2)


def _tops(canvas, draw, sections, images, y, height):
    if not sections:
        _panel(draw, MARGIN, y, INNER, height)
        _title(draw, y, "Hardest", "No ranked clears yet")
        return
    dual = len(sections) == 2
    for idx, section in enumerate(sections):
        x = MARGIN + idx * (HALF + 20)
        panel_w = HALF if dual else INNER
        _panel(draw, x, y, panel_w, height)
        first = section.entries[0]
        rows = len(section.entries) - 1
        cx, cy = x + TOP_PAD, y + TOP_PAD
        if not dual and rows == 0:
            # Solo: a 16:9 cover on the left, name and rank centered on the right.
            cover_h = height - 2 * TOP_PAD
            cover_w = round(cover_h * 16 / 9)
            _cover(canvas, images, first, cx, cy, cover_w, cover_h)
            _tag(draw, x, y, section.mode)
            left, right, mid = cx + cover_w + 40, x + panel_w - 40, y + height // 2
            rank = first.rank_display or ""
            _label(draw, left, mid - 24 if rank else mid, first.display_name, 48, right - left)
            if rank:
                _label(draw, left, mid + 32, rank, 30, right - left, MUTED, display=False)
            continue
        # Dual / side list: the hero fills its column width and the name row is
        # overlaid on a darkened cover bottom instead of taking its own row.
        cover_h = TOP_DUAL_COVER_H if dual else height - 2 * TOP_PAD
        mask = _cover(canvas, images, first, cx, cy, HALF - 2 * TOP_PAD, cover_h, face_dy=0)
        _scrim(canvas, mask, cx, cy)
        _tag(draw, x, y, section.mode)
        _overlay_row(draw, first, x + 34, x + HALF - 34, cy + cover_h - TOP_NAME_LIFT)
        if not dual and rows:
            draw.line((x + HALF + 8, y + 22, x + HALF + 8, y + height - 22), "#f7dbe6", 3)
        list_top = cy + cover_h + TOP_LIST_GAP + TOP_THUMB_H // 2
        for n, entry in enumerate(section.entries[1:]):
            if dual:
                left, row_cy = x + 22, list_top + n * TOP_LIST_STEP
            else:
                left = x + HALF + 28
                row_cy = y + height // 2 + round((n - (rows - 1) / 2) * TOP_LIST_STEP)
            _cover(canvas, images, entry, left, row_cy - TOP_THUMB_H // 2, TOP_THUMB_W, TOP_THUMB_H)
            _label(draw, left + 143, row_cy, f"#{entry.position}", 21, 48, MUTED)
            _row(draw, entry, left + 202, x + panel_w - 24, row_cy, False)


def _legend(draw, y):
    _label(draw, 406, y + 38, "+ 7 Days", 24, 178, GREEN)


def _activity(canvas, draw, cards, images, y):
    _panel(draw, MARGIN, y, INNER, ACTIVITY_HEIGHT)
    _title(draw, y, "Last 7 Days")
    _legend(draw, y)
    for index, card in enumerate(cards):
        x = 52 + 682 * index
        right = x + (634 if len(cards) == 2 else 1318)
        left = x + 204
        _cover(canvas, images, card, x, y + 78, 184, 110)
        pb = card.normal_pb if card.show_pb_bar else None
        cy = y + (104 if pb is not None else 133)
        prefix = "≥" if card.is_lower_bound else "+"
        attempts = f"{prefix}{card.attempts_delta:,} Att"
        span = min(218, ceil(_font(23, False, False).getlength(attempts)) + 8)
        _label(draw, right, cy, attempts, 23, span, MUTED, "rm", False)
        _label(draw, left, cy, card.display_name, 28, right - left - span - 12)
        if pb is None:
            continue
        label = f"PB {pb}%"
        bar = right - left - ceil(_font(25, True, False).getlength(label)) - 18
        _label(draw, right, y + 164, label, 25, right - left - bar, anchor="rm")
        for width, fill in ((bar, "#eee9ef"), (round(bar * pb / 100), "#f687ab")):
            if width > 0:
                draw.rounded_rectangle((left, y + 154, left + width, y + 174),
                                       min(10, width // 2), fill)


def _split_hints(section, demon):
    entries = [section.weekly if demon else section.daily, section.gauntlet, section.event]
    if demon:
        entries.append(section.daily)
    hints = []
    for entry in entries:
        if entry.visible:
            value = entry.count if entry.verifiable else f"{entry.resolved_count}+"
            hints.append(f"{entry.key.title()}  {value}")
    if demon:
        pending = section.classic.unclassified + section.plat.unclassified
        if pending:
            hints.append(f"Unclassified  {pending}")
    elif not section.metadata_complete:
        hints.append("Partial")
    return "     /     ".join(hints)


def _split(canvas, draw, section, y, demon, activity, legend):
    _panel(draw, MARGIN, y, INNER, 300)
    _title(draw, y, "Demon Split" if demon else "Non-Demons", _split_hints(section, demon))
    if activity and legend:
        _legend(draw, y)
    keys = DEMON_DIFFICULTIES if demon else NON_DEMON_BUCKETS
    faces = (11, 12, 13, 14, 15) if demon else (1, 2, 3, 4, 6, 8)
    step = 1236 / (len(keys) + 1)
    for i in range(len(keys) + 1):
        cx = round(157 + (i + 0.5) * step)
        if i == len(keys):
            _label(draw, cx, y + 99, "All", 30, 120, MUTED, "mm")
        else:
            _paste(canvas, _face(faces[i]), cx, y + 98, 88, 72)
    for idx, row in enumerate((section.classic, section.plat)):
        cy = y + 177 + 76 * idx
        draw.rounded_rectangle((50, cy - 35, 1390, cy + 35), 17,
                               "#fff6df" if idx == 0 else "#eaf5ff")
        _mode(canvas, 106, cy, row.mode)
        gains = [(row.deltas or {}).get(key, 0) for key in keys] + [row.all_delta or 0]
        show = activity and section.delta_visible and any(n > 0 for n in gains)
        for i, value in enumerate([row.counts[key] for key in keys] + [row.all]):
            color = INK if i < len(keys) else ("#a05100" if idx == 0 else "#1e6096")
            cx = round(157 + (i + 0.5) * step)
            _label(draw, cx, cy - 12 if show else cy, value, 35 if show else 36, step - 12, color, "mm")
            if show and gains[i] > 0:
                _label(draw, cx, cy + 20, f"+{gains[i]}", 23, step - 12, GREEN, "mm", False)


def _tiers(canvas, draw, section, y):
    _panel(draw, MARGIN, y, INNER, 337)
    _title(draw, y, "GDDL Tier Split",
           f"{section.tiered_total} tiered clears    /    Max T{section.max_tier}")
    slot = 1352 // section.column_count
    col_w = min(440, slot)
    left = (WIDTH - slot * section.column_count) // 2
    for col, cells in enumerate(section.columns):
        x = left + slot * col + 8
        for row, cell in enumerate(cells):
            cy = y + 100 + row * 51
            if 1 <= cell.tier <= 39:
                _paste_cached(canvas, _asset_scaled(f"tiers/tier_{cell.tier}.png", 46, 46), x + 23, cy)
            else:
                _label(draw, x + 23, cy, cell.tier, 20, 44, MUTED, "mm")
            span = col_w - 66
            bar = log_bar_width(cell.count, section.max_cell_count, span)
            if bar:
                tone = "#e5def8" if cell.tier <= 5 else "#f0d3f0" if cell.tier <= 10 else (
                    "#ffcfc4" if cell.tier <= 20 else "#fbdcc7" if cell.tier <= 30 else "#efbfdc"
                )
                # Keep positive pills wide enough to enclose the digit at high max_cell_count.
                min_pill = ceil(_font(28, True, False).getlength(str(cell.count))) + 14
                bar_w = min(span, max(bar, min_pill))
                draw.rounded_rectangle((x + 56, cy - 18, x + 56 + bar_w, cy + 18), min(8, bar_w // 2), tone)
            _label(draw, x + 62, cy, cell.count, 28, span - 8, "#a79fa8" if cell.is_zero else INK)


def _collection(canvas, draw, section, y, height):
    _panel(draw, MARGIN, y, INNER, height)
    _title(draw, y, "Collection")
    for i, item in enumerate(section.items):
        x, cy = 52 + 682 * (i % 2), y + 104 + 66 * (i // 2)
        _mode(canvas, x + 22, cy, item.mode, 42)
        _paste(canvas, _face(10 + DEMON_DIFFICULTY[item.difficulty]), x + 87, cy, 62, 52)
        for ratio, fill in ((1, "#eee9ef"), (item.ratio, "#ffb334" if item.mode == "classic" else "#6abfff")):
            draw.rounded_rectangle((x + 144, cy - 12, x + 144 + round(208 * ratio), cy + 12), 12, fill)
        _label(draw, x + 367, cy, f"{item.completed} / {item.denominator}", 23, 151, MUTED, display=False)
        percent = "100%" if item.is_complete else f"{min(99.9, item.percent):.1f}%"
        _label(draw, x + 634, cy, percent, 26, 112, anchor="rm")


def render(
    model: ProfileViewModel, images: dict[int, bytes] | None = None, *, show_activity: bool = False,
) -> bytes:
    """Activity is opt-in and requires an eligible precomputed view."""
    activity = show_activity and model.history_gate.eligible
    cards = model.last_7_days.cards[:2] if activity and model.last_7_days.visible else ()
    legend = model.seven_day_legend_anchor
    sections = [s for s in (model.top.classic, model.top.plat) if s.visible and s.entries]
    show_top = bool(sections) or model.header.source_kind != "online"
    top_h = _tops_height(sections)
    heights = [top_h] if show_top else []
    if cards:
        heights.append(ACTIVITY_HEIGHT)
    if model.demon_split.visible:
        heights.append(300)
    if model.non_demon_split.visible:
        heights.append(300)
    if model.gddl_tier_split.visible:
        heights.append(337)
    collection_h = 81 + 66 * ceil(len(model.collection.items) / 2)
    if model.collection.visible:
        heights.append(collection_h)
    has_icons = any(model.header.icons.get(f.key) for f in FORMS)
    has_sub = bool(_subtitle_items(model.header))
    header_h = (236 if has_sub else 204) if has_icons else (156 if has_sub else 120)
    height = 24 + header_h + sum(h + GAP for h in heights) + 30
    canvas = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(canvas)
    _header(canvas, draw, model.header, header_h)
    y = 24 + header_h + GAP
    if show_top:
        _tops(canvas, draw, sections, images or {}, y, top_h)
        y += top_h + GAP
    if cards:
        _activity(canvas, draw, cards, images or {}, y)
        y += ACTIVITY_HEIGHT + GAP
    if model.demon_split.visible:
        _split(canvas, draw, model.demon_split, y, True, activity, legend == "demon_split")
        y += 300 + GAP
    if model.non_demon_split.visible:
        _split(canvas, draw, model.non_demon_split, y, False, activity, legend == "non_demon_split")
        y += 300 + GAP
    if model.gddl_tier_split.visible:
        _tiers(canvas, draw, model.gddl_tier_split, y)
        y += 337 + GAP
    if model.collection.visible:
        _collection(canvas, draw, model.collection, y, collection_h)
    out = BytesIO()
    canvas.save(out, "JPEG", quality=93, subsampling=0)
    return out.getvalue()
