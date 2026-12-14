import asyncio
import io
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TypeVar, cast

from nonebot import logger
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ..api.aredlapi import Aredl, AREDLLevel
from ..api.gdapi import GDLevel, get_level_by_id
from ..api.gddl_store import get_by_id
from ..api.gddlapi import Gddl, GDDLLevel, GDDLSearchEntry
from ..api.listsapi import Lists
from ..api.nlwapi import Level as NLWLevel
from ..api.nlwapi import Nlw
from ..api.platapi import Platapi, PlatInfo
from ..api.ratedplusapi import Ratedplus
from ..api.thumbnail import fetch_thumbnail
from ..api.unratedlevels import UnratedLevels
from ..paths import PLUGIN_DIR, RES_DIR

# Tier 颜色表
TIER_COLOR_MAP = {
    # for one and only NLW
    "Fuck": "#800000", "Beginner": "#3a86e4", "Easy": "#00fffe",
    "Medium": "#00ff37", "Hard": "#ffff3f", "Very Hard": "#ff992b",
    "Insane": "#ff031c", "Extreme": "#ff0cfb", "Remorseless": "#9d0afa",
    "Relentless": "#b287e8", "Terrifying": "#f19eea", "Catastrophic": "#ea6661",
    "Inexorable": "#ffc183", "Excruciating": "#ffe599", #Merciless?
    "Super Fucking Terrifying": "#000000",
    "Low End": "#00c0ed", "Low-Mid Range": "#00ff87", "Mid Range": "#ffcc34",
    "Mid-High Range": "#ff0580", "High End": "#a75df2",
    "Unknown": "#ffffff", "New Rates": "#ffffff", "Potential Extremes": "#ebebeb",
    # for IDS and HDS
    "Demote": "#3a86e4",
    "Legacy": "#808080",
    "Leaderboard Mods Wall Of Shame": "#980000",
    # for LW
    "Merciless": "#a7e58d", "Monstrous": "#5bad96",
    "Apocalyptic": "#528cb1","Demonic": "#6d6ab0", "Menacing": "#9452a2",
    "Unreal": "#913869", "Nightmare": "#832828", "Unfathomable":"#C76E00",
    # for Platinfo
    "1 - BEGINNER": "#7fb8ff", "2 - EASY": "#7fcbff", "3 - MODERATE": "#7fe8ff",
    "4 - INTERMEDIATE": "#7ffff9","5 - TOUGH": "#82ffc9", "6 - CHALLENGING": "#a9ff82",
    "7 - DIFFICULT": "#dbff7f", "8 - FORMIDABLE": "#fffd7f", "9 - CRUEL": "#ffe47f",
    "10 - INSANE": "#ffc37f", "11 - DEADLY": "#ffa57f", "12 - EXTREME": "#ff7f7f",
    "13 - TERRIFYING": "#ff7fb5",
}
DEFAULT_TIER_COLOR = "#ffffff"
# Real tier names (casefolded). Everything else that shows up in a sheet's tier
# slot is a section label -- Legacy, Pending, Demote, the Wall Of Shame, range
# names like "Low End" -- and is printed without a " Tier" suffix. Adding a new
# tier upstream means adding its name here, otherwise it prints bare.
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

# ----------------- 常量 -----------------


@lru_cache(maxsize=32)
def _load_font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    """加载字体，加载不了就退到 PIL 自带的默认字体。

    resources/ 没进仓库，新克隆一份是没有字体文件的；
    以前这里直接 truetype，缺文件就 OSError，整条出图路径全灭。
    宁可字丑也别整个功能不可用。

    带 lru_cache：一张关卡图要加载同一个 ARIAL.TTF（1MB）好几次，
    每次都重新读盘解析，缓存下来能省掉出图的一大块耗时。
    """
    try:
        return ImageFont.truetype(str(path), size)
    except OSError:
        logger.error(f"字体加载失败，退回默认字体：{path}")
        try:
            return cast("ImageFont.FreeTypeFont", ImageFont.load_default(size))
        except TypeError:  # Pillow < 10.1 的 load_default 不吃 size
            return cast("ImageFont.FreeTypeFont", ImageFont.load_default())

@lru_cache(maxsize=16)
def _load_static_rgba(path: Path) -> Image.Image | None:
    """Decode a build-time asset once and share it.

    These files are shipped with the resources and never change at runtime, so
    re-decoding them on every card is pure waste (left_bg alone is ~18 ms).
    Callers must treat the result as read-only: paste from it, never into it.
    """
    try:
        return Image.open(path).convert("RGBA")
    except (OSError, ValueError) as exc:
        logger.error("[gdlevelsearch.draw] 静态资源读不了 {}: {}", path, exc)
        return None


@lru_cache(maxsize=1)
def _no_thumb_image(size: tuple[int, int]) -> Image.Image | None:
    """Pre-scaled placeholder for levels with no thumbnail. Cached read-only."""
    source = _load_static_rgba(RES_DIR / "noThumb.png")
    if source is None:
        return None
    return source.resize(size, Image.Resampling.LANCZOS)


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

# ---------- 配置 ----------
# Keep the QQ websocket and other plain clients off the system SOCKS proxy.
# http_client captures the system proxy before this module sets NO_PROXY and
# passes it explicitly, so HTTP requests still use Clash.
_no_proxy = os.environ.get("NO_PROXY", "")
os.environ["NO_PROXY"] = ",".join(
    filter(None, [_no_proxy, "history.geometrydash.eu,geometrydash.eu"])
)

# ---------------------------------------------------------------------
def draw_outlined_text(draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, font: ImageFont.FreeTypeFont,
                       fill: str = "white", outline: str = "black", outline_width: int = 4) -> None:
    x, y = xy
    draw.text((x, y), text, fill=outline, font=font,
              stroke_width=outline_width, stroke_fill=outline)
    draw.text((x, y), text, fill=fill, font=font)


def rounded_image(im: Image.Image, radius: int) -> Image.Image:
    mask = Image.new("L", im.size, 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([0, 0, im.size[0], im.size[1]], radius=radius, fill=255)
    im = im.convert("RGBA")
    im.putalpha(mask)
    return im


@lru_cache(maxsize=4)
def create_vertical_gradient(size: tuple[int,int], top_color: tuple[int,int,int], bottom_color: tuple[int,int,int]) -> Image.Image:
    """Build a vertical gradient. Cached: callers must not mutate the result."""
    w, h = size
    grad = Image.new("RGB", (w, h))
    draw_grad = ImageDraw.Draw(grad)
    tr, tg, tb = top_color
    br, bg, bb = bottom_color
    for i in range(h):
        # 高度为 1 时没有插值区间（h-1 == 0），取顶色 —— 任何高度下第 0 行都是顶色，
        # 1 px 高的渐变就是「只剩第 0 行」。高度为 0 时循环压根不进，宽度 0 / 负数
        # 由上面的 Image.new 自己管（负数它会抛 ValueError）。
        t = i / (h - 1) if h > 1 else 0.0
        r = int(tr + (br - tr) * t)
        g = int(tg + (bg - tg) * t)
        b = int(tb + (bb - tb) * t)
        draw_grad.line([(0, i), (w, i)], fill=(r, g, b))
    return grad


def wrap_text_by_width(text: str, max_width: int, font: ImageFont.FreeTypeFont) -> list:
    """按像素宽度贪心断行，返回逐行文本。

    几条约定，改之前先看清楚（侧边栏排版全靠它）：

    - 空行会保留成一条空行。调用方的 detail_text 是用 "\\n\\n" 分段的，
      那条空行就是段与段之间的视觉间隔，吞掉的话几段描述会糊在一起。
      只含空格的行同样算空行。整个 text 是空串时返回 []（没内容就没行）。
    - 连续空格会被压成一个，这是有意的：断行以后行首/行尾留着空格，
      画出来就是一段看不见的缩进，行与行对不齐。
    - 单个词超过 max_width 时逐字符拆。max_width 连一个字符都放不下时
      每行只能放一个字符（必然溢出），但不会因此吐出空行。
    """
    def _width(value: str) -> int:
        bbox = font.getbbox(value)
        return bbox[2] - bbox[0]

    if not text:
        return []
    # Measure each word once and carry a running total. Re-measuring the whole
    # growing line on every word is quadratic in words, and this ran once per
    # font size while the sidebar searched for a size that fits. Summing word
    # widths ignores inter-word kerning, which can move a wrap point by a
    # pixel or two; the fit check afterwards still runs.
    space_width = _width(" ")
    result = []
    for para in text.split("\n"):
        if not para.strip():
            result.append("")
            continue
        current_line = ""
        current_width = 0
        for word in para.split(" "):
            # An empty word contributes nothing once the line is stripped, which
            # is what collapses runs of spaces.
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
            # The word alone overflows: fill line by line, one character at a
            # time, so a pathological token still gets broken somewhere.
            for ch in word:
                candidate = current_line + ch
                candidate_width = _width(candidate)
                if candidate_width <= max_width:
                    current_line = candidate
                    current_width = candidate_width
                else:
                    if current_line:  # 宽度连一个字符都放不下时别吐空行
                        result.append(current_line)
                    current_line = ch
                    current_width = _width(ch)
        if current_line:
            result.append(current_line)
    return result

import json

# NONG 歌曲索引。读不到就当空的用 —— 这只影响歌名显示，
# 不该因为一个缓存文件坏了就让整个插件加载失败。
nong_index: dict = {}
NONG_PATH = PLUGIN_DIR / "data" / "nong_index.json"


def reload_nong_index() -> None:
    """Reload the NONG song index from disk.

    The updater rewrites this file daily; without a reload hook the bot keeps
    the version it read at import time until the next restart. The in-memory
    dict is replaced only after the whole file parsed into an object, so a
    half-written or wrong-shaped file keeps the previous index instead of
    turning every card lookup into a TypeError.
    """
    global nong_index
    try:
        with NONG_PATH.open(encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise TypeError(f"song index is a {type(data).__name__}, not an object")
    except (OSError, ValueError, TypeError):
        logger.warning(f"NONG index not available: {NONG_PATH}")
        return
    nong_index = data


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



@dataclass(slots=True)
class LevelRenderData:
    level_line: str = ""
    creator_line: str = ""
    id_line: str = ""
    rank_line: str = ""
    tier_prefix: str = ""
    tier_category_line: str = ""
    tier_color: str = ""
    skillset_line: str = ""
    song_line1: str = ""
    song_line2: str = ""
    diff_icon_path: Path = field(
        default_factory=lambda: RES_DIR / "diffIcon/diffIcon_0.png"
    )
    # None means "no featured effect". A default of Path() would be ".", which
    # is truthy and makes Image.open(".") raise -- absence, not a file.
    featured_fx_path: Path | None = None
    line1: str = ""
    line2: str = ""
    tier_icon_path: Path = field(default_factory=lambda: RES_DIR / "tiers/tier_0.png")
    skill_icons: list[Path] = field(default_factory=list)
    detail_text: str = ""
    thumb_bytes: bytes | None = None
    derived_suffix: str = ""
    derived_difficulty: str = ""
    title_text: str = "GDDL"
    pusab_font_path: Path = field(default_factory=lambda: RES_DIR / "PUSAB.TTF")
    sans_font_path: Path = field(default_factory=lambda: RES_DIR / "ARIAL.TTF")
    left_bg_path: Path = field(default_factory=lambda: RES_DIR / "left_bg.png")
    right_bg_path: Path = field(default_factory=lambda: RES_DIR / "right_bg.png")


@dataclass(slots=True)
class FetchedData:
    level_id: int
    gdlevel: GDLevel | None = None
    gddl_info: GDDLLevel | GDDLSearchEntry | None = None
    thumb_bytes: bytes | None = None
    aredl_info: AREDLLevel | None = None
    # Solo / 2P entries behind aredl_info. aredl_dict collapses the two into the
    # better placement, so they are looked up separately to draw both ranks.
    aredl_solo_info: AREDLLevel | None = None
    aredl_two_player_info: AREDLLevel | None = None
    nlw_info: NLWLevel | None = None
    plat_info: PlatInfo | None = None
    list_rank: str | None = None
    ratedplus_rank: int | None = None
    nong_song: dict | None = None
    unrated_note: str | None = None


def _panel_rect() -> tuple[int, int, int, int]:
    return (
        PANEL_MARGIN,
        PANEL_MARGIN,
        PANEL_MAIN_WIDTH - PANEL_RIGHT_OFFSET,
        CANVAS_H - PANEL_BOTTOM_OFFSET,
    )


def _sidebar_rect() -> tuple[int, int, int, int]:
    sidebar_x = PANEL_MAIN_WIDTH + SIDEBAR_X_OFFSET
    return (sidebar_x, PANEL_MARGIN, CANVAS_W - PANEL_MARGIN, CANVAS_H - PANEL_BOTTOM_OFFSET)


def _draw_background(data: LevelRenderData) -> Image.Image:
    W, H = CANVAS_W, CANVAS_H  # noqa: N806
    base = create_vertical_gradient((W, H), (255, 180, 220), (255, 240, 250)).convert("RGBA")

    panel_mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(panel_mask).rounded_rectangle(_panel_rect(), radius=PANEL_RADIUS, fill=255)
    sidebar_mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(sidebar_mask).rounded_rectangle(_sidebar_rect(), radius=PANEL_RADIUS, fill=255)

    left_bg_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    left_bg = _load_static_rgba(data.left_bg_path)
    if left_bg is not None:
        try:
            if left_bg.size != (W, H):
                left_bg = left_bg.resize((W, H), Image.Resampling.LANCZOS)
            left_bg_layer.paste(left_bg, (0, 0), left_bg)
        except Exception as e:
            logger.error("[gdlevelsearch.draw] ERROR: {}", e)
    left_bg_masked = Image.composite(left_bg_layer, Image.new("RGBA", (W, H), (0, 0, 0, 0)), panel_mask)

    right_bg_layer = Image.new("RGBA", (W, H), (255, 255, 255, 255))
    right_bg_masked = Image.composite(right_bg_layer, Image.new("RGBA", (W, H), (0, 0, 0, 0)), sidebar_mask)
    base = Image.alpha_composite(base, left_bg_masked)
    return Image.alpha_composite(base, right_bg_masked)


def _draw_main_panel(img: Image.Image, data: LevelRenderData) -> Image.Image:
    draw = ImageDraw.Draw(img)
    font_title = _load_font(data.pusab_font_path, FONT_PUSAB_TITLE)
    font_sub = _load_font(data.pusab_font_path, FONT_PUSAB_SUB)
    font_small = _load_font(data.sans_font_path, FONT_SANS_SMALL)
    panel = _panel_rect()
    x = panel[0] + PANEL_PAD
    y = panel[1] + PANEL_PAD

    title_bbox = draw.textbbox((0, 0), data.level_line, font=font_title)
    title_h = int(title_bbox[3] - title_bbox[1])
    draw_outlined_text(draw, (x, y), data.level_line, font_title, fill="white", outline="black", outline_width=OUTLINE_TITLE)
    title_y = y
    title_w = draw.textbbox((0, 0), data.level_line, font=font_title)[2]

    if data.derived_suffix or data.derived_difficulty:
        derived_lines = []
        if data.derived_suffix:
            derived_lines.append((data.derived_suffix, (255, 255, 255)))
        if data.derived_difficulty:
            derived_lines.append((data.derived_difficulty, TIER_COLOR_MAP.get(data.derived_difficulty, DEFAULT_TIER_COLOR)))
        derived_line_h = draw.textbbox((0, 0), "A", font=font_sub)[3]
        max_line_w = max(draw.textbbox((0, 0), text, font=font_sub)[2] for text, _ in derived_lines)
        card_w = max_line_w + 24
        card_h = len(derived_lines) * derived_line_h + 24 + max(0, len(derived_lines) - 1) * SPACING_SMALL
        card_x = panel[2] - PANEL_PAD - card_w
        card_y = title_y - 16
        if title_w + card_w > PANEL_MAIN_WIDTH:
            card_y += title_h
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ImageDraw.Draw(overlay).rectangle([card_x, card_y, card_x + card_w, card_y + card_h], fill=(0, 0, 0, 51))
        img = Image.alpha_composite(img, overlay)
        draw = ImageDraw.Draw(img)
        text_x = card_x + 12
        text_y = card_y + 16
        for text, fill in derived_lines:
            draw_outlined_text(draw, (text_x, text_y), text, fill=fill, font=font_sub, outline_width=OUTLINE_SUB)
            text_y += derived_line_h + SPACING_SMALL

    y += title_h + SPACING_SMALL
    for text in (data.creator_line, data.id_line, data.rank_line):
        draw_outlined_text(draw, (x, y), text, font_sub, fill="white", outline="black", outline_width=OUTLINE_SUB)
        y += draw.textbbox((0, 0), text, font=font_sub)[3] + SPACING_SMALL

    if data.tier_prefix:
        draw_outlined_text(draw, (x, y), data.tier_prefix, font_sub, fill="white", outline="black", outline_width=OUTLINE_SUB)
        prefix_w = draw.textbbox((0, 0), data.tier_prefix, font=font_sub)[2]
    else:
        prefix_w = 0
    draw_outlined_text(draw, (x + prefix_w, y), data.tier_category_line, font_sub, fill=data.tier_color, outline="black", outline_width=OUTLINE_SUB)
    y += SPACING_TIER_ROW

    skillset_outline_width = 3
    draw_outlined_text(draw, (x, y), data.skillset_line, font_small, fill="black", outline="white", outline_width=skillset_outline_width)
    y += draw.textbbox((0, 0), data.skillset_line, font=font_small)[3] + SPACING_SMALL
    draw_outlined_text(draw, (x, y), data.song_line1, font_small, fill="black", outline="white", outline_width=skillset_outline_width)
    y += SPACING_SONG_LINE
    draw_outlined_text(draw, (x, y), data.song_line2, font_small, fill="black", outline="white", outline_width=skillset_outline_width)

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
        try:
            fx_img = Image.open(data.featured_fx_path).convert("RGBA").resize(diff_target_size, Image.Resampling.LANCZOS)
            img.paste(fx_img, (diff_x, diff_y), fx_img)
            draw = ImageDraw.Draw(img)
        except Exception:
            logger.opt(exception=True).warning(
                f"[draw] featured 特效贴图贴不上，跳过: {data.featured_fx_path}"
            )
    if diff_icon_img is not None:
        # diff_target_size is the icon's own size, so resampling it was a no-op.
        try:
            img.paste(diff_icon_img, (diff_x, diff_y), diff_icon_img)
            draw = ImageDraw.Draw(img)
        except Exception:
            diff_icon_img = None
    if diff_icon_img is None:
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([diff_x, diff_y, diff_x + diff_w, diff_y + diff_h], radius=12, outline=(200, 60, 60), width=3)
        draw_outlined_text(draw, (diff_x + 8, diff_y + diff_h // 2 - 24), "No\nImage", font_sub, fill="red", outline="white", outline_width=2)
    return img


def _draw_thumbnail(img: Image.Image, data: LevelRenderData) -> Image.Image:
    panel = _panel_rect()
    thumb_w, thumb_h = THUMB_W, THUMB_H
    thumb_x = panel[0] + PANEL_PAD
    thumb_y = panel[3] - PANEL_PAD - thumb_h
    thumb_img = None
    if data.thumb_bytes:
        try:
            thumb_img = Image.open(io.BytesIO(data.thumb_bytes)).convert("RGBA").resize((thumb_w, thumb_h), Image.Resampling.LANCZOS)
        except Exception:
            logger.warning("缩略图拿到了但解不开，退回占位图")
    if thumb_img is None:
        thumb_img = _no_thumb_image((thumb_w, thumb_h))
        if thumb_img is None:
            thumb_img = Image.new("RGBA", (thumb_w, thumb_h), (220, 220, 220, 255))

    thumb_round = rounded_image(thumb_img, THUMB_RADIUS)
    # Blur the shadow inside its own box, in L mode. A full-canvas RGBA blur
    # costs ~25 ms to soften a 480x270 region that covers ~5% of the canvas,
    # and it would be blurring four channels instead of one. The pad keeps the
    # blur from clipping at the crop edge.
    blur_pad = THUMB_SHADOW_BLUR * 3
    shadow_size = (thumb_w + blur_pad * 2, thumb_h + blur_pad * 2)
    shadow_alpha = Image.new("L", shadow_size, 0)
    ImageDraw.Draw(shadow_alpha).rounded_rectangle(
        [blur_pad, blur_pad, blur_pad + thumb_w, blur_pad + thumb_h],
        radius=THUMB_RADIUS, fill=THUMB_SHADOW_ALPHA,
    )
    shadow_alpha = shadow_alpha.filter(ImageFilter.GaussianBlur(THUMB_SHADOW_BLUR))
    # Black tile carrying the blurred alpha, pasted into a full-canvas layer so
    # the result still goes through alpha_composite (paste with a mask would
    # replace pixels instead of blending them).
    shadow_tile = Image.merge(
        "RGBA",
        (Image.new("L", shadow_size, 0),) * 3 + (shadow_alpha,),
    )
    shadow_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    shadow_layer.paste(
        shadow_tile,
        (thumb_x + THUMB_SHADOW_OFFSET - blur_pad, thumb_y + THUMB_SHADOW_OFFSET - blur_pad),
    )
    img = Image.alpha_composite(img, shadow_layer)
    img.paste(thumb_round, (thumb_x, thumb_y), thumb_round)
    return img


def _sidebar_line_height(size: int) -> int:
    """Keep the default text/line ratio while the font shrinks.

    22 px text on a 22 px line is deliberately tight. Scaling both together
    keeps that density instead of slowly opening gaps as the size drops.
    """
    return max(1, round(size * SIDEBAR_LINE_HEIGHT / FONT_SANS_SMALL))


def _layout_sidebar_text(
    text: str, avail_px: int, font_path: Path, usable_height: int
) -> tuple[ImageFont.FreeTypeFont, int, list[str]]:
    """Shrink the sidebar font until the wrapped body fits ``usable_height``.

    Returns ``(font, line_height, wrapped_lines)``. Sizes step down 1 px at a
    time and the first one that fits wins, so the text stays as large as the
    panel allows. Bodies at or above ``SIDEBAR_OVERFLOW_CHARS`` skip the
    default size because it is known to overflow -- that only saves a
    measurement, the fit check below is what actually decides.
    """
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
        # First line sits at y_start, so only the gaps between lines count.
        if max(0, len(lines) - 1) * line_height <= usable_height:
            break
    return font, line_height, lines


def _draw_sidebar(img: Image.Image, data: LevelRenderData) -> Image.Image:
    W, H = CANVAS_W, CANVAS_H  # noqa: N806
    sb_rect = _sidebar_rect()
    sb_w = sb_rect[2] - sb_rect[0]
    text_left = sb_rect[0] + SIDEBAR_TEXT_LEFT
    text_right = sb_rect[2] - SIDEBAR_TEXT_RIGHT_MARGIN
    avail_px = max(SIDEBAR_MIN_AVAIL_PX, text_right - text_left)
    max_y = sb_rect[3] - 20
    y_start = sb_rect[1] + 10
    font_small, line_height, wrapped_lines = _layout_sidebar_text(
        data.detail_text, avail_px, data.sans_font_path, max_y - y_start
    )
    y_text = y_start
    last_y = y_text
    for _line in wrapped_lines:
        if y_text > max_y:
            break
        last_y = y_text + line_height
        y_text += line_height
    white_rect_height = last_y - sb_rect[1]
    bg_y_top = PANEL_MARGIN + white_rect_height + RIGHT_BG_SPACING
    bg_height = H - PANEL_BOTTOM_OFFSET - bg_y_top
    img_before_sidebar = img.copy()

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

    draw = ImageDraw.Draw(img)
    y_text = y_start
    for line in wrapped_lines:
        if y_text > max_y:
            break
        draw.text((text_left, y_text), line, fill=(0, 0, 0), font=font_small)
        y_text += line_height

    sidebar_mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(sidebar_mask).rounded_rectangle(sb_rect, radius=PANEL_RADIUS, fill=255)
    return Image.composite(img, img_before_sidebar, sidebar_mask)


def _draw_card(img: Image.Image, data: LevelRenderData) -> Image.Image:
    draw = ImageDraw.Draw(img)
    icon_paths = [data.tier_icon_path, *data.skill_icons]
    icons: list[Image.Image | None] = []
    for ipath in icon_paths:
        try:
            icon = Image.open(ipath).convert("RGBA")
            w, h = icon.size
            new_h = ICON_DEFAULT_H
            new_w = max(1, int(w * new_h / h))
            icons.append(icon.resize((new_w, new_h), Image.Resampling.LANCZOS))
        except (FileNotFoundError, OSError, ZeroDivisionError):
            # One missing icon must not hide the ones behind it: the paths are
            # independent resources (tier face, each skillset tag).
            continue

    title_font = _load_font(data.pusab_font_path, TITLE_FONT_SIZE)
    card_line_font = _load_font(data.pusab_font_path, CARD_LINE_FONT_SIZE)
    title_w = draw.textbbox((0, 0), data.title_text, font=title_font)[2]
    total_icon_w = sum(icon.width for icon in icons if icon) + max(0, len(icons) - 1) * ICON_SPACING
    block_w = max(CARD_WIDTH, title_w + 16 + total_icon_w + 40)
    allowed_icon_area = block_w - title_w - ICON_ALLOWED_EXTRA
    if total_icon_w > allowed_icon_area and total_icon_w > 0:
        scale = max(ICON_MIN_SCALE, allowed_icon_area / total_icon_w)
        resized_icons: list[Image.Image | None] = []
        for icon in icons:
            if icon:
                ow, oh = icon.size
                new_h = max(ICON_MIN_H, int(oh * scale))
                resized_icons.append(icon.resize((max(1, int(ow * new_h / oh)), new_h), Image.Resampling.LANCZOS))
            else:
                resized_icons.append(None)
        icons = resized_icons
        total_icon_w = sum(icon.width for icon in icons if icon) + max(0, len(icons) - 1) * ICON_SPACING
        block_w = max(block_w, title_w + 16 + total_icon_w + 40)

    title_bbox = draw.textbbox((0, 0), data.title_text, font=title_font)
    title_h = title_bbox[3] - title_bbox[1]
    line_h = draw.textbbox((0, 0), "A", font=card_line_font)[3]
    required_height = CARD_TOP_PADDING + title_h + CARD_BETWEEN_TITLE_AND_LINES + line_h + CARD_INTER_LINE_SPACING + line_h + CARD_BOTTOM_PADDING
    block_h = max(DESIRED_BLOCK_HEIGHT, required_height)
    panel = _panel_rect()
    block_x = panel[2] - PANEL_PAD - block_w
    block_y = panel[3] - PANEL_PAD - block_h

    card = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(card).rounded_rectangle([block_x, block_y, block_x + block_w, block_y + block_h], radius=CARD_BG_RADIUS, fill=CARD_BG_COLOR)
    img = Image.alpha_composite(img, card)
    draw = ImageDraw.Draw(img)
    tx = block_x + 16
    ty = block_y + CARD_TOP_PADDING
    draw.text((tx, ty), data.title_text, fill=(255, 255, 255), font=title_font)
    center_y = ty + title_h / 2 - ICON_NEGATIVE_MARGIN
    tx += title_w + 12
    for icon in icons:
        if icon:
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
    img = _draw_background(data)
    img = _draw_main_panel(img, data)
    img = _draw_thumbnail(img, data)
    img = _draw_sidebar(img, data)
    img = _draw_card(img, data)
    return img.convert("RGB")


async def _immediate(value: T) -> T:
    """Wrap an already-fetched value so it can join an asyncio.gather()."""
    return value


async def _fetch_all_data(level_id: int, gdlevel: GDLevel | None = None) -> FetchedData:
    """Fetch everything one card needs.

    ``gdlevel`` lets a caller that already holds the official record (the ID
    search path, *gdfullsearch) skip a second boomlings round trip. That call
    is the slowest and least reliable part of rendering, so re-fetching it
    just to draw the same level can double the command's worst-case latency.
    """
    aredl_info = Aredl.getlevelbyid(level_id)
    # An AREDL entry can stand for the 2P version (DICHOTOMY: the 2P placement
    # is better), so pull the solo entry too instead of trusting aredl_info to
    # be the solo one. Skipped when the level is not on AREDL at all.
    aredl_solo_info, aredl_two_player_info = (
        Aredl.getrankpair(level_id) if aredl_info is not None else (None, None)
    )
    # The AREDL list feeds dropped description; only the per-level detail
    # endpoint has it, so fetch once per render when the entry has none yet.
    aredl_description_source = (
        asyncio.to_thread(
            Aredl.getdescription,
            level_id,
            bool(getattr(aredl_info, "two_player", False)),
        )
        if aredl_info is not None and not getattr(aredl_info, "description", None)
        else _immediate(None)
    )
    gd_source = (
        _immediate(gdlevel)
        if gdlevel is not None
        else asyncio.to_thread(get_level_by_id, level_id)
    )
    gdlevel_result, gddl_info, gddl_tags, thumb_bytes, aredl_description = (
        await asyncio.gather(
            gd_source,
            asyncio.to_thread(Gddl.getlevelbyid, level_id, False),
            asyncio.to_thread(Gddl.getleveltags, level_id),
            fetch_thumbnail(level_id),
            aredl_description_source,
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
    if aredl_description and aredl_info is not None:
        # Cache on the shared entry so later renders skip the request.
        aredl_info.description = aredl_description

    nlw_info = Nlw.getlevelbyid(level_id)
    plat_info = Platapi.getlevelbyid(level_id)
    if gddl_info is None:
        cached_info = get_by_id(level_id)
        if cached_info is not None:
            gddl_info = GDDLSearchEntry(cached_info)
    if isinstance(gddl_info, GDDLLevel) and gddl_tags:
        gddl_info.Tags = gddl_tags

    ratedplus_rank = Ratedplus.get_position(level_id)
    # 手写白名单是纯内存查表，顺手带上；只有人工录入过的关卡才有值
    unrated_note = UnratedLevels.get_note(level_id)

    # A Legacy AREDL row carries no rank: the level fell off the extreme chart
    # and belongs to one of the (insane/hard/medium/easy) demon lists instead.
    # Look that up even when AREDL has an entry, so the legacy row cannot shadow
    # it. Same fallback order as Nlw.getlevelbyid: a Legacy entry only wins
    # when nothing better is available.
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


def _aredl_entry_is_ranked(aredl_info: AREDLLevel | None) -> bool:
    """Whether an AREDL entry is a live placement instead of a legacy row.

    Legacy rows stay in the snapshot so lookups keep working, but they sit at
    the tail of the chart with no meaningful rank. AREDL covers extreme demons
    and the IDL/HDL/MDL/EDL lists cover the non-extreme ones, so a legacy row
    must yield to a demon-list placement instead of printing "AREDL #Legacy"
    over it.
    """
    return aredl_info is not None and getattr(aredl_info, "status", None) != "Legacy"


def _aredl_rank_text(
    primary: AREDLLevel | None,
    solo: AREDLLevel | None,
    two_player: AREDLLevel | None,
) -> str:
    """Format the AREDL line, listing both placements for a 2P level.

    ``AREDL #83 / #1059 (2P)`` means solo rank 83 and 2P rank 1059. Levels
    that are only on one of the two charts keep a single number, and a level
    that is not on AREDL at all yields "".
    """
    if primary is None:
        return ""
    # Legacy entries sit at the tail of the list with no meaningful rank.
    if getattr(primary, "status", None) == "Legacy":
        return "AREDL #Legacy"
    if solo is not None and two_player is not None:
        return f"AREDL #{solo.position} / #{two_player.position} (2P)"
    if two_player is not None:
        return f"AREDL #{two_player.position} (2P)"
    # solo/two_player are empty when the entry came from AREPL, an older cache
    # or a caller-built stub; fall back to whatever aredl_dict exposed.
    ranked = solo or primary
    return f"AREDL #{ranked.position}"


def _truncate_nlw_description(
    text: str, limit: int = NLW_DESCRIPTION_MAX_CHARS
) -> str:
    """Cap an NLW blurb at ``limit`` characters including the ellipsis.

    Cuts at the last word boundary when there is one so the card does not end
    mid-word; a single unbroken run of characters still gets a hard cut.
    """
    if len(text) <= limit:
        return text
    cut = text[: limit - 3]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return cut.rstrip() + "..."


def _tier_label_text(tier: object) -> str:
    """Print a tier name, adding " Tier" only when it really is one.

    The sheets also use the tier slot for section labels that are not tiers at
    all -- "Legacy", "Pending", "Demote", range names such as "Low End", the
    "Wall Of Shame" section -- and those must be printed as written.
    """
    text = str(tier or "").strip()
    if not text:
        return ""
    return f"{text} Tier" if text.casefold() in TIER_NAMES else text


def _build_render_data(data: FetchedData) -> LevelRenderData:
    gdlevel = data.gdlevel
    gddl_info = data.gddl_info
    gddl_meta = gddl_info.Meta if isinstance(gddl_info, GDDLLevel) else None
    nlw_info = data.nlw_info
    plat_info = data.plat_info
    aredl_info = data.aredl_info
    nong_song = data.nong_song

    # basic info (name, creator, length)
    level_line = (
        getattr(gdlevel, "level_name", "")
        or getattr(gddl_meta, "Name", "")
        or getattr(nlw_info, "name", "")
        or getattr(plat_info, "name", "")
        or getattr(aredl_info, "name", "")
        or getattr(gddl_info, "Name", "")
        or ""
    )
    creator = getattr(nlw_info, "creator", None) or getattr(plat_info, "creator", None)
    creator = creator or getattr(gdlevel, "creator_name", None)
    creator = creator or getattr(gddl_info, "PublisherName", None)
    creator_line = f"By {creator}" if creator else ""

    length_text = ""
    if nlw_info and getattr(nlw_info, "length", None):
        length_text = f"({nlw_info.length})"
    elif gddl_info and not gddl_info.is_pemon() and (seconds := getattr(gddl_meta, "seconds", None)) is not None:
        # Zero-pad the seconds so 65s reads "1:05", matching how lengths are
        # written everywhere else. "1:5" is easy to misread.
        length_text = f"({int(seconds // 60)}:{int(seconds) % 60:02d})"
    else:
        length = getattr(gdlevel, "length", None)
        if length is None and gddl_meta is not None:
            length = getattr(gddl_meta, "Length", None)
            if length is not None:
                length = int(length) - 1
        if length is not None and length != 5 and 0 <= length < 5:
            length_text = f"({['Tiny', 'Short', 'Medium', 'Long', 'XL'][length]})"
    # Negative ids are synthetic handles for official levels (see
    # gdapi.OFFICIAL_LEVELS); "Level ID: -4" reads like corrupt data.
    id_label = "官方关" if data.level_id < 0 else f"Level ID: {data.level_id}"
    # join instead of an f-string so the optional length leaves no trailing space
    id_line = " ".join(part for part in (id_label, length_text) if part)

    # advanced info (rank, tier)
    rank_parts = []
    if plat_info:
        if plat_info.tpl:
            rank_parts.append(f"{plat_info.tpl}(TPL)")
        if plat_info.pemonlist:
            rank_parts.append(f"{plat_info.pemonlist}(Pemonlist)")
        elif aredl_info:
            rank_parts.append(f"{aredl_info.position}(AREDL)")
    elif aredl_info is not None and _aredl_entry_is_ranked(aredl_info):
        aredl_rank = _aredl_rank_text(
            aredl_info, data.aredl_solo_info, data.aredl_two_player_info
        )
        if aredl_rank:
            rank_parts.append(aredl_rank)
        edel = getattr(aredl_info, "edel_enjoyment", None)
        if edel is not None and not getattr(aredl_info, "is_edel_pending", False):
            rank_parts.append(f"EDEL {edel:.1f}")
    elif data.list_rank:
        # Non-extreme level: the demon list is the authoritative rank.
        rank_parts.append(data.list_rank)
    elif aredl_info is not None:
        # Legacy row and no demon-list placement either: keep the only signal.
        rank_parts.append("AREDL #Legacy")
    elif data.ratedplus_rank and data.ratedplus_rank <= 150:
        rank_parts.append(f"Rated+ #{data.ratedplus_rank}")
    rank_line = " | ".join(rank_parts) if rank_parts else ""

    tier_prefix = ""
    tier_category_line = ""
    tier_value = ""
    if nlw_info and getattr(nlw_info, "tier", None):
        tier_prefix = f"{nlw_info.source} "
        tier_category_line = _tier_label_text(nlw_info.tier)
        tier_value = str(nlw_info.tier)
    elif aredl_info and getattr(aredl_info, "nlw_tier", None):
        tier_prefix = "NLW "
        tier_category_line = _tier_label_text(aredl_info.nlw_tier)
        tier_value = str(aredl_info.nlw_tier)
    elif plat_info and plat_info.tier:
        tier_prefix = "Plat "
        tier_category_line = str(plat_info.tier)
        tier_value = str(plat_info.tier)
    tier_color = TIER_COLOR_MAP.get(tier_value,"#FFFFFF")

    # derived things for derived info
    derived_suffix = ""
    derived_difficulty = ""
    if plat_info and plat_info.derived_levels:
        derived_levels = Platapi.getderivedlevels(plat_info)
        if derived_levels:
            derived_level = derived_levels[0]
            derived_suffix = derived_level.name.removeprefix(plat_info.name).strip()
            derived_difficulty = str(derived_level.tier or "")

    # additional info (skillset, nong)
    skillset = getattr(nlw_info, "skillset", None)
    skillset_line = f"Skillset: {skillset}" if skillset else ""

    if nong_song:
        song_name = nong_song.get("name", "")
        song_artist = nong_song.get("artist", "")
        song_id = "NONG"
    else:
        # The in-game record wins over GDDL: it is what the level actually
        # plays. GDLevel.song_name returns the literal "Unknown" when the
        # custom song id is missing from the response's song block, so treat
        # that as "no data" and fall through to GDDL instead of printing it.
        game_name = getattr(gdlevel, "song_name", "") if gdlevel is not None else ""
        if game_name and game_name != "Unknown":
            song_name = game_name
            song_artist = getattr(gdlevel, "song_author", "")
            song_id = getattr(gdlevel, "song_id", "")
        else:
            gddl_song = getattr(gddl_meta, "Song", None)
            song_name = getattr(gddl_song, "Name", "") or ""
            song_artist = getattr(gddl_song, "Author", "") or ""
            song_id = getattr(gddl_song, "ID", "")
    # Never let None reach the canvas; the card prints whatever is here.
    song_name = song_name or "Unknown"
    song_artist = song_artist or "Unknown"
    if song_id in (None, ""):
        song_id = "Unknown"
    song_line1 = f"Song: {song_name}"
    song_line2 = f"Artist: {song_artist}  ID: {song_id}"

    # icons (face/fire, gddl tier/skillset, plat)
    diff_icon_path = RES_DIR / "diffIcon/diffIcon_0.png"
    try:
        if gdlevel is not None:
            if getattr(gdlevel, "is_demon", False):
                # Field 43 is optional: hand-built records (the official ones
                # in gdapi) and some old responses leave it None. Indexing the
                # map with None raised, and the except below swallowed it into
                # the plain star icon; a demon keeps the generic demon face.
                demon_index = getattr(gdlevel, "demon_difficulty", None)
                if isinstance(demon_index, int) and 0 <= demon_index <= 6:
                    # GD sends 0, 3..6; the map folds them onto the six faces.
                    icon_index = "3001245"[demon_index]
                    diff_icon_path = RES_DIR / f"diffIcon/diffIcon_1{icon_index}.png"
                else:
                    diff_icon_path = RES_DIR / "diffIcon/diffIcon_10.png"
            else:
                stars = max(0, min(9, int(getattr(gdlevel, "stars", 0) or 0)))
                diff_icon_path = RES_DIR / f"diffIcon/diffIcon_{stars}.png"
        elif gddl_meta is not None:
            demon_difficulty = DEMON_DIFFICULTY.get(getattr(gddl_meta, "Difficulty", ""), 0)
            diff_icon_path = RES_DIR / f"diffIcon/diffIcon_1{demon_difficulty}.png"
        elif isinstance(gddl_info, GDDLSearchEntry):
            demon_difficulty = DEMON_DIFFICULTY.get(getattr(gddl_info, "Difficulty", ""), 0)
            diff_icon_path = RES_DIR / f"diffIcon/diffIcon_1{demon_difficulty}.png"
    except (IndexError, TypeError, ValueError):
        pass

    rarity = gdlevel.rarity if gdlevel is not None else gddl_meta.Rarity if gddl_meta is not None else 0
    # None, not Path(): the latter is "." and passed the old truthiness check,
    # so every rarity-0 card opened a directory and logged a traceback.
    featured_fx = RES_DIR / f"diffIcon/featured_{rarity}.png" if rarity else None

    # to do: change everything below to 2 main branch for classic and
    # and figure out how to compose gddl info and plat info at the same pic (another card?)
    tier_icon_path = RES_DIR / "tiers/tier_0.png"
    is_plat = False
    if gdlevel is not None:
        try:
            is_plat = gdlevel.is_plat()
        except Exception:
            is_plat = False
    if is_plat or (gdlevel is None and gddl_meta is not None and gddl_meta.is_pemon()):
        tier_icon_path = RES_DIR / "moon.png"
    else:
        rating = getattr(gddl_info, "Rating", None)
        default_rating = getattr(gddl_info, "DefaultRating", None)
        if gddl_info and (rating or default_rating) is not None:
            rating_value = int(rating + 0.5) if rating else default_rating
            tier_icon_path = RES_DIR / f"tiers/tier_{rating_value}.png"

    skill_icons = []
    if isinstance(gddl_info, GDDLLevel):
        for tag in (getattr(gddl_info, "Tags", None) or [])[:3]:
            name = tag.get("Name") if isinstance(tag, dict) else None
            if name:
                fname = name.replace(" ", "_").replace("-", "_").lower()
                skill_icons.append(RES_DIR / f"skillsets/skillset_{fname}.png")

    if plat_info:
        title_text = "P.Diff"
        line1 = str(plat_info.tier or "")
        line2 = f"Enjoyment: {plat_info.enjoyment}" if plat_info.enjoyment is not None else ""
    elif gddl_info:
        title_text = "GDDL"
        rating = getattr(gddl_info, "Rating", None)
        enjoyment = getattr(gddl_info, "Enjoyment", None)
        is_two_player = getattr(gdlevel, "is_two_player", False) or getattr(gddl_meta, "IsTwoPlayer", False)
        if isinstance(gddl_info, GDDLLevel):
            # this logic is to prevent nine circles display 2p ratings
            # `is not None`, not truthiness: enjoyment 0 is a real score
            # (someone rated it zero) and must not render as "no data".
            two_player_rating = getattr(gddl_info, "TwoPlayerRating", None)
            two_player_enjoyment = getattr(gddl_info, "TwoPlayerEnjoyment", None)
            rating_suffix = f"/{round(two_player_rating, 2)}(2p)" if is_two_player and two_player_rating is not None else f"({gddl_info.RatingCount})" if gddl_info.RatingCount else ""
            enj_suffix = f"/{round(two_player_enjoyment, 2)}(2p)" if is_two_player and two_player_enjoyment is not None else f"({gddl_info.EnjoymentCount})" if gddl_info.EnjoymentCount else ""
        else:
            rating_suffix = ""
            enj_suffix = ""
        line1 = f"Tier: {round(rating, 2) if rating is not None else 'N/A'}{rating_suffix}"
        line2 = f"Enj: {round(enjoyment, 2) if enjoyment is not None else 'N/A'}{enj_suffix}"
    else:
        title_text = "No info"
        line1 = "sorry :("
        line2 = ""

    # The sidebar renders one string; paragraphs are separated by blank lines.
    # Building a list and joining it keeps a leading blank line from appearing
    # when the first section (Description) is empty.
    sections: list[str] = []
    description = (
        getattr(gdlevel, "description", "") or getattr(gddl_meta, "Description", "")
    )
    if description:
        sections.append(f"Description: {description}")
    if data.unrated_note:
        sections.append(f"Note: {data.unrated_note}")
    if plat_info and plat_info.tags:
        # Must stay a local: plat_info is the very object held in Platapi's
        # module-level cache, so writing back here would permanently strip
        # these tags for every later lookup in this process. set() would also
        # shuffle the order the upstream API chose.
        chart_tags = [
            tag for tag in plat_info.tags if tag not in {"On TPL", "On Pemonlist"}
        ]
        if chart_tags:
            sections.append(f"Difficulty Chart Tags: {', '.join(chart_tags)}")
    if nlw_info and getattr(nlw_info, "description", None):
        sections.append(
            f"{nlw_info.source} Description: "
            f"{_truncate_nlw_description(nlw_info.description)}"
        )
    if aredl_info and getattr(aredl_info, "description", None):
        sections.append(f"AREDL Description: {aredl_info.description}")
    detail_text = "\n\n".join(sections)

    return LevelRenderData(
        level_line=level_line,
        creator_line=creator_line,
        id_line=id_line,
        rank_line=rank_line,
        tier_category_line=tier_category_line,
        skillset_line=skillset_line,
        song_line1=song_line1,
        song_line2=song_line2,
        diff_icon_path=diff_icon_path,
        featured_fx_path=featured_fx,
        line1=line1,
        line2=line2,
        tier_color=tier_color,
        tier_icon_path=tier_icon_path,
        skill_icons=skill_icons,
        detail_text=detail_text,
        thumb_bytes=data.thumb_bytes,
        derived_suffix=derived_suffix,
        derived_difficulty=derived_difficulty,
        tier_prefix=tier_prefix,
        title_text=title_text,
    )


async def create_image_from_gdlevel(
    level_id: int, gdlevel: GDLevel | None = None
) -> Image.Image:
    """Render one level card.

    Pass ``gdlevel`` when the official record is already at hand; leaving it
    out makes this function fetch it, which is the expensive default.
    """
    fetched = await _fetch_all_data(level_id, gdlevel)
    # Rendering is pure CPU work on a 1280x720 canvas (blur, resize, a
    # per-row gradient loop). Running it inline freezes every matcher in the
    # process for hundreds of milliseconds, so hand it to a worker thread.
    return await asyncio.to_thread(
        create_level_image, _build_render_data(fetched)
    )
