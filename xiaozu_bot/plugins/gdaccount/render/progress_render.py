"""B2-style Pillow renderers for *gdprogress (single-level & 7-day digest).

Call render_single_level() / render_weekly() on a worker thread.
"""

from __future__ import annotations

from collections.abc import Mapping
from io import BytesIO
from math import ceil
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageOps

from ...gdlevelsearch.render import iconrender
from ...gdlevelsearch.render.theme import DEMON_DIFFICULTY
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
GREEN = "#007c5d"
GREEN_BG = "#e5f6ef"
GREEN_BORDER = "#b2e2cf"
TRACK_BG = "#f2e6ec"
FILL_PINK = "#f687ab"
GRID_LINE = "#f3dfe8"

_STAR_FACE_INDEX: dict[int, int] = {
    1: 1,
    2: 2,
    3: 3,
    4: 4,
    5: 4,
    6: 6,
    7: 6,
    8: 8,
    9: 8,
}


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
        r2 = outline * outline
        for dx in range(-outline, outline + 1):
            for dy in range(-outline, outline + 1):
                if dx * dx + dy * dy <= r2:
                    draw.text((x + dx, y + dy), text, fill=INK, anchor=anchor, font=font)
        draw.text((x, y), text, fill=color, anchor=anchor, font=font)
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


def _title(draw: ImageDraw.ImageDraw, y: int, title: str, hint: str = "") -> None:
    draw.rounded_rectangle((60, y + 22, 70, y + 54), 5, pr.PINK)
    _text(draw, 86, y + 38, title, 28, 560, INK, display=True)
    if hint:
        _text(draw, pr.WIDTH - pr.MARGIN - 32, y + 38, hint, 21, 760, CAPTION, "rm")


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


def _face_index(demon_difficulty: str | None, stars: int | None) -> int:
    if demon_difficulty and demon_difficulty in DEMON_DIFFICULTY:
        return 10 + DEMON_DIFFICULTY[demon_difficulty]
    if stars == 10:
        return 10
    if stars in _STAR_FACE_INDEX:
        return _STAR_FACE_INDEX[stars]
    return 10


def _draw_player_cube(
    canvas: Image.Image, icons: Mapping[str, object], cx: int, cy: int, size: int = 56
) -> None:
    norm = read_model.normalize_icons(icons)
    cube_id = norm.get("cube")
    if isinstance(cube_id, int) and cube_id > 0:
        try:
            src = iconrender.get_icon_from_cols(
                "player",
                cube_id,
                norm.get("color1"),
                norm.get("color2"),
                norm.get("glow"),
                norm.get("glowColor"),
            )
            if src is not None and src.getbbox():
                pr._paste(canvas, src.crop(src.getbbox()), cx, cy, size, size)
                return
        except (KeyError, ValueError, TypeError, OSError, RuntimeError):
            pass
    pr._paste(canvas, pr._face(10), cx, cy, size, size)


def _draw_cover(
    canvas: Image.Image,
    images: Mapping[int, bytes | None],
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
) -> Image.Image:
    data = images.get(level_id) if namespace == "online" else None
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
        pr._paste(
            thumb,
            pr._face(face_index if face_index is not None else _face_index(demon_difficulty, stars)),
            w // 2,
            h // 2,
            icon_sz,
            icon_sz,
        )
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, 255)
    canvas.paste(thumb, (x, y), mask)
    return mask


def _encode_png(canvas: Image.Image) -> bytes:
    buf = BytesIO()
    canvas.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def render_single_level(
    model: SingleLevelProgressModel,
    images: Mapping[int, bytes | None] | None = None,
) -> bytes:
    """Render a single-level *gdprogress PNG card."""
    thumbs = images or {}
    r_right = pr.WIDTH - pr.MARGIN - 32

    header_h = 96
    hero_h = 330
    prog_h = 340 if model.show_progression else 0
    sources_h = 136 if model.show_sources else 0

    total_h = 24 + header_h + pr.GAP + hero_h
    if prog_h:
        total_h += pr.GAP + prog_h
    if sources_h:
        total_h += pr.GAP + sources_h
    total_h += 28

    canvas = Image.new("RGB", (pr.WIDTH, total_h), pr.BG)
    draw = ImageDraw.Draw(canvas)

    # 1. Compact Header
    pr._panel(draw, pr.MARGIN, 24, pr.INNER, header_h)
    _draw_player_cube(canvas, model.icons, 86, 72, 56)
    _text(draw, 134, 70, model.username, 40, 560, "white", display=True, outline=5)

    p2_text = "Single Level Progress"
    p2_w = _pill_width(p2_text, 20)
    _pill(draw, r_right - p2_w, 72, p2_text, bg=PILL_BG, border=PILL_BORDER, color=SUB_INK, size=20, height=40)

    src_text = "Synced" if model.source_kind == "service" else "Local Import"
    p1_w = _pill_width(src_text, 20)
    _pill(
        draw,
        r_right - p2_w - 12 - p1_w,
        72,
        src_text,
        bg=GREEN_BG if model.source_kind == "service" else SOFT_PINK,
        border=GREEN_BORDER if model.source_kind == "service" else PILL_BORDER,
        color=GREEN if model.source_kind == "service" else SUB_INK,
        size=20,
        height=40,
        bold=model.source_kind == "service",
    )

    # 2. Hero Level Panel
    hy = 24 + header_h + pr.GAP
    pr._panel(draw, pr.MARGIN, hy, pr.INNER, hero_h)
    cov_x, cov_y, cov_w, cov_h = pr.MARGIN + 18, hy + 18, 522, hero_h - 36
    mask = _draw_cover(
        canvas,
        thumbs,
        namespace=model.namespace,
        level_id=model.level_id,
        demon_difficulty=model.demon_difficulty,
        face_index=model.face_index, stars=model.stars,
        x=cov_x,
        y=cov_y,
        w=cov_w,
        h=cov_h,
        radius=20,
    )
    pr._scrim(canvas, mask, cov_x, cov_y, depth=90, peak=160)

    # Mode / difficulty badge top-left of cover
    diff_label = model.demon_difficulty or (
        "Unrated" if model.is_unrated else (f"{model.stars}★" if model.stars else "Level")
    )
    tag_w = max(136, _pill_width(diff_label, 20, display=True, pad_x=18) + 32)
    draw.rounded_rectangle(
        (cov_x + 18, cov_y + 16, cov_x + 18 + tag_w, cov_y + 60), 16, "#fff6f9"
    )
    pr._paste(
        canvas,
        pr._face(model.face_index or _face_index(model.demon_difficulty, model.stars)),
        cov_x + 42,
        cov_y + 38,
        30,
        30,
    )
    _text(draw, cov_x + 64, cov_y + 38, diff_label, 20, tag_w - 54, INK, display=True)

    id_label = (
        f"Official #{model.level_id}"
        if model.namespace == "official"
        else f"ID {model.level_id}"
    )
    _text(draw, cov_x + 20, cov_y + cov_h - 24, id_label, 21, 260, "#ffe3ee", outline=3)

    # Right column inside Hero
    rx = cov_x + cov_w + 34
    badge_right = r_right
    if model.primary_badge:
        bw1 = _pill_width(model.primary_badge, 21)
        _pill(
            draw,
            badge_right - bw1,
            hy + 54,
            model.primary_badge,
            bg=PILL_BG,
            border=PILL_BORDER,
            color=INK,
            size=21,
            height=42,
            bold=True,
        )
        badge_right -= bw1 + 12
    if model.secondary_badge:
        bw2 = _pill_width(model.secondary_badge, 20)
        _pill(
            draw,
            badge_right - bw2,
            hy + 54,
            model.secondary_badge,
            bg=SOFT_PINK,
            border=PILL_BORDER,
            color=SUB_INK,
            size=20,
            height=42,
        )
        badge_right -= bw2 + 12

    name_max_w = max(220, badge_right - rx - 12)
    _text(draw, rx, hy + 56, model.display_name, 50, name_max_w, INK, display=True)

    meta_parts: list[str] = []
    if model.author:
        meta_parts.append(f"by {model.author}")
    if model.mode in ("classic", "plat"):
        meta_parts.append("Platformer" if model.mode == "plat" else "Classic")
    if model.length_label and model.length_label != "Plat":
        meta_parts.append(model.length_label)
    if meta_parts:
        _text(draw, rx, hy + 102, "  ·  ".join(meta_parts), 22, r_right - rx, SUB_INK)

    # Progress section (PB bar or clean non-percentage status for Plat 0/100)
    bar_y = hy + 154
    if model.show_pb_bar and model.normal_pb is not None:
        _text(draw, rx, bar_y, "Normal Progress", 21, 240, SUB_INK)
        if (
            model.seven_day_pb_raised
            and model.seven_day_pb_best is not None
            and model.seven_day_pb_before is not None
        ):
            delta_txt = f"7d PB {model.seven_day_pb_before}% -> {model.seven_day_pb_best}%"
            bw_pb = _pill_width(delta_txt, 19)
            _pill(
                draw,
                r_right - bw_pb,
                bar_y,
                delta_txt,
                bg=GREEN_BG,
                border=GREEN_BORDER,
                color=GREEN,
                size=19,
                height=34,
                bold=True,
            )
        bar_top = hy + 184
        bar_h = 30
        pb = model.normal_pb
        pb_text = f"PB {pb}%"
        pb_w = ceil(pr._font(32, True, False).getlength(pb_text)) + 6
        bar_w = max(120, (r_right - rx) - pb_w - 22)
        draw.rounded_rectangle((rx, bar_top, rx + bar_w, bar_top + bar_h), 15, TRACK_BG)
        fill_w = round(bar_w * pb / 100)
        if fill_w > 0:
            bar_color = GREEN if model.completed else FILL_PINK
            draw.rounded_rectangle(
                (rx, bar_top, rx + fill_w, bar_top + bar_h),
                min(15, fill_w // 2),
                bar_color,
            )
        if (
            model.seven_day_pb_raised
            and model.seven_day_pb_before is not None
            and 0 < model.seven_day_pb_before < pb
        ):
            prev_x = rx + round(bar_w * model.seven_day_pb_before / 100)
            draw.line((prev_x, bar_top + 4, prev_x, bar_top + bar_h - 4), "#ffffff", 3)
        _text(draw, r_right, bar_top + bar_h // 2, pb_text, 32, pb_w + 6, INK, "rm", display=True)
    else:
        banner_bg = GREEN_BG if model.completed else SOFT_PINK
        banner_bd = GREEN_BORDER if model.completed else PILL_BORDER
        banner_col = GREEN if model.completed else SUB_INK
        banner_text = (
            "Cleared · Platformer"
            if model.completed and model.mode == "plat"
            else (
                "Cleared"
                if model.completed
                else ("Excluded from clears" if model.excluded else "No percentage progress recorded")
            )
        )
        draw.rounded_rectangle((rx, hy + 162, r_right, hy + 214), 16, banner_bg, banner_bd, 2)
        _text(draw, rx + 20, hy + 188, banner_text, 22, r_right - rx - 40, banner_col, bold=True)

    # Compact KPI row (2 or 3 tiles)
    kpis: list[tuple[str, str, str]] = []
    if model.total_attempts is not None:
        att_prefix = "≥" if model.attempts_is_lower_bound else ""
        kpis.append(("Total Attempts", f"{att_prefix}{model.total_attempts:,}", INK))
    else:
        kpis.append(("Total Attempts", "--", CAPTION))
    if model.seven_day_attempts is not None:
        att7_prefix = "≥" if model.seven_day_lower_bound else "+"
        kpis.append(("Last 7 Days", f"{att7_prefix}{model.seven_day_attempts:,} Att", GREEN))
    status_color = GREEN if model.completed else (pr.PINK if model.status_label == "In Progress" else SUB_INK)
    kpis.append(("Status", model.status_label, status_color))

    ky = hy + 236
    kh = 72
    gap_k = 14
    kw = (r_right - rx - gap_k * (len(kpis) - 1)) // len(kpis)
    for idx, (cap, val, col) in enumerate(kpis):
        kx = rx + idx * (kw + gap_k)
        draw.rounded_rectangle((kx, ky, kx + kw, ky + kh), 18, SOFT_PINK, PILL_BORDER, 2)
        _text(draw, kx + 18, ky + 22, cap, 17, kw - 28, CAPTION)
        _text(draw, kx + 18, ky + 50, val, 26, kw - 28, col, display=True)

    y = hy + hero_h

    # 3. k88 New Best Progression Panel
    if model.show_progression and model.milestones:
        y += pr.GAP
        pr._panel(draw, pr.MARGIN, y, pr.INNER, prog_h)
        n = len(model.milestones)
        _title(draw, y, "New Best Progression", f"{n} New Bests  ·  k88 Save History")

        px0, py0, px1, py1 = 116, y + 88, pr.WIDTH - 76, y + prog_h - 56
        for pct in (0, 25, 50, 75, 100):
            gy = round(py1 - (py1 - py0) * pct / 100)
            line_col = "#e6bdd0" if pct == 100 else GRID_LINE
            draw.line((px0, gy, px1, gy), line_col, 2)
            _text(draw, px0 - 14, gy, f"{pct}%", 18, 60, CAPTION, "rm")

        pts: list[tuple[int, int]] = []
        for idx, step in enumerate(model.milestones):
            tx = round(px0 + (px1 - px0) * (idx + 0.5) / n)
            ty = round(py1 - (py1 - py0) * step.percent / 100)
            pts.append((tx, ty))

        if len(pts) >= 2:
            overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            odraw = ImageDraw.Draw(overlay)
            odraw.polygon([(pts[0][0], py1), *pts, (pts[-1][0], py1)], fill=(250, 118, 159, 42))
            canvas.paste(Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB"))
            draw = ImageDraw.Draw(canvas)
            for idx in range(len(pts) - 1):
                draw.line((pts[idx], pts[idx + 1]), pr.PINK, 5)

        # Thin labels cleanly when a level has >12 k88 milestones so text never collides.
        label_stride = max(1, ceil(n / 10))
        for idx, ((tx, ty), step) in enumerate(zip(pts, model.milestones, strict=True)):
            is_last = idx == n - 1
            r = 9 if is_last else 7
            dot_col = GREEN if (step.is_recent or (is_last and model.completed)) else pr.PINK
            draw.ellipse((tx - r - 3, ty - r - 3, tx + r + 3, ty + r + 3), "#ffffff")
            draw.ellipse((tx - r, ty - r, tx + r, ty + r), dot_col)
            show_lbl = is_last or idx == 0 or (idx % label_stride == 0 and (n - 1 - idx) >= label_stride)
            if show_lbl:
                lbl_col = GREEN if (step.is_recent and is_last) else INK
                _text(draw, tx, ty - 24, f"{step.percent}%", 19, 70, lbl_col, "mm", bold=True)
                _text(draw, tx, py1 + 24, f"#{step.index} (+{step.delta})", 16, 108, CAPTION, "mm")
        y += prog_h

    # 4. Multi-Source Breakdown (auto-folded when only Normal exists)
    if model.show_sources and model.active_sources:
        y += pr.GAP
        pr._panel(draw, pr.MARGIN, y, pr.INNER, sources_h)
        count = len(model.active_sources)
        _title(draw, y, "Entry Sources", f"{count} Active Sources")
        ew = (pr.INNER - 72 - (count - 1) * 16) // count
        ey = y + 68
        for idx, src in enumerate(model.active_sources):
            ex = pr.MARGIN + 36 + idx * (ew + 16)
            bg = GREEN_BG if src.completed else SOFT_PINK
            bd = GREEN_BORDER if src.completed else PILL_BORDER
            draw.rounded_rectangle((ex, ey, ex + ew, ey + 48), 16, bg, bd, 2)
            _text(draw, ex + 20, ey + 24, src.label, 20, 140, INK, "lm", bold=True)
            _text(
                draw,
                ex + ew - 20,
                ey + 24,
                src.detail,
                19,
                max(60, ew - 160),
                GREEN if src.completed else SUB_INK,
                "rm",
            )

    return _encode_png(canvas)


def render_weekly(
    model: WeeklyProgressModel,
    images: Mapping[int, bytes | None] | None = None,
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
        _title(draw, y, "7-Day Gains", "Verified rolling 168h deltas")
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
            else f"{model.total_clears} Confirmed Clears  ·  Strict play_report"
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
            _draw_cover(
                canvas,
                thumbs,
                namespace=item.namespace,
                level_id=item.level_id,
                demon_difficulty=item.demon_difficulty,
                face_index=item.face_index, stars=item.stars,
                x=cx + 8,
                y=cy_card + 8,
                w=134,
                h=76,
                radius=14,
            )
            pr._paste(
                canvas,
                pr._face(item.face_index or _face_index(item.demon_difficulty, item.stars)),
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
