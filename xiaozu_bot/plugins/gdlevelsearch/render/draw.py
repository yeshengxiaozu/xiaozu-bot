"""Async data fetching and layered Pillow rendering for GD level cards.

Layout constants and cached drawing primitives live in ``render/theme.py``;
pure view-model assembly lives in ``render/viewmodel.py``.
"""

from __future__ import annotations

import asyncio
import io
import json
from functools import lru_cache
from pathlib import Path
from typing import TypeVar

from nonebot import logger
from PIL import Image, ImageDraw, ImageFont

from ..api.aredlapi import Aredl
from ..api.gdapi import DEMON_STARS, OFFICIAL_LEVELS, GDLevel, get_level_by_id
from ..api.gddl_store import get_by_id
from ..api.gddlapi import Gddl, GDDLLevel, GDDLSearchEntry
from ..api.listsapi import Lists
from ..api.nlwapi import Nlw
from ..api.platapi import Platapi
from ..api.ratedplusapi import Ratedplus
from ..api.thumbnail import fetch_thumbnail
from ..api.unratedlevels import UnratedLevels
from ..paths import PLUGIN_DIR, RES_DIR
from ..services import prefetch
from ..services.performance import measure
from .special_themes import SpecialTheme, pick_special_theme, render_special_background
from .theme import (
    CANVAS_H,
    CANVAS_W,
    CARD_BETWEEN_TITLE_AND_LINES,
    CARD_BG_COLOR,
    CARD_BG_RADIUS,
    CARD_BOTTOM_PADDING,
    CARD_INTER_LINE_SPACING,
    CARD_LINE_FONT_SIZE,
    CARD_LINE_MIN_FONT_SIZE,
    CARD_TOP_PADDING,
    CARD_WIDTH,
    DEFAULT_TIER_COLOR,
    DESIRED_BLOCK_HEIGHT,
    DIFF_Y_EXTRA,
    FONT_PUSAB_SUB,
    FONT_PUSAB_TITLE,
    FONT_SANS_SMALL,
    ICON_ALLOWED_EXTRA,
    ICON_DEFAULT_H,
    ICON_MIN_H,
    ICON_MIN_SCALE,
    ICON_NEGATIVE_MARGIN,
    ICON_SPACING,
    OUTLINE_SUB,
    OUTLINE_TITLE,
    PANEL_BOTTOM_OFFSET,
    PANEL_MARGIN,
    PANEL_PAD,
    PANEL_RADIUS,
    RIGHT_BG_SPACING,
    SIDEBAR_MIN_AVAIL_PX,
    SIDEBAR_TEXT_LEFT,
    SIDEBAR_TEXT_RIGHT_MARGIN,
    SPACING_SMALL,
    SPACING_SONG_LINE,
    SPACING_TIER_ROW,
    THUMB_H,
    THUMB_RADIUS,
    THUMB_SHADOW_OFFSET,
    THUMB_W,
    TIER_COLOR_MAP,
    TITLE_FONT_SIZE,
    _layout_sidebar_text,
    _load_font,
    _load_icon_at_height,
    _load_scaled_rgba,
    _load_static_rgba,
    _no_thumb_image,
    _panel_rect,
    _rounded_mask,
    _sidebar_rect,
    _thumbnail_shadow_tile,
    create_vertical_gradient,
    draw_outlined_text,
    rounded_image,
)
from .viewmodel import (
    FetchedData,
    LevelRenderData,
    _aredl_entry_is_ranked,
    _build_render_data,
)

# NONG song index. Missing or corrupt cache only degrades song names and must
# never prevent the plugin from loading.
nong_index: dict = {}
NONG_PATH = PLUGIN_DIR / "data" / "nong_index.json"


def reload_nong_index() -> None:
    """Reload the NONG song index from disk, keeping the prior copy on error."""
    global nong_index
    try:
        with NONG_PATH.open(encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise TypeError(f"song index is a {type(data).__name__}, not an object")
    except (OSError, ValueError, TypeError):
        logger.warning(f"NONG index not available: {NONG_PATH}")
        return
    # Keep only the two fields read by _resolve_song_lines so thousands of
    # download URLs do not stay resident in memory.
    nong_index = {
        key: {
            field: value
            for field, value in entry.items()
            if field in ("name", "artist")
        }
        if isinstance(entry, dict)
        else entry
        for key, entry in data.items()
    }


def reload() -> None:
    """Reload every on-disk asset draw.py caches in memory."""
    reload_nong_index()


reload_nong_index()

T = TypeVar("T")


def _optional_remote_result(
    value: T | BaseException,
    source: str,
) -> T | None:
    if isinstance(value, asyncio.CancelledError):
        raise value
    if isinstance(value, BaseException):
        if not isinstance(value, Exception):
            raise value
        logger.warning(f"{source} lookup failed while rendering: {value}")
        return None
    return value


def _alpha_composite_at(
    canvas: Image.Image, tile: Image.Image, xy: tuple[int, int]
) -> None:
    """Alpha-composite a small RGBA tile onto ``canvas`` in-place, clipping bounds."""
    x, y = xy
    src_x = max(0, -x)
    src_y = max(0, -y)
    dest_x = max(0, x)
    dest_y = max(0, y)
    if (
        dest_x < canvas.width
        and dest_y < canvas.height
        and src_x < tile.width
        and src_y < tile.height
    ):
        canvas.alpha_composite(tile, dest=(dest_x, dest_y), source=(src_x, src_y))


def _fit_card_line_font(
    draw: ImageDraw.ImageDraw,
    font_path: Path,
    lines: tuple[str, ...],
    max_width: int,
) -> ImageFont.FreeTypeFont:
    """Shrink the card body font until every non-empty line fits ``max_width``."""
    font = _load_font(font_path, CARD_LINE_MIN_FONT_SIZE)
    for size in range(CARD_LINE_FONT_SIZE, CARD_LINE_MIN_FONT_SIZE - 1, -1):
        font = _load_font(font_path, size)
        if all(draw.textbbox((0, 0), line, font=font)[2] <= max_width for line in lines if line):
            return font
    return font


@lru_cache(maxsize=4)
def _base_background(left_bg_path: Path) -> Image.Image:
    """Build and cache the static background template; callers must copy it."""
    size = (CANVAS_W, CANVAS_H)
    base = create_vertical_gradient(size, (255, 180, 220), (255, 240, 250)).convert("RGBA")

    panel_mask = _rounded_mask(size, _panel_rect(), PANEL_RADIUS)
    sidebar_mask = _rounded_mask(size, _sidebar_rect(), PANEL_RADIUS)

    left_bg = _load_scaled_rgba(left_bg_path, size)
    if left_bg is not None:
        left_bg_masked = Image.composite(
            left_bg, Image.new("RGBA", size, (0, 0, 0, 0)), panel_mask
        )
        base = Image.alpha_composite(base, left_bg_masked)

    # Sidebar background is opaque white, so pasting with the cached mask avoids
    # allocating and blending two full-canvas RGBA layers.
    base.paste((255, 255, 255, 255), (0, 0), sidebar_mask)
    return base


def _draw_background(
    data: LevelRenderData, theme: SpecialTheme | None = None
) -> Image.Image:
    if theme is not None:
        return render_special_background(theme)
    return _base_background(data.left_bg_path).copy()


@lru_cache(maxsize=64)
def _coin_sprite(coin_kind: str, collected: bool, size: int) -> Image.Image | None:
    """Return a cached RGBA coin sprite (secret gold / verified silver / unverified bronze)."""
    filename = "secret_coin.png" if coin_kind == "secret" else "user_coin.png"
    base = _load_static_rgba(RES_DIR / filename)
    if base is None:
        return None
    sprite = base.resize((size, size), Image.Resampling.LANCZOS)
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
        a = a.point(lambda v: int(v * 0.62))
        sprite = Image.merge("RGBA", (r, g, b, a))
    return sprite


def _overlaps_badge(box, badge) -> bool:
    return bool(
        badge
        and box[2] + SPACING_SMALL > badge[0]
        and box[1] < badge[3]
        and box[3] > badge[1]
    )


def _draw_personal(img, draw, data, font, x, y, right, badge):
    if not data.id_line:
        return
    mark = data.personal
    has_mark = bool(mark and 1 <= mark <= 100)
    total_coins = max(0, min(3, int(data.total_coins or 0)))
    if not has_mark and total_coins <= 0:
        return
    _, top, end, bottom = draw.textbbox((x, y), data.id_line, font=font, stroke_width=OUTLINE_SUB)
    cursor = end + SPACING_SMALL
    if has_mark:
        if mark == 100:
            with Image.open(RES_DIR / "GJ_completesIcon_001.png") as source:
                height = bottom - top
                width = max(1, round(height * source.width / source.height))
                icon = source.convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)
            box = (cursor, top, cursor + width, bottom)
        else:
            text = f"{mark}%"
            start = (cursor + OUTLINE_SUB, y)
            box = draw.textbbox(start, text, font=font, stroke_width=OUTLINE_SUB)
        if box[2] <= right and not _overlaps_badge(box, badge):
            if mark == 100:
                _alpha_composite_at(img, icon, (int(cursor), int(top)))
            else:
                draw_outlined_text(draw, start, text, font, fill="#FFD700", outline_width=OUTLINE_SUB)
            cursor = box[2] + 12

    if total_coins <= 0:
        return
    lit = (
        max(0, min(total_coins, data.collected_coins))
        if isinstance(data.collected_coins, int) and not isinstance(data.collected_coins, bool)
        else 0
    )
    center_y = (top + bottom) / 2
    default_size = max(24, min(int(bottom - top), 36))
    chosen: tuple[int, int] | None = None
    for coin_size, coin_gap in ((default_size, 4), (28, 3)):
        strip_w = total_coins * coin_size + (total_coins - 1) * coin_gap
        cy0 = round(center_y - coin_size / 2)
        cbox = (cursor, cy0, cursor + strip_w, cy0 + coin_size)
        if cbox[2] <= right and not _overlaps_badge(cbox, badge):
            chosen = (coin_size, coin_gap)
            break
    if chosen is None:
        return
    coin_size, coin_gap = chosen
    cy0 = round(center_y - coin_size / 2)
    for idx in range(total_coins):
        sprite = _coin_sprite(data.coin_kind, idx < lit, coin_size)
        if sprite is not None:
            _alpha_composite_at(img, sprite, (int(cursor + idx * (coin_size + coin_gap)), int(cy0)))


def _draw_main_panel(
    img: Image.Image,
    data: LevelRenderData,
    theme: SpecialTheme | None = None,
) -> Image.Image:
    draw = ImageDraw.Draw(img)
    font_title = _load_font(data.pusab_font_path, FONT_PUSAB_TITLE)
    font_sub = _load_font(data.pusab_font_path, FONT_PUSAB_SUB)
    font_small = _load_font(data.sans_font_path, FONT_SANS_SMALL)
    panel = _panel_rect()
    x = panel[0] + PANEL_PAD
    y = panel[1] + PANEL_PAD

    title_bbox = draw.textbbox((0, 0), data.level_line, font=font_title)
    title_h = int(title_bbox[3] - title_bbox[1])
    title_w = title_bbox[2]
    draw_outlined_text(
        draw,
        (x, y),
        data.level_line,
        font_title,
        fill="white",
        outline="black",
        outline_width=OUTLINE_TITLE,
    )
    title_y = y

    badge = None
    if data.derived_suffix or data.derived_difficulty:
        derived_lines: list[tuple[str, str | tuple[int, int, int]]] = []
        if data.derived_suffix:
            derived_lines.append((data.derived_suffix, (255, 255, 255)))
        if data.derived_difficulty:
            derived_lines.append(
                (
                    data.derived_difficulty,
                    TIER_COLOR_MAP.get(data.derived_difficulty, DEFAULT_TIER_COLOR),
                )
            )
        derived_line_h = draw.textbbox((0, 0), "A", font=font_sub)[3]
        max_line_w = max(
            draw.textbbox((0, 0), text, font=font_sub)[2] for text, _ in derived_lines
        )
        card_w = max_line_w + 24
        card_h = (
            len(derived_lines) * derived_line_h
            + 24
            + max(0, len(derived_lines) - 1) * SPACING_SMALL
        )
        card_x = panel[2] - PANEL_PAD - card_w
        card_y = title_y - 16
        panel_inner_w = (panel[2] - panel[0]) - 2 * PANEL_PAD
        if title_w + SPACING_SMALL + card_w > panel_inner_w:
            card_y += title_h
        badge = (card_x, card_y, card_x + card_w, card_y + card_h)
        badge_tile = Image.new("RGBA", (max(1, int(card_w)), max(1, int(card_h))), (0, 0, 0, 51))
        _alpha_composite_at(img, badge_tile, (int(card_x), int(card_y)))
        draw = ImageDraw.Draw(img)
        text_x = card_x + 12
        text_y = card_y + 16
        for text, fill in derived_lines:
            draw_outlined_text(
                draw,
                (text_x, text_y),
                text,
                fill=fill,  # type: ignore[arg-type]
                font=font_sub,
                outline_width=OUTLINE_SUB,
            )
            text_y += derived_line_h + SPACING_SMALL

    y += title_h + SPACING_SMALL
    for index, text in enumerate((data.creator_line, data.id_line, data.rank_line)):
        if index == 1:
            _draw_personal(img, draw, data, font_sub, x, y, panel[2] - PANEL_PAD, badge)
        draw_outlined_text(
            draw,
            (x, y),
            text,
            font_sub,
            fill="white",
            outline="black",
            outline_width=OUTLINE_SUB,
        )
        y += draw.textbbox((0, 0), text, font=font_sub)[3] + SPACING_SMALL

    if data.tier_prefix:
        draw_outlined_text(
            draw,
            (x, y),
            data.tier_prefix,
            font_sub,
            fill="white",
            outline="black",
            outline_width=OUTLINE_SUB,
        )
        prefix_w = draw.textbbox((0, 0), data.tier_prefix, font=font_sub)[2]
    else:
        prefix_w = 0
    draw_outlined_text(
        draw,
        (x + prefix_w, y),
        data.tier_category_line,
        font_sub,
        fill=data.tier_color or DEFAULT_TIER_COLOR,
        outline="black",
        outline_width=OUTLINE_SUB,
    )
    y += SPACING_TIER_ROW

    if theme is not None:
        small_fill = theme.main_text_fill
        small_outline = theme.main_text_outline
        skillset_outline_width = theme.main_text_outline_width
    else:
        small_fill = "black"
        small_outline = "white"
        skillset_outline_width = 3
    draw_outlined_text(
        draw,
        (x, y),
        data.skillset_line,
        font_small,
        fill=small_fill,
        outline=small_outline,
        outline_width=skillset_outline_width,
    )
    y += draw.textbbox((0, 0), data.skillset_line, font=font_small)[3] + SPACING_SMALL
    draw_outlined_text(
        draw,
        (x, y),
        data.song_line1,
        font_small,
        fill=small_fill,
        outline=small_outline,
        outline_width=skillset_outline_width,
    )
    y += SPACING_SONG_LINE
    draw_outlined_text(
        draw,
        (x, y),
        data.song_line2,
        font_small,
        fill=small_fill,
        outline=small_outline,
        outline_width=skillset_outline_width,
    )

    diff_icon_img = _load_static_rgba(data.diff_icon_path)
    if diff_icon_img is not None:
        orig_w, orig_h = diff_icon_img.size
        diff_target_size = (max(1, int(orig_w)), max(1, int(orig_h)))
    else:
        diff_target_size = (320, 280)
    diff_w, diff_h = diff_target_size
    diff_x = panel[2] - PANEL_PAD - diff_w
    diff_y = panel[1] + PANEL_PAD + title_h + DIFF_Y_EXTRA

    if data.featured_fx_path is not None:
        fx_img = _load_scaled_rgba(data.featured_fx_path, diff_target_size)
        if fx_img is not None:
            img.paste(fx_img, (diff_x, diff_y), fx_img)
        else:
            logger.warning(f"[draw] featured 特效贴图贴不上，跳过: {data.featured_fx_path}")
    if diff_icon_img is not None:
        img.paste(diff_icon_img, (diff_x, diff_y), diff_icon_img)
    else:
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle(
            [diff_x, diff_y, diff_x + diff_w, diff_y + diff_h],
            radius=12,
            outline=(200, 60, 60),
            width=3,
        )
        draw_outlined_text(
            draw,
            (diff_x + 8, diff_y + diff_h // 2 - 24),
            "No\nImage",
            font_sub,
            fill="red",
            outline="white",
            outline_width=2,
        )
    return img


def _draw_thumbnail(img: Image.Image, data: LevelRenderData) -> Image.Image:
    panel = _panel_rect()
    thumb_w, thumb_h = THUMB_W, THUMB_H
    thumb_x = panel[0] + PANEL_PAD
    thumb_y = panel[3] - PANEL_PAD - thumb_h
    thumb_img = None
    if data.thumb_bytes:
        try:
            with Image.open(io.BytesIO(data.thumb_bytes)) as opened:
                rgba = opened.convert("RGBA")
                thumb_img = (
                    rgba
                    if rgba.size == (thumb_w, thumb_h)
                    else rgba.resize((thumb_w, thumb_h), Image.Resampling.LANCZOS)
                )
        except Exception:
            logger.warning("缩略图拿到了但解不开，退回占位图")
    if thumb_img is None:
        thumb_img = _no_thumb_image((thumb_w, thumb_h))
        if thumb_img is None:
            thumb_img = Image.new("RGBA", (thumb_w, thumb_h), (220, 220, 220, 255))

    thumb_round = rounded_image(thumb_img, THUMB_RADIUS)
    shadow_tile, blur_pad = _thumbnail_shadow_tile()
    _alpha_composite_at(
        img,
        shadow_tile,
        (
            thumb_x + THUMB_SHADOW_OFFSET - blur_pad,
            thumb_y + THUMB_SHADOW_OFFSET - blur_pad,
        ),
    )
    img.paste(thumb_round, (thumb_x, thumb_y), thumb_round)
    return img


def _draw_sidebar(
    img: Image.Image,
    data: LevelRenderData,
    theme: SpecialTheme | None = None,
) -> Image.Image:
    sb_rect = _sidebar_rect()
    sb_w = sb_rect[2] - sb_rect[0]
    sb_h = sb_rect[3] - sb_rect[1]
    text_left = sb_rect[0] + SIDEBAR_TEXT_LEFT
    text_right = sb_rect[2] - SIDEBAR_TEXT_RIGHT_MARGIN
    avail_px = max(SIDEBAR_MIN_AVAIL_PX, text_right - text_left)
    max_y = sb_rect[3] - 20
    y_start = sb_rect[1] + 10
    font_small, line_height, wrapped_lines = _layout_sidebar_text(
        data.detail_text, avail_px, data.sans_font_path, max_y - y_start
    )

    visible_rows: list[tuple[int, str]] = []
    y_text = y_start
    last_y = y_text
    for line in wrapped_lines:
        if y_text > max_y:
            break
        visible_rows.append((y_text, line))
        last_y = y_text + line_height
        y_text += line_height

    white_rect_height = last_y - sb_rect[1]
    bg_y_top = PANEL_MARGIN + white_rect_height + RIGHT_BG_SPACING
    bg_height = CANVAS_H - PANEL_BOTTOM_OFFSET - bg_y_top
    img_before_sidebar = img.copy()

    if theme is None:
        right_bg_img = _load_static_rgba(data.right_bg_path) if bg_height > 0 else None
        if right_bg_img is not None:
            try:
                crop_w = min(right_bg_img.width, sb_w + 1)
                crop_h = min(right_bg_img.height, bg_height + 20)
                cropped = right_bg_img.crop((0, 0, crop_w, crop_h))
                if crop_w < sb_w:
                    padded = Image.new("RGBA", (sb_w, bg_height), (0, 0, 0, 0))
                    padded.paste(cropped, (0, 0))
                    img.paste(padded, (sb_rect[0], bg_y_top), padded)
                else:
                    img.paste(cropped, (sb_rect[0], bg_y_top), cropped)
            except Exception as e:
                logger.error("[gdlevelsearch.draw] ERROR: {}", e)
    elif white_rect_height > sb_h * 0.5:
        # Hide the baked sidebar art when text occupies more than half the sidebar.
        ImageDraw.Draw(img).rectangle(sb_rect, fill=theme.side_rgba)

    text_fill = theme.ink_rgb if theme is not None else (0, 0, 0)
    draw = ImageDraw.Draw(img)
    for row_y, line in visible_rows:
        draw.text((text_left, row_y), line, fill=text_fill, font=font_small)

    sidebar_mask = _rounded_mask((CANVAS_W, CANVAS_H), sb_rect, PANEL_RADIUS)
    return Image.composite(img, img_before_sidebar, sidebar_mask)


def _draw_card(
    img: Image.Image,
    data: LevelRenderData,
    theme: SpecialTheme | None = None,
) -> Image.Image:
    draw = ImageDraw.Draw(img)
    icon_paths = [data.tier_icon_path, *data.skill_icons]
    icons: list[Image.Image] = []
    for ipath in icon_paths:
        icon = _load_icon_at_height(ipath, ICON_DEFAULT_H)
        if icon is not None:
            icons.append(icon)

    title_font = _load_font(data.pusab_font_path, TITLE_FONT_SIZE)
    base_line_font = _load_font(data.pusab_font_path, CARD_LINE_FONT_SIZE)
    title_bbox = draw.textbbox((0, 0), data.title_text, font=title_font)
    title_w = title_bbox[2]
    title_h = title_bbox[3] - title_bbox[1]

    panel = _panel_rect()
    # Cap card width so it stays clear of the bottom-left thumbnail.
    max_card_w = max(
        CARD_WIDTH,
        (panel[2] - PANEL_PAD) - (panel[0] + PANEL_PAD + THUMB_W + SPACING_SMALL),
    )

    total_icon_w = (
        sum(icon.width for icon in icons) + max(0, len(icons) - 1) * ICON_SPACING
    )
    max_text_w = max(
        draw.textbbox((0, 0), data.line1, font=base_line_font)[2],
        draw.textbbox((0, 0), data.line2, font=base_line_font)[2],
    )
    desired_w = max(
        CARD_WIDTH,
        title_w + 16 + total_icon_w + 40,
        max_text_w + 32,
    )
    block_w = min(desired_w, max_card_w)

    allowed_icon_area = block_w - title_w - ICON_ALLOWED_EXTRA
    if icons and total_icon_w > allowed_icon_area and allowed_icon_area > 0:
        scale = max(ICON_MIN_SCALE, allowed_icon_area / total_icon_w)
        icons = [
            icon.resize(
                (
                    max(1, int(icon.width * max(ICON_MIN_H, int(icon.height * scale)) / icon.height)),
                    max(ICON_MIN_H, int(icon.height * scale)),
                ),
                Image.Resampling.LANCZOS,
            )
            for icon in icons
        ]

    card_line_font = _fit_card_line_font(
        draw, data.pusab_font_path, (data.line1, data.line2), int(block_w) - 32
    )
    line_h = draw.textbbox((0, 0), "A", font=card_line_font)[3]
    required_height = (
        CARD_TOP_PADDING
        + title_h
        + CARD_BETWEEN_TITLE_AND_LINES
        + line_h
        + CARD_INTER_LINE_SPACING
        + line_h
        + CARD_BOTTOM_PADDING
    )
    block_h = max(DESIRED_BLOCK_HEIGHT, required_height)
    block_x = panel[2] - PANEL_PAD - block_w
    block_y = panel[3] - PANEL_PAD - block_h

    card_w_int = max(1, int(block_w))
    card_h_int = max(1, int(block_h))
    card_tile = Image.new("RGBA", (card_w_int, card_h_int), (0, 0, 0, 0))
    card_fill = theme.card_rgba if theme is not None else CARD_BG_COLOR
    ImageDraw.Draw(card_tile).rounded_rectangle(
        [0, 0, card_w_int - 1, card_h_int - 1],
        radius=CARD_BG_RADIUS,
        fill=card_fill,
    )
    _alpha_composite_at(img, card_tile, (int(block_x), int(block_y)))

    draw = ImageDraw.Draw(img)
    tx = block_x + 16
    ty = block_y + CARD_TOP_PADDING
    draw.text((tx, ty), data.title_text, fill=(255, 255, 255), font=title_font)
    center_y = ty + title_h / 2 - ICON_NEGATIVE_MARGIN
    tx += title_w + 12
    for icon in icons:
        icon_y = int(center_y - icon.height / 2)
        img.paste(icon, (int(tx), int(icon_y)), icon)
        tx += icon.width + ICON_SPACING

    current_y = block_y + CARD_TOP_PADDING + title_h + CARD_BETWEEN_TITLE_AND_LINES
    line1_color = TIER_COLOR_MAP.get(data.line1, (230, 230, 230))
    draw = ImageDraw.Draw(img)
    draw.text((block_x + 16, current_y), data.line1, fill=line1_color, font=card_line_font)
    current_y += line_h + CARD_INTER_LINE_SPACING + 4
    draw.text((block_x + 16, current_y), data.line2, fill=(200, 200, 200), font=card_line_font)
    return img


def create_level_image(data: LevelRenderData) -> Image.Image:
    theme = pick_special_theme()
    img = _draw_background(data, theme=theme)
    img = _draw_main_panel(img, data, theme=theme)
    img = _draw_thumbnail(img, data)
    img = _draw_sidebar(img, data, theme=theme)
    img = _draw_card(img, data, theme=theme)
    return img.convert("RGB")


async def _immediate(value: T) -> T:
    """Wrap an already-fetched value so it can join an asyncio.gather()."""
    return value


def _is_non_gddl_official(level_id: int) -> bool:
    return level_id in OFFICIAL_LEVELS and level_id not in (1, 2, 3)


def _should_skip_gddl(level_id: int, gdlevel: GDLevel | None) -> bool:
    """Return True when remote GDDL calls cannot match this level.

    GDDL only indexes Demon levels (including synthetic IDs 1, 2, 3 for the
    three official Classic Demons). Require a positively rated non-Demon
    (``is_demon is False`` and ``0 < stars < DEMON_STARS``) so unrated levels
    and partial GDBrowser fallback payloads (where missing ``stars`` defaults
    to ``0``) still query GDDL normally.
    """
    if _is_non_gddl_official(level_id):
        return True
    if gdlevel is None or level_id in (1, 2, 3):
        return False
    is_demon = getattr(gdlevel, "is_demon", None)
    stars = getattr(gdlevel, "stars", None)
    return (
        is_demon is False
        and isinstance(stars, int)
        and not isinstance(stars, bool)
        and 0 < stars < DEMON_STARS
    )


async def _official_source(level_id: int):
    level = await prefetch.official(level_id)
    if level is not None:
        return level
    return await asyncio.to_thread(get_level_by_id, level_id)


THUMBNAIL_BUDGET = 3.0


async def _thumbnail_source(level_id: int):
    try:
        return await asyncio.wait_for(fetch_thumbnail(level_id), timeout=THUMBNAIL_BUDGET)
    except asyncio.TimeoutError:
        return None


async def _fetch_all_data(level_id: int, gdlevel: GDLevel | None = None) -> FetchedData:
    """Fetch everything one card needs in parallel.

    ``gdlevel`` lets callers that already hold the official record skip a second
    boomlings round trip.
    """
    aredl_info = Aredl.getlevelbyid(level_id)
    aredl_solo_info, aredl_two_player_info = (
        Aredl.getrankpair(level_id) if aredl_info is not None else (None, None)
    )
    # An empty string marks a confirmed empty upstream description; only None
    # means it has not been fetched yet.
    aredl_description_source = (
        asyncio.to_thread(
            Aredl.getdescription,
            level_id,
            bool(getattr(aredl_info, "two_player", False)),
        )
        if aredl_info is not None and getattr(aredl_info, "description", None) is None
        else _immediate(None)
    )
    gd_source = (
        _immediate(gdlevel)
        if gdlevel is not None
        else _official_source(level_id)
    )
    skip_gddl = _should_skip_gddl(level_id, gdlevel)
    gddl_level_source = (
        _immediate(None)
        if skip_gddl
        else asyncio.to_thread(Gddl.getlevelbyid, level_id, False)
    )
    gddl_tags_source = (
        _immediate([])
        if skip_gddl
        else asyncio.to_thread(Gddl.getleveltags, level_id)
    )
    gdlevel_result, gddl_info, gddl_tags, thumb_bytes, aredl_description = (
        await asyncio.gather(
            measure("gd_wait", gd_source),
            measure("gddl", gddl_level_source),
            measure("tags", gddl_tags_source),
            measure("thumb", _thumbnail_source(level_id)),
            measure("aredl", aredl_description_source),
            return_exceptions=True,
        )
    )
    gdlevel = _optional_remote_result(gdlevel_result, "GD level")
    gddl_info = _optional_remote_result(gddl_info, "GDDL level")
    gddl_tags = _optional_remote_result(gddl_tags, "GDDL tags")
    thumb_bytes = _optional_remote_result(thumb_bytes, "thumbnail")
    aredl_description = _optional_remote_result(
        aredl_description, "AREDL description"
    )
    if (
        aredl_description is not None
        and aredl_info is not None
        and (
            aredl_description
            or getattr(aredl_info, "description", None) is None
        )
    ):
        aredl_info.description = aredl_description

    nlw_info = Nlw.getlevelbyid(level_id)
    plat_info = Platapi.getlevelbyid(level_id)
    if gddl_info is None and level_id > 0 and not _is_non_gddl_official(level_id):
        cached_info = get_by_id(level_id)
        if cached_info is not None:
            gddl_info = GDDLSearchEntry(cached_info)
    if isinstance(gddl_info, GDDLLevel) and gddl_tags:
        gddl_info.Tags = gddl_tags

    ratedplus_rank = Ratedplus.get_position(level_id)
    unrated_note = UnratedLevels.get_note(level_id)

    list_rank = None
    if plat_info is None and not _aredl_entry_is_ranked(aredl_info):
        list_rank = Lists.search_level(level_id)
    nong_song = nong_index.get(str(level_id))

    return FetchedData(
        level_id=level_id,
        gdlevel=gdlevel,
        gddl_info=gddl_info,
        thumb_bytes=thumb_bytes,
        aredl_info=aredl_info,
        aredl_solo_info=aredl_solo_info,
        aredl_two_player_info=aredl_two_player_info,
        nlw_info=nlw_info,
        plat_info=plat_info,
        list_rank=list_rank,
        ratedplus_rank=ratedplus_rank,
        nong_song=nong_song,
        unrated_note=unrated_note,
    )


async def create_level_card(
    level_id: int,
    gdlevel: GDLevel | None = None,
    *,
    personal: int | None = None,
    personal_coins: int | None = None,
) -> tuple[Image.Image, LevelRenderData]:
    """Render a card and return the data needed to render it again."""
    fetched = await _fetch_all_data(level_id, gdlevel)
    data = _build_render_data(fetched)
    if personal:
        platform = (fetched.plat_info or (fetched.gdlevel and fetched.gdlevel.is_plat())
                    or (fetched.gddl_info and fetched.gddl_info.is_pemon()))
        if personal == 100 or not platform:
            data.personal = personal
    if (
        isinstance(personal_coins, int)
        and not isinstance(personal_coins, bool)
        and 0 <= personal_coins <= 3
    ):
        data.collected_coins = personal_coins
    image = await measure("draw", asyncio.to_thread(create_level_image, data))
    return image, data


async def create_image_from_gdlevel(
    level_id: int,
    gdlevel: GDLevel | None = None,
    *,
    personal: int | None = None,
    personal_coins: int | None = None,
) -> Image.Image:
    """Render a standalone level card without sending it."""
    kwargs: dict[str, object] = {"personal": personal}
    if personal_coins is not None:
        kwargs["personal_coins"] = personal_coins
    image, _ = await create_level_card(level_id, gdlevel, **kwargs)
    return image
