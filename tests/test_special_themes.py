"""Offline tests for procedural Easter-egg card themes in render/special_themes.py."""

from __future__ import annotations

import random

from PIL import Image, ImageDraw

from xiaozu_bot.plugins.gdlevelsearch.paths import RES_DIR
from xiaozu_bot.plugins.gdlevelsearch.render import (
    draw,
    special_themes,
    theme,
    viewmodel,
)


def _sample_render_data() -> viewmodel.LevelRenderData:
    return viewmodel.LevelRenderData(
        level_line="Bloodbath",
        creator_line="By Riot",
        id_line="ID: 10565740",
        rank_line="Rank: #1",
        tier_prefix="Tier: ",
        tier_category_line="Extreme",
        tier_color="#ff0cfb",
        skillset_line="Wave, Ship",
        song_line1="At the Speed of Light",
        song_line2="by Dimrain47",
        detail_text="Test description for special theme rendering.",
        title_text="GDDL",
        line1="Extreme",
        line2="10.00",
        thumb_bytes=None,
        left_bg_path=RES_DIR / "missing_left_bg.png",
        right_bg_path=RES_DIR / "missing_right_bg.png",
        diff_icon_path=RES_DIR / "missing_diff.png",
        featured_fx_path=None,
        tier_icon_path=RES_DIR / "missing_tier.png",
        skill_icons=(),
        pusab_font_path=RES_DIR / "missing_pusab.ttf",
        sans_font_path=RES_DIR / "missing_sans.ttf",
    )


def test_special_theme_chance_and_selection(monkeypatch) -> None:
    assert special_themes.SPECIAL_THEME_CHANCE == 0.10
    assert [t.name for t in special_themes.SPECIAL_THEMES] == [
        "slate",
        "arcade",
        "bloodbath",
        "contour",
    ]

    monkeypatch.setattr(random, "random", lambda: 0.10)
    assert special_themes.pick_special_theme() is None

    monkeypatch.setattr(random, "random", lambda: 0.0999)
    picked = []
    for target in special_themes.SPECIAL_THEMES:
        monkeypatch.setattr(random, "choice", lambda seq, t=target: t)
        picked.append(special_themes.pick_special_theme())
    assert picked == list(special_themes.SPECIAL_THEMES)


def test_each_special_theme_renders_copy_without_mutating_rng() -> None:
    random.seed(12345)
    expected_next = random.Random(12345).random()

    for spec in special_themes.SPECIAL_THEMES:
        first = special_themes.render_special_background(spec)
        assert first.size == (theme.CANVAS_W, theme.CANVAS_H)
        assert first.mode == "RGBA"
        original_px = first.getpixel((0, 0))
        first.putpixel((0, 0), (1, 2, 3, 255))

        second = special_themes.render_special_background(spec)
        assert second.getpixel((0, 0)) == original_px

    assert random.random() == expected_next


def test_arcade_uses_square_bricks_and_two_slate_ratio_spikes() -> None:
    recorded_boxes: list[tuple[float, float, float, float]] = []
    recorded_polys: list[list[tuple[float, float]]] = []

    class RecordingPen(special_themes._CanvasPen):
        def box(self, x, y, w, h, color, radius=0):
            recorded_boxes.append((x, y, w, h))
            super().box(x, y, w, h, color, radius)

        def poly(self, points, color):
            recorded_polys.append(list(points))
            super().poly(points, color)

    canvas = Image.new("RGBA", (theme.CANVAS_W * 2, theme.CANVAS_H * 2))
    pen = RecordingPen(ImageDraw.Draw(canvas, "RGBA"))
    special_themes._draw_arcade(pen, random.Random(78), (233, 247, 255))

    floor_bricks = [b for b in recorded_boxes if b[1] == 626]
    assert len(floor_bricks) == 5
    for _, _, w, h in floor_bricks:
        assert w == h

    outer_spikes = [
        p
        for p in recorded_polys
        if len(p) == 3 and p[0][1] == 626 and p[2][1] == 626 and abs(p[1][1] - 556) < 0.01
    ]
    assert len(outer_spikes) == 2
    slate_ratio = 80 / 77
    for left, apex, right in outer_spikes:
        width = right[0] - left[0]
        height = left[1] - apex[1]
        assert abs((width / height) - slate_ratio) < 0.05


def test_create_level_image_applies_picked_theme(monkeypatch) -> None:
    data = _sample_render_data()

    monkeypatch.setattr(draw, "pick_special_theme", lambda: None)
    default_img = draw.create_level_image(data)

    arcade = next(t for t in special_themes.SPECIAL_THEMES if t.name == "arcade")
    monkeypatch.setattr(draw, "pick_special_theme", lambda: arcade)
    themed_img = draw.create_level_image(data)

    assert default_img.size == themed_img.size == (theme.CANVAS_W, theme.CANVAS_H)
    assert themed_img.getpixel((0, 0)) != default_img.getpixel((0, 0))


def test_special_theme_hides_sidebar_art_when_text_exceeds_half_height() -> None:
    arcade = next(t for t in special_themes.SPECIAL_THEMES if t.name == "arcade")

    short_data = _sample_render_data()
    short_bg = special_themes.render_special_background(arcade)
    short_out = draw._draw_sidebar(short_bg, short_data, theme=arcade)
    # Bottom brick area stays visible when sidebar text is short.
    assert short_out.getpixel((1108, 660)) != arcade.side_rgba

    long_data = _sample_render_data()
    long_data.detail_text = "\n".join(f"Line {i}" for i in range(25))
    long_bg = special_themes.render_special_background(arcade)
    long_out = draw._draw_sidebar(long_bg, long_data, theme=arcade)
    # Bottom brick area is replaced by solid sidebar color when text > 50% height.
    assert long_out.getpixel((1108, 660)) == arcade.side_rgba
