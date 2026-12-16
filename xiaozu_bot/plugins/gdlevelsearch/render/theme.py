"""Visual constants, cached static assets, and low-level Pillow primitives.

All cached images returned from this module are shared read-only across renders;
callers must paste or composite from them and never mutate them in place.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import cast

from nonebot import logger
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ..paths import RES_DIR

# Tier color map shared by main panel, derived badge, and bottom-right card.
TIER_COLOR_MAP = {
    # NLW
    "Fuck": "#800000", "Beginner": "#3a86e4", "Easy": "#00fffe",
    "Medium": "#00ff37", "Hard": "#ffff3f", "Very Hard": "#ff992b",
    "Insane": "#ff031c", "Extreme": "#ff0cfb", "Remorseless": "#9d0afa",
    "Relentless": "#b287e8", "Terrifying": "#f19eea", "Catastrophic": "#ea6661",
    "Inexorable": "#ffc183", "Excruciating": "#ffe599",
    "Super Fucking Terrifying": "#000000",
    "Low End": "#00c0ed", "Low-Mid Range": "#00ff87", "Mid Range": "#ffcc34",
    "Mid-High Range": "#ff0580", "High End": "#a75df2",
    "Unknown": "#ffffff", "New Rates": "#ffffff", "Potential Extremes": "#ebebeb",
    # IDS and HDS
    "Demote": "#3a86e4",
    "Legacy": "#808080",
    "Leaderboard Mods Wall Of Shame": "#980000",
    # LW
    "Merciless": "#a7e58d", "Monstrous": "#5bad96",
    "Apocalyptic": "#528cb1", "Demonic": "#6d6ab0", "Menacing": "#9452a2",
    "Unreal": "#913869", "Nightmare": "#832828", "Unfathomable": "#C76E00",
    # Platinfo
    "1 - BEGINNER": "#7fb8ff", "2 - EASY": "#7fcbff", "3 - MODERATE": "#7fe8ff",
    "4 - INTERMEDIATE": "#7ffff9", "5 - TOUGH": "#82ffc9", "6 - CHALLENGING": "#a9ff82",
    "7 - DIFFICULT": "#dbff7f", "8 - FORMIDABLE": "#fffd7f", "9 - CRUEL": "#ffe47f",
    "10 - INSANE": "#ffc37f", "11 - DEADLY": "#ffa57f", "12 - EXTREME": "#ff7f7f",
    "13 - TERRIFYING": "#ff7fb5",
}
DEFAULT_TIER_COLOR = "#ffffff"

# Real tier names (casefolded). Everything else that shows up in a sheet's tier
# slot is a section label -- Legacy, Pending, Demote, the Wall Of Shame, range
# names like "Low End" -- and is printed without a " Tier" suffix.
TIER_NAMES = frozenset({
    "beginner", "easy", "medium", "hard", "very hard", "insane", "extreme",
    "remorseless", "relentless", "terrifying", "catastrophic", "inexorable",
    "excruciating", "fuck", "super fucking terrifying",
    # LW
    "merciless", "monstrous", "apocalyptic", "demonic", "menacing",
    "nightmare", "unfathomable", "unreal",
})

DEMON_DIFFICULTY = {
    "Official": 0,
    "Easy": 1,
    "Medium": 2,
    "Hard": 3,
    "Insane": 4,
    "Extreme": 5,
}

# Canvas and layout geometry constants.
CANVAS_W = 1280
CANVAS_H = 720

PANEL_MAIN_WIDTH = 940
PANEL_MARGIN = 24
PANEL_RIGHT_OFFSET = 8
PANEL_BOTTOM_OFFSET = 24
PANEL_PAD = 28
PANEL_RADIUS = 24

FONT_PUSAB_TITLE = 60
FONT_PUSAB_SUB = 44
FONT_SANS_SMALL = 22

OUTLINE_TITLE = 4
OUTLINE_SUB = 3

SPACING_SMALL = 16
SPACING_TIER_ROW = 36
SPACING_SONG_LINE = 30

DIFF_Y_EXTRA = 70

THUMB_W = 480
THUMB_H = 270
THUMB_RADIUS = 12
THUMB_SHADOW_OFFSET = 6
THUMB_SHADOW_ALPHA = 100
THUMB_SHADOW_BLUR = 6

SIDEBAR_X_OFFSET = 20
SIDEBAR_TEXT_LEFT = 18
SIDEBAR_TEXT_RIGHT_MARGIN = 8
SIDEBAR_MIN_AVAIL_PX = 100
SIDEBAR_LINE_HEIGHT = 22
# Hand testing: a sidebar body of roughly 630 characters already clips at the
# default size, so 600 leaves a little headroom. Anything at or above it starts
# one size smaller; the real fit check still runs afterwards.
SIDEBAR_OVERFLOW_CHARS = 600
# Floor for the auto-shrink. Under this the text stops being readable, so a
# pathological description is allowed to clip rather than turn to dust.
SIDEBAR_MIN_FONT_SIZE = 12
# NLW reviews regularly run past a thousand characters and drown the sidebar.
# Cap that one section; the other sources stay as they are.
NLW_DESCRIPTION_MAX_CHARS = 500

ICON_NEGATIVE_MARGIN = 3
ICON_DEFAULT_H = 40
ICON_SPACING = 6
TITLE_FONT_SIZE = 36
CARD_LINE_FONT_SIZE = 30
CARD_LINE_MIN_FONT_SIZE = 18

DESIRED_BLOCK_HEIGHT = 157
CARD_WIDTH = 300

ICON_ALLOWED_EXTRA = 48
ICON_MIN_H = 12
ICON_MIN_SCALE = 0.4

CARD_TOP_PADDING = 20
CARD_BETWEEN_TITLE_AND_LINES = 26
CARD_INTER_LINE_SPACING = 15
CARD_BOTTOM_PADDING = 15

CARD_BG_RADIUS = 12
CARD_BG_COLOR = (28, 28, 28, 220)

RIGHT_BG_SPACING = 20


def _panel_rect() -> tuple[int, int, int, int]:
    return (
        PANEL_MARGIN,
        PANEL_MARGIN,
        PANEL_MAIN_WIDTH - PANEL_RIGHT_OFFSET,
        CANVAS_H - PANEL_BOTTOM_OFFSET,
    )


def _sidebar_rect() -> tuple[int, int, int, int]:
    sidebar_x = PANEL_MAIN_WIDTH + SIDEBAR_X_OFFSET
    return (
        sidebar_x,
        PANEL_MARGIN,
        CANVAS_W - PANEL_MARGIN,
        CANVAS_H - PANEL_BOTTOM_OFFSET,
    )


@lru_cache(maxsize=32)
def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    """Load a TrueType font, falling back to Pillow's built-in font if missing."""
    try:
        return ImageFont.truetype(str(path), size)
    except OSError:
        logger.error(f"字体加载失败，退回默认字体：{path}")
        try:
            return cast("ImageFont.FreeTypeFont", ImageFont.load_default(size))
        except TypeError:  # Pillow < 10.1 does not accept size
            return cast("ImageFont.FreeTypeFont", ImageFont.load_default())


@lru_cache(maxsize=128)
def _load_static_rgba(path: Path) -> Image.Image | None:
    """Decode a build-time PNG once and share it read-only across renders."""
    try:
        with Image.open(path) as im:
            return im.convert("RGBA")
    except (OSError, ValueError) as exc:
        logger.error("[gdlevelsearch.draw] 静态资源读不了 {}: {}", path, exc)
        return None


@lru_cache(maxsize=64)
def _load_scaled_rgba(path: Path, size: tuple[int, int]) -> Image.Image | None:
    """Decode and resize a static RGBA asset once per target size."""
    source = _load_static_rgba(path)
    if source is None:
        return None
    if source.size == size:
        return source
    return source.resize(size, Image.Resampling.LANCZOS)


@lru_cache(maxsize=128)
def _load_icon_at_height(path: Path, target_h: int) -> Image.Image | None:
    """Decode and aspect-scale an optional card icon; missing files return None."""
    try:
        with Image.open(path) as im:
            rgba = im.convert("RGBA")
    except (FileNotFoundError, OSError, ValueError):
        return None
    w, h = rgba.size
    if h <= 0:
        return None
    new_h = max(1, int(target_h))
    new_w = max(1, int(w * new_h / h))
    if (w, h) == (new_w, new_h):
        return rgba
    return rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)


@lru_cache(maxsize=1)
def _no_thumb_image(size: tuple[int, int]) -> Image.Image | None:
    """Pre-scaled placeholder for levels with no thumbnail. Cached read-only."""
    return _load_scaled_rgba(RES_DIR / "noThumb.png", size)


@lru_cache(maxsize=8)
def _rounded_mask(
    size: tuple[int, int],
    rect: tuple[int, int, int, int],
    radius: int,
) -> Image.Image:
    """Build and cache a rounded-rectangle L-mode mask."""
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(rect, radius=radius, fill=255)
    return mask


@lru_cache(maxsize=1)
def _thumbnail_shadow_tile() -> tuple[Image.Image, int]:
    """Pre-compute the blurred RGBA shadow tile for the fixed-size thumbnail.

    Blurring inside a tight L-mode box and caching the result avoids running a
    GaussianBlur on every render. Returns ``(tile, blur_pad)`` read-only.
    """
    blur_pad = THUMB_SHADOW_BLUR * 3
    shadow_size = (THUMB_W + blur_pad * 2, THUMB_H + blur_pad * 2)
    shadow_alpha = Image.new("L", shadow_size, 0)
    ImageDraw.Draw(shadow_alpha).rounded_rectangle(
        [blur_pad, blur_pad, blur_pad + THUMB_W, blur_pad + THUMB_H],
        radius=THUMB_RADIUS,
        fill=THUMB_SHADOW_ALPHA,
    )
    shadow_alpha = shadow_alpha.filter(ImageFilter.GaussianBlur(THUMB_SHADOW_BLUR))
    zero = Image.new("L", shadow_size, 0)
    tile = Image.merge("RGBA", (zero, zero, zero, shadow_alpha))
    return tile, blur_pad


def draw_outlined_text(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: str = "white",
    outline: str = "black",
    outline_width: int = 4,
) -> None:
    x, y = xy
    draw.text(
        (x, y),
        text,
        fill=outline,
        font=font,
        stroke_width=outline_width,
        stroke_fill=outline,
    )
    draw.text((x, y), text, fill=fill, font=font)


def rounded_image(im: Image.Image, radius: int) -> Image.Image:
    mask = _rounded_mask(im.size, (0, 0, im.size[0], im.size[1]), radius)
    out = im.convert("RGBA")
    out.putalpha(mask)
    return out


@lru_cache(maxsize=4)
def create_vertical_gradient(
    size: tuple[int, int],
    top_color: tuple[int, int, int],
    bottom_color: tuple[int, int, int],
) -> Image.Image:
    """Build a vertical gradient. Cached: callers must not mutate the result."""
    w, h = size
    grad = Image.new("RGB", (w, h))
    draw_grad = ImageDraw.Draw(grad)
    tr, tg, tb = top_color
    br, bg, bb = bottom_color
    for i in range(h):
        # Single-pixel height has no interpolation span (h - 1 == 0): use top_color.
        t = i / (h - 1) if h > 1 else 0.0
        r = int(tr + (br - tr) * t)
        g = int(tg + (bg - tg) * t)
        b = int(tb + (bb - tb) * t)
        draw_grad.line([(0, i), (w, i)], fill=(r, g, b))
    return grad


def wrap_text_by_width(
    text: str, max_width: int, font: ImageFont.FreeTypeFont
) -> list[str]:
    """Greedy pixel-width word wrapper preserving blank paragraph separators.

    Invariants depended on by the sidebar layout:
    - Blank / whitespace-only lines become ``""`` to preserve ``\\n\\n`` gaps;
      an empty input string returns ``[]``.
    - Runs of spaces collapse so wrapped lines have no invisible indent.
    - Tokens wider than ``max_width`` break character-by-character without
      emitting empty lines when even one glyph overflows.
    """
    def _width(value: str) -> int:
        bbox = font.getbbox(value)
        return bbox[2] - bbox[0]

    if not text:
        return []
    space_width = _width(" ")
    result: list[str] = []
    for para in text.split("\n"):
        if not para.strip():
            result.append("")
            continue
        current_line = ""
        current_width = 0
        for word in para.split(" "):
            if not word:
                continue
            word_width = _width(word)
            if current_line:
                joined_width = current_width + space_width + word_width
                if joined_width <= max_width:
                    current_line = f"{current_line} {word}"
                    current_width = joined_width
                    continue
                result.append(current_line)
                current_line = ""
                current_width = 0
            if word_width <= max_width:
                current_line = word
                current_width = word_width
                continue
            for ch in word:
                candidate = current_line + ch
                candidate_width = _width(candidate)
                if candidate_width <= max_width:
                    current_line = candidate
                    current_width = candidate_width
                else:
                    if current_line:
                        result.append(current_line)
                    current_line = ch
                    current_width = _width(ch)
        if current_line:
            result.append(current_line)
    return result


def _sidebar_line_height(size: int) -> int:
    """Keep the default text/line ratio while the sidebar font shrinks."""
    return max(1, round(size * SIDEBAR_LINE_HEIGHT / FONT_SANS_SMALL))


def _layout_sidebar_text(
    text: str, avail_px: int, font_path: Path, usable_height: int
) -> tuple[ImageFont.FreeTypeFont, int, list[str]]:
    """Shrink the sidebar font 1 px at a time until wrapped text fits."""
    start_size = FONT_SANS_SMALL
    if len(text) >= SIDEBAR_OVERFLOW_CHARS:
        start_size -= 1
    font = _load_font(font_path, SIDEBAR_MIN_FONT_SIZE)
    line_height = _sidebar_line_height(SIDEBAR_MIN_FONT_SIZE)
    lines: list[str] = []
    for size in range(start_size, SIDEBAR_MIN_FONT_SIZE - 1, -1):
        font = _load_font(font_path, size)
        line_height = _sidebar_line_height(size)
        lines = wrap_text_by_width(text, avail_px, font)
        if max(0, len(lines) - 1) * line_height <= usable_height:
            break
    return font, line_height, lines
