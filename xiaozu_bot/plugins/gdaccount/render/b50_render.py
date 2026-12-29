"""Five-column GD best sheet inspired by maimai DX B50."""

from functools import lru_cache
from io import BytesIO
from math import ceil
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from ...gdlevelsearch.render import iconrender
from ...gdlevelsearch.render.icons import FORMS
from ...gdlevelsearch.render.theme import DEMON_DIFFICULTY, RES_DIR
from ..models import read_model

W = 1600
INK = "#2a2356"
PINK = "#de3d6b"
BLUE = "#3f57d1"
# Deepened arcade tones so white card text stays legible across every tier.
COLORS = {
    "Easy": "#1a9c49",
    "Medium": "#d47a00",
    "Hard": "#2e4fd8",
    "Insane": "#8229d4",
    "Extreme": "#cf1f48",
}

HEADER_TOP = 16
HEADER_H = 168
SECTION_GAP = 22
PILL_H = 46
PILL_GAP = 12
CARD_W, CARD_H = 300, 128
ROW_STEP = 138
EMPTY_H = 76
FOOTER_GAP = 18
FOOTER_H = 36
BOTTOM_PAD = 16


@lru_cache(maxsize=32)
def font(size, display=False, cjk=False):
    if cjk:
        for path in (
            "C:/Windows/Fonts/msyh.ttc",
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        ):
            if Path(path).is_file():
                return ImageFont.truetype(path, size)
    return ImageFont.truetype(
        str(RES_DIR / ("PUSAB.TTF" if display else "ARIAL.TTF")), size
    )


@lru_cache(maxsize=16)
def face(difficulty, size):
    index = DEMON_DIFFICULTY.get(difficulty, 0)
    with Image.open(RES_DIR / "diffIcon" / f"diffIcon_1{index}.png") as src:
        return ImageOps.contain(
            src.convert("RGBA"), (size, size), Image.Resampling.LANCZOS
        )


@lru_cache(maxsize=8)
def _local_icon(name: str, size: int):
    path = Path(__file__).resolve().parents[1] / "resources" / name
    with Image.open(path) as src:
        img = src.convert("RGBA")
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    return ImageOps.contain(img, (size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=4)
def _moon_icon(size: int):
    with Image.open(RES_DIR / "moon.png") as src:
        img = src.convert("RGBA")
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    return ImageOps.contain(img, (size, size), Image.Resampling.LANCZOS)


def _section_content_height(count: int) -> int:
    if count <= 0:
        return EMPTY_H
    rows = ceil(count / 5)
    return rows * CARD_H + (rows - 1) * (ROW_STEP - CARD_H)


def compute_height(old_count: int, new_count: int) -> int:
    b35_h = PILL_H + PILL_GAP + _section_content_height(old_count)
    b15_h = PILL_H + PILL_GAP + _section_content_height(new_count)
    return (
        HEADER_TOP
        + HEADER_H
        + 18
        + b35_h
        + SECTION_GAP
        + b15_h
        + FOOTER_GAP
        + FOOTER_H
        + BOTTOM_PAD
    )


@lru_cache(maxsize=16)
def _backdrop_template(height: int) -> Image.Image:
    ramp = Image.new("RGB", (1, 4))
    ramp.putdata(
        [(142, 154, 255), (147, 218, 255), (170, 248, 224), (255, 218, 238)]
    )
    canvas = ramp.resize((W, height), Image.Resampling.BILINEAR)
    # Pre-render one 48x48 diamond tile and paste across canvas instead of 3,000 draw.polygon calls.
    tile = Image.new("RGBA", (48, 48), (0, 0, 0, 0))
    td = ImageDraw.Draw(tile, "RGBA")
    for cx, cy in ((0, 0), (48, 0), (24, 24), (0, 48), (48, 48)):
        td.polygon([(cx - 3, cy), (cx, cy - 3), (cx + 3, cy), (cx, cy + 3)], "#ffffff58")
    row_strip = Image.new("RGBA", (W, 48), (0, 0, 0, 0))
    for x in range(0, W, 48):
        row_strip.paste(tile, (x, 0))
    for y in range(0, height, 48):
        canvas.paste(row_strip, (0, y), row_strip)
    draw = ImageDraw.Draw(canvas, "RGBA")
    for x in (0, W):
        for r, color in zip(
            (296, 264, 232, 200),
            ("#ff8fbf", "#ffdf80", "#74ffe7", "#ab92ff"),
            strict=True,
        ):
            draw.ellipse((x - r, -r, x + r, r), outline=color, width=32)
    return canvas


def backdrop(height: int):
    return _backdrop_template(height).copy()


@lru_cache(maxsize=4)
def _cover_mask() -> Image.Image:
    mask = Image.new("L", (92, 92), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 91, 91), 8, 255)
    return mask


@lru_cache(maxsize=256)
def _b50_vehicle(resource: str, icon_id: int, c1, c2, glow, gc):
    src = iconrender.get_icon_from_cols(resource, icon_id, c1, c2, glow, gc)
    if src is None:
        return None
    bbox = src.getbbox()
    if not bbox:
        return None
    return ImageOps.contain(src.crop(bbox), (96, 58), Image.Resampling.LANCZOS)


def cover(canvas, x, y, difficulty, data):
    if data:
        try:
            with Image.open(BytesIO(data)) as src:
                thumb = ImageOps.fit(
                    src.convert("RGB"), (92, 92), Image.Resampling.LANCZOS
                )
            canvas.paste(thumb, (x, y), _cover_mask())
            return
        except (OSError, ValueError):
            pass
    icon = face(difficulty, 82)
    canvas.paste(icon, (x + 46 - icon.width // 2, y + 46 - icon.height // 2), icon)


def title(name):
    name = " ".join(name.split())
    if font(20).getlength(name) <= 181:
        return name
    while name and font(20).getlength(name + "...") > 181:
        name = name[:-1]
    return name + "..."


def _shadow_text(draw, xy, text, fill, fnt, anchor="lm", stroke_width=0):
    draw.text(
        (xy[0], xy[1] + 1),
        text,
        "#120e2866",
        fnt,
        anchor=anchor,
        stroke_width=stroke_width,
    )
    draw.text(xy, text, fill, fnt, anchor=anchor, stroke_width=stroke_width)


def card(canvas, draw, x, y, rank, entry, images):
    box = (x, y, x + CARD_W, y + CARD_H)
    color = COLORS.get(entry.difficulty, BLUE)
    # Soft card drop shadow so white frames separate cleanly from the pastel sky.
    draw.rounded_rectangle((x, y + 4, x + CARD_W, y + CARD_H + 4), 14, "#241d4e30")
    draw.rounded_rectangle(box, 14, "#ffffff")
    draw.rounded_rectangle((x + 3, y + 3, x + 297, y + 99), 11, color)
    draw.rectangle((x + 3, y + 84, x + 297, y + 99), color)
    cover(canvas, x + 6, y + 6, entry.difficulty, images.get(entry.level_id))
    _shadow_text(
        draw, (x + 107, y + 18), title(entry.name), "white", font(20), stroke_width=0.4
    )
    draw.line((x + 107, y + 32, x + 290, y + 32), "#ffffffa8", 2)
    value = f"#{entry.position}" if entry.position else f"T{entry.tier:.2f}"
    _shadow_text(draw, (x + 107, y + 55), value, "white", font(31, True))
    source = "AREDL" if entry.position else "GDDL"
    if entry.difficulty == "Extreme" and not entry.position:
        source += "  /  AREDL --"
    _shadow_text(draw, (x + 108, y + 85), source, "white", font(16))
    draw.text((x + 10, y + 114), f"#{rank:02}", color, font(17, True), anchor="lm")
    draw.text((x + 63, y + 114), f"ID {entry.level_id}", INK, font(16), anchor="lm")
    draw.text(
        (x + 264, y + 114), entry.difficulty or "Demon", color, font(16), anchor="rm"
    )
    icon = face(entry.difficulty, 27)
    canvas.paste(icon, (x + 267, y + 100), icon)


def player_bar(canvas, draw, player):
    """Maimai-style nameplate matched to the arcade backdrop and section pills."""
    left, top, right, bottom = 160, HEADER_TOP, W - 160, HEADER_TOP + HEADER_H
    draw.rounded_rectangle((left, top + 6, right, bottom + 6), 26, "#2c347a38")
    draw.rounded_rectangle((left, top, right, bottom), 26, "#f7faffeb", "#566fe3", 4)
    draw.rounded_rectangle(
        (left + 5, top + 5, right - 5, bottom - 5), 22, None, "#ffffffcc", 2
    )

    stats = player.get("stats") or {}
    icons = read_model.normalize_icons(player.get("icons") or {})
    stat_specs = (
        ("demons", "#ffe7ef", "#de4975", "#7a1738"),
        ("moons", "#e6f5ff", "#449be3", "#184f86"),
        ("stars", "#fff6d8", "#dfa124", "#754700"),
    )
    pill_cy = top + 44
    rx = right - 22
    for key, fill, border, text_color in stat_specs:
        number = str(stats[key]) if stats.get(key) is not None else "--"
        num_font = font(28, True)
        num_w = ceil(num_font.getlength(number))
        pill_w = max(112, num_w + 68)
        px0 = rx - pill_w
        draw.rounded_rectangle(
            (px0, pill_cy - 24, rx, pill_cy + 24), 16, fill, border, 2
        )
        if key == "stars":
            badge = _local_icon("GJ_bigStar_noShadow_001.png", 34)
        elif key == "moons":
            badge = _moon_icon(34)
        else:
            badge = face("Official", 56).crop((5, 7, 48, 39))
        canvas.paste(
            badge,
            (rx - 26 - badge.width // 2, pill_cy - badge.height // 2),
            badge,
        )
        draw.text((rx - 52, pill_cy), number, text_color, num_font, anchor="rm")
        rx = px0 - 12

    # Username nameplate box on the left, matching maimai's white name strip.
    name_left = left + 22
    name_right = max(name_left + 160, rx - 4)
    draw.rounded_rectangle(
        (name_left, pill_cy - 26, name_right, pill_cy + 26), 16, "#ffffff", "#c5d2ff", 2
    )
    name = " ".join(str(player.get("username") or "GD PLAYER").split())
    avail_w = name_right - name_left - 32
    size = 38
    is_cjk = any(ord(ch) > 255 for ch in name)
    is_display = not is_cjk and name.isascii()
    while size > 16 and font(size, is_display, is_cjk).getlength(name) > avail_w:
        size -= 2
    name_font = font(size, is_display, is_cjk)
    if name_font.getlength(name) > avail_w:
        while name and name_font.getlength(name + "...") > avail_w:
            name = name[:-1]
        name += "..."
    draw.text((name_left + 18, pill_cy), name, INK, name_font, anchor="lm")

    # Frosted vehicle tray across the lower half of the nameplate.
    tray_top = top + 82
    tray_bottom = bottom - 14
    draw.rounded_rectangle(
        (left + 22, tray_top, right - 22, tray_bottom), 16, "#edf3ff", "#d2dfff", 2
    )
    tray_cy = (tray_top + tray_bottom) // 2
    tray_w = (right - 22) - (left + 22)
    step = tray_w / len(FORMS)
    for i, form in enumerate(FORMS):
        cx = round(left + 22 + (i + 0.5) * step)
        if icons.get(form.key):
            try:
                img = _b50_vehicle(
                    form.resource,
                    icons[form.key],
                    icons.get("color1"),
                    icons.get("color2"),
                    icons.get("glow"),
                    icons.get("glowColor"),
                )
                if img is None:
                    raise ValueError("Missing icon layers")
                canvas.paste(img, (cx - img.width // 2, tray_cy - img.height // 2), img)
                continue
            except (KeyError, ValueError, TypeError, OSError, RuntimeError):
                pass
        draw.text((cx, tray_cy), "--", "#959ec2", font(20, True), anchor="mm")


def render(old, new, unrated, images, player):
    height = compute_height(len(old), len(new))
    canvas = backdrop(height)
    draw = ImageDraw.Draw(canvas, "RGBA")
    player_bar(canvas, draw, player)

    y = HEADER_TOP + HEADER_H + 18
    for group, limit, label, color in (
        (old, 35, "PRE-2.2", BLUE),
        (new, 15, "2.2+", PINK),
    ):
        draw.rounded_rectangle((524, y + 3, 1076, y + PILL_H + 3), 23, "#241d4e2a")
        draw.rounded_rectangle((524, y, 1076, y + PILL_H), 23, color, "white", 3)
        draw.text(
            (800, y + PILL_H // 2),
            f"B{limit}   /   {label}     {len(group)} of {limit}",
            "white",
            font(22, True),
            anchor="mm",
        )
        grid_y = y + PILL_H + PILL_GAP
        if not group:
            draw.rounded_rectangle(
                (22, grid_y + 3, W - 22, grid_y + EMPTY_H + 3), 16, "#241d4e1f"
            )
            draw.rounded_rectangle(
                (22, grid_y, W - 22, grid_y + EMPTY_H), 16, "#ffffffc8", "#ffffff", 2
            )
            draw.text(
                (800, grid_y + EMPTY_H // 2),
                "暂无记录",
                "#605c88",
                font(26, cjk=True),
                anchor="mm",
            )
        else:
            for i, entry in enumerate(group):
                card(
                    canvas,
                    draw,
                    22 + 314 * (i % 5),
                    grid_y + ROW_STEP * (i // 5),
                    i + 1,
                    entry,
                    images,
                )
        y = grid_y + _section_content_height(len(group)) + SECTION_GAP

    footer_y = y - SECTION_GAP + FOOTER_GAP
    draw.rounded_rectangle(
        (360, footer_y, W - 360, footer_y + FOOTER_H), 18, "#ffffffa8"
    )
    draw.text(
        (800, footer_y + FOOTER_H // 2),
        f"AREDL  /  GDDL     +     VERSION BY UPLOAD ID     +     UNRANKED SKIPPED   {unrated}",
        INK,
        font(17),
        anchor="mm",
    )
    buffer = BytesIO()
    canvas.save(buffer, "JPEG", quality=93, subsampling=0)
    return buffer.getvalue()
