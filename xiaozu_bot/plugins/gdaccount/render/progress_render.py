"""B2-style Pillow renderers for *gdprogress (single-level & 7-day digest).

Call render_single_level() / render_weekly() on a worker thread.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from io import BytesIO
from math import ceil
from typing import TYPE_CHECKING

from PIL import Image, ImageChops, ImageDraw, ImageOps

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
TRACK_BORDER = "#ebd6e1"
FILL_PINK = "#f687ab"
GRID_LINE = "#f3dfe8"
PLACEHOLDER_TOP = "#f7eef5"
PLACEHOLDER_BOTTOM = "#efe1ec"

SINGLE_WIDTH = 1100
SINGLE_INNER = SINGLE_WIDTH - pr.MARGIN * 2

# Single-level layout geometry constants (cover geometry is fixed for tests).
HEADER_TOP = 24
HEADER_H = 88
HERO_H = 330
COVER_PAD = 18
COVER_W = 522
PROG_H = 300
FLUKE_H = 176
SOURCES_H = 128
BOTTOM_PAD = 26

HERO_BADGE_CY = 50
HERO_TITLE_CY = 52
HERO_TITLE_MIN_PT = 28
HERO_META_CY = 98
HERO_META_BOTTOM = 114
HERO_BAR_LABEL_Y = 144
HERO_BAR_TOP = 170
HERO_BAR_H = 36
HERO_BANNER_H = 52
HERO_KPI_H = 70
HERO_KPI_BOTTOM_PAD = 26

CHART_TOP_OFFSET = 100
CHART_BOTTOM_PAD = 34
CHART_LABEL_MIN_GAP = 56
CHART_OVERSAMPLE = 2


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
    min_size: int | None = None,
) -> None:
    """Draw crisp text without muddy faux-bold stroke on regular body labels."""
    text = " ".join(str(text).split())[:180] or "--"
    cjk = any(ord(ch) > 255 for ch in text)
    use_disp = display and text.isascii()
    font = pr._font(size, use_disp, cjk)
    min_pt = min(14, size) if min_size is None else min(min_size, size)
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
    norm_diff = (
        demon_difficulty.strip().title()
        if isinstance(demon_difficulty, str) and demon_difficulty.strip()
        else None
    )
    return official_levels.resolve_level_face_index(
        namespace=namespace,
        level_id=level_id,
        demon_difficulty=norm_diff,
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


def _vertical_gradient(w: int, h: int, top_color: str, bottom_color: str) -> Image.Image:
    """Create a smooth vertical RGB gradient between two hex colors."""
    ramp = Image.linear_gradient("L").resize((w, h))
    top_img = Image.new("RGB", (w, h), top_color)
    bot_img = Image.new("RGB", (w, h), bottom_color)
    return Image.composite(bot_img, top_img, ramp)


def _horizontal_gradient(w: int, h: int, left_color: str, right_color: str) -> Image.Image:
    """Create a smooth horizontal RGB gradient between two hex colors."""
    ramp = Image.linear_gradient("L").rotate(90, expand=True).resize((w, h))
    left_img = Image.new("RGB", (w, h), left_color)
    right_img = Image.new("RGB", (w, h), right_color)
    return Image.composite(right_img, left_img, ramp)


def _alpha_composite_region(
    canvas: Image.Image, overlay: Image.Image, x: int, y: int
) -> None:
    """Composite an RGBA overlay onto a cropped region of canvas in place."""
    bw, bh = overlay.size
    region = canvas.crop((x, y, x + bw, y + bh)).convert("RGBA")
    blended = Image.alpha_composite(region, overlay).convert("RGB")
    canvas.paste(blended, (x, y))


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
    out_has_photo: list[bool] | None = None,
) -> Image.Image:
    key = official_levels.cover_key(namespace, level_id)
    data = images.get(key)
    if data is None and namespace == "online":
        data = images.get(level_id)
    if data is None:
        data = images.get((namespace, level_id))
    thumb: Image.Image | None = None
    has_photo = False
    if data:
        try:
            with Image.open(BytesIO(data)) as src:
                thumb = ImageOps.fit(src.convert("RGB"), (w, h), pr.RESAMPLE)
                has_photo = True
        except (OSError, ValueError):
            thumb = None
    if thumb is None and use_no_thumb:
        thumb = ImageOps.fit(pr._asset("noThumb.png").convert("RGB"), (w, h), pr.RESAMPLE)
        has_photo = True
    if thumb is None:
        thumb = _vertical_gradient(w, h, PLACEHOLDER_TOP, PLACEHOLDER_BOTTOM)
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
    if out_has_photo is not None:
        out_has_photo.append(has_photo)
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
    canvas.save(buf, "PNG", compress_level=6)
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


def _draw_progress_bar(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    pb: int,
    *,
    completed: bool,
    prev_pb: int | None = None,
) -> None:
    """Draw a rounded progress bar with rectangular fill clipped to the track mask."""
    radius = h // 2
    draw.rounded_rectangle((x, y, x + w, y + h), radius, TRACK_BG)

    # Clip a rectangular fill to the track mask so 98% has no crescent and 1% stays inside.
    if pb > 0:
        fill_w = w if pb >= 100 else max(radius, round(w * pb / 100))
        bar_fill = GOLD_BAR if completed else FILL_PINK
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        ld.rectangle((0, 0, fill_w, h), fill=bar_fill)
        # Alpha-composite a subtle top highlight (ImageDraw.rectangle on RGBA overwrites alpha).
        sheen = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(sheen).rectangle((0, 0, fill_w, h // 2), fill=(255, 255, 255, 44))
        layer = Image.alpha_composite(layer, sheen)
        if prev_pb is not None and 0 < prev_pb < pb:
            prev_x = max(2, min(w - 3, round(w * prev_pb / 100)))
            ImageDraw.Draw(layer).line(
                (prev_x, 3, prev_x, h - 4), fill=(255, 255, 255, 255), width=3
            )
        track_mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(track_mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, 255)
        alpha = ImageChops.multiply(layer.getchannel("A"), track_mask)
        layer.putalpha(alpha)
        _alpha_composite_region(canvas, layer, x, y)

    # Continuous outline painted last over the clipped fill.
    draw.rounded_rectangle((x, y, x + w, y + h), radius, fill=None, outline=TRACK_BORDER, width=2)
    _text(
        draw,
        x + w // 2,
        y + h // 2,
        f"{pb}%",
        26,
        max(80, w - 24),
        "white",
        "mm",
        display=True,
        outline=3,
    )


def _select_progression_labels(
    pts: list[tuple[int, int]],
    deltas: list[int],
    plot_width: int,
) -> set[int]:
    """Select well-spaced milestone indices prioritizing endpoints, jumps, and spread."""
    n = len(pts)
    if n == 0:
        return set()
    selected: set[int] = {n - 1}
    if n > 1 and abs(pts[0][0] - pts[n - 1][0]) >= CHART_LABEL_MIN_GAP:
        selected.add(0)
    max_labels = max(2, min(10, int(plot_width // CHART_LABEL_MIN_GAP)))
    remaining = set(range(1, n - 1))
    while len(selected) < max_labels and remaining:
        best_idx: int | None = None
        best_key: tuple[int, int, int] | None = None
        for idx in remaining:
            px = pts[idx][0]
            min_gap = min(abs(px - pts[other][0]) for other in selected)
            if min_gap < CHART_LABEL_MIN_GAP:
                continue
            # Prefer largest jump first, then widest horizontal gap to break ties evenly.
            key = (deltas[idx], min_gap, idx)
            if best_key is None or key > best_key:
                best_key = key
                best_idx = idx
        if best_idx is None:
            break
        selected.add(best_idx)
        remaining.remove(best_idx)
    return selected


def _draw_progression_panel(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    y: int,
    model: SingleLevelProgressModel,
) -> None:
    """Draw the New Best Progression chart with 2x oversampled vector primitives."""
    w = SINGLE_WIDTH
    pr._panel(draw, pr.MARGIN, y, SINGLE_INNER, PROG_H)
    n = len(model.milestones)
    _title(draw, y, "New Best Progression", f"{n} New Bests", width=w)

    px0 = 112
    py0 = y + CHART_TOP_OFFSET
    px1 = w - 68
    py1 = y + PROG_H - CHART_BOTTOM_PAD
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

    spacing = (px1 - px0) / n
    base_r = max(3, min(7, round(spacing / 4)))
    ring = 2 if base_r <= 4 else 3
    line_w = 5 if n <= 25 else 4
    clear_idx = n - 1 if model.completed else -1

    # Render area, polyline, glow, and dots at 2x over the plot bounding box only.
    pad = 36
    bx0 = max(pr.MARGIN + 8, px0 - pad)
    by0 = max(y + 56, py0 - pad)
    bx1 = min(w - pr.MARGIN - 8, px1 + pad)
    by1 = min(y + PROG_H - 8, py1 + pad)
    bw, bh = bx1 - bx0, by1 - by0
    s = CHART_OVERSAMPLE
    hi = Image.new("RGBA", (bw * s, bh * s), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hi, "RGBA")

    def _to_hi(pt: tuple[int, int]) -> tuple[int, int]:
        return ((pt[0] - bx0) * s, (pt[1] - by0) * s)

    hi_pts = [_to_hi(pt) for pt in pts]
    hi_py1 = (py1 - by0) * s

    if len(hi_pts) >= 2:
        hd.polygon(
            [(hi_pts[0][0], hi_py1), *hi_pts, (hi_pts[-1][0], hi_py1)],
            fill=(250, 118, 159, 40),
        )
        if clear_idx > 0:
            if len(hi_pts) >= 3:
                hd.line(hi_pts[:-1], fill=pr.PINK, width=line_w * s, joint="curve")
            hd.line(
                [hi_pts[-2], hi_pts[-1]],
                fill=GOLD_DOT,
                width=(line_w + 1) * s,
                joint="curve",
            )
        else:
            hd.line(hi_pts, fill=pr.PINK, width=line_w * s, joint="curve")

    for idx, (hx, hy_pt) in enumerate(hi_pts):
        step = model.milestones[idx]
        if idx == clear_idx:
            for glow_r, glow_a in ((22, 70), (14, 110)):
                gr = glow_r * s
                hd.ellipse(
                    (hx - gr, hy_pt - gr, hx + gr, hy_pt + gr),
                    fill=(246, 193, 73, glow_a),
                )
            continue
        r = (base_r + 2) if idx == n - 1 else base_r
        outer_r = (r + ring) * s
        inner_r = r * s
        dot_col = GOLD_DOT if step.is_recent else pr.PINK
        hd.ellipse(
            (hx - outer_r, hy_pt - outer_r, hx + outer_r, hy_pt + outer_r),
            fill="#ffffff",
        )
        hd.ellipse(
            (hx - inner_r, hy_pt - inner_r, hx + inner_r, hy_pt + inner_r),
            fill=dot_col,
        )

    lo = hi.resize((bw, bh), pr.RESAMPLE)
    _alpha_composite_region(canvas, lo, bx0, by0)

    # Paste 1x star badge on the completion point after downsampling so it stays crisp.
    if clear_idx >= 0:
        cx_clear, cy_clear = pts[clear_idx]
        _draw_reward_badge(canvas, model.mode, cx_clear, cy_clear, size=34)

    chosen = _select_progression_labels(
        pts,
        [step.delta for step in model.milestones],
        px1 - px0,
    )
    for idx in sorted(chosen):
        tx, ty = pts[idx]
        step = model.milestones[idx]
        is_clear = idx == clear_idx
        dot_r = 17 if is_clear else ((base_r + 2) if idx == n - 1 else base_r)
        lbl_offset = (dot_r + 12) if is_clear else (dot_r + 15)
        lbl_y = ty - lbl_offset
        if lbl_y < py0 - 32:
            lbl_y = ty + lbl_offset
        if is_clear:
            _text(draw, tx, lbl_y, f"{step.percent}%", 22, 86, GOLD_INK, "mm", display=True)
        else:
            _text(draw, tx, lbl_y, f"{step.percent}%", 19, 70, INK, "mm", bold=True)


def _draw_full_fluke_mini_chart(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
) -> None:
    """Draw a 2x-oversampled 0% -> 100% single-leap arc inside the Full Fluke banner."""
    s = CHART_OVERSAMPLE
    hi = Image.new("RGBA", (w * s, h * s), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hi, "RGBA")

    mx0 = 26
    mx1 = w - 30
    my0 = 32
    my1 = h - 28

    # Subtle golden baseline.
    hd.line((mx0 * s, my1 * s, mx1 * s, my1 * s), fill="#e9c46a", width=2 * s)

    # Quadratic Bezier arc from (mx0, my1) to (mx1, my0) evoking a single leap.
    ctrl_x = mx0 + (mx1 - mx0) * 0.42
    ctrl_y = my0 + (my1 - my0) * 0.08
    steps = 36
    curve: list[tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / steps
        inv = 1.0 - t
        px = inv * inv * mx0 + 2 * inv * t * ctrl_x + t * t * mx1
        py = inv * inv * my1 + 2 * inv * t * ctrl_y + t * t * my0
        curve.append((px * s, py * s))

    hd.polygon(
        [(mx0 * s, my1 * s), *curve, (mx1 * s, my1 * s)],
        fill=(232, 165, 38, 48),
    )
    hd.line(curve, fill=GOLD_DOT, width=5 * s, joint="curve")

    # Start dot (0%): white center with gold outline.
    r0 = 5 * s
    hd.ellipse(
        (mx0 * s - r0, my1 * s - r0, mx0 * s + r0, my1 * s + r0),
        fill="#ffffff",
        outline=GOLD_DOT,
        width=2 * s,
    )
    # End dot (100%): gold dot with white halo ring.
    r1_outer = 10 * s
    r1_inner = 7 * s
    hd.ellipse(
        (mx1 * s - r1_outer, my0 * s - r1_outer, mx1 * s + r1_outer, my0 * s + r1_outer),
        fill="#ffffff",
    )
    hd.ellipse(
        (mx1 * s - r1_inner, my0 * s - r1_inner, mx1 * s + r1_inner, my0 * s + r1_inner),
        fill=GOLD_DOT,
    )

    lo = hi.resize((w, h), pr.RESAMPLE)
    _alpha_composite_region(canvas, lo, x, y)
    _text(draw, x + mx0, y + my1 + 16, "0%", 16, 48, GOLD_INK, "mm", bold=True)
    _text(draw, x + mx1, y + my0 - 18, "100%", 16, 62, GOLD_INK, "mm", bold=True)


def _draw_full_fluke_panel(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    y: int,
    model: SingleLevelProgressModel,
) -> None:
    """Render the dedicated warm-gold Full Fluke celebration panel below hero."""
    pr._panel(draw, pr.MARGIN, y, SINGLE_INNER, FLUKE_H)

    bx = pr.MARGIN + 18
    by = y + 18
    bw = SINGLE_INNER - 36
    bh = FLUKE_H - 36
    radius = 24

    # Warm gold horizontal gradient base + soft top-down white sheen.
    banner = _horizontal_gradient(bw, bh, "#fff4cf", "#ffe08a").convert("RGBA")
    sheen_h = bh // 2
    sheen_ramp = Image.linear_gradient("L").resize((bw, sheen_h))
    sheen_alpha = sheen_ramp.point(lambda v: int((255 - v) * 60 / 255))
    sheen = Image.new("RGBA", (bw, bh), (255, 255, 255, 0))
    sheen.paste(Image.new("RGBA", (bw, sheen_h), (255, 255, 255, 255)), (0, 0), sheen_alpha)
    banner = Image.alpha_composite(banner, sheen)

    star_cx = 96
    star_cy = bh // 2

    # Clip banner to rounded corners and composite onto canvas.
    banner_mask = Image.new("L", (bw, bh), 0)
    ImageDraw.Draw(banner_mask).rounded_rectangle((0, 0, bw - 1, bh - 1), radius, 255)
    banner.putalpha(ImageChops.multiply(banner.getchannel("A"), banner_mask))
    _alpha_composite_region(canvas, banner, bx, by)
    draw.rounded_rectangle(
        (bx, by, bx + bw - 1, by + bh - 1),
        radius,
        fill=None,
        outline="#efc457",
        width=2,
    )

    # Left star and 2 crisp warm-gold accent sparkles.
    _draw_reward_badge(canvas, "classic", bx + star_cx, by + star_cy, size=92)
    _draw_sparkle(draw, bx + star_cx + 46, by + star_cy - 34, 7.5, "#f5be3b")
    _draw_sparkle(draw, bx + star_cx - 46, by + star_cy + 30, 5.5, "#e6a320")

    # Right mini 0% -> 100% leap chart when banner width allows.
    mini_w = 230
    mini_margin_r = 28
    text_left = bx + star_cx + 64
    show_mini = bw >= 760
    if show_mini:
        mini_x = bx + bw - mini_margin_r - mini_w
        mini_y = by + 10
        _draw_full_fluke_mini_chart(canvas, draw, mini_x, mini_y, mini_w, bh - 20)
        text_max_w = mini_x - text_left - 20
    else:
        text_max_w = bx + bw - text_left - 24

    # Center title and attempt subtitle.
    mid_y = by + bh // 2
    _text(
        draw,
        text_left,
        mid_y - 18,
        "FULL FLUKE",
        50,
        text_max_w,
        "white",
        "lm",
        display=True,
        outline=5,
    )
    if model.total_attempts == 1 and not model.attempts_is_lower_bound:
        subtitle = "0% -> 100% on the very first attempt"
    elif model.total_attempts is not None and model.total_attempts >= 1:
        prefix = "≥" if model.attempts_is_lower_bound else ""
        unit = "attempt" if model.total_attempts == 1 else "attempts"
        subtitle = f"0% -> 100% in a single run · {prefix}{model.total_attempts:,} {unit}"
    else:
        subtitle = "0% -> 100% in a single run"
    _text(draw, text_left, mid_y + 28, subtitle, 21, text_max_w, GOLD_INK, "lm")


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

    has_prog = bool(model.show_progression and model.milestones)
    has_fluke = bool(model.is_full_fluke)
    has_sources = bool(model.show_sources and model.active_sources)

    total_h = HEADER_TOP + HEADER_H + pr.GAP + HERO_H
    if has_fluke:
        total_h += pr.GAP + FLUKE_H
    if has_prog:
        total_h += pr.GAP + PROG_H
    if has_sources:
        total_h += pr.GAP + SOURCES_H
    total_h += BOTTOM_PAD

    canvas = Image.new("RGB", (w, total_h), pr.BG)
    draw = ImageDraw.Draw(canvas)

    # 1. Compact Header
    pr._panel(draw, pr.MARGIN, HEADER_TOP, inner, HEADER_H)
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
        color=SUB_INK,
        size=19,
        height=38,
        bold=model.source_kind == "service",
    )

    # 2. Hero Level Panel (fixed 522x294 cover geometry)
    hy = HEADER_TOP + HEADER_H + pr.GAP
    pr._panel(draw, pr.MARGIN, hy, inner, HERO_H)
    cov_x = pr.MARGIN + COVER_PAD
    cov_y = hy + COVER_PAD
    cov_w = COVER_W
    cov_h = HERO_H - COVER_PAD * 2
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
    cover_has_photo: list[bool] = []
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
        out_has_photo=cover_has_photo,
    )
    has_photo = bool(cover_has_photo and cover_has_photo[0])
    if has_photo:
        pr._scrim(canvas, mask, cov_x, cov_y, depth=90, peak=160)

    # Mode and difficulty badge at top-left of cover (ASCII + star/moon sprite)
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
    if has_photo:
        _text(draw, cov_x + 20, cov_y + cov_h - 24, id_label, 21, 260, "#ffe3ee", outline=3)
    else:
        _text(draw, cov_x + 20, cov_y + cov_h - 24, id_label, 21, 260, SUB_INK)

    # Right column inside Hero
    rx = cov_x + cov_w + 28
    col_w = r_right - rx
    badge_right = r_right
    badge_cy = hy + HERO_BADGE_CY
    if model.primary_badge:
        bw1 = _pill_width(model.primary_badge, 19, pad_x=14)
        _pill(
            draw,
            badge_right - bw1,
            badge_cy,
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
    if model.secondary_badge and badge_right - rx > 220:
        bw2 = _pill_width(model.secondary_badge, 17, pad_x=10)
        if badge_right - bw2 - rx >= 156:
            _pill(
                draw,
                badge_right - bw2,
                badge_cy,
                model.secondary_badge,
                bg=SOFT_PINK,
                border=PILL_BORDER,
                color=SUB_INK,
                size=17,
                height=36,
                pad_x=10,
            )
            badge_right -= bw2 + 8

    name_max_w = max(170, badge_right - rx - 10)
    _text(
        draw,
        rx,
        hy + HERO_TITLE_CY,
        model.display_name,
        42,
        name_max_w,
        INK,
        display=True,
        min_size=HERO_TITLE_MIN_PT,
    )

    meta_cy = hy + HERO_META_CY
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
        cy=meta_cy,
        total_coins=model.total_coins,
        collected_coins=model.collected_coins,
        coin_kind=model.coin_kind,
        size=28,
        gap=4,
    )
    meta_max_w = max(120, col_w - (coins_w + 14 if coins_w else 0))
    if meta_parts:
        _text(draw, rx, meta_cy, "  ·  ".join(meta_parts), 21, meta_max_w, SUB_INK)

    # Bottom KPI row anchor computed up front so no-bar banners center vertically.
    ky = hy + HERO_H - HERO_KPI_BOTTOM_PAD - HERO_KPI_H

    # Progress bar or vertically centered status banner
    if model.show_pb_bar and model.normal_pb is not None:
        bar_label_y = hy + HERO_BAR_LABEL_Y
        _text(draw, rx, bar_label_y, "Normal Mode", 20, 200, SUB_INK)
        if (
            model.seven_day_pb_raised
            and model.seven_day_pb_best is not None
            and model.seven_day_pb_before is not None
        ):
            delta_txt = f"7d {model.seven_day_pb_before}% -> {model.seven_day_pb_best}%"
            bw_pb = _pill_width(delta_txt, 18, pad_x=12)
            if r_right - bw_pb > rx + 140:
                _pill(
                    draw,
                    r_right - bw_pb,
                    bar_label_y,
                    delta_txt,
                    bg=GOLD_BG if model.completed else PILL_BG,
                    border=GOLD_BORDER if model.completed else PILL_BORDER,
                    color=GOLD_INK if model.completed else SUB_INK,
                    size=18,
                    height=32,
                    pad_x=12,
                    bold=True,
                )

        bar_top = hy + HERO_BAR_TOP
        bar_h = HERO_BAR_H
        bar_cy = bar_top + bar_h // 2
        star_pad = 22 if model.completed else 0
        bar_w = max(160, col_w - star_pad)
        prev_pb = (
            model.seven_day_pb_before
            if model.seven_day_pb_raised and model.seven_day_pb_before is not None
            else None
        )
        _draw_progress_bar(
            canvas,
            draw,
            rx,
            bar_top,
            bar_w,
            bar_h,
            model.normal_pb,
            completed=model.completed,
            prev_pb=prev_pb,
        )
        if model.completed:
            _draw_reward_badge(canvas, model.mode, rx + bar_w - 2, bar_cy, size=44)
    else:
        meta_bottom = hy + HERO_META_BOTTOM
        banner_top = meta_bottom + (ky - meta_bottom - HERO_BANNER_H) // 2
        banner_cy = banner_top + HERO_BANNER_H // 2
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
        draw.rounded_rectangle(
            (rx, banner_top, r_right, banner_top + HERO_BANNER_H),
            18,
            banner_bg,
            banner_bd,
            2,
        )
        text_pad_r = 60 if model.completed else 24
        _text(
            draw,
            rx + 20,
            banner_cy,
            banner_text,
            22,
            col_w - 20 - text_pad_r,
            banner_col,
            bold=True,
        )
        if model.completed:
            _draw_reward_badge(canvas, model.mode, r_right - 26, banner_cy, size=38)

    # Compact metrics row at bottom of Hero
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

    kh = HERO_KPI_H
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

    y = hy + HERO_H

    # 3. Full Fluke Celebration Panel (mutually exclusive with progression chart)
    if has_fluke:
        y += pr.GAP
        _draw_full_fluke_panel(canvas, draw, y, model)
        y += FLUKE_H

    # 4. New Best Progression Panel
    if has_prog:
        y += pr.GAP
        _draw_progression_panel(canvas, draw, y, model)
        y += PROG_H

    # 5. Multi-Source Breakdown (auto-folded when only Normal exists)
    if has_sources:
        y += pr.GAP
        pr._panel(draw, pr.MARGIN, y, inner, SOURCES_H)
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
