"""gdlevelsearch/draw.py 里那些不需要真出图的部分。

draw.py 是仓库第二大的模块（545 条语句），之前一条测试都没有 —— 19% 的覆盖率
全是 import 期执行的模块级常量，所有函数体都是空白。

`create_level_image` / `create_image_from_gdlevel` 是几百行 PIL 排版，
断言「第 731 个像素是不是 #3a86e4」既没意义又一改就红，这里不碰。
真正值得测的是四个纯函数和两个薄封装：

- `wrap_text_by_width`：贪心断行 + 超长单词的逐字符兜底，是真有分支的算法；
- `_thumbnail_id_for`：一张写死的映射表，边界一擦就错；
- `create_vertical_gradient` / `rounded_image`：像素级契约可以直接读回来验；
- `_load_font`：缺字体文件时的降级路径（新克隆就是这个状态）；
- `_fetch_thumbnail`：重试/404 不重试/退避时长/去掉 /medium 的兜底，用 stub_httpx 走完整条真实请求路径。
"""

from __future__ import annotations

import asyncio
import io
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont

from xiaozu_bot.plugins.gdlevelsearch.api.aredlapi import AREDLLevel
from xiaozu_bot.plugins.gdlevelsearch.api.gdapi import GDLevel
from xiaozu_bot.plugins.gdlevelsearch.api.gddlapi import GDDLLevel
from xiaozu_bot.plugins.gdlevelsearch.api.thumbnail import (
    THUMB_BACKOFF,
    THUMB_RETRIES,
    _fetch_thumbnail,
    _none,
    _thumbnail_id_for,
    fetch_thumbnail,
)
from xiaozu_bot.plugins.gdlevelsearch.constants import (
    HTTP_NOT_FOUND,
    HTTP_OK,
    HTTP_SERVER_ERROR,
    USER_AGENT,
)
from xiaozu_bot.plugins.gdlevelsearch.paths import RES_DIR
from xiaozu_bot.plugins.gdlevelsearch.render import draw, theme, viewmodel
from xiaozu_bot.plugins.gdlevelsearch.render.draw import (
    _optional_remote_result,
    create_image_from_gdlevel,
)
from xiaozu_bot.plugins.gdlevelsearch.render.theme import (
    _load_font,
    create_vertical_gradient,
    rounded_image,
    wrap_text_by_width,
)
from xiaozu_bot.utils import http_client as http_transport

# 整个文件都要 Pillow 合图 + 加载字体文件，63 个用例约 2.2s，是全套里最慢的一块。
# 平时改别的插件可以 `-m "not slow"` 跳过；CI 和发版前照跑不误。
pytestmark = pytest.mark.slow

# ==========================================================================
# 公共工具
# ==========================================================================


class MonoFont:
    """每个字符固定宽度的假字体。

    `wrap_text_by_width` 对字体的全部要求就是「有 getbbox，返回的元组
    第 2 项减第 0 项是像素宽」。用真 TTF 的话每个字符宽度都不一样，
    断言就得跟着字体文件走，改个字体全红；固定宽度才能把断行算法本身
    的分支一条条钉死。下面另有一条用真 PIL 字体的用例，保证接口没错位。
    """

    def __init__(self, char_width: int = 10) -> None:
        self.char_width = char_width
        self.calls: list[str] = []

    def getbbox(self, text: str) -> tuple[int, int, int, int]:
        self.calls.append(text)
        return (0, 0, self.char_width * len(text), self.char_width)


def png_bytes(size: tuple[int, int] = (8, 8)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (1, 2, 3, 255)).save(buf, format="PNG")
    return buf.getvalue()


# ==========================================================================
# _thumbnail_id_for
# ==========================================================================
class TestThumbnailIdFor:
    def test_none_becomes_empty_string(self) -> None:
        assert _thumbnail_id_for(None) == ""

    @pytest.mark.parametrize(
        ("level_id", "expected"),
        [(0, "0"), (1, "14"), (2, "18"), (3, "20")],
    )
    def test_official_first_four_use_the_lookup_table(
        self, level_id: int, expected: str
    ) -> None:
        """官方前几关在 levelthumbs 上的 id 和关卡 id 对不上，走写死的表"""
        assert _thumbnail_id_for(level_id) == expected

    @pytest.mark.parametrize("level_id", [4, 5, 128, 26681070])
    def test_everything_else_is_just_str(self, level_id: int) -> None:
        assert _thumbnail_id_for(level_id) == str(level_id)

    @pytest.mark.parametrize("level_id", [-1, -2, -3, -4])
    def test_negative_ids_do_not_index_from_the_end(self, level_id: int) -> None:
        """守卫带下界，负数不再从表尾倒着取

        以前守卫是 `level_id <= 3`，负数也满足，-1 会静默拿到 "20"
        （官方第 4 关的缩略图）。现在和其他表外 id 一样原样转字符串。
        """
        assert _thumbnail_id_for(level_id) == str(level_id)

    def test_id_below_minus_four_no_longer_raises(self) -> None:
        """同一个洞再往下走一步以前是直接 IndexError，现在也只是普通表外 id"""
        assert _thumbnail_id_for(-5) == "-5"


class TestFetchThumbnailOfficialLevel:
    async def test_official_plat_fetches_its_internal_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Secret Hollow 使用实际内部 id 5004，levelthumbs 上有对应封面."""
        called: list[str] = []

        async def fake_fetch(tid: str) -> bytes | None:
            called.append(tid)
            return b"thumb"

        monkeypatch.setattr(
            "xiaozu_bot.plugins.gdlevelsearch.api.thumbnail._fetch_by_id",
            fake_fetch,
        )
        assert await fetch_thumbnail(5004) == b"thumb"
        assert called == ["5004"]


# ==========================================================================
# wrap_text_by_width
# ==========================================================================
class TestWrapTextByWidth:
    def test_empty_string_yields_no_lines(self) -> None:
        """空串 -> []（不是 [""]）：末尾那句 `if current_line:` 把空行滤掉了"""
        assert wrap_text_by_width("", 100, MonoFont()) == []

    def test_short_text_stays_on_one_line(self) -> None:
        assert wrap_text_by_width("ab cd", 100, MonoFont()) == ["ab cd"]

    def test_exact_width_boundary_still_fits(self) -> None:
        """比较用的是 `<=`，正好等于 max_width 不换行"""
        font = MonoFont(char_width=10)
        assert wrap_text_by_width("abc", 30, font) == ["abc"]
        # 再多一个字符就放不下，于是走超长单词的逐字符拆分
        assert wrap_text_by_width("abcd", 30, font) == ["abc", "d"]

    def test_greedy_wrap_between_words(self) -> None:
        """能塞下就继续塞，塞不下才把当前行吐出去"""
        # 宽 10/字符、上限 50：'aa bbb' 是 6 字符 = 60 > 50
        assert wrap_text_by_width("aa bbb cc", 50, MonoFont(10)) == ["aa", "bbb", "cc"]

    def test_overlong_word_falls_back_to_character_split(self) -> None:
        """单个词就超宽时逐字符切，切剩的部分留在 current_line 上继续拼"""
        assert wrap_text_by_width("a bbbbb", 30, MonoFont(10)) == ["a", "bbb", "bb"]

    def test_newlines_split_paragraphs(self) -> None:
        assert wrap_text_by_width("ab\ncd", 100, MonoFont()) == ["ab", "cd"]

    def test_blank_paragraphs_are_preserved(self) -> None:
        """空行要留住：以前 'ab\\n\\ncd' 只出两行，段间那个视觉间隔就没了"""
        assert wrap_text_by_width("ab\n\ncd", 100, MonoFont()) == ["ab", "", "cd"]

    def test_consecutive_blank_lines_are_all_kept(self) -> None:
        """连着几条空行就是几条，不合并"""
        assert wrap_text_by_width("ab\n\n\ncd", 100, MonoFont()) == ["ab", "", "", "cd"]

    def test_leading_and_trailing_blank_lines_are_kept_too(self) -> None:
        """首尾的空行也照留 —— 是调用方自己写进 text 里的"""
        assert wrap_text_by_width("\nab\n", 100, MonoFont()) == ["", "ab", ""]

    def test_whitespace_only_line_counts_as_blank(self) -> None:
        """只含空格的行画出来也是一条空行，按空行处理（而不是被静默丢掉）"""
        assert wrap_text_by_width("ab\n   \ncd", 100, MonoFont()) == ["ab", "", "cd"]

    def test_detail_text_shape_keeps_its_section_gaps(self) -> None:
        """draw.py:521 唯一的调用方就是这个形状：detail_text 用 '\\n\\n' 分段"""
        text = "Description: x\n\nAREDL Description: y"
        assert wrap_text_by_width(text, 1000, MonoFont(1)) == [
            "Description: x",
            "",
            "AREDL Description: y",
        ]

    def test_runs_of_spaces_collapse(self) -> None:
        """连续空格压成一个 —— 这是有意的，不是 bug（见函数 docstring）

        `f"{cur} {word}".strip()` 顺带做了这件事：断行后行首/行尾要是留着
        空格，画出来就是一段看不见的缩进，行与行对不齐。
        """
        assert wrap_text_by_width("a  b", 100, MonoFont()) == ["a b"]

    def test_width_smaller_than_one_character_emits_no_empty_line(self) -> None:
        """连一个字符都放不下时不能吐空行

        逐字符分支里第一次 append 的 sub_line 还是空串，以前没判空，
        结果里就混进一个 ""，排版时是一行看不见的空行。
        每行只放得下一个字符（必然溢出）是这种宽度下唯一能做的。
        """
        assert wrap_text_by_width("ab", 5, MonoFont(10)) == ["a", "b"]

    def test_width_zero_still_emits_one_character_per_line(self) -> None:
        """max_width=0 是极端退化输入，同样不能出空行、不能丢字符"""
        assert wrap_text_by_width("abc", 0, MonoFont(10)) == ["a", "b", "c"]

    def test_blank_line_fix_does_not_resurrect_the_empty_string_case(self) -> None:
        """保空行不等于空串也出一行：整段没内容还是 []"""
        assert wrap_text_by_width("", 100, MonoFont()) == []

    def test_only_getbbox_is_ever_asked(self) -> None:
        """算宽只用 getbbox，没有偷偷调 getlength / getsize 之类"""
        font = MonoFont(10)
        wrap_text_by_width("aa bbb", 50, font)
        assert font.calls  # 确实量过
        assert all(isinstance(c, str) for c in font.calls)

    def test_works_with_a_real_pil_font(self) -> None:
        """拿真 PIL 字体跑一遍，保证上面那个假字体的接口没写错

        真字体的字符宽度不确定，所以只断言「每行都不超宽」这个不变量
        （单字符本身就超宽的情况除外，那种一定会溢出）。
        """
        font = ImageFont.load_default()
        max_width = 60
        lines = wrap_text_by_width(
            "the quick brown fox jumps over the lazy dog", max_width, font
        )
        assert len(lines) > 1
        for line in lines:
            bbox = font.getbbox(line)
            assert bbox[2] - bbox[0] <= max_width, line


# ==========================================================================
# _layout_sidebar_text / _sidebar_line_height
#
# 侧边栏高度是固定的，长描述以前直接画到面板外面被裁掉。这里的契约是：
# 默认字号放得下就别动，放不下就一级一级缩小，缩到能完整显示为止。
# ==========================================================================
def _sidebar_geometry() -> tuple[int, int]:
    """(文字可用宽度, 文字可用高度)，和 _draw_sidebar 里算的是同一套"""
    sb = theme._sidebar_rect()
    avail_px = max(
        theme.SIDEBAR_MIN_AVAIL_PX,
        (sb[2] - theme.SIDEBAR_TEXT_RIGHT_MARGIN)
        - (sb[0] + theme.SIDEBAR_TEXT_LEFT),
    )
    usable_height = (sb[3] - 20) - (sb[1] + 10)
    return avail_px, usable_height


def _body_of_length(length: int) -> str:
    """造一段指定字符数的普通英文，用来验证按长度触发的那道门槛"""
    return ("word " * (length // 5 + 2))[:length]


class TestLayoutSidebarText:
    def test_short_text_keeps_the_default_size(self) -> None:
        avail_px, usable_height = _sidebar_geometry()
        font, line_height, lines = theme._layout_sidebar_text(
            "Description: short", avail_px, RES_DIR / "ARIAL.TTF", usable_height
        )

        assert font.size == theme.FONT_SANS_SMALL
        assert line_height == theme.SIDEBAR_LINE_HEIGHT
        assert lines

    def test_long_body_shrinks_and_then_fits(self) -> None:
        """982 个字符是 Nhelv 的真实体量：默认字号要 880 px 高，面板只有 642"""
        avail_px, usable_height = _sidebar_geometry()
        font, line_height, lines = theme._layout_sidebar_text(
            _body_of_length(982), avail_px, RES_DIR / "ARIAL.TTF", usable_height
        )

        assert font.size < theme.FONT_SANS_SMALL
        assert max(0, len(lines) - 1) * line_height <= usable_height

    def test_the_threshold_alone_knocks_one_size_off(self) -> None:
        """刚好到门槛就开始缩，差一个字符就还是默认字号

        门槛是保守的起手式（600 以下也可能放不下，那种由实际测量兜住），
        但「到门槛一定不会保持默认字号」这件事要能被钉住。
        """
        avail_px, usable_height = _sidebar_geometry()
        font_path = RES_DIR / "ARIAL.TTF"
        exactly = _body_of_length(theme.SIDEBAR_OVERFLOW_CHARS)
        just_under = _body_of_length(theme.SIDEBAR_OVERFLOW_CHARS - 1)

        bigger, _, _ = theme._layout_sidebar_text(
            just_under, avail_px, font_path, usable_height
        )
        smaller, _, _ = theme._layout_sidebar_text(
            exactly, avail_px, font_path, usable_height
        )

        assert bigger.size == theme.FONT_SANS_SMALL
        assert smaller.size < bigger.size

    def test_a_modest_body_that_does_not_fit_still_shrinks(self) -> None:
        """不到 600 也一样：塞不下就缩，长度门槛不是唯一判据"""
        avail_px, usable_height = _sidebar_geometry()
        text = _body_of_length(theme.SIDEBAR_OVERFLOW_CHARS - 1)

        font, line_height, lines = theme._layout_sidebar_text(
            text, avail_px, RES_DIR / "ARIAL.TTF", usable_height // 4
        )

        assert font.size < theme.FONT_SANS_SMALL
        assert max(0, len(lines) - 1) * line_height <= usable_height // 4

    def test_shrinking_stops_at_the_readable_floor(self) -> None:
        """再长也不会缩到看不清，最小字号下允许溢出"""
        avail_px, _ = _sidebar_geometry()

        font, _, _ = theme._layout_sidebar_text(
            _body_of_length(6000), avail_px, RES_DIR / "ARIAL.TTF", 10
        )

        assert font.size == theme.SIDEBAR_MIN_FONT_SIZE

    def test_empty_body_keeps_the_default_size(self) -> None:
        avail_px, usable_height = _sidebar_geometry()
        font, line_height, lines = theme._layout_sidebar_text(
            "", avail_px, RES_DIR / "ARIAL.TTF", usable_height
        )

        assert (font.size, line_height, lines) == (
            theme.FONT_SANS_SMALL,
            theme.SIDEBAR_LINE_HEIGHT,
            [],
        )

    def test_line_height_keeps_the_default_density(self) -> None:
        assert theme._sidebar_line_height(theme.FONT_SANS_SMALL) == (
            theme.SIDEBAR_LINE_HEIGHT
        )
        # 等比缩放：18 px 的字配 18 px 的行距，观感和默认字号一致
        assert theme._sidebar_line_height(18) == 18
        assert theme._sidebar_line_height(11) >= 11


# ==========================================================================
# create_vertical_gradient
# ==========================================================================
class TestCreateVerticalGradient:
    def test_size_and_mode(self) -> None:
        img = create_vertical_gradient((5, 7), (0, 0, 0), (255, 255, 255))
        assert img.size == (5, 7)
        assert img.mode == "RGB"

    def test_endpoints_are_exactly_the_given_colors(self) -> None:
        img = create_vertical_gradient((3, 10), (10, 20, 30), (200, 100, 50))
        assert img.getpixel((0, 0)) == (10, 20, 30)
        assert img.getpixel((2, 0)) == (10, 20, 30)
        assert img.getpixel((0, 9)) == (200, 100, 50)
        assert img.getpixel((2, 9)) == (200, 100, 50)

    def test_midpoint_is_linear_and_truncated_not_rounded(self) -> None:
        """插值用的是 int()，是截断不是四舍五入：255*0.5=127.5 -> 127"""
        img = create_vertical_gradient((2, 3), (0, 0, 0), (100, 200, 255))
        assert img.getpixel((0, 1)) == (50, 100, 127)

    def test_every_row_is_a_solid_colour(self) -> None:
        """一行内不做横向变化，整行同色"""
        img = create_vertical_gradient((4, 4), (0, 0, 0), (255, 255, 255))
        for y in range(4):
            row = {img.getpixel((x, y)) for x in range(4)}
            assert len(row) == 1

    def test_height_one_is_a_solid_top_colour(self) -> None:
        """高度 1 以前是 ZeroDivisionError（`t = i / (h - 1)`）

        现在取顶色：任何高度下第 0 行都是顶色，1 px 高就是「只剩第 0 行」。
        """
        img = create_vertical_gradient((4, 1), (10, 20, 30), (200, 100, 50))
        assert img.size == (4, 1)
        assert {img.getpixel((x, 0)) for x in range(4)} == {(10, 20, 30)}

    def test_height_zero_is_an_empty_image(self) -> None:
        """高度 0 时循环压根不进，出来一张 0 px 高的空图，不该抛"""
        img = create_vertical_gradient((4, 0), (0, 0, 0), (255, 255, 255))
        assert img.size == (4, 0)

    def test_width_zero_is_an_empty_image(self) -> None:
        """宽度 0 同理：PIL 允许 0 px 宽，逐行画线不会炸"""
        img = create_vertical_gradient((0, 4), (0, 0, 0), (255, 255, 255))
        assert img.size == (0, 4)

    def test_width_one_still_gradates_vertically(self) -> None:
        """宽度 1 不是退化情况，纵向该渐变还是得渐变"""
        img = create_vertical_gradient((1, 3), (0, 0, 0), (100, 200, 255))
        assert img.getpixel((0, 0)) == (0, 0, 0)
        assert img.getpixel((0, 1)) == (50, 100, 127)
        assert img.getpixel((0, 2)) == (100, 200, 255)

    def test_negative_size_is_rejected_by_pil(self) -> None:
        """负数尺寸不用我们自己判，Image.new 会先抛 ValueError"""
        with pytest.raises(ValueError):
            create_vertical_gradient((4, -1), (0, 0, 0), (255, 255, 255))


# ==========================================================================
# rounded_image
# ==========================================================================
class TestRoundedImage:
    def test_corners_become_transparent_and_centre_stays_opaque(self) -> None:
        src = Image.new("RGB", (40, 40), (255, 0, 0))
        out = rounded_image(src, radius=12)

        assert out.mode == "RGBA"
        assert out.size == (40, 40)
        assert out.getpixel((0, 0))[3] == 0  # 左上角被圆角切掉
        assert out.getpixel((39, 39))[3] == 0
        centre = out.getpixel((20, 20))
        assert centre[3] == 255
        assert centre[:3] == (255, 0, 0)  # 颜色没被动过

    def test_radius_zero_keeps_every_pixel(self) -> None:
        out = rounded_image(Image.new("RGB", (10, 10), (0, 255, 0)), radius=0)
        assert out.getpixel((0, 0)) == (0, 255, 0, 255)


# ==========================================================================
# _load_font
# ==========================================================================
class TestLoadFont:
    def test_loads_a_real_ttf_from_resources(self) -> None:
        """仓库里 resources/PUSAB.TTF 是跟着 git 走的，能直接 truetype 出来"""
        path = RES_DIR / "PUSAB.TTF"
        assert path.is_file(), f"资源文件不见了：{path}"
        font = _load_font(path, 32)
        assert isinstance(font, ImageFont.FreeTypeFont)
        assert font.size == 32

    def test_missing_file_falls_back_instead_of_raising(self, tmp_path: Path) -> None:
        """字体文件缺了不能让整条出图路径全灭，退到 PIL 自带字体"""
        font = _load_font(tmp_path / "nope.ttf", 24)
        assert font is not None
        assert not isinstance(font, ImageFont.FreeTypeFont) or font.size == 24
        # 退回来的东西还得能量字，否则后面 wrap_text_by_width 会炸
        assert font.getbbox("abc")[2] > 0

    def test_directory_instead_of_file_also_falls_back(self, tmp_path: Path) -> None:
        """传进来的是目录时 truetype 抛的还是 OSError（不是 IsADirectoryError 漏网）"""
        font = _load_font(tmp_path, 18)
        assert font.getbbox("x")[2] >= 0


# ==========================================================================
# draw_outlined_text
# ==========================================================================
class TestDrawOutlinedText:
    def test_fill_and_outline_colours_both_land_on_the_canvas(self) -> None:
        img = Image.new("RGB", (200, 80), (0, 0, 0))
        d = ImageDraw.Draw(img)
        theme.draw_outlined_text(
            d, (10, 10), "AB", ImageFont.load_default(20),
            fill="white", outline="red", outline_width=3,
        )
        colours = {img.getpixel((x, y)) for x in range(200) for y in range(80)}
        assert (255, 255, 255) in colours, "描边把填充色整个盖住了"
        assert (255, 0, 0) in colours, "描边没画出来"


# ==========================================================================
# _none / 常量
# ==========================================================================
class TestMisc:
    async def test_none_placeholder_returns_none(self) -> None:
        assert await _none() is None

    def test_unknown_tier_falls_back_to_the_default_colour(self) -> None:
        """draw.py:385/422 用的都是 `.get(tier, DEFAULT_TIER_COLOR)`

        所以表里没有的 tier 不会 KeyError，只会变成白色。
        """
        assert theme.DEFAULT_TIER_COLOR == "#ffffff"
        assert theme.TIER_COLOR_MAP.get("这个 tier 不存在", theme.DEFAULT_TIER_COLOR) == (
            "#ffffff"
        )

    def test_all_thirteen_plat_tiers_have_a_colour(self) -> None:
        """plat 源的 tier 只可能是这 13 个串，缺一个整张卡就白给

        `1 - BEGINNER` 到 `13 - TERRIFYING` 是 platapi 数据里的固定写法
        （见 tests/test_gd_sources.py 里的 make_plat_row），
        少一个不会报错，只会静默退成白色 —— 所以在这里显式挡一道。
        """
        names = [
            "BEGINNER", "EASY", "MODERATE", "INTERMEDIATE", "TOUGH",
            "CHALLENGING", "DIFFICULT", "FORMIDABLE", "CRUEL", "INSANE",
            "DEADLY", "EXTREME", "TERRIFYING",
        ]
        missing = [
            f"{i} - {n}"
            for i, n in enumerate(names, start=1)
            if f"{i} - {n}" not in theme.TIER_COLOR_MAP
        ]
        assert missing == []

    def test_every_colour_is_a_six_digit_hex_string(self) -> None:
        """PIL 只认 #rrggbb 这种写法，混进个 3 位缩写就会在出图时才炸"""
        bad = [
            (k, v) for k, v in theme.TIER_COLOR_MAP.items()
            if not (isinstance(v, str) and len(v) == 7 and v.startswith("#"))
        ]
        assert bad == []

    def test_retry_constants(self) -> None:
        assert THUMB_RETRIES == 3
        assert THUMB_BACKOFF == 0.6
        assert (HTTP_OK, HTTP_NOT_FOUND, HTTP_SERVER_ERROR) == (
            200, 404, 500,
        )


# ==========================================================================
# _fetch_thumbnail
# ==========================================================================
@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """把重试之间的退避换成立即返回，顺便记下每次等了多久"""
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake(delay: float, *a: Any, **k: Any) -> Any:
        sleeps.append(delay)
        return await real_sleep(0)

    monkeypatch.setattr(http_transport.asyncio, "sleep", _fake)
    return sleeps


THUMB_URL = "https://levelthumbs.prevter.me/thumbnail/128/medium"
THUMB_BASE_URL = "https://levelthumbs.prevter.me/thumbnail/128"
THUMB_SMALL_URL = "https://levelthumbs.prevter.me/thumbnail/128/small"


class TestFetchThumbnail:
    async def test_happy_path_returns_the_bytes(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        payload = png_bytes()
        stub_httpx.get(THUMB_URL, httpx.Response(200, content=payload))

        assert await _fetch_thumbnail("128") == payload
        assert stub_httpx.urls == [THUMB_URL]
        assert no_sleep == []  # 一次就成，不该退避

    async def test_url_and_headers_are_what_the_service_expects(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        stub_httpx.get("levelthumbs.prevter.me", httpx.Response(200, content=b"x"))
        await _fetch_thumbnail("26681070")

        req = stub_httpx.requests[0]
        assert str(req.url) == (
            "https://levelthumbs.prevter.me/thumbnail/26681070/medium"
        )
        assert req.headers["user-agent"] == USER_AGENT
        assert req.headers["accept"] == "image/webp,image/*;q=0.8"

    async def test_404_falls_back_to_url_without_medium(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """medium 没图时再按原图 URL 试一次，两个 URL 都不重试不退避"""
        stub_httpx.get(THUMB_URL, httpx.Response(404))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(404))

        assert await _fetch_thumbnail("128") is None
        assert stub_httpx.urls == [THUMB_URL, THUMB_BASE_URL]
        assert no_sleep == []

    async def test_fallback_without_medium_returns_the_bytes(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """medium 404 但原图存在时，兜底 URL 的图片要能被取回来"""
        payload = png_bytes()
        stub_httpx.get(THUMB_URL, httpx.Response(404))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(200, content=payload))

        assert await _fetch_thumbnail("128") == payload
        assert stub_httpx.urls == [THUMB_URL, THUMB_BASE_URL]
        assert no_sleep == []

    async def test_recovers_after_an_empty_200_response(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        payload = png_bytes()
        responses = [
            httpx.Response(200, content=b""),
            httpx.Response(200, content=payload),
        ]

        def _next(_request: httpx.Request) -> httpx.Response:
            return responses.pop(0)

        stub_httpx.get(THUMB_URL, _next)

        assert await _fetch_thumbnail("128") == payload
        assert len(stub_httpx.requests) == 2
        assert no_sleep == [pytest.approx(0.6)]

    async def test_other_4xx_also_stops_immediately(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """4xx（403 之类）重试没意义，但仍要走一次无 /medium 的兜底"""
        stub_httpx.get(THUMB_URL, httpx.Response(403, content=b"nope"))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(403, content=b"nope"))

        assert await _fetch_thumbnail("128") is None
        assert stub_httpx.urls == [THUMB_URL, THUMB_BASE_URL]

    async def test_5xx_is_retried_on_both_urls(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """每个 URL 各重试满 3 次，退避 0.6 / 1.2（最后一次不再睡）

        503 属于重试状态码，三轮打完全部抛 ServiceUnavailable —— 重试预算已经
        烧光，不该再去试 /small（那条只给「立刻返回 5xx」的尺寸级故障兜底）。
        """
        stub_httpx.get(THUMB_URL, httpx.Response(503))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(503))

        assert await _fetch_thumbnail("128") is None
        assert stub_httpx.urls == [THUMB_URL] * 3 + [THUMB_BASE_URL] * 3
        assert no_sleep == [
            pytest.approx(0.6),
            pytest.approx(1.2),
            pytest.approx(0.6),
            pytest.approx(1.2),
        ]

    async def test_530_on_both_sizes_falls_back_to_the_small_variant(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """Cloudflare 530 是按尺寸返回的：medium 和原图都挂时 /small 还能出图"""
        payload = png_bytes()
        stub_httpx.get(THUMB_URL, httpx.Response(530))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(530))
        stub_httpx.get(THUMB_SMALL_URL, httpx.Response(200, content=payload))

        assert await _fetch_thumbnail("128") == payload
        # 530 不在重试状态码里，三个 URL 各只打一次
        assert stub_httpx.urls == [THUMB_URL, THUMB_BASE_URL, THUMB_SMALL_URL]
        assert no_sleep == []

    async def test_530_everywhere_still_gives_up(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """三个尺寸都 5xx 时返回 None，别无限试下去"""
        stub_httpx.get(THUMB_URL, httpx.Response(530))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(530))
        stub_httpx.get(THUMB_SMALL_URL, httpx.Response(530))

        assert await _fetch_thumbnail("128") is None
        assert stub_httpx.urls == [THUMB_URL, THUMB_BASE_URL, THUMB_SMALL_URL]

    async def test_404_never_tries_the_small_variant(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """404 是「这关没有缩略图」，换尺寸也没用，不该多打一次"""
        stub_httpx.get(THUMB_URL, httpx.Response(404))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(404))

        assert await _fetch_thumbnail("128") is None
        assert stub_httpx.urls == [THUMB_URL, THUMB_BASE_URL]

    async def test_recovers_on_a_later_attempt(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        payload = png_bytes()
        seq = [httpx.Response(500), httpx.Response(200, content=payload)]

        def _next(_request: httpx.Request) -> httpx.Response:
            return seq.pop(0)

        stub_httpx.get(THUMB_URL, _next)

        assert await _fetch_thumbnail("128") == payload
        assert len(stub_httpx.requests) == 2
        assert no_sleep == [pytest.approx(0.6)]

    async def test_transport_exceptions_are_retried_too(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """超时/连接错误走的是 except 分支，两个 URL 各重试满 3 次"""
        stub_httpx.get(THUMB_URL, httpx.ConnectTimeout("boom"))
        stub_httpx.get(THUMB_BASE_URL, httpx.ConnectTimeout("boom"))

        assert await _fetch_thumbnail("128") is None
        assert stub_httpx.urls == [THUMB_URL] * 3 + [THUMB_BASE_URL] * 3
        assert no_sleep == [
            pytest.approx(0.6),
            pytest.approx(1.2),
            pytest.approx(0.6),
            pytest.approx(1.2),
        ]

    async def test_200_with_empty_body_is_treated_as_a_failure(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        """`resp.status_code == 200 and resp.content` —— 空 body 不算成功，
        两个 URL 都会按 retry_if 打满 3 次。
        """
        stub_httpx.get(THUMB_URL, httpx.Response(200, content=b""))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(200, content=b""))

        assert await _fetch_thumbnail("128") is None
        assert stub_httpx.urls == [THUMB_URL] * 3 + [THUMB_BASE_URL] * 3
        assert no_sleep == [
            pytest.approx(0.6),
            pytest.approx(1.2),
            pytest.approx(0.6),
            pytest.approx(1.2),
        ]

    async def test_corrupt_medium_payload_falls_back_to_full_size(
        self, stub_httpx: Any, no_sleep: list[float]
    ) -> None:
        payload = png_bytes()
        stub_httpx.get(THUMB_URL, httpx.Response(200, content=b"not-an-image"))
        stub_httpx.get(THUMB_BASE_URL, httpx.Response(200, content=payload))

        assert await _fetch_thumbnail("128") == payload
        assert stub_httpx.urls == [THUMB_URL, THUMB_BASE_URL]
        assert no_sleep == []


# ========================================================================
# create_image_from_gdlevel remote-failure isolation
# ========================================================================
class TestCreateImageFromGdlevelRemoteFailures:
    def test_successful_remote_value_is_kept(self) -> None:
        assert _optional_remote_result(b"image", "thumbnail") == b"image"

    def test_cancellation_is_not_swallowed(self) -> None:
        with pytest.raises(asyncio.CancelledError):
            _optional_remote_result(asyncio.CancelledError(), "thumbnail")

    async def test_one_remote_failure_does_not_abort_rendering(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        level = GDLevel()
        level.level_id = 123
        level.level_name = "Network Safe"
        level.length = 3
        level.is_demon = False
        level.stars = 5
        level.demon_difficulty = 0
        level.is_two_player = False
        level.epic = 0
        level.feature_score = 0
        level.description = ""
        level.official_song = 0
        level.custom_song_id = 0

        def _broken(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("temporary upstream failure")

        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: level)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", _broken)
        monkeypatch.setattr(draw.Gddl, "getleveltags", _broken)

        async def _broken_thumb(*_args: Any, **_kwargs: Any) -> bytes | None:
            raise RuntimeError("temporary thumbnail failure")

        monkeypatch.setattr(draw, "fetch_thumbnail", _broken_thumb)
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        rendered: dict[str, Any] = {}

        def _fake_create_level_image(data: viewmodel.LevelRenderData) -> Image.Image:
            rendered.update({item.name: getattr(data, item.name) for item in fields(data)})
            return Image.new("RGB", (1, 1))

        monkeypatch.setattr(draw, "create_level_image", _fake_create_level_image)

        image = await create_image_from_gdlevel(level.level_id)

        assert image.size == (1, 1)
        assert rendered["thumb_bytes"] is None
        assert rendered["title_text"] == "No info"

    @pytest.mark.parametrize(
        ("difficulty", "icon_name"),
        [
            ("Official", "diffIcon_10.png"),
            ("Easy", "diffIcon_11.png"),
            ("Medium", "diffIcon_12.png"),
            ("Hard", "diffIcon_13.png"),
            ("Insane", "diffIcon_14.png"),
            ("Extreme", "diffIcon_15.png"),
            ("Unexpected", "diffIcon_10.png"),
        ],
    )
    async def test_gddl_fills_missing_gd_fields(
        self,
        difficulty: str,
        icon_name: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        gddl = GDDLLevel(
            {
                "levelId": 123,
                "rating": 20.5,
                "enjoyment": 7.5,
                "deviation": 1.0,
                "ratingCount": 10,
                "enjoymentCount": 11,
                "submissionCount": 12,
                "defaultRating": None,
                "Meta": {
                    "id": 123,
                    "name": "GDDL Level",
                    "description": "GDDL description",
                    "songId": 456,
                    "length": "long",
                    "isTwoPlayer": False,
                    "difficulty": difficulty,
                    "rarity": "mythic",
                    "publisherId": None,
                    "uploadedAt": None,
                    "Song": {"id": 456, "name": "GDDL Song", "author": "GDDL Artist"},
                },
            }
        )
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: gddl)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        rendered: dict[str, Any] = {}

        def _fake_create_level_image(data: viewmodel.LevelRenderData) -> Image.Image:
            rendered.update({item.name: getattr(data, item.name) for item in fields(data)})
            return Image.new("RGB", (1, 1))

        monkeypatch.setattr(draw, "create_level_image", _fake_create_level_image)

        image = await create_image_from_gdlevel(123)

        assert image.size == (1, 1)
        assert rendered["level_line"] == "GDDL Level"
        assert rendered["song_line1"] == "Song: GDDL Song"
        assert rendered["song_line2"] == "Artist: GDDL Artist  ID: 456"
        assert rendered["detail_text"] == "Description: GDDL description"
        assert rendered["diff_icon_path"].name == icon_name
        assert rendered["featured_fx_path"].name == "featured_4.png"

    async def test_nong_overrides_gddl_song_when_gdlevel_is_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gddl = GDDLLevel(
            {
                "levelId": 123,
                "rating": None,
                "enjoyment": None,
                "deviation": None,
                "ratingCount": 0,
                "enjoymentCount": 0,
                "submissionCount": 0,
                "defaultRating": None,
                "Meta": {
                    "id": 123,
                    "name": "Level",
                    "description": None,
                    "songId": 456,
                    "length": "long",
                    "isTwoPlayer": False,
                    "difficulty": "extreme",
                    "rarity": "star",
                    "publisherId": None,
                    "uploadedAt": None,
                    "Song": {"id": 456, "name": "GDDL Song", "author": "GDDL Artist"},
                },
            }
        )
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: gddl)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)
        monkeypatch.setitem(
            draw.nong_index,
            "123",
            {"name": "NONG Song", "artist": "NONG Artist"},
        )

        rendered: dict[str, Any] = {}

        def _fake_create_level_image(data: viewmodel.LevelRenderData) -> Image.Image:
            rendered.update({item.name: getattr(data, item.name) for item in fields(data)})
            return Image.new("RGB", (1, 1))

        monkeypatch.setattr(draw, "create_level_image", _fake_create_level_image)

        await create_image_from_gdlevel(123)

        assert rendered["song_line1"] == "Song: NONG Song"
        assert rendered["song_line2"] == "Artist: NONG Artist  ID: NONG"
        # rarity 0: 没有特效就是 None，不是 Path()（后者是 "."）
        assert rendered["featured_fx_path"] is None


# ==========================================================================
# 侧边栏 detail_text 的段落拼装
#
# 侧边栏只画一个字符串，各段落靠空行分段。unrated 白名单那句手写 note 也走
# 这里，位置必须稳定 —— 它是«为什么这关会被收进来»的唯一出口。
# ==========================================================================
class _Stub:
    """只填了部分字段的替身；没填的一律当 None，省得每种分支各造一遍对象"""

    def __init__(self, **attrs: Any) -> None:
        self.__dict__.update(attrs)

    def __getattr__(self, _name: str) -> None:
        return None


def _fetched(**overrides: Any) -> Any:
    """造一个字段基本为空的 FetchedData，只往里塞本次要用的那几个"""
    data = viewmodel.FetchedData(level_id=123)
    for name, value in overrides.items():
        setattr(data, name, value)
    return data


class TestDetailTextSections:
    def test_note_alone_has_no_leading_blank_line(self) -> None:
        rendered = viewmodel._build_render_data(_fetched(unrated_note="恒rd这张榜单第 7 名"))

        assert rendered.detail_text == "Note: 恒rd这张榜单第 7 名"

    def test_note_comes_right_after_the_description(self) -> None:
        data = _fetched(
            gdlevel=_Stub(description="desc"),
            unrated_note="note",
        )
        rendered = viewmodel._build_render_data(data)

        assert rendered.detail_text == "Description: desc\n\nNote: note"

    def test_without_a_note_the_text_is_unchanged(self) -> None:
        """回归护栏：没有 note 时，输出必须和改动前一字不差"""
        data = _fetched(gdlevel=_Stub(description="desc"))
        rendered = viewmodel._build_render_data(data)

        assert rendered.detail_text == "Description: desc"

    def test_sections_keep_their_order(self) -> None:
        data = _fetched(
            gdlevel=_Stub(description="desc"),
            plat_info=_Stub(tags=["Chokepoint"]),
            nlw_info=_Stub(source="NLW", description="nlw"),
            aredl_info=_Stub(description="aredl", name="a", position=1),
            unrated_note="note",
        )
        rendered = viewmodel._build_render_data(data)

        positions = [
            rendered.detail_text.index("Description: "),
            rendered.detail_text.index("Note: "),
            rendered.detail_text.index("Difficulty Chart Tags: "),
            rendered.detail_text.index("NLW Description: "),
            rendered.detail_text.index("AREDL Description: "),
        ]
        assert positions == sorted(positions)

    async def test_note_reaches_the_card_through_the_real_pipeline(        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_fetch_all_data 真的会把白名单里的 note 塞进 FetchedData"""
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: None)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)
        monkeypatch.setattr(
            draw.UnratedLevels, "get_note", staticmethod(lambda _id: "白名单里的留言")
        )

        rendered: dict[str, Any] = {}

        def _fake_create_level_image(data: viewmodel.LevelRenderData) -> Image.Image:
            rendered.update({item.name: getattr(data, item.name) for item in fields(data)})
            return Image.new("RGB", (1, 1))

        monkeypatch.setattr(draw, "create_level_image", _fake_create_level_image)

        await create_image_from_gdlevel(123)

        assert rendered["detail_text"] == "Note: 白名单里的留言"


# ==========================================================================
# NLW 描述截断
#
# NLW 的评测动辄上千字符，整段塞进固定高度的侧边栏等于把别的段落全挤掉。
# 截到 500 字符（含省略号），且尽量断在词边界上。
# ==========================================================================
class TestNlwDescriptionTruncation:
    def test_short_description_is_untouched(self) -> None:
        assert viewmodel._truncate_nlw_description("short blurb") == "short blurb"

    def test_exactly_at_the_limit_is_untouched(self) -> None:
        text = "a" * theme.NLW_DESCRIPTION_MAX_CHARS

        assert viewmodel._truncate_nlw_description(text) == text

    def test_over_the_limit_is_cut_to_the_limit(self) -> None:
        text = "word " * 400

        cut = viewmodel._truncate_nlw_description(text)

        assert len(cut) <= theme.NLW_DESCRIPTION_MAX_CHARS
        assert cut.endswith("...")
        assert text.startswith(cut[:-3])

    def test_cut_lands_on_a_word_boundary(self) -> None:
        text = "word " * 400

        cut = viewmodel._truncate_nlw_description(text)

        # 省略号前面是一个完整的 word，不是半个词
        assert cut[:-3].endswith("word")
        assert not cut[:-3].endswith("word ")
        assert "  " not in cut

    def test_unbroken_run_still_gets_hard_cut(self) -> None:
        """整段没有空格时没有词边界可用，只能硬切，但长度仍要守住"""
        text = "x" * 2000

        cut = viewmodel._truncate_nlw_description(text)

        assert cut == "x" * (theme.NLW_DESCRIPTION_MAX_CHARS - 3) + "..."

    def test_pipeline_truncates_the_nlw_section_only(self) -> None:
        long_nlw = "word " * 400
        data = _fetched(
            gdlevel=_Stub(description="desc"),
            nlw_info=_Stub(source="NLW", description=long_nlw),
            aredl_info=_Stub(description="aredl", name="a", position=1),
        )
        section = viewmodel._truncate_nlw_description(long_nlw)

        rendered = viewmodel._build_render_data(data)

        assert rendered.detail_text == (
            f"Description: desc\n\nNLW Description: {section}"
            "\n\nAREDL Description: aredl"
        )
        assert long_nlw not in rendered.detail_text


# ==========================================================================
# 档名行
#
# 真档名（Beginner / Medium / Extreme …）后面跟 " Tier"；表里拿档名格当
# 分区标题用的词（Legacy / Pending / Demote / 区间名）原样印，不补后缀。
# ==========================================================================
class TestTierLabelLine:
    @pytest.mark.parametrize(
        "tier", ["Beginner", "Medium", "Extreme", "Very Hard", "Fuck"]
    )
    def test_真档名带上_Tier(self, tier: str) -> None:
        data = _fetched(nlw_info=_Stub(source="NLW", tier=tier))

        rendered = viewmodel._build_render_data(data)

        assert rendered.tier_prefix == "NLW "
        assert rendered.tier_category_line == f"{tier} Tier"
        # 颜色仍然按档名查
        assert rendered.tier_color == theme.TIER_COLOR_MAP[tier]

    @pytest.mark.parametrize(
        "tier",
        [
            "Legacy",
            "Pending",
            "Demote",
            "Low End",
            "Low End Range",
            "Mid Range",
            "Unknown",
            "New Rates",
            "Leaderboard Mods Wall Of Shame",
            "Other",
        ],
    )
    def test_不是档名的分区标题原样印(self, tier: str) -> None:
        data = _fetched(nlw_info=_Stub(source="HDS", tier=tier))

        assert viewmodel._build_render_data(data).tier_category_line == tier

    def test_大小写不影响判断(self) -> None:
        assert viewmodel._tier_label_text("beginner") == "beginner Tier"
        assert viewmodel._tier_label_text("LEGACY") == "LEGACY"

    def test_空档名印空串(self) -> None:
        assert viewmodel._tier_label_text(None) == ""
        assert viewmodel._tier_label_text("") == ""

    def test_AREDL_的裸档名走同一套规则(self) -> None:
        data = _fetched(aredl_info=_Stub(nlw_tier="Beginner", position=3))

        rendered = viewmodel._build_render_data(data)

        assert rendered.tier_prefix == "NLW "
        assert rendered.tier_category_line == "Beginner Tier"

    def test_色表里每一个档名都在_TIER_NAMES_里(self) -> None:
        """色表和档名表是两份手写清单，漏一个就会出现「有颜色但不带 Tier」"""
        non_tiers = {
            "Demote", "Legacy", "Leaderboard Mods Wall Of Shame", "Unknown",
            "New Rates", "Potential Extremes", "Low End", "Low-Mid Range",
            "Mid Range", "Mid-High Range", "High End",
        }
        sentinels = {
            f"{i} - {name}"
            for i, name in enumerate(
                ["BEGINNER", "EASY", "MODERATE", "INTERMEDIATE", "TOUGH",
                 "CHALLENGING", "DIFFICULT", "FORMIDABLE", "CRUEL", "INSANE",
                 "DEADLY", "EXTREME", "TERRIFYING"],
                start=1,
            )
        }

        missing = [
            key
            for key in theme.TIER_COLOR_MAP
            if key not in non_tiers
            and key not in sentinels
            and key.casefold() not in theme.TIER_NAMES
        ]

        assert missing == []


# ==========================================================================
# AREDL 名次行
#
# 2P 关卡在 AREDL 上同时有一条 solo 排位和一条 2P 排位，红线要求两个名次
# 一起出现：`AREDL #83 / #1059 (2P)`。只排了一侧的关卡不能凭空补数字。
# ==========================================================================
def _aredl_level(**overrides: Any) -> AREDLLevel:
    payload: dict[str, Any] = {
        "id": "00000000-0000-0000-0000-000000000000",
        "name": "Level",
        "position": 1,
        "points": 100,
        "status": "MainList",
        "level_id": 123,
        "two_player": False,
        "tags": [],
        "description": None,
        "song": None,
        "edel_enjoyment": None,
        "is_edel_pending": False,
        "gddl_tier": None,
        "nlw_tier": None,
    }
    payload.update(overrides)
    return AREDLLevel(payload)


class TestAredlRankLine:
    def test_2p_level_shows_solo_and_2p_ranks(self) -> None:
        solo = _aredl_level(position=83)
        two_player = _aredl_level(position=1059, two_player=True)
        data = _fetched(aredl_info=solo, aredl_solo_info=solo, aredl_two_player_info=two_player)

        assert viewmodel._build_render_data(data).rank_line == "AREDL #83 / #1059 (2P)"

    def test_2p_entry_found_through_the_better_placement(self) -> None:
        """aredl_dict 里留住的是 2P 名次时（比 solo 靠前），两个名次照样都要出。"""
        solo = _aredl_level(position=11)
        two_player = _aredl_level(position=10, two_player=True)
        data = _fetched(
            aredl_info=two_player, aredl_solo_info=solo, aredl_two_player_info=two_player
        )

        assert viewmodel._build_render_data(data).rank_line == "AREDL #11 / #10 (2P)"

    def test_solo_only_level_keeps_a_single_number(self) -> None:
        solo = _aredl_level(position=83)
        data = _fetched(aredl_info=solo, aredl_solo_info=solo)

        assert viewmodel._build_render_data(data).rank_line == "AREDL #83"

    def test_2p_only_level_is_marked(self) -> None:
        two_player = _aredl_level(position=1624, two_player=True)
        data = _fetched(aredl_info=two_player, aredl_two_player_info=two_player)

        assert viewmodel._build_render_data(data).rank_line == "AREDL #1624 (2P)"

    def test_legacy_stays_unranked(self) -> None:
        solo = _aredl_level(position=1629, status="Legacy")
        two_player = _aredl_level(position=1628, status="Legacy", two_player=True)
        data = _fetched(
            aredl_info=two_player, aredl_solo_info=solo, aredl_two_player_info=two_player
        )

        assert viewmodel._build_render_data(data).rank_line == "AREDL #Legacy"

    def test_legacy_row_yields_to_a_demon_list_rank(self) -> None:
        """Demoted off the extreme chart: IDL/HDL/MDL/EDL is the real placement."""
        legacy = _aredl_level(position=1640, status="Legacy")
        data = _fetched(aredl_info=legacy, aredl_solo_info=legacy, list_rank="IDL #20")

        assert viewmodel._build_render_data(data).rank_line == "IDL #20"

    def test_live_aredl_rank_beats_the_demon_list(self) -> None:
        """AREDL covers extreme demons, so a live placement keeps the line."""
        live = _aredl_level(position=83)
        data = _fetched(aredl_info=live, aredl_solo_info=live, list_rank="IDL #20")

        assert viewmodel._build_render_data(data).rank_line == "AREDL #83"

    def test_missing_pair_index_falls_back_to_the_exposed_entry(self) -> None:
        """AREPL / 旧缓存没有 pair 索引，不能因此把名次整个丢掉。"""
        primary = _aredl_level(position=42)
        data = _fetched(aredl_info=primary)

        assert viewmodel._build_render_data(data).rank_line == "AREDL #42"

    def test_no_aredl_entry_draws_no_rank(self) -> None:
        assert viewmodel._build_render_data(_fetched()).rank_line == ""

    async def test_pipeline_feeds_both_entries_into_the_card(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_fetch_all_data 真的会去查 2P 那条记录，而不只是看 aredl_dict 的取舍。"""
        solo = _aredl_level(position=83)
        two_player = _aredl_level(position=1059, two_player=True)
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: None)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: solo)
        monkeypatch.setattr(draw.Aredl, "getrankpair", lambda _id: (solo, two_player))
        monkeypatch.setattr(draw.Aredl, "getdescription", lambda *_args: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        fetched = await draw._fetch_all_data(123)

        assert fetched.aredl_solo_info is solo
        assert fetched.aredl_two_player_info is two_player
        assert viewmodel._build_render_data(fetched).rank_line == "AREDL #83 / #1059 (2P)"

    async def test_pipeline_skips_the_pair_lookup_without_an_aredl_entry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: None)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)

        def _boom(_id: int) -> Any:
            raise AssertionError("no AREDL entry means no pair lookup")

        monkeypatch.setattr(draw.Aredl, "getrankpair", _boom)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        fetched = await draw._fetch_all_data(123)

        assert fetched.aredl_solo_info is None
        assert fetched.aredl_two_player_info is None

    async def test_pipeline_queries_the_demon_list_for_a_legacy_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Legacy AREDL 没有名次，必须再去查一次 IDL/HDL/MDL/EDL。"""
        legacy = _aredl_level(position=1640, status="Legacy")
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: None)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: legacy)
        monkeypatch.setattr(draw.Aredl, "getrankpair", lambda _id: (legacy, None))
        monkeypatch.setattr(draw.Aredl, "getdescription", lambda *_args: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: "IDL #20")

        fetched = await draw._fetch_all_data(123)

        assert fetched.list_rank == "IDL #20"
        assert viewmodel._build_render_data(fetched).rank_line == "IDL #20"

    async def test_pipeline_skips_the_demon_list_for_a_live_aredl_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Extreme demon：在 AREDL 上还有名次时不必再查四个榜单。"""
        live = _aredl_level(position=83)
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: None)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: live)
        monkeypatch.setattr(draw.Aredl, "getrankpair", lambda _id: (live, None))
        monkeypatch.setattr(draw.Aredl, "getdescription", lambda *_args: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)

        def _boom(_id: int) -> Any:
            raise AssertionError("a live AREDL placement needs no demon-list lookup")

        monkeypatch.setattr(draw.Lists, "search_level", _boom)

        fetched = await draw._fetch_all_data(123)

        assert fetched.list_rank is None
        assert viewmodel._build_render_data(fetched).rank_line == "AREDL #83"


class TestAredlDescriptionOnRender:
    """列表接口删了 description 之后，渲染时按需补一次详情请求。"""

    def _pipeline_stubs(
        self, monkeypatch: pytest.MonkeyPatch, aredl_info: AREDLLevel
    ) -> None:
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: None)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: aredl_info)
        monkeypatch.setattr(draw.Aredl, "getrankpair", lambda _id: (aredl_info, None))
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

    async def test_missing_description_is_fetched_and_rendered(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _aredl_level(position=83, description=None)
        self._pipeline_stubs(monkeypatch, entry)
        seen: list[tuple[int, bool]] = []

        def fake_description(level_id: int, two_player: bool) -> str:
            seen.append((level_id, two_player))
            return "detail description"

        monkeypatch.setattr(draw.Aredl, "getdescription", fake_description)

        fetched = await draw._fetch_all_data(123)

        assert seen == [(123, False)]
        assert fetched.aredl_info.description == "detail description"
        assert "AREDL Description: detail description" in viewmodel._build_render_data(
            fetched
        ).detail_text

    async def test_two_player_entry_asks_for_two_player_description(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _aredl_level(position=1059, two_player=True, description=None)
        self._pipeline_stubs(monkeypatch, entry)
        seen: list[tuple[int, bool]] = []

        def fake_description(level_id: int, two_player: bool) -> str:
            seen.append((level_id, two_player))
            return "2p description"

        monkeypatch.setattr(draw.Aredl, "getdescription", fake_description)

        fetched = await draw._fetch_all_data(123)

        assert seen == [(123, True)]
        assert fetched.aredl_info.description == "2p description"

    async def test_cached_description_skips_the_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _aredl_level(position=83, description="already cached")
        self._pipeline_stubs(monkeypatch, entry)

        def _boom(_level_id: int, _two_player: bool = False) -> Any:
            raise AssertionError("description already present")

        monkeypatch.setattr(draw.Aredl, "getdescription", _boom)

        fetched = await draw._fetch_all_data(123)

        assert "AREDL Description: already cached" in viewmodel._build_render_data(
            fetched
        ).detail_text

    async def test_failed_description_lookup_still_renders(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _aredl_level(position=83, description=None)
        self._pipeline_stubs(monkeypatch, entry)

        def _broken(*_args: Any) -> Any:
            raise RuntimeError("detail endpoint down")

        monkeypatch.setattr(draw.Aredl, "getdescription", _broken)

        fetched = await draw._fetch_all_data(123)

        assert fetched.aredl_info is entry
        assert entry.description is None
        assert "AREDL Description" not in viewmodel._build_render_data(fetched).detail_text

    async def test_confirmed_empty_description_is_negatively_cached(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _aredl_level(position=83, description=None)
        self._pipeline_stubs(monkeypatch, entry)
        calls: list[int] = []

        def empty_description(level_id: int, _two_player: bool) -> str:
            calls.append(level_id)
            return ""

        monkeypatch.setattr(draw.Aredl, "getdescription", empty_description)

        first = await draw._fetch_all_data(123)
        second = await draw._fetch_all_data(123)

        assert calls == [123]
        assert entry.description == ""
        assert "AREDL Description" not in viewmodel._build_render_data(first).detail_text
        assert "AREDL Description" not in viewmodel._build_render_data(second).detail_text

    async def test_late_empty_description_does_not_overwrite_populated_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _aredl_level(position=83, description=None)
        self._pipeline_stubs(monkeypatch, entry)

        def race_description(_level_id: int, _two_player: bool) -> str:
            # Simulate a concurrent render filling description before this returns "".
            entry.description = "concurrent description"
            return ""

        monkeypatch.setattr(draw.Aredl, "getdescription", race_description)

        await draw._fetch_all_data(123)

        assert entry.description == "concurrent description"


# ==========================================================================
# 歌曲行与长度
#
# 歌曲优先级：NONG > 游戏内记录 > GDDL。游戏内记录返回字面量 "Unknown" 表示
# 「这条记录里没有歌曲信息」，那不算有数据，要继续往后找。
# 秒数转时长要和别处一样补零，1:05 不是 1:5。
# ==========================================================================
def _gd_with_song(**attrs: Any) -> GDLevel:
    level = GDLevel()
    level.level_id = 123
    level.level_name = "Level"
    level.is_demon = False
    level.stars = 10
    level.demon_difficulty = 3
    level.epic = 0
    level.feature_score = 0
    level.description = ""
    level.official_song = 0
    level.custom_song_id = 0
    for key, value in attrs.items():
        setattr(level, key, value)
    return level


def _gddl_with_song(name: str = "GDDL Song", author: str = "GDDL Artist", song_id: int = 456,
                    seconds: float | None = None, length: int = 4) -> GDDLLevel:
    return GDDLLevel(
        {
            "levelId": 123,
            "rating": 20.5,
            "enjoyment": 7.5,
            "deviation": 1.0,
            "ratingCount": 10,
            "enjoymentCount": 11,
            "submissionCount": 12,
            "defaultRating": None,
            "Meta": {
                "id": 123,
                "name": "GDDL Level",
                "description": None,
                "songId": song_id,
                "length": length,
                "isTwoPlayer": False,
                "difficulty": "extreme",
                "rarity": "star",
                "publisherId": None,
                "uploadedAt": None,
                "seconds": seconds,
                "Song": {"id": song_id, "name": name, "author": author},
            },
        }
    )


class TestSongLine:
    def test_the_game_record_wins_over_gddl(self) -> None:
        data = _fetched(
            gdlevel=_gd_with_song(
                custom_song_id=900,
                song_info={"name": "Game Song", "artist_name": "Game Artist"},
            ),
            gddl_info=_gddl_with_song(),
        )

        rendered = viewmodel._build_render_data(data)

        assert rendered.song_line1 == "Song: Game Song"
        assert rendered.song_line2 == "Artist: Game Artist  ID: 900"

    def test_an_unknown_game_song_falls_back_to_gddl(self) -> None:
        """游戏内记录里查不到歌名（"Unknown"）时不该把这四个字印上去。"""
        data = _fetched(
            gdlevel=_gd_with_song(custom_song_id=900, song_info=None),
            gddl_info=_gddl_with_song(),
        )

        assert viewmodel._build_render_data(data).song_line1 == "Song: GDDL Song"

    def test_nong_still_wins_over_both(self) -> None:
        data = _fetched(
            gdlevel=_gd_with_song(
                custom_song_id=900,
                song_info={"name": "Game Song", "artist_name": "Game Artist"},
            ),
            gddl_info=_gddl_with_song(),
            nong_song={"name": "NONG Song", "artist": "Someone", "url": "https://x"},
        )

        rendered = viewmodel._build_render_data(data)

        assert rendered.song_line1 == "Song: NONG Song"
        assert rendered.song_line2 == "Artist: Someone  ID: NONG"

    def test_no_song_anywhere_prints_unknown_not_none(self) -> None:
        rendered = viewmodel._build_render_data(_fetched())

        assert rendered.song_line1 == "Song: Unknown"
        assert rendered.song_line2 == "Artist: Unknown  ID: Unknown"


class TestLengthLine:
    def test_seconds_are_zero_padded(self) -> None:
        data = _fetched(gddl_info=_gddl_with_song(seconds=65))

        assert viewmodel._build_render_data(data).id_line.endswith("(1:05)")

    def test_exact_minutes_still_pad(self) -> None:
        data = _fetched(gddl_info=_gddl_with_song(seconds=120))

        assert viewmodel._build_render_data(data).id_line.endswith("(2:00)")


class TestLevelPassthrough:
    """调用方已经拿到官方记录时，出图不该再打一次 boomlings。"""

    async def test_supplied_level_skips_the_second_fetch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        level = _gd_with_song(
            custom_song_id=900,
            song_info={"name": "Game Song", "artist_name": "Game Artist"},
        )

        def _boom(_id: int) -> Any:
            raise AssertionError("调用方给了 gdlevel 就不该再查一次")

        monkeypatch.setattr(draw, "get_level_by_id", _boom)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: None)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        fetched = await draw._fetch_all_data(123, level)

        assert fetched.gdlevel is level
        assert viewmodel._build_render_data(fetched).level_line == "Level"

    async def test_without_a_supplied_level_it_still_fetches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[int] = []
        monkeypatch.setattr(draw, "get_level_by_id", asked.append)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: None)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        await draw._fetch_all_data(123)

        assert asked == [123]

    async def test_negative_id_and_confirmed_non_demon_skip_gddl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        level_calls: list[int] = []
        tag_calls: list[int] = []
        store_calls: list[int] = []

        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(
            draw.Gddl,
            "getlevelbyid",
            lambda lid, *_a: (level_calls.append(lid), None)[1],
        )
        monkeypatch.setattr(
            draw.Gddl, "getleveltags", lambda lid: (tag_calls.append(lid), [])[1]
        )
        monkeypatch.setattr(
            draw, "get_by_id", lambda lid: (store_calls.append(lid), None)[1]
        )
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        official_plat = await draw._fetch_all_data(5004)
        assert official_plat.gddl_info is None
        assert level_calls == []
        assert tag_calls == []
        assert store_calls == []

        non_demon = _gd_with_song(is_demon=False, stars=7)
        non_demon_fetched = await draw._fetch_all_data(99999, non_demon)
        assert non_demon_fetched.gddl_info is None
        assert level_calls == []
        assert tag_calls == []
        assert store_calls == [99999]

    async def test_official_demon_and_partial_record_still_query_gddl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queried: list[int] = []
        monkeypatch.setattr(
            draw.Gddl, "getlevelbyid", lambda lid, *_a: (queried.append(lid), None)[1]
        )
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(
            draw,
            "get_by_id",
            lambda lid: (
                {
                    "id": 10565740,
                    "name": "Bloodbath",
                    "rating": 24.0,
                    "enjoyment": 8.5,
                    "difficulty": "Extreme",
                    "rarity": "Rated",
                    "publisherName": "Riot",
                    "songName": "At the Speed of Light",
                }
                if lid == 10565740
                else None
            ),
        )
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        official_demon = _gd_with_song(level_id=1, is_demon=True, stars=10)
        partial = GDLevel()
        partial.level_id = 45678
        gdb_partial = GDLevel.from_gdbrowser({"id": 10565740, "name": "Bloodbath"})
        await draw._fetch_all_data(1, official_demon)
        await draw._fetch_all_data(45678, partial)
        gdb_fetched = await draw._fetch_all_data(10565740, gdb_partial)

        assert queried == [1, 45678, 10565740]
        assert gdb_fetched.gddl_info is not None
        assert gdb_fetched.gddl_info.Rating == 24.0


class TestNongIndexReload:
    """NONG 歌名索引每天被 updater 重写，bot 不能一直用启动时那份。"""

    def test_reload_picks_up_the_new_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "nong_index.json"
        path.write_text('{"1": {"name": "old"}}', encoding="utf-8")
        monkeypatch.setattr(draw, "NONG_PATH", path)

        draw.reload_nong_index()
        assert draw.nong_index == {"1": {"name": "old"}}

        path.write_text(
            '{"1": {"name": "new", "artist": "art", "url": "https://cdn/1.mp3"}}',
            encoding="utf-8",
        )
        draw.reload_nong_index()
        assert draw.nong_index == {"1": {"name": "new", "artist": "art"}}

    def test_wrong_shape_keeps_the_previous_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """合法 JSON 但不是 object（比如一个数组）也不能替换进来。

        索引是按 id 取值的字典；换成 list 之后每张卡片都会在
        nong_index.get(...) 上抛 AttributeError，而文件本身"解析成功"，
        只看异常是发现不了的。
        """
        path = tmp_path / "nong_index.json"
        path.write_text('[{"name": "wrong shape"}]', encoding="utf-8")
        monkeypatch.setattr(draw, "NONG_PATH", path)
        monkeypatch.setattr(draw, "nong_index", {"9": {"name": "kept"}})

        draw.reload_nong_index()

        assert draw.nong_index == {"9": {"name": "kept"}}

    def test_missing_file_keeps_the_previous_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """文件暂时读不到时不能把已加载的索引清空。"""
        monkeypatch.setattr(draw, "NONG_PATH", tmp_path / "absent.json")
        monkeypatch.setattr(draw, "nong_index", {"9": {"name": "kept"}})

        draw.reload_nong_index()

        assert draw.nong_index == {"9": {"name": "kept"}}


class TestLayoutFallbacks:
    """排版层最容易被「资源文件缺了」打中，而且失败方式是用户什么都收不到。"""

    def test_background_without_left_bg_still_returns_a_canvas(
        self, tmp_path: Path
    ) -> None:
        data = viewmodel.LevelRenderData(left_bg_path=tmp_path / "missing_bg.png")

        img = draw._draw_background(data)

        assert img.size == (theme.CANVAS_W, theme.CANVAS_H)

    def test_cached_background_returns_isolated_copy(self) -> None:
        data = viewmodel.LevelRenderData()
        first = draw._draw_background(data)
        original_pixel = first.getpixel((10, 10))
        first.putpixel((10, 10), (1, 2, 3, 255))

        second = draw._draw_background(data)
        assert second.getpixel((10, 10)) == original_pixel

    def test_card_without_icon_still_draws(self, tmp_path: Path) -> None:
        """图标打开失败时跳过它，不能把整张图带崩。"""
        data = viewmodel.LevelRenderData(
            tier_icon_path=tmp_path / "missing_icon.png",
            skill_icons=[],
            title_text="GDDL",
        )
        canvas = Image.new("RGBA", (theme.CANVAS_W, theme.CANVAS_H), (0, 0, 0, 0))

        img = draw._draw_card(canvas, data)

        assert img.size == canvas.size

    def test_sidebar_with_long_text_stops_at_the_bottom(self) -> None:
        data = viewmodel.LevelRenderData(detail_text="\n".join(f"line {i}" for i in range(200)))
        canvas = Image.new("RGBA", (theme.CANVAS_W, theme.CANVAS_H), (0, 0, 0, 0))

        img = draw._draw_sidebar(canvas, data)

        assert img.size == canvas.size


# ==========================================================================
# featured 特效贴图：没有特效时必须是 None
#
# 字段以前默认 Path()，而 Path() 就是 "."（truthy）。rarity=0 的关卡占绝大多数，
# 每画一次都会走进 Image.open(".")，在 Windows 上抛 PermissionError 再被 except
# 吞掉，只留下一行带 traceback 的 warning —— 出图功能的可观测缺陷。
# ==========================================================================
def _blank_canvas() -> Image.Image:
    return Image.new("RGBA", (theme.CANVAS_W, theme.CANVAS_H), (0, 0, 0, 0))


class _WarnRecorder:
    """收 draw.py warning 文本的 logger 替身。

    贴图失败的出口是 logger.opt(exception=True).warning(...)，所以替身要同时
    吃下 .warning(...) 和 .opt(...).warning(...) 两种调用。
    """

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, msg: Any, *_args: Any, **_kwargs: Any) -> None:
        self.warnings.append(str(msg))

    def opt(self, *_args: Any, **_kwargs: Any) -> "_WarnRecorder":
        return self


class TestFeaturedFx:
    def test_plain_level_has_no_fx_path_at_all(self) -> None:
        data = _fetched(gdlevel=_gd_with_song())

        assert viewmodel._build_render_data(data).featured_fx_path is None

    def test_dataclass_default_is_none_not_a_directory(self) -> None:
        """第二个入口：裸 LevelRenderData() 的默认值也不能是 Path()"""
        assert viewmodel.LevelRenderData().featured_fx_path is None

    def test_plain_card_logs_no_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rec = _WarnRecorder()
        monkeypatch.setattr(draw, "logger", rec)
        data = viewmodel._build_render_data(_fetched(gdlevel=_gd_with_song()))

        draw._draw_main_panel(_blank_canvas(), data)

        assert rec.warnings == []

    def test_plain_card_never_opens_the_current_directory(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """回归护栏：Path() 会以 "." 的身份进 Image.open"""
        opened: list[Any] = []
        real_open = Image.open

        def _recording_open(fp: Any, *args: Any, **kwargs: Any) -> Any:
            opened.append(fp)
            return real_open(fp, *args, **kwargs)

        monkeypatch.setattr(draw.Image, "open", _recording_open)
        data = viewmodel._build_render_data(_fetched(gdlevel=_gd_with_song()))

        draw._draw_main_panel(_blank_canvas(), data)

        assert [str(p) for p in opened if str(p) == "."] == []

    def test_featured_level_still_pastes_its_effect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _WarnRecorder()
        monkeypatch.setattr(draw, "logger", rec)
        data = viewmodel._build_render_data(_fetched(gdlevel=_gd_with_song(feature_score=1)))

        with_fx = draw._draw_main_panel(_blank_canvas(), data)
        without_fx = draw._draw_main_panel(_blank_canvas(), replace(data, featured_fx_path=None))

        assert data.featured_fx_path is not None
        assert data.featured_fx_path.name == "featured_1.png"
        assert rec.warnings == []
        # 特效真的贴上去了，而不只是路径算对了
        assert with_fx.tobytes() != without_fx.tobytes()


# ==========================================================================
# demon 难度的兜底
#
# 字段 43 不是必给项：gdapi 里手搓的官方关记录就没有它。以前拿
# getattr(..., 0) 直接索引 "3001245"，None 上抛 TypeError 再被外层 except 吞成
# 普通星图标 —— 一个 demon 显示成"没难度"。
# ==========================================================================
class TestDemonIconFallback:
    @staticmethod
    def _icon(demon_difficulty: Any) -> str:
        level = _gd_with_song(is_demon=True, demon_difficulty=demon_difficulty)
        return viewmodel._build_render_data(_fetched(gdlevel=level)).diff_icon_path.name

    @pytest.mark.parametrize("value", [None, 9, -1, 7, "3"])
    def test_values_that_cannot_index_the_map_fall_back(self, value: Any) -> None:
        """缺字段 / 越界 / 不是整数：退回普通 demon 脸，不抛异常、不是星图标"""
        assert self._icon(value) == "diffIcon_10.png"

    @pytest.mark.parametrize(
        ("demon_difficulty", "icon"),
        [
            (0, "diffIcon_13.png"),
            (3, "diffIcon_11.png"),
            (4, "diffIcon_12.png"),
            (5, "diffIcon_14.png"),
            (6, "diffIcon_15.png"),
        ],
    )
    def test_real_field_43_values_still_pick_their_face(
        self, demon_difficulty: int, icon: str
    ) -> None:
        assert self._icon(demon_difficulty) == icon


# ==========================================================================
# 卡片图标循环：一个图标缺失不能连坐后面的
# ==========================================================================
class TestCardIconLoop:
    @staticmethod
    def _card(data: viewmodel.LevelRenderData) -> bytes:
        return draw._draw_card(_blank_canvas(), data).tobytes()

    def test_a_missing_first_icon_does_not_hide_the_second(self) -> None:
        missing = RES_DIR / "absent_icon_for_test.png"
        moon = RES_DIR / "moon.png"
        assert not missing.exists()

        only_missing = viewmodel.LevelRenderData(tier_icon_path=missing, title_text="GDDL")
        with_second = viewmodel.LevelRenderData(
            tier_icon_path=missing, skill_icons=[moon], title_text="GDDL"
        )

        assert self._card(with_second) != self._card(only_missing)

    def test_a_missing_icon_in_the_middle_does_not_hide_the_last(self) -> None:
        tier = RES_DIR / "tiers/tier_0.png"
        missing = RES_DIR / "absent_icon_for_test.png"
        moon = RES_DIR / "moon.png"
        assert not missing.exists()

        without_last = viewmodel.LevelRenderData(
            tier_icon_path=tier, skill_icons=[missing], title_text="GDDL"
        )
        with_last = viewmodel.LevelRenderData(
            tier_icon_path=tier, skill_icons=[missing, moon], title_text="GDDL"
        )

        assert self._card(with_last) != self._card(without_last)


# ==========================================================================
# 官方关的 id 行
#
# 非 GDDL 官方关（5004 = The Secret Hollow）在卡片上印 "官方关"。
# ==========================================================================
class TestOfficialIdLine:
    def test_official_plat_id_prints_the_official_label(self) -> None:
        id_line = viewmodel._build_render_data(_fetched(level_id=5004)).id_line

        assert id_line.startswith("官方关")
        assert "5004" not in id_line

    def test_positive_id_is_printed_as_before(self) -> None:
        id_line = viewmodel._build_render_data(_fetched(level_id=26681070)).id_line

        assert id_line == "Level ID: 26681070"

    def test_length_still_rides_along_for_official_levels(self) -> None:
        data = _fetched(level_id=5004, gdlevel=_gd_with_song(length=2))

        id_line = viewmodel._build_render_data(data).id_line

        assert id_line.startswith("官方关")
        assert id_line.endswith("(Medium)")

    def test_the_real_official_record_renders_the_label(self) -> None:
        """gdapi 里 5004 那条手搓记录是这条约定的真实样本"""
        data = _fetched(level_id=5004, gdlevel=draw.get_level_by_id(5004))
        assert data.gdlevel is not None

        id_line = viewmodel._build_render_data(data).id_line

        assert id_line.startswith("官方关")


# ==========================================================================
# enjoyment 0 分
# ==========================================================================
class TestEnjoymentZero:
    """0 分是真实评分，不是"没有数据"。

    以前 line1/line2 用的是真假值判断，0 会走 N/A 分支，卡片分不清
    "有人评了 0 分"和"没人评"。
    """

    @staticmethod
    def _gddl(**overrides: Any) -> Any:
        payload = {
            "levelId": 123,
            "rating": 20.5,
            "enjoyment": 0,
            "deviation": 1.0,
            "ratingCount": 10,
            "enjoymentCount": 3,
            "submissionCount": 12,
            "defaultRating": None,
            "Meta": {
                "id": 123,
                "name": "Zero Level",
                "description": "",
                "songId": 456,
                "length": "long",
                "isTwoPlayer": False,
                "difficulty": "extreme",
                "rarity": "mythic",
                "publisherId": None,
                "uploadedAt": None,
                "Song": {"id": 456, "name": "Song", "author": "Artist"},
            },
        }
        payload.update(overrides)
        return GDDLLevel(payload)

    @staticmethod
    async def _render(monkeypatch: pytest.MonkeyPatch, gddl: Any) -> dict[str, Any]:
        monkeypatch.setattr(draw, "get_level_by_id", lambda _id: None)
        monkeypatch.setattr(draw.Gddl, "getlevelbyid", lambda *_args: gddl)
        monkeypatch.setattr(draw.Gddl, "getleveltags", lambda _id: [])
        monkeypatch.setattr(draw, "fetch_thumbnail", lambda *_args: _none())
        monkeypatch.setattr(draw.Aredl, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Nlw, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Platapi, "getlevelbyid", lambda _id: None)
        monkeypatch.setattr(draw.Lists, "search_level", lambda _id: None)

        rendered: dict[str, Any] = {}

        def _fake_create_level_image(data: viewmodel.LevelRenderData) -> Image.Image:
            rendered.update({item.name: getattr(data, item.name) for item in fields(data)})
            return Image.new("RGB", (1, 1))

        monkeypatch.setattr(draw, "create_level_image", _fake_create_level_image)
        await create_image_from_gdlevel(123)
        return rendered

    async def test_zero_enjoyment_is_printed_not_na(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rendered = await self._render(monkeypatch, self._gddl())

        assert rendered["line2"] == "Enj: 0(3)"

    async def test_missing_enjoyment_is_still_na(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rendered = await self._render(
            monkeypatch, self._gddl(enjoyment=None, enjoymentCount=0)
        )

        assert rendered["line2"] == "Enj: N/A"

    async def test_zero_two_player_enjoyment_keeps_its_suffix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gddl = self._gddl()
        gddl.TwoPlayerEnjoyment = gddl.TwoPlayerRating = 0
        gddl.Meta.IsTwoPlayer = True

        rendered = await self._render(monkeypatch, gddl)

        assert "0/0(2p)" in rendered["line2"]


class TestCardLayoutAndCaching:
    """Verify card width constraints, local compositing, and asset caches."""

    def test_card_stays_clear_of_thumbnail_even_with_long_text_and_four_icons(
        self, tmp_path: Path
    ) -> None:
        wide_icon = tmp_path / "wide_icon.png"
        Image.new("RGBA", (120, 40), (255, 0, 0, 255)).save(wide_icon)

        data = viewmodel.LevelRenderData(
            title_text="P.Diff",
            line1="13 - TERRIFYING EXTRA LONG TIER",
            line2="Tier: 25.12/28.34(2p) Enjoyment: 9.99",
            tier_icon_path=wide_icon,
            skill_icons=[wide_icon, wide_icon, wide_icon],
        )
        canvas = _blank_canvas()
        result = draw._draw_card(canvas, data)

        # Pixels in the thumbnail region (left of thumb right edge + spacing)
        # must remain untouched (fully transparent) after drawing the card.
        panel = theme._panel_rect()
        thumb_right = panel[0] + theme.PANEL_PAD + theme.THUMB_W
        thumb_region = result.crop((0, 0, thumb_right, theme.CANVAS_H))
        assert thumb_region.getbbox() is None

        # And pixels inside the card region must actually be drawn.
        card_region = result.crop((thumb_right, 0, panel[2], panel[3]))
        assert card_region.getbbox() is not None

    def test_fit_card_line_font_shrinks_only_when_text_exceeds_width(self) -> None:
        canvas = _blank_canvas()
        d = ImageDraw.Draw(canvas)
        font_path = RES_DIR / "PUSAB.TTF"

        short_font = draw._fit_card_line_font(d, font_path, ("Tier: 20", "Enj: 8"), 300)
        long_font = draw._fit_card_line_font(
            d,
            font_path,
            ("Tier: 25.12/28.34(2p) VERY LONG", "Enj: 10.00/9.50(2p)"),
            260,
        )
        assert short_font.size == theme.CARD_LINE_FONT_SIZE
        assert theme.CARD_LINE_MIN_FONT_SIZE <= long_font.size < theme.CARD_LINE_FONT_SIZE

    def test_icon_and_featured_fx_caches_avoid_reopening_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        icon_path = tmp_path / "cached_icon.png"
        fx_path = tmp_path / "cached_fx.png"
        Image.new("RGBA", (40, 40), (0, 200, 0, 255)).save(icon_path)
        Image.new("RGBA", (100, 100), (255, 215, 0, 180)).save(fx_path)

        theme._load_icon_at_height.cache_clear()
        theme._load_scaled_rgba.cache_clear()
        theme._load_static_rgba.cache_clear()

        opened: list[Path] = []
        real_open = Image.open

        def _counting_open(fp: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(fp, Path):
                opened.append(fp)
            return real_open(fp, *args, **kwargs)

        monkeypatch.setattr(draw.Image, "open", _counting_open)

        card_data = viewmodel.LevelRenderData(
            tier_icon_path=icon_path,
            skill_icons=[icon_path],
            featured_fx_path=fx_path,
            diff_icon_path=icon_path,
        )
        draw._draw_card(_blank_canvas(), card_data)
        draw._draw_card(_blank_canvas(), card_data)
        draw._draw_main_panel(_blank_canvas(), card_data)
        draw._draw_main_panel(_blank_canvas(), card_data)

        # Each asset is opened at most once per cache helper across repeated renders.
        assert opened.count(fx_path) == 1
        assert opened.count(icon_path) <= 2

    def test_masks_and_thumbnail_shadow_are_cached(self) -> None:
        size = (theme.CANVAS_W, theme.CANVAS_H)
        m1 = theme._rounded_mask(size, theme._panel_rect(), theme.PANEL_RADIUS)
        m2 = theme._rounded_mask(size, theme._panel_rect(), theme.PANEL_RADIUS)
        assert m1 is m2

        s1, pad1 = theme._thumbnail_shadow_tile()
        s2, pad2 = theme._thumbnail_shadow_tile()
        assert s1 is s2
        assert pad1 == pad2

    def test_derived_badge_shifts_down_when_title_and_badge_exceed_inner_width(
        self,
    ) -> None:
        short_data = viewmodel.LevelRenderData(
            level_line="Short",
            derived_suffix="(Deathless)",
            derived_difficulty="13 - TERRIFYING",
        )
        # Choose a title wide enough that title_w + card_w > panel_inner_w (852)
        # while the title itself stays clear of the far-right probe box.
        long_data = viewmodel.LevelRenderData(
            level_line="Platformer Level Name",
            derived_suffix="(Deathless)",
            derived_difficulty="13 - TERRIFYING",
        )
        short_img = draw._draw_main_panel(_blank_canvas(), short_data)
        long_img = draw._draw_main_panel(_blank_canvas(), long_data)

        # Inspect the right edge where the derived badge sits: for the long title
        # the badge shifts down by title_h, so the top strip above the title stays
        # clear at the far right edge.
        panel = theme._panel_rect()
        top_y = panel[1] + theme.PANEL_PAD - 16
        probe_box = (panel[2] - theme.PANEL_PAD - 20, top_y, panel[2] - theme.PANEL_PAD, top_y + 10)
        assert short_img.crop(probe_box).getbbox() is not None
        assert long_img.crop(probe_box).getbbox() is None
