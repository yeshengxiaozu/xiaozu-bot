"""Five-column GD best sheet."""

from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps

from ..gdlevelsearch.render import iconrender
from ..gdlevelsearch.render.icons import FORMS
from ..gdlevelsearch.render.theme import DEMON_DIFFICULTY, RES_DIR
from . import read_model

W, H = 1600, 1710
INK = "#322963"
PINK = "#df416e"
BLUE = "#4056ce"
COLORS = {
    "Easy": "#3173cb",
    "Medium": "#9751c5",
    "Hard": "#d54774",
    "Insane": "#bc3e9e",
    "Extreme": "#cc3652",
}


@lru_cache(maxsize=24)
def font(size, display=False):
    return ImageFont.truetype(
        str(RES_DIR / ("PUSAB.TTF" if display else "ARIAL.TTF")), size
    )


@lru_cache(maxsize=12)
def face(difficulty, size):
    index = DEMON_DIFFICULTY.get(difficulty, 0)
    with Image.open(RES_DIR / "diffIcon" / f"diffIcon_1{index}.png") as src:
        return ImageOps.contain(
            src.convert("RGBA"), (size, size), Image.Resampling.LANCZOS
        )


def backdrop():
    ramp = Image.new("RGB", (1, 4))
    ramp.putdata([(146, 149, 255), (147, 220, 255), (167, 252, 223), (255, 219, 238)])
    canvas = ramp.resize((W, H), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(canvas, "RGBA")
    for y in range(0, H, 24):
        for x in range(y % 48, W, 48):
            draw.polygon([(x - 3, y), (x, y - 3), (x + 3, y), (x, y + 3)], "#ffffff65")
    for x in (0, W):
        for r, color in zip(
            (296, 264, 232, 200),
            ("#ff8fbf", "#ffdf80", "#74ffe7", "#ab92ff"),
            strict=True,
        ):
            draw.ellipse((x - r, -r, x + r, r), outline=color, width=32)
    return canvas


def cover(canvas, x, y, difficulty, data):
    if data:
        try:
            with Image.open(BytesIO(data)) as src:
                canvas.paste(ImageOps.fit(src.convert("RGB"), (92, 92)), (x, y))
            return
        except (OSError, ValueError):
            pass
    icon = face(difficulty, 84)
    canvas.paste(icon, (x + 46 - icon.width // 2, y + 46 - icon.height // 2), icon)


def title(name):
    name = " ".join(name.split())
    if font(20).getlength(name) <= 181:
        return name
    while name and font(20).getlength(name + "...") > 181:
        name = name[:-1]
    return name + "..."


def card(canvas, draw, x, y, rank, entry, images):
    box = (x, y, x + 300, y + 128)
    if entry is None:
        draw.rounded_rectangle(box, 14, "#ffffff70", "#ffffffab", 2)
        draw.text(
            (x + 150, y + 64), f"#{rank:02}", "#8889b4", font(24, True), anchor="mm"
        )
        return
    color = COLORS.get(entry.difficulty, BLUE)
    draw.rounded_rectangle(box, 14, "white")
    draw.rounded_rectangle((x + 3, y + 3, x + 297, y + 99), 11, color)
    draw.rectangle((x + 3, y + 84, x + 297, y + 99), color)
    cover(canvas, x + 6, y + 6, entry.difficulty, images.get(entry.level_id))
    draw.text(
        (x + 107, y + 18),
        title(entry.name),
        "white",
        font(20),
        anchor="lm",
        stroke_width=0.4,
    )
    draw.line((x + 107, y + 32, x + 290, y + 32), "#ffffff98", 2)
    value = f"#{entry.position}" if entry.position else f"T{entry.tier:.2f}"
    draw.text((x + 107, y + 55), value, "white", font(31, True), anchor="lm")
    source = "AREDL" if entry.position else "GDDL"
    if entry.difficulty == "Extreme" and not entry.position:
        source += "  /  AREDL --"
    draw.text((x + 108, y + 85), source, "white", font(16), anchor="lm")
    draw.text((x + 10, y + 114), f"#{rank:02}", color, font(17, True), anchor="lm")
    draw.text((x + 63, y + 114), f"ID {entry.level_id}", INK, font(16), anchor="lm")
    draw.text(
        (x + 264, y + 114), entry.difficulty or "Demon", color, font(16), anchor="rm"
    )
    icon = face(entry.difficulty, 27)
    canvas.paste(icon, (x + 267, y + 100), icon)


def player_bar(canvas, draw, player):
    draw.rounded_rectangle((194, 12, W - 194, 164), 28, "#fffcfd", "#f8d1e1", 4)
    stats = player.get("stats") or {}
    icons = read_model.normalize_icons(player.get("icons") or {})
    ink = "#201b23"
    x = W - 222
    for key in ("demons", "moons", "stars"):
        if key == "stars":
            points = [
                (0, -21),
                (6, -8),
                (21, -6),
                (10, 4),
                (13, 19),
                (0, 12),
                (-13, 19),
                (-10, 4),
                (-21, -6),
                (-6, -8),
            ]
            draw.polygon(
                [(x - 19 + dx, 53 + dy) for dx, dy in points], "#ffdf55", "#b36a30", 2
            )
        else:
            if key == "moons":
                with Image.open(RES_DIR / "moon.png") as moon:
                    badge = moon.convert("RGBA").resize(
                        (38, 38), Image.Resampling.LANCZOS
                    )
            else:
                badge = face("Official", 66).crop((6, 10, 55, 45))
            canvas.paste(
                badge, (x - 19 - badge.width // 2, 53 - badge.height // 2), badge
            )
        number = str(stats[key]) if stats.get(key) is not None else "--"
        draw.text((x - 48, 52), number, ink, font(32, True), anchor="rm")
        x -= 78 + round(font(32, True).getlength(number))
    name = player.get("username") or "GD PLAYER"
    size = 44
    while size > 16 and font(size, True).getlength(name) > x - 224:
        size -= 2
    draw.text(
        (224, 52),
        name,
        "white",
        font(size, True),
        anchor="lm",
        stroke_width=5,
        stroke_fill=ink,
    )
    for i, form in enumerate(FORMS):
        cx = 280 + 130 * i
        if icons.get(form.key):
            try:
                src = iconrender.get_icon_from_cols(
                    form.resource,
                    icons[form.key],
                    icons.get("color1"),
                    icons.get("color2"),
                    icons.get("glow"),
                    icons.get("glowColor"),
                )
                if src is None:
                    raise ValueError("Missing icon layers")
                src = src.crop(src.getbbox())
                img = ImageOps.contain(src, (104, 69), Image.Resampling.LANCZOS)
                canvas.paste(img, (cx - img.width // 2, 119 - img.height // 2), img)
                continue
            except (KeyError, ValueError, TypeError, OSError, RuntimeError):
                pass
        draw.text((cx, 119), "--", "#aa99b3", font(22, True), anchor="mm")


def render(old, new, unrated, images, player):
    canvas = backdrop()
    draw = ImageDraw.Draw(canvas, "RGBA")
    player_bar(canvas, draw, player)

    for y, group, limit, label, color in (
        (178, old, 35, "PRE-2.2", BLUE),
        (1196, new, 15, "2.2+", PINK),
    ):
        draw.rounded_rectangle((524, y, 1076, y + 44), 22, color, "white", 3)
        draw.text(
            (800, y + 22),
            f"B{limit}   /   {label}     {len(group)} of {limit}",
            "white",
            font(22, True),
            anchor="mm",
        )
        for i in range(limit):
            card(
                canvas,
                draw,
                22 + 314 * (i % 5),
                y + 56 + 137 * (i // 5),
                i + 1,
                group[i] if i < len(group) else None,
                images,
            )
    draw.text(
        (800, 1681),
        f"AREDL  /  GDDL     +     VERSION BY UPLOAD ID     +     UNRANKED SKIPPED   {unrated}",
        INK,
        font(18),
        anchor="mm",
    )
    buffer = BytesIO()
    canvas.save(buffer, "JPEG", quality=93, subsampling=0)
    return buffer.getvalue()
