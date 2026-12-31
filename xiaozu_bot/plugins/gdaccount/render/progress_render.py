"""B2-style Pillow renderers for *gdprogress (single-level & 7-day digest).

Call render_single_level() / render_weekly() on a worker thread.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from io import BytesIO
from math import ceil
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageOps

from ...gdlevelsearch.api import official_levels
from ..models import read_model
from . import profile_render as pr

if TYPE_CHECKING:
    from ..models.progress_model import SingleLevelProgressModel, WeeklyProgressModel

INK = "#241922"
SUB_INK = "#6e475d"
CAPTION = "#91627b"
SOFT_PINK = "#fff4f8"
PILL_BG = "#ffebf3"
PILL_BORDER = "#f7c7db"
ACCENT_PINK = "#e2588c"
GOLD_BAR = "#f6c149"
GOLD_BAR_EDGE = "#e3a62b"
GOLD_DOT = "#e8a526"
GOLD_INK = "#8f5c0c"
GOLD_BG = "#fff8e8"
GOLD_BORDER = "#efd08a"
GREEN = "#007c5d"
GREEN_BG = "#e5f6ef"
GREEN_BORDER = "#b2e2cf"
TRACK_BG = "#f2e6ec"
FILL_PINK = "#f687ab"
GRID_LINE = "#f3dfe8"

SINGLE_WIDTH = 1100
SINGLE_INNER = SINGLE_WIDTH - pr.MARGIN * 2


def _text(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    size: int,
    width: int,
    color: str = INK,
    anchor: str = "lm",
    *,
    display: bool = False,
    bold: bool = False,
    outline: int = 0,
) -> None:
    """Draw crisp text without muddy faux-bold stroke on regular body labels."""
    text = " ".join(str(text).split())[:180] or "--"
    cjk = any(ord(ch) > 255 for ch in text)
    use_disp = display and text.isascii()
    font = pr._font(size, use_disp, cjk)
    min_pt = min(14, size)
    for pt in range(size, min_pt - 1, -1):
        font = pr._font(pt, use_disp, cjk)
        if font.getlength(text) <= width:
            break
    if font.getlength(text) > width:
        while text and font.getlength(text + "...") > width:
            text = text[:-1]
        text += "..."
    if outline:
        pr._draw_outlined_text(draw, x, y, text, font, color, anchor, outline)
    elif bold and not use_disp:
        draw.text(
            (x, y),
            text,
            fill=color,
            anchor=anchor,
            font=font,
            stroke_width=1,
            stroke_fill=color,
        )
    else:
        draw.text((x, y), text, fill=color, anchor=anchor, font=font)


def _title(
    draw: ImageDraw.ImageDraw,
    y: int,
    title: str,
    hint: str = "",
    *,
    width: int = pr.WIDTH,
) -> None:
    draw.rounded_rectangle((60, y + 22, 70, y + 54), 5, pr.PINK)
    _text(draw, 86, y + 38, title, 28, min(520, width - 380), INK, display=True)
    if hint:
        _text(draw, width - pr.MARGIN - 32, y + 38, hint, 20, min(520, width - 460), CAPTION, "rm")


def _pill_width(text: str, size: int = 20, *, display: bool = False, pad_x: int = 16) -> int:
    cjk = any(ord(ch) > 255 for ch in text)
    font = pr._font(size, display and text.isascii(), cjk)
    return ceil(font.getlength(text)) + pad_x * 2


def _pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    cy: int,
    text: str,
    *,
    bg: str = PILL_BG,
    border: str = PILL_BORDER,
    color: str = SUB_INK,
    size: int = 20,
    display: bool = False,
    bold: bool = False,
    pad_x: int = 16,
    height: int = 40,
) -> int:
    w = _pill_width(text, size, display=display, pad_x=pad_x)
    y0 = cy - height // 2
    draw.rounded_rectangle((x, y0, x + w, y0 + height), height // 2, bg, border, 2)
    _text(
        draw,
        x + w // 2,
        cy,
        text,
        size,
        max(10, w - pad_x),
        color,
        "mm",
        display=display,
        bold=bold,
    )
    return w


def _face_index(
    demon_difficulty: str | None,
    stars: int | None,
    *,
    namespace: str = "online",
    level_id: int = 0,
    is_unrated: bool = False,
) -> int:
    return official_levels.resolve_level_face_index(
        namespace=namespace,
        level_id=level_id,
        demon_difficulty=demon_difficulty,
        stars=stars,
        is_unrated=is_unrated,
    )


def _draw_player_cube(
    canvas: Image.Image, icons: Mapping[str, object], cx: int, cy: int, size: int = 56
) -> None:
    norm = read_model.normalize_icons(icons)
    cube_id = norm.get("cube")
    if isinstance(cube_id, int) and cube_id > 0:
        try:
            img = pr._vehicle_icon(
                "player",
                cube_id,
                norm.get("color1"),
                norm.get("color2"),
                norm.get("glow"),
                norm.get("glowColor"),
                size,
                size,
            )
            if img is not None:
                pr._paste_cached(canvas, img, cx, cy)
                return
        except (KeyError, ValueError, TypeError, OSError, RuntimeError):
            pass
    pr._paste(canvas, pr._face(10), cx, cy, size, size)


def _draw_cover(
    canvas: Image.Image,
    images: Mapping[tuple[str, int] | int, bytes | None],
    *,
    namespace: str,
    level_id: int,
    demon_difficulty: str | None,
    stars: int | None,
    x: int,
    y: int,
    w: int,
    h: int,
    radius: int = 18,
    use_no_thumb: bool = False,
    face_index: int | None = None,
    is_unrated: bool = False,
) -> Image.Image:
    key = official_levels.cover_key(namespace, level_id)
    data = images.get(key)
    if data is None and namespace == "online":
        data = images.get(level_id)
    thumb: Image.Image | None = None
    if data:
        try:
            with Image.open(BytesIO(data)) as src:
                thumb = ImageOps.fit(src.convert("RGB"), (w, h), pr.RESAMPLE)
        except (OSError, ValueError):
            thumb = None
    if thumb is None and use_no_thumb:
        thumb = ImageOps.fit(pr._asset("noThumb.png").convert("RGB"), (w, h), pr.RESAMPLE)
    if thumb is None:
        thumb = Image.new("RGB", (w, h), "#f2e9f3")
        icon_sz = round(h * 0.56)
        resolved_face = (
            face_index
            if face_index is not None
            else _face_index(
                demon_difficulty,
                stars,
                namespace=namespace,
                level_id=level_id,
                is_unrated=is_unrated,
            )
        )
        pr._paste(
            thumb,
            pr._face(resolved_face),
            w // 2,
            h // 2,
            icon_sz,
            icon_sz,
        )
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, 255)
    canvas.paste(thumb, (x, y), mask)
    return mask


@lru_cache(maxsize=32)
def _coin_icon(coin_kind: str, collected: bool, size: int) -> Image.Image | None:
    filename = "secret_coin.png" if coin_kind == "secret" else "user_coin.png"
    try:
        base = pr._local_icon(filename).convert("RGBA")
    except (OSError, ValueError):
        return None
    sprite = base.resize((size, size), pr.RESAMPLE)
    if coin_kind == "unverified":
        r, g, b, a = sprite.split()
        r = r.point(lambda v: min(255, int(v * 1.02)))
        g = g.point(lambda v: int(v * 0.72))
        b = b.point(lambda v: int(v * 0.44))
        sprite = Image.merge("RGBA", (r, g, b, a))
    if not collected:
        r, g, b, a = sprite.split()
        r = r.point(lambda v: int(v * 0.36))
        g = g.point(lambda v: int(v * 0.36))
        b = b.point(lambda v: int(v * 0.38))
        a = a.point(lambda v: int(v * 0.55))
        sprite = Image.merge("RGBA", (r, g, b, a))
    return sprite


def _draw_coins_strip(
    canvas: Image.Image,
    *,
    right_x: int,
    cy: int,
    total_coins: int,
    collected_coins: int | None,
    coin_kind: str,
    size: int = 28,
    gap: int = 4,
) -> int:
    """Draw GD-aligned lit/dimmed coin strip right-aligned at right_x. Returns width."""
    n = max(0, min(3, int(total_coins or 0)))
    if n <= 0:
        return 0
    lit = (
        max(0, min(n, collected_coins))
        if isinstance(collected_coins, int) and not isinstance(collected_coins, bool)
        else 0
    )
    total_w = n * size + (n - 1) * gap
    x0 = right_x - total_w
    for idx in range(n):
        sprite = _coin_icon(coin_kind, idx < lit, size)
        if sprite is not None:
            pr._paste_cached(canvas, sprite, x0 + idx * (size + gap) + size // 2, cy)
    return total_w


def _encode_png(canvas: Image.Image) -> bytes:
    buf = BytesIO()
    canvas.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _draw_sparkle(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    fill: str | tuple[int, int, int, int],
) -> None:
    """Draw a crisp 4-point diamond sparkle without relying on font glyphs."""
    inner = max(1.5, radius * 0.28)
    pts = [
        (cx, cy - radius),
        (cx + inner, cy - inner),
        (cx + radius, cy),
        (cx + inner, cy + inner),
        (cx, cy + radius),
        (cx - inner, cy + inner),
        (cx - radius, cy),
        (cx - inner, cy - inner),
    ]
    draw.polygon(pts, fill=fill)


def _draw_full_fluke_bar_effect(
    canvas: Image.Image,
    x: int,
    y: int,
    w: int,
    h: int,
) -> None:
    """Overlay a soft golden diagonal sheen and sparkle accents for Classic Full Fluke."""
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    # Soft warm-gold to peach-gold horizontal highlight gradient on top half
    od.rectangle((0, 0, w, h // 2), fill=(255, 245, 198, 72))
    # Subtle diagonal specular shimmer bands
    for offset, band_w, alpha in ((0.18, 28, 86), (0.28, 12, 56), (0.72, 24, 72)):
        sx = int(w * offset)
        od.polygon(
            [(sx, h), (sx + 18, 0), (sx + 18 + band_w, 0), (sx + band_w, h)],
            fill=(255, 252, 232, alpha),
        )
    # Clip cleanly to rounded bar pill
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((2, 2, w - 3, h - 3), max(4, h // 2 - 2), 255)
    clipped = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    clipped.paste(overlay, (0, 0), mask)
    canvas.paste(clipped, (x, y), clipped)


def _draw_full_fluke_pill(
    draw: ImageDraw.ImageDraw,
    right_x: int,
    cy: int,
) -> int:
    """Draw a compact warm-gold FULL FLUKE pill with a vector 4-point star."""
    label = "FULL FLUKE"
    text_w = ceil(pr._font(17, True, False).getlength(label))
    height = 32
    pad_l = 30
    pad_r = 14
    w = pad_l + text_w + pad_r
    x = right_x - w
    y0 = cy - height // 2
    draw.rounded_rectangle((x, y0, x + w, y0 + height), height // 2, "#fff2c6", "#e6b43c", 2)
    _draw_sparkle(draw, x + 15, cy, 7.5, "#e09a14")
    _text(draw, x + pad_l + text_w // 2, cy, label, 17, text_w + 4, "#8a5000", "mm", display=True)
    return w


def _draw_reward_badge(canvas: Image.Image, mode: str, cx: int, cy: int, size: int = 44) -> None:
    """Paste the in-game star (Classic) or moon (Plat) badge at the tip of a cleared bar."""
    try:
        icon = (
            pr._asset_scaled("moon.png", size, size)
            if mode == "plat"
            else pr._local_icon_scaled("GJ_bigStar_noShadow_001.png", size, size)
        )
        pr._paste_cached(canvas, icon, cx, cy)
    except (OSError, ValueError, AttributeError):
        pass


def render_single_level(
    model: SingleLevelProgressModel,
    images: Mapping[tuple[str, int] | int, bytes | None] | None = None,
) -> bytes:
    """Render a compact, harmonious pink-and-gold single-level *gdprogress PNG card."""
    thumbs = images or {}
    w = SINGLE_WIDTH
    inner = SINGLE_INNER
    r_right = w - pr.MARGIN - 28

    header_h = 88
    hero_h = 330
    prog_h = 300 if model.show_progression else 0
    sources_h = 128 if model.show_sources else 0

    total_h = 24 + header_h + pr.GAP + hero_h
    if prog_h:
        total_h += pr.GAP + prog_h
    if sources_h:
        total_h += pr.GAP + sources_h
    total_h += 26

    canvas = Image.new("RGB", (w, total_h), pr.BG)
    draw = ImageDraw.Draw(canvas)

    # 1. Compact Header (unified pink palette, no jarring green)
    pr._panel(draw, pr.MARGIN, 24, inner, header_h)
    _draw_player_cube(canvas, model.icons, 82, 68, 52)
    _text(draw, 128, 66, model.username, 38, 520, "white", display=True, outline=5)

    src_text = "Synced" if model.source_kind == "service" else "Local Import"
    p1_w = _pill_width(src_text, 19)
    _pill(
        draw,
        r_right - p1_w,
        68,
        src_text,
        bg=PILL_BG if model.source_kind == "service" else SOFT_PINK,
        border=PILL_BORDER,
        color=ACCENT_PINK if model.source_kind == "service" else SUB_INK,
        size=19,
        height=38,
        bold=model.source_kind == "service",
    )

    # 2. Hero Level Panel (keep 522x294 cover unchanged, tightened right column)
    hy = 24 + header_h + pr.GAP
    pr._panel(draw, pr.MARGIN, hy, inner, hero_h)
    cov_x, cov_y, cov_w, cov_h = pr.MARGIN + 18, hy + 18, 522, hero_h - 36
    resolved_face = (
        model.face_index
        if model.face_index is not None
        else _face_index(
            model.demon_difficulty,
            model.stars,
            namespace=model.namespace,
            level_id=model.level_id,
            is_unrated=model.is_unrated,
        )
    )
    mask = _draw_cover(
        canvas,
        thumbs,
        namespace=model.namespace,
        level_id=model.level_id,
        demon_difficulty=model.demon_difficulty,
        face_index=resolved_face,
        stars=model.stars,
        is_unrated=model.is_unrated,
        x=cov_x,
        y=cov_y,
        w=cov_w,
        h=cov_h,
        radius=20,
    )
    pr._scrim(canvas, mask, cov_x, cov_y, depth=90, peak=160)

    # Mode / difficulty badge top-left of cover (pure ASCII + real star/moon sprite)
    diff_label = official_levels.resolve_difficulty_label(
        namespace=model.namespace,
        level_id=model.level_id,
        demon_difficulty=model.demon_difficulty,
        stars=model.stars,
        is_unrated=model.is_unrated,
        face_index=resolved_face,
    )
    show_reward_count = (
        isinstance(model.stars, int)
        and model.stars > 0
        and not model.is_unrated
        and not (model.demon_difficulty and model.stars == 10)
    )
    diff_text_w = ceil(pr._font(20, True, False).getlength(diff_label))
    reward_text = str(model.stars) if show_reward_count else ""
    reward_text_w = (
        ceil(pr._font(19, True, False).getlength(reward_text))
        if show_reward_count
        else 0
    )
    reward_block_w = (12 + 20 + 5 + reward_text_w) if show_reward_count else 0
    tag_w = max(124, 58 + diff_text_w + reward_block_w + 16)
    draw.rounded_rectangle(
        (cov_x + 18, cov_y + 16, cov_x + 18 + tag_w, cov_y + 60), 16, "#fff6f9"
    )
    pr._paste(
        canvas,
        pr._face(resolved_face),
        cov_x + 42,
        cov_y + 38,
        30,
        30,
    )
    _text(draw, cov_x + 64, cov_y + 38, diff_label, 20, diff_text_w + 6, INK, display=True)
    if show_reward_count:
        star_cx = cov_x + 64 + diff_text_w + 12 + 10
        _draw_reward_badge(canvas, model.mode, star_cx, cov_y + 38, size=20)
        _text(
            draw,
            star_cx + 15,
            cov_y + 38,
            reward_text,
            19,
            reward_text_w + 6,
            GOLD_INK,
            display=True,
        )

    id_label = (
        f"Official #{model.level_id}"
        if model.namespace == "official"
        else f"ID {model.level_id}"
    )
    _text(draw, cov_x + 20, cov_y + cov_h - 24, id_label, 21, 260, "#ffe3ee", outline=3)

    # Right column inside Hero
    rx = cov_x + cov_w + 28
    col_w = r_right - rx
    badge_right = r_right
    if model.primary_badge:
        bw1 = _pill_width(model.primary_badge, 19, pad_x=14)
        _pill(
            draw,
            badge_right - bw1,
            hy + 50,
            model.primary_badge,
            bg=PILL_BG,
            border=PILL_BORDER,
            color=INK,
            size=19,
            height=38,
            pad_x=14,
            bold=True,
        )
        badge_right -= bw1 + 8
    if model.secondary_badge and badge_right - rx > 240:
        bw2 = _pill_width(model.secondary_badge, 18, pad_x=12)
        if badge_right - bw2 - rx >= 180:
            _pill(
                draw,
                badge_right - bw2,
                hy + 50,
                model.secondary_badge,
                bg=SOFT_PINK,
                border=PILL_BORDER,
                color=SUB_INK,
                size=18,
                height=38,
                pad_x=12,
            )
            badge_right -= bw2 + 8

    name_max_w = max(170, badge_right - rx - 10)
    _text(draw, rx, hy + 52, model.display_name, 42, name_max_w, INK, display=True)

    meta_parts: list[str] = []
    if model.author:
        meta_parts.append(f"by {model.author}")
    if model.mode in ("classic", "plat"):
        meta_parts.append("Platformer" if model.mode == "plat" else "Classic")
    if model.length_label and model.length_label != "Plat":
        meta_parts.append(model.length_label)
    coins_w = _draw_coins_strip(
        canvas,
        right_x=r_right,
        cy=hy + 98,
        total_coins=model.total_coins,
        collected_coins=model.collected_coins,
        coin_kind=model.coin_kind,
        size=28,
        gap=4,
    )
    meta_max_w = max(120, col_w - (coins_w + 14 if coins_w else 0))
    if meta_parts:
        _text(draw, rx, hy + 98, "  ·  ".join(meta_parts), 21, meta_max_w, SUB_INK)

    # Progress bar (game-inspired: centered % inside bar, warm gold + star/moon on clear)
    bar_label_y = hy + 144
    if model.show_pb_bar and model.normal_pb is not None:
        _text(draw, rx, bar_label_y, "Normal Mode", 20, 200, SUB_INK)
        pill_right = r_right
        if model.is_full_fluke:
            fw = _draw_full_fluke_pill(draw, pill_right, bar_label_y)
            pill_right -= fw + 8
        if (
            model.seven_day_pb_raised
            and model.seven_day_pb_best is not None
            and model.seven_day_pb_before is not None
        ):
            delta_txt = f"7d {model.seven_day_pb_before}% -> {model.seven_day_pb_best}%"
            bw_pb = _pill_width(delta_txt, 18, pad_x=12)
            if pill_right - bw_pb > rx + 140:
                _pill(
                    draw,
                    pill_right - bw_pb,
                    bar_label_y,
                    delta_txt,
                    bg=GOLD_BG if model.completed else PILL_BG,
                    border=GOLD_BORDER if model.completed else PILL_BORDER,
                    color=GOLD_INK if model.completed else ACCENT_PINK,
                    size=18,
                    height=32,
                    pad_x=12,
                    bold=True,
                )

        bar_top = hy + 170
        bar_h = 36
        bar_cy = bar_top + bar_h // 2
        pb = model.normal_pb
        star_pad = 22 if model.completed else 0
        bar_w = max(160, col_w - star_pad)
        if model.is_full_fluke:
            # Subtle warm golden outer glow around the bar for Classic Full Fluke
            draw.rounded_rectangle(
                (rx - 3, bar_top - 3, rx + bar_w + 3, bar_top + bar_h + 3),
                21,
                "#ffefc0",
                "#f4d06f",
                2,
            )
        draw.rounded_rectangle(
            (rx, bar_top, rx + bar_w, bar_top + bar_h),
            18,
            TRACK_BG,
            "#ebd6e1",
            2,
        )
        fill_w = round(bar_w * pb / 100)
        if fill_w > 0:
            bar_fill = GOLD_BAR if model.completed else FILL_PINK
            bar_edge = GOLD_BAR_EDGE if model.completed else "#e26a96"
            draw.rounded_rectangle(
                (rx, bar_top, rx + fill_w, bar_top + bar_h),
                min(18, fill_w // 2),
                bar_fill,
                bar_edge,
                2,
            )
        if model.is_full_fluke and fill_w > 0:
            _draw_full_fluke_bar_effect(canvas, rx, bar_top, fill_w, bar_h)
            draw = ImageDraw.Draw(canvas)
        if (
            model.seven_day_pb_raised
            and model.seven_day_pb_before is not None
            and 0 < model.seven_day_pb_before < pb
        ):
            prev_x = rx + round(bar_w * model.seven_day_pb_before / 100)
            draw.line((prev_x, bar_top + 5, prev_x, bar_top + bar_h - 5), "#ffffff", 3)

        _text(
            draw,
            rx + bar_w // 2,
            bar_cy,
            f"{pb}%",
            26,
            max(80, bar_w - 24),
            "white",
            "mm",
            display=True,
            outline=3,
        )
        if model.completed:
            _draw_reward_badge(canvas, model.mode, rx + bar_w - 2, bar_cy, size=44)
            if model.is_full_fluke:
                draw = ImageDraw.Draw(canvas)
                _draw_sparkle(draw, rx + bar_w - 28, bar_top - 4, 8.5, "#f0a91f")
                _draw_sparkle(draw, rx + bar_w + 18, bar_top + 2, 6.5, "#f4b938")
                _draw_sparkle(draw, rx + 24, bar_top + 7, 5.5, "#fff8dc")
    else:
        banner_bg = GOLD_BG if model.completed else SOFT_PINK
        banner_bd = GOLD_BORDER if model.completed else PILL_BORDER
        banner_col = GOLD_INK if model.completed else SUB_INK
        banner_text = (
            "Cleared · Platformer"
            if model.completed and model.mode == "plat"
            else (
                "Cleared"
                if model.completed
                else ("Excluded from clears" if model.excluded else "No progress recorded")
            )
        )
        draw.rounded_rectangle((rx, hy + 158, r_right, hy + 210), 18, banner_bg, banner_bd, 2)
        text_pad_r = 60 if model.completed else 24
        _text(draw, rx + 20, hy + 184, banner_text, 22, col_w - 20 - text_pad_r, banner_col, bold=True)
        if model.completed:
            _draw_reward_badge(canvas, model.mode, r_right - 26, hy + 184, size=38)

    # Compact Metrics Row (NO redundant Status box — progress bar already communicates it!)
    kpis: list[tuple[str, str, str]] = []
    if model.total_attempts is not None:
        att_prefix = "≥" if model.attempts_is_lower_bound else ""
        kpis.append(("Total Attempts", f"{att_prefix}{model.total_attempts:,}", INK))
    else:
        kpis.append(("Total Attempts", "--", CAPTION))
    if model.seven_day_attempts is not None:
        att7_prefix = "≥" if model.seven_day_lower_bound else "+"
        kpis.append(("Last 7 Days", f"{att7_prefix}{model.seven_day_attempts:,} Att", ACCENT_PINK))
    if model.completed_date_label:
        kpis.append(("Cleared On", model.completed_date_label, GOLD_INK))

    ky = hy + 234
    kh = 70
    if len(kpis) == 1:
        cap, val, col = kpis[0]
        draw.rounded_rectangle((rx, ky, r_right, ky + kh), 18, SOFT_PINK, PILL_BORDER, 2)
        _text(draw, rx + 20, ky + kh // 2, cap, 20, 200, SUB_INK, "lm")
        _text(draw, r_right - 20, ky + kh // 2, val, 28, col_w - 220, col, "rm", display=True)
    else:
        gap_k = 12
        kw = (col_w - gap_k * (len(kpis) - 1)) // len(kpis)
        for idx, (cap, val, col) in enumerate(kpis):
            kx = rx + idx * (kw + gap_k)
            draw.rounded_rectangle((kx, ky, kx + kw, ky + kh), 18, SOFT_PINK, PILL_BORDER, 2)
            _text(draw, kx + 16, ky + 22, cap, 16, kw - 24, CAPTION)
            _text(draw, kx + 16, ky + 49, val, 24, kw - 24, col, display=True)

    y = hy + hero_h

    # 3. New Best Progression Panel
    if model.show_progression and model.milestones:
        y += pr.GAP
        pr._panel(draw, pr.MARGIN, y, inner, prog_h)
        n = len(model.milestones)
        _title(draw, y, "New Best Progression", f"{n} New Bests", width=w)

        px0, py0, px1, py1 = 112, y + 84, w - 68, y + prog_h - 52
        for pct in (0, 25, 50, 75, 100):
            gy = round(py1 - (py1 - py0) * pct / 100)
            line_col = "#e6bdd0" if pct == 100 else GRID_LINE
            draw.line((px0, gy, px1, gy), line_col, 2)
            _text(draw, px0 - 12, gy, f"{pct}%", 18, 60, CAPTION, "rm")

        pts: list[tuple[int, int]] = []
        for idx, step in enumerate(model.milestones):
            tx = round(px0 + (px1 - px0) * (idx + 0.5) / n)
            ty = round(py1 - (py1 - py0) * step.percent / 100)
            pts.append((tx, ty))

        if len(pts) >= 2:
            overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            odraw = ImageDraw.Draw(overlay)
            odraw.polygon([(pts[0][0], py1), *pts, (pts[-1][0], py1)], fill=(250, 118, 159, 40))
            canvas.paste(Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB"))
            draw = ImageDraw.Draw(canvas)
            for idx in range(len(pts) - 1):
                draw.line((pts[idx], pts[idx + 1]), pr.PINK, 5)

        label_stride = max(1, ceil(n / 9))
        for idx, ((tx, ty), step) in enumerate(zip(pts, model.milestones, strict=True)):
            is_last = idx == n - 1
            r = 9 if is_last else 7
            is_highlight = step.is_recent or (is_last and model.completed)
            dot_col = GOLD_DOT if is_highlight else pr.PINK
            draw.ellipse((tx - r - 3, ty - r - 3, tx + r + 3, ty + r + 3), "#ffffff")
            draw.ellipse((tx - r, ty - r, tx + r, ty + r), dot_col)
            show_lbl = is_last or idx == 0 or (idx % label_stride == 0 and (n - 1 - idx) >= label_stride)
            if show_lbl:
                lbl_col = GOLD_INK if (is_last and model.completed) else INK
                _text(draw, tx, ty - 22, f"{step.percent}%", 19, 70, lbl_col, "mm", bold=True)
                bottom_lbl = (
                    f"{step.achieved_date} (+{step.delta})"
                    if step.achieved_date
                    else f"#{step.index} (+{step.delta})"
                )
                _text(draw, tx, py1 + 22, bottom_lbl, 16, 120, CAPTION, "mm")
        y += prog_h

    # 4. Multi-Source Breakdown (auto-folded when only Normal exists)
    if model.show_sources and model.active_sources:
        y += pr.GAP
        pr._panel(draw, pr.MARGIN, y, inner, sources_h)
        count = len(model.active_sources)
        _title(draw, y, "Entry Sources", f"{count} Active Sources", width=w)
        ew = (inner - 64 - (count - 1) * 14) // count
        ey = y + 66
        for idx, src in enumerate(model.active_sources):
            ex = pr.MARGIN + 32 + idx * (ew + 14)
            bg = GOLD_BG if src.completed else SOFT_PINK
            bd = GOLD_BORDER if src.completed else PILL_BORDER
            draw.rounded_rectangle((ex, ey, ex + ew, ey + 46), 16, bg, bd, 2)
            _text(draw, ex + 18, ey + 23, src.label, 20, 140, INK, "lm", bold=True)
            _text(
                draw,
                ex + ew - 18,
                ey + 23,
                src.detail,
                19,
                max(60, ew - 160),
                GOLD_INK if src.completed else SUB_INK,
                "rm",
            )

    return _encode_png(canvas)


def render_weekly(
    model: WeeklyProgressModel,
    images: Mapping[tuple[str, int] | int, bytes | None] | None = None,
) -> bytes:
    """Render a no-arg 7-day *gdprogress digest PNG card (no k146 panel)."""
    thumbs = images or {}
    r_right = pr.WIDTH - pr.MARGIN - 32

    header_h = 96
    macro_h = 162 if model.macro_gains else 0
    clear_rows = ceil(len(model.recent_clears) / 2) if model.recent_clears else 0
    clears_h = (84 + clear_rows * 108) if clear_rows else 0
    focus_rows = ceil(len(model.focus.cards) / 2) if model.focus.cards else 0
    focus_h = (84 + focus_rows * 144) if focus_rows else 0

    total_h = 24 + header_h
    for h in (macro_h, clears_h, focus_h):
        if h:
            total_h += pr.GAP + h
    total_h += 28

    canvas = Image.new("RGB", (pr.WIDTH, total_h), pr.BG)
    draw = ImageDraw.Draw(canvas)

    # 1. Header
    pr._panel(draw, pr.MARGIN, 24, pr.INNER, header_h)
    _draw_player_cube(canvas, model.icons, 86, 72, 56)
    _text(draw, 134, 70, model.username, 40, 540, "white", display=True, outline=5)

    win_text = model.window_label or "Last 7 Days"
    p2_w = _pill_width(win_text, 20)
    _pill(draw, r_right - p2_w, 72, win_text, bg=PILL_BG, border=PILL_BORDER, color=SUB_INK, size=20, height=40)

    p1_text = "+ 7 Days"
    p1_w = _pill_width(p1_text, 21, display=True)
    _pill(
        draw,
        r_right - p2_w - 12 - p1_w,
        72,
        p1_text,
        bg=GREEN_BG,
        border=GREEN_BORDER,
        color=GREEN,
        size=21,
        height=40,
        display=True,
    )
    if model.coverage_gaps:
        p0_w = _pill_width("Partial", 19)
        _pill(
            draw,
            r_right - p2_w - 12 - p1_w - 12 - p0_w,
            72,
            "Partial",
            bg=SOFT_PINK,
            border=PILL_BORDER,
            color=CAPTION,
            size=19,
            height=40,
        )

    y = 24 + header_h

    # 2. Macro 7-Day Gains
    if model.macro_gains:
        y += pr.GAP
        pr._panel(draw, pr.MARGIN, y, pr.INNER, macro_h)
        _title(draw, y, "7-Day Gains", "Last 7 Days")
        n = len(model.macro_gains)
        mw = (pr.INNER - 72 - (n - 1) * 14) // n
        tile_y = y + 72
        for idx, item in enumerate(model.macro_gains):
            mx = pr.MARGIN + 36 + idx * (mw + 14)
            draw.rounded_rectangle((mx, tile_y, mx + mw, tile_y + 72), 18, SOFT_PINK, PILL_BORDER, 2)
            if item.icon_kind == "star":
                pr._mode(canvas, mx + 30, tile_y + 36, "classic", 34)
            elif item.icon_kind == "moon":
                pr._mode(canvas, mx + 30, tile_y + 36, "plat", 34)
            elif item.icon_kind == "demon":
                pr._paste(canvas, pr._face(10), mx + 30, tile_y + 36, 36, 36)
            else:
                pr._paste(canvas, pr._local_icon(item.icon_kind), mx + 30, tile_y + 36, 32, 32)
            _text(draw, mx + 56, tile_y + 24, item.label, 16, max(40, mw - 66), CAPTION)
            prefix = "≥" if item.is_lower_bound else "+"
            _text(
                draw,
                mx + 56,
                tile_y + 50,
                f"{prefix}{item.value:,}",
                26,
                max(40, mw - 66),
                GREEN,
                display=True,
            )
        y += macro_h

    # 3. Recent Clears
    if model.recent_clears:
        y += pr.GAP
        pr._panel(draw, pr.MARGIN, y, pr.INNER, clears_h)
        shown_n = len(model.recent_clears)
        hint = (
            f"{model.total_clears} Confirmed Clears  ·  Top {shown_n}"
            if model.total_clears > shown_n
            else f"{model.total_clears} Confirmed Clears"
        )
        _title(draw, y, "Recent Clears", hint)
        cw = (pr.INNER - 72 - 20) // 2
        ch = 92
        for idx, item in enumerate(model.recent_clears):
            col = idx % 2
            row = idx // 2
            cx = pr.MARGIN + 36 + col * (cw + 20)
            cy_card = y + 76 + row * (ch + 16)
            draw.rounded_rectangle((cx, cy_card, cx + cw, cy_card + ch), 20, SOFT_PINK, PILL_BORDER, 2)
            item_face = (
                item.face_index
                if item.face_index is not None
                else _face_index(
                    item.demon_difficulty,
                    item.stars,
                    namespace=item.namespace,
                    level_id=item.level_id,
                )
            )
            _draw_cover(
                canvas,
                thumbs,
                namespace=item.namespace,
                level_id=item.level_id,
                demon_difficulty=item.demon_difficulty,
                face_index=item_face,
                stars=item.stars,
                x=cx + 8,
                y=cy_card + 8,
                w=134,
                h=76,
                radius=14,
            )
            pr._paste(
                canvas,
                pr._face(item_face),
                cx + 166,
                cy_card + 46,
                36,
                36,
            )
            date_space = 0
            if item.observed_date:
                dw = _pill_width(item.observed_date, 18, pad_x=14)
                _pill(
                    draw,
                    cx + cw - 16 - dw,
                    cy_card + 46,
                    item.observed_date,
                    bg=GREEN_BG,
                    border=GREEN_BORDER,
                    color=GREEN,
                    size=18,
                    height=34,
                    pad_x=14,
                    bold=True,
                )
                date_space = dw + 26
            text_w = max(120, cw - 204 - date_space)
            _text(draw, cx + 194, cy_card + 32, item.display_name, 26, text_w, INK, display=True)
            mode_txt = "Plat" if item.mode == "plat" else ("Classic" if item.mode == "classic" else "")
            sub_parts = [p for p in (mode_txt, item.rank_badge) if p]
            _text(draw, cx + 194, cy_card + 64, "  ·  ".join(sub_parts) or "Cleared", 19, text_w, SUB_INK)
        y += clears_h

    # 4. Focus & PB Breakthroughs
    if model.focus.cards:
        y += pr.GAP
        pr._panel(draw, pr.MARGIN, y, pr.INNER, focus_h)
        _title(draw, y, "Focus & PB Breakthroughs", f"Top {len(model.focus.cards)} Most Played")
        fw = (pr.INNER - 72 - 20) // 2
        f_ch = 128
        for idx, card in enumerate(model.focus.cards):
            col = idx % 2
            row = idx // 2
            fx = pr.MARGIN + 36 + col * (fw + 20)
            fy_card = y + 76 + row * (f_ch + 16)
            draw.rounded_rectangle((fx, fy_card, fx + fw, fy_card + f_ch), 20, "#fff8fb", PILL_BORDER, 2)
            _draw_cover(
                canvas,
                thumbs,
                namespace=card.namespace,
                level_id=card.level_id,
                demon_difficulty=None,
                stars=10,
                x=fx + 10,
                y=fy_card + 10,
                w=178,
                h=108,
                radius=16,
                use_no_thumb=True,
            )
            left = fx + 204
            right = fx + fw - 20
            prefix = "≥" if card.is_lower_bound else "+"
            att_text = f"{prefix}{card.attempts_delta:,} Att"
            att_w = min(176, ceil(pr._font(21, False, False).getlength(att_text)) + 10)
            if card.show_pb_bar and card.normal_pb is not None:
                _text(draw, right, fy_card + 38, att_text, 21, att_w, SUB_INK, "rm", bold=True)
                _text(draw, left, fy_card + 38, card.display_name, 28, max(100, right - left - att_w - 12), INK, display=True)
                if card.pb_raised and card.pb_before is not None and card.pb_before < card.normal_pb:
                    _pill(
                        draw,
                        left,
                        fy_card + 72,
                        f"PB {card.pb_before}% -> {card.normal_pb}%",
                        bg=GREEN_BG,
                        border=GREEN_BORDER,
                        color=GREEN,
                        size=16,
                        height=28,
                        pad_x=10,
                        bold=True,
                    )
                bar_y = fy_card + 98
                pb_lbl = f"PB {card.normal_pb}%"
                lbl_w = ceil(pr._font(22, True, False).getlength(pb_lbl)) + 6
                bar_w = max(80, (right - left) - lbl_w - 14)
                draw.rounded_rectangle((left, bar_y, left + bar_w, bar_y + 18), 9, TRACK_BG)
                fill_w = round(bar_w * card.normal_pb / 100)
                if fill_w > 0:
                    draw.rounded_rectangle(
                        (left, bar_y, left + fill_w, bar_y + 18),
                        min(9, fill_w // 2),
                        GREEN if card.normal_pb == 100 else FILL_PINK,
                    )
                _text(draw, right, bar_y + 9, pb_lbl, 22, lbl_w + 4, INK, "rm", display=True)
            else:
                _text(draw, right, fy_card + 50, att_text, 21, att_w, SUB_INK, "rm", bold=True)
                _text(draw, left, fy_card + 50, card.display_name, 28, max(100, right - left - att_w - 12), INK, display=True)
                sub_txt = "Platformer" if card.mode == "plat" else ("Classic" if card.mode == "classic" else "Level")
                _text(draw, left, fy_card + 86, sub_txt, 19, right - left, SUB_INK)

    return _encode_png(canvas)
