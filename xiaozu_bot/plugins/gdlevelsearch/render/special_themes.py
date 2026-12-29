"""Procedural Easter-egg card themes for gdlevelsearch level cards.

Each theme renders deterministically with an isolated RNG seed so backgrounds
can be cached read-only across renders. Callers must copy cached images.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageColor, ImageDraw, ImageOps

from .theme import (
    CANVAS_H,
    CANVAS_W,
    PANEL_RADIUS,
    _panel_rect,
    _rounded_mask,
    _sidebar_rect,
)

SPECIAL_THEME_CHANCE = 0.10
_SUPERSAMPLE = 2
_THEME_SEED = 78


@dataclass(frozen=True)
class SpecialTheme:
    """Color and text-contrast overrides for one procedural card theme."""

    name: str
    top: str
    bottom: str
    bg: str
    side: str
    ink: str
    card: str
    card_alpha: int = 238
    main_text_fill: str = "#f3f7ff"
    main_text_outline: str = "#101325"
    main_text_outline_width: int = 1

    @property
    def card_rgba(self) -> tuple[int, int, int, int]:
        r, g, b = ImageColor.getrgb(self.card)
        return (r, g, b, self.card_alpha)

    @property
    def ink_rgb(self) -> tuple[int, int, int]:
        return ImageColor.getrgb(self.ink)

    @property
    def side_rgba(self) -> tuple[int, int, int, int]:
        r, g, b = ImageColor.getrgb(self.side)
        return (r, g, b, 255)


SPECIAL_THEMES: tuple[SpecialTheme, ...] = (
    SpecialTheme(
        name="slate",
        top="#485876",
        bottom="#303950",
        bg="#e1e7f2",
        side="#f9fbff",
        ink="#202c42",
        card="#1b2236",
    ),
    SpecialTheme(
        name="arcade",
        top="#1640ba",
        bottom="#00a6e8",
        bg="#071b54",
        side="#e9f7ff",
        ink="#11295b",
        card="#09235c",
    ),
    SpecialTheme(
        name="bloodbath",
        top="#360e1e",
        bottom="#8f1423",
        bg="#150812",
        side="#270e17",
        ink="#ffe9e8",
        card="#230912",
    ),
    SpecialTheme(
        name="contour",
        top="#141b23",
        bottom="#0c1118",
        bg="#080b10",
        side="#161e27",
        ink="#dce5ea",
        card="#202c38",
    ),
)


def pick_special_theme() -> SpecialTheme | None:
    """Return one of the four themes with total probability SPECIAL_THEME_CHANCE."""
    if random.random() >= SPECIAL_THEME_CHANCE:
        return None
    return random.choice(SPECIAL_THEMES)


def _draw_slate(pen: ImageDraw.ImageDraw, draw_helpers: _CanvasPen) -> None:
    for x, y, r in ((791, 290, 211), (791, 290, 182), (791, 290, 153), (791, 290, 124)):
        draw_helpers.line(
            [
                (x + r * math.cos(j * math.pi / 4), y + r * math.sin(j * math.pi / 4))
                for j in range(9)
            ],
            (245, 248, 255, 22),
            2,
        )
    for j in range(4):
        x = 486 + j * 140
        draw_helpers.poly(
            [(x, 24), (x + 76, 24), (x - 290, 696), (x - 366, 696)],
            (254, 254, 255, 7),
        )
    for j in range(3):
        y = 640
        for x in (965, 1045, 1125, 1205):
            draw_helpers.poly(
                [(x, y), (x + 40, y - 77 + j * 11), (x + 80, y)],
                ("#a6b9da", "#c4d1e7", "#e3eaf6")[j],
            )
    draw_helpers.box(960, 641, 300, 60, "#d7e1f1")
    draw_helpers.line([(960, 641), (1256, 641)], "#8298be", 3)
    for x in range(965, 1256, 36):
        draw_helpers.line([(x, 645), (x - 32, 695)], "#becde5", 2)
    draw_helpers.cube(
        1115, 480, 50, 0.31, ("#354969", "#faffff", "#829ac2", "#344868", "#ebf5ff")
    )
    for j in range(6):
        draw_helpers.diamond(1080 - 13 * j, 487 + 3 * j * j, 6 - j * 0.65, "#94aace")


def _draw_arcade(
    draw_helpers: _CanvasPen,
    rng: random.Random,
    side_rgb: tuple[int, int, int],
) -> None:
    for start, end in ((24, 931), (960, 1256)):
        for y in range(-10, 710, 88):
            x = start - 38
            while x < end:
                w = rng.choice((88, 88, 176, 264))
                x1 = min(end, x + w - 6)
                if x1 > x and (start == 24 or y > 305):
                    draw_helpers.box(x, y, x1 - x, 82, (0, 14, 93, 36), 7)
                    draw_helpers.box(x + 5, y + 5, x1 - x - 10, 71, (255, 255, 255, 18), 4)
                x += w
    for r in range(245, 80, -5):
        draw_helpers.circ(750, 289, r, (0, 242, 255, 4))
    draw_helpers.sparks(745, 290, 195, rng)
    for y in range(484):
        draw_helpers.box(960, y, 300, 1, (*side_rgb, min(255, round((484 - y) * 1.55))))

    # Square bottom bricks (70x70) filling the y=626..696 sidebar floor band.
    brick_size = 70
    for j in range(5):
        x = 933 + j * brick_size
        draw_helpers.box(x, 626, brick_size, brick_size, "#12328b")
        draw_helpers.box(x + 3, 629, brick_size - 6, brick_size - 6, "#65dfff")
        draw_helpers.box(x + 7, 633, brick_size - 14, brick_size - 14, "#0665ca")
        draw_helpers.box(x + 12, 638, brick_size - 24, brick_size - 24, "#114bb3")

    # Two spikes matching slate's ~80:77 width:height ratio (72x70 here).
    spike_w = 72
    spike_h = 70
    spike_half = spike_w / 2
    for x in (1046, 1118):
        for off, col in ((0, "#0c2360"), (4, "#fff"), (9, "#1551b4")):
            draw_helpers.poly(
                [
                    (x + off, 626),
                    (x + spike_half, 626 - spike_h + off * 2.2),
                    (x + spike_w - off, 626),
                ],
                col,
            )

    path = [(956 + 1.6 * j, 608 - 164 * (1 - ((j - 91) / 91) ** 2)) for j in range(101)]
    for j in range(0, 98, 3):
        draw_helpers.line(path[j : j + 5], (55, 175, 241, 50 + 2 * j), 2 + j * 0.09)
    draw_helpers.sparks(1115, 445, 90, rng)
    draw_helpers.cube(
        1116, 445, 49, 0.26, ("#061e67", "#fff", "#69ed25", "#0b255c", "#00edff")
    )


def _draw_bloodbath(
    draw_helpers: _CanvasPen,
    rng: random.Random,
    side_color: str,
) -> None:
    for x in range(30, 915, 41):
        draw_helpers.line([(x, 24), (x, 696)], (255, 138, 119, 15))
    for y in range(24, 697, 41):
        draw_helpers.line([(24, y), (930, y)], (255, 138, 119, 15))
    for x, y, r in ((749, 294, 259), (942, 531, 145), (1105, 688, 179)):
        if x == 1105:
            draw_helpers.box(960, 0, 320, 720, side_color)
        draw_helpers.gear(x, y, r, 18, (245, 43, 43, 67))
        draw_helpers.gear(x, y, r * 0.94, 18, (18, 0, 9, 183))
        draw_helpers.circ(x, y, r * 0.66, "#8d1d29")
        draw_helpers.circ(x, y, r * 0.64, "#320b16")
        draw_helpers.circ(x, y, r * 0.5, "#57101a")
        draw_helpers.circ(x, y, r * 0.46, "#200813")
        draw_helpers.diamond(x, y, r * 0.36, "#a6252a")
        draw_helpers.diamond(x, y, r * 0.32, "#240910")
        draw_helpers.diamond(x, y, r * 0.18, "#ff6351")
    for _ in range(85):
        x = rng.uniform(41, 1240)
        y = rng.uniform(32, 682)
        if x > 932 and y < 352:
            continue
        draw_helpers.diamond(x, y, rng.uniform(1, 5), (255, 111, 76, rng.randint(50, 165)))
    for j in range(3):
        draw_helpers.line(
            [(1082, 452 - 26 * j), (1105, 435 - 26 * j), (1128, 452 - 26 * j)],
            ("#882333", "#ca3b40", "#ff8578")[j],
            5,
        )


def _draw_contour(draw_helpers: _CanvasPen) -> None:
    for j in range(41):
        draw_helpers.line(
            [
                (
                    x,
                    348
                    + j * 10
                    + 43 * math.sin(x / 93 + j * 0.13)
                    - 119 * math.exp(-(((x - 827 - j * 3) / 158) ** 2))
                    + 17 * math.sin(x / 42 + j * 0.16),
                )
                for x in range(0, 940, 3)
            ],
            (88, 222, 208, 33),
            1,
        )
    for x in range(570, 933, 21):
        for y in range(35, 245, 21):
            draw_helpers.circ(x, y, 1, (122, 227, 241, 55))
    for j in range(26):
        draw_helpers.line(
            [
                (
                    x,
                    486
                    + 8 * j
                    + 55 * math.sin(x / 63 + j / 8)
                    + 18 * math.sin(x / 26 + j / 9),
                )
                for x in range(956, 1265, 2)
            ],
            (83, 217, 193, 110 - j * 3),
            1,
        )
    draw_helpers.line([(982, 366), (1234, 366)], "#30424b")
    draw_helpers.stripes(991, 392, 4, "#67e1cc")
    draw_helpers.line([(1215, 400), (1233, 400)], "#65e3cc", 2)
    draw_helpers.line([(1224, 391), (1224, 409)], "#65e3cc", 2)


class _CanvasPen:
    """Supersampled vector drawing helpers for procedural card backgrounds."""

    def __init__(self, pen: ImageDraw.ImageDraw, scale: int = _SUPERSAMPLE) -> None:
        self._pen = pen
        self._s = scale

    def _pts(self, points: list[tuple[float, float]]) -> list[tuple[int, int]]:
        s = self._s
        return [(round(x * s), round(y * s)) for x, y in points]

    def line(self, points: list[tuple[float, float]], color, width: float = 1) -> None:
        self._pen.line(self._pts(points), fill=color, width=round(width * self._s), joint="curve")

    def poly(self, points: list[tuple[float, float]], color) -> None:
        self._pen.polygon(self._pts(points), fill=color)

    def box(self, x: float, y: float, w: float, h: float, color, radius: float = 0) -> None:
        s = self._s
        self._pen.rounded_rectangle(
            (x * s, y * s, (x + w) * s, (y + h) * s),
            radius=radius * s,
            fill=color,
        )

    def circ(self, x: float, y: float, r: float, color) -> None:
        s = self._s
        self._pen.ellipse(((x - r) * s, (y - r) * s, (x + r) * s, (y + r) * s), fill=color)

    def gear(self, x: float, y: float, r: float, teeth: int, color) -> None:
        profile = (0.78, 1.0, 0.93, 0.78)
        self.poly(
            [
                (
                    x + r * profile[j % 4] * math.cos(j * math.pi / (teeth * 2)),
                    y + r * profile[j % 4] * math.sin(j * math.pi / (teeth * 2)),
                )
                for j in range(teeth * 4)
            ],
            color,
        )

    def diamond(self, x: float, y: float, r: float, color) -> None:
        self.poly([(x - r, y), (x, y - r), (x + r, y), (x, y + r)], color)

    def cube(
        self,
        x: float,
        y: float,
        r: float,
        angle: float,
        colors: tuple[str, ...],
    ) -> None:
        for k, col in zip((1.0, 0.9, 0.7, 0.47, 0.32), colors, strict=True):
            self.poly(
                [
                    (
                        x + r * k * math.cos(angle + j * math.pi / 2),
                        y + r * k * math.sin(angle + j * math.pi / 2),
                    )
                    for j in range(4)
                ],
                col,
            )

    def sparks(self, x: float, y: float, r: float, rng: random.Random) -> None:
        for _ in range(26):
            angle = rng.random() * 6.28
            dist = rng.uniform(0.55, 1.2) * r
            self.diamond(
                x + math.cos(angle) * dist,
                y + math.sin(angle) * dist,
                rng.randint(2, 5),
                (255, 255, 255, 85),
            )

    def stripes(self, x: float, y: float, count: int, color) -> None:
        for j in range(count):
            u = x + j * 20
            self.poly([(u, y), (u + 11, y), (u + 2, y + 15), (u - 9, y + 15)], color)


@lru_cache(maxsize=4)
def _cached_special_background(theme: SpecialTheme) -> Image.Image:
    """Build and cache one procedural background template; callers must copy it."""
    size = (CANVAS_W * _SUPERSAMPLE, CANVAS_H * _SUPERSAMPLE)
    art = ImageOps.colorize(
        Image.linear_gradient("L").resize(size),
        theme.top,
        theme.bottom,
    )
    pen = ImageDraw.Draw(art, "RGBA")
    draw_helpers = _CanvasPen(pen)
    draw_helpers.box(960, 0, 320, 720, theme.side)

    rng = random.Random(_THEME_SEED)
    if theme.name == "slate":
        _draw_slate(pen, draw_helpers)
    elif theme.name == "arcade":
        _draw_arcade(draw_helpers, rng, ImageColor.getrgb(theme.side))
    elif theme.name == "bloodbath":
        _draw_bloodbath(draw_helpers, rng, theme.side)
    elif theme.name == "contour":
        _draw_contour(draw_helpers)

    layer = art.resize((CANVAS_W, CANVAS_H), Image.Resampling.LANCZOS)
    base = Image.new("RGBA", (CANVAS_W, CANVAS_H), theme.bg)
    for rect in (_panel_rect(), _sidebar_rect()):
        base.paste(layer, (0, 0), _rounded_mask((CANVAS_W, CANVAS_H), rect, PANEL_RADIUS))
    return base


def render_special_background(theme: SpecialTheme) -> Image.Image:
    """Return a mutable copy of the cached procedural background for ``theme``."""
    return _cached_special_background(theme).copy()
