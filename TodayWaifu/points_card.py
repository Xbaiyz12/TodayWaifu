"""积分类命令的卡片渲染：把已经算好的数据排版成 PNG 字节。

文字消息在群里会被刷走，数字与名次挤在一行文字里也很难扫读，因此「我的积分」与
「积分排行」改为渲染成卡片图。本模块只做排版：不查库、不读配置、不发消息，名次与
文案由调用方算好传入，渲染层不做任何业务判断。

两张卡片各有一套配色：

- **积分排行**（`render_rank_card`）按参考模板做「透明感」：默认自带暮色渐变 + 柔光散景
  背景，调用方传入 `background`（一张老婆立绘字节）时改用它铺满整张卡——等比放大居中
  裁切、压一层暮色与上下暗角，保留画面细节，只让玻璃面板覆盖的区域被高斯模糊。上面浮
  三块半透明磨砂玻璃面板（个人成绩卡、排行说明、榜单）。先模糊面板底下的背景再叠半透
  明白与白色描边，才有毛玻璃质感；白色标题居中带阴影，大字排版（头像 58、积分 40px），
  积分数字用粉→紫渐变字（对应 CSS `background-clip: text`），前三名的名次也用同一套
  渐变，自己所在行额外叠一层白色玻璃高亮。背景图解码失败或未传入时回退到默认渐变。
- **我的积分**（`render_balance_card`）仍是浅色纸面：白色卡片浮在极淡的冷蓝灰底上，
  正文用深灰蓝而不是纯黑，雾蓝/灰粉/灰绿三色点缀只出现在胶囊、圆点与关键数字上。

画布按 760 逻辑宽设计（输出同为 760px 宽），所有元素先按 2 倍尺寸绘制再降采样，
否则细线、圆角与渐变字在缩略图里会糊成一团。

绘制必须注意 alpha：PIL 在 RGBA 图上 `draw` 带 alpha 的填充**不做混合**，而是把 alpha
直接写进像素。半透明元素（排行卡的高亮条、分隔线、阴影、玻璃面板）都必须画在单独的
装饰层上再 `alpha_composite` 合成，或直接用不透明色；否则会把成品像素「打穿」成半透明。

字体优先取 GsCore 自带的 MiSans 可变字体；取不到时按平台回落系统字体，再取不到
就退回 PIL 内置位图字体——那种情况下中文会显示成方块，但至少不会让命令报错。
"""

from __future__ import annotations

import io
import math
from typing import Sequence
from pathlib import Path
from dataclasses import dataclass

from PIL import Image, ImageOps, ImageDraw, ImageFont, ImageFilter

try:  # 与图库下载侧共用同一像素上限；预览脚本等独立加载场景没有包上下文，回退同值
    from .image_shrink import MAX_DECODE_PIXELS as _MAX_DECODE_PIXELS
except ImportError:
    _MAX_DECODE_PIXELS = 40_000_000

# 逻辑坐标按 760 宽设计，绘制时统一放大 _SCALE 倍再降采样。
_SCALE = 2
_WIDTH = 760
_PAD = 40
_RADIUS = 26
_CONTENT_TOP = 224

# 浅色纸面：带冷调的浅灰蓝底 + 纯白面板 + 深灰蓝正文 + 雾蓝/灰粉/灰绿三色点缀。
# 底色不能贴到纯白：太白的画布会让白面板失去边界、点缀色也显得发飘。
_BG_TOP = (246, 249, 254)
_BG_BOTTOM = (227, 234, 245)
_PANEL_TOP = (255, 255, 255)
_PANEL_BOTTOM = (246, 249, 254)
_PANEL_EDGE = (208, 218, 231)
_TEXT = (34, 42, 56)
_TEXT_DIM = (92, 104, 122)
_TEXT_FAINT = (138, 149, 165)
_BLUE = (72, 108, 164)
_PINK = (176, 104, 120)
_GREEN = (82, 134, 100)
_HAIRLINE = (223, 229, 238, 255)
_CARD_FILL = (244, 248, 253, 255)
_CARD_EDGE = (221, 229, 240, 255)
_TRACK = (138, 149, 165, 44)
_WHITE = (255, 255, 255)
_ACCENTS = (_BLUE, _PINK, _GREEN)
# 排行卡唯一的高饱和强调色：粉→紫渐变（对应参考模板的渐变数值），积分数字、
# 前三名名次与个人卡圆点共用同一套色标。
_GRADIENT = ((236, 56, 124), (104, 88, 240))

# 胶囊的左右内边距与圆点尺寸：`_pill` 画底与计算文字左边界共用同一组值。
_PILL_PAD_L = 29
_PILL_PAD_R = 18
_PILL_DOT = 2.8
_PILL_DOT_LEFT = 15

# 系统字体候选：优先挑带完整中文的，避免渲染成一排方块。
_SYSTEM_FONTS = (
    'C:/Windows/Fonts/msyh.ttc',
    'C:/Windows/Fonts/msyhl.ttc',
    'C:/Windows/Fonts/simhei.ttf',
    'C:/Windows/Fonts/simsun.ttc',
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    '/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc',
    '/System/Library/Fonts/PingFang.ttc',
    '/System/Library/Fonts/Supplemental/Songti.ttc',
)

_FONT_CACHE: dict[tuple[int, float], ImageFont.FreeTypeFont] = {}


@dataclass(frozen=True)
class RankEntry:
    """榜单的一行；`is_me` 决定是否高亮，不由渲染层去比对用户 ID。

    `avatar` 是头像的原始字节，取不到时传 None——渲染层不联网，无头像时画首字占位圆，
    这样断网或 openid 账号也不会让整张图出现空洞。
    """

    rank: int
    name: str
    points: int
    is_me: bool = False
    avatar: bytes | None = None


def _px(value: float) -> int:
    """逻辑坐标 → 设备像素。"""
    return int(round(value * _SCALE))


def _mix(base: tuple[int, int, int], tint: tuple[int, int, int], ratio: float) -> tuple[int, int, int]:
    """按比例把 base 往 tint 混：白底上用它把点缀色压深或调淡。"""
    return tuple(round(base[i] + (tint[i] - base[i]) * ratio) for i in range(3))  # type: ignore[return-value]


def _ink(color: tuple[int, int, int]) -> tuple[int, int, int]:
    """点缀色 → 可读文字色：往正文色压一点，白底上不至于发飘。"""
    return _mix(color, _TEXT, 0.18)


def _font_path() -> str | None:
    candidates: list[Path] = []
    try:
        from gsuid_core.utils.fonts.fonts import FONT_ORIGIN_PATH

        candidates.append(Path(FONT_ORIGIN_PATH))
    except Exception:  # noqa: BLE001 - 字体不是关键路径，取不到就走系统字体
        pass
    candidates.extend(Path(item) for item in _SYSTEM_FONTS)
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _font(size: int, weight: float = 630) -> ImageFont.FreeTypeFont:
    """按像素尺寸与字重取字体；MiSans 是可变字体，字重靠 variation 轴设置。"""
    key = (size, weight)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    path = _font_path()
    if path is None:
        font: ImageFont.FreeTypeFont = ImageFont.load_default()
    else:
        font = ImageFont.truetype(path, size)
        set_axes = getattr(font, 'set_variation_by_axes', None)
        if callable(set_axes):
            try:
                set_axes([min(700.0, max(150.0, float(weight)))])
            except (OSError, ValueError, TypeError):
                pass
    _FONT_CACHE[key] = font
    return font


def _text(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    size: float,
    fill: tuple[int, int, int] | tuple[int, int, int, int],
    weight: float = 630,
    anchor: str = 'lt',
) -> None:
    draw.text((_px(x), _px(y)), text, font=_font(_px(size), weight), fill=fill, anchor=anchor)


def _text_width(draw: ImageDraw.ImageDraw, text: str, size: float, weight: float = 630) -> float:
    return draw.textlength(text, font=_font(_px(size), weight)) / _SCALE


def _text_width_plain(text: str, size: float) -> float:
    font = _font(_px(size), 500)
    return font.getlength(text) / _SCALE


def _fit_text(draw: ImageDraw.ImageDraw, text: str, size: float, max_width: float, weight: float = 630) -> str:
    """按像素宽度截断并补省略号：不同字形宽度差异很大，只按字数截会溢出。"""
    if _text_width(draw, text, size, weight) <= max_width:
        return text
    trimmed = text
    while trimmed and _text_width(draw, f'{trimmed}…', size, weight) > max_width:
        trimmed = trimmed[:-1]
    return f'{trimmed}…' if trimmed else ''


def _spaced_text(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    size: float,
    fill: tuple[int, int, int] | tuple[int, int, int, int],
    weight: float = 500,
    spacing: float = 2.0,
) -> float:
    """逐字绘制并拉开字距，用于小号英文副标；返回总宽。"""
    total = sum(_text_width(draw, char, size, weight) + spacing for char in text) - spacing
    cursor = x
    for char in text:
        _text(draw, cursor, y, char, size, fill, weight)
        cursor += _text_width(draw, char, size, weight) + spacing
    return total


def _vertical_gradient(width: int, height: int, top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
    width, height = max(1, width), max(1, height)
    column = Image.new('RGB', (1, height))
    column.putdata(
        [
            tuple(round(top[i] + (bottom[i] - top[i]) * (y / max(1, height - 1))) for i in range(3))
            for y in range(height)
        ]
    )
    return column.resize((width, height), Image.BILINEAR)


def _h_gradient(width: int, height: int, colors: Sequence[tuple[int, int, int]]) -> Image.Image:
    """水平多色标渐变：粉紫渐变文字与个人卡小圆点共用的底图。"""
    width, height = max(1, width), max(1, height)
    stops = list(colors)
    last = len(stops) - 1
    row = Image.new('RGB', (width, 1))
    pixels = []
    for x in range(width):
        position = x / max(1, width - 1) * last
        index = min(int(position), max(0, last - 1))
        ratio = position - index
        start, end = stops[index], stops[min(last, index + 1)]
        pixels.append(tuple(round(start[c] + (end[c] - start[c]) * ratio) for c in range(3)))
    row.putdata(pixels)
    return row.resize((width, height), Image.BILINEAR).convert('RGBA')


def _gradient_text(
    target: Image.Image,
    x: float,
    y: float,
    text: str,
    size: float,
    colors: Sequence[tuple[int, int, int]],
    weight: float = 700,
    anchor: str = 'lm',
) -> float:
    """渐变文字：把字形当蒙版、多色渐变当填充（对应 CSS `background-clip: text`）。

    `draw.text` 只能上单色；这里按字形的实际包围盒裁一条水平渐变再合成回去，
    渐变横跨整个文字宽度，返回逻辑宽度供调用方排版。
    """
    font = _font(_px(size), weight)
    px, py = _px(x), _px(y)
    bbox = font.getbbox(text, anchor=anchor)
    width, height = max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1])
    mask = Image.new('L', (width, height), 0)
    ImageDraw.Draw(mask).text((-bbox[0], -bbox[1]), text, font=font, fill=255, anchor=anchor)
    piece = _h_gradient(width, height, colors)
    piece.putalpha(mask)
    target.alpha_composite(piece, (px + bbox[0], py + bbox[1]))
    return width / _SCALE


def _gradient_ellipse(
    target: Image.Image,
    cx: float,
    cy: float,
    radius: float,
    colors: Sequence[tuple[int, int, int]],
    alpha: int = 255,
) -> None:
    """实心渐变圆：个人成绩卡每行前面那枚小圆点。"""
    side = max(1, _px(radius * 2))
    piece = _h_gradient(side, side, colors)
    mask = Image.new('L', (side, side), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, side - 1, side - 1), fill=alpha)
    piece.putalpha(mask)
    target.alpha_composite(piece, (_px(cx - radius), _px(cy - radius)))


def _shadow(size: tuple[int, int], box: tuple[float, float, float, float], radius: float) -> Image.Image:
    """面板下方的柔灰投影：白底上靠它把卡片从纸面托起来，否则浮不起来。"""
    x0, y0, x1, y1 = (_px(value) for value in box)
    layer = Image.new('RGBA', size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).rounded_rectangle(
        (x0, y0 + _px(7), x1, y1 + _px(7)),
        radius=_px(radius),
        fill=(46, 70, 104, 30),
    )
    return layer.filter(ImageFilter.GaussianBlur(_px(9)))


def _panel(size: tuple[int, int], box: tuple[float, float, float, float], radius: float) -> Image.Image:
    """圆角面板：纯白到极淡冷白的微渐变，配细灰描边，避免大片死白。"""
    x0, y0, x1, y1 = (_px(value) for value in box)
    width, height = max(1, x1 - x0), max(1, y1 - y0)
    gradient = _vertical_gradient(width, height, _PANEL_TOP, _PANEL_BOTTOM)
    mask = Image.new('L', (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=_px(radius), fill=255)
    layer = Image.new('RGBA', size, (0, 0, 0, 0))
    layer.paste(gradient, (x0, y0), mask)
    ImageDraw.Draw(layer).rounded_rectangle(
        (x0, y0, x1, y1),
        radius=_px(radius),
        outline=(*_PANEL_EDGE, 255),
        width=max(1, _px(0.8)),
    )
    return layer


def _glow(
    size: tuple[int, int],
    center: tuple[float, float],
    radius: float,
    color: tuple[int, int, int],
    alpha: int,
) -> Image.Image:
    """柔和光斑：多圈递减透明度再模糊，比单色椭圆更接近真实的光。"""
    layer = Image.new('RGBA', size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    steps = 22
    cx, cy = _px(center[0]), _px(center[1])
    limit = _px(radius)
    for index in range(steps, 1, -1):
        ring = int(limit * index / steps)
        opacity = int(alpha * (1 - index / steps) ** 1.5)
        if opacity <= 0 or ring <= 0:
            continue
        draw.ellipse((cx - ring, cy - ring, cx + ring, cy + ring), fill=(*color, opacity))
    return layer.filter(ImageFilter.GaussianBlur(max(1, _px(radius) * 0.14)))


def _corner_rings(size: tuple[int, int]) -> Image.Image:
    """右上角的同心弧：只压低透明度的细线，给标题区一点纵深，不抢内容。"""
    layer = Image.new('RGBA', size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx, cy = _px(_WIDTH - 18), _px(52)
    for radius, color, alpha, width in ((96, _BLUE, 94, 1.8), (144, _PINK, 72, 1.5), (194, _GREEN, 58, 1.3)):
        r = _px(radius)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(*color, alpha), width=max(1, _px(width)))
    return layer


def _edge_strip(size: tuple[int, int]) -> Image.Image:
    """顶部三色细条：白底上最直接的点缀，一眼就能认出是同一套卡片。"""
    width, _height = size
    layer = Image.new('RGBA', size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cursor = 0.0
    for ratio, color in zip((0.42, 0.31, 0.27), _ACCENTS):
        end = cursor + width * ratio
        draw.rectangle((int(cursor), 0, int(end), _px(7)), fill=(*color, 205))
        cursor = end
    return layer


def _background(width: int, height: int) -> Image.Image:
    base = _vertical_gradient(width, height, _BG_TOP, _BG_BOTTOM).convert('RGBA')
    base = Image.alpha_composite(base, _glow((width, height), (width * 0.04, height * 0.02), 340, _BLUE, 88))
    base = Image.alpha_composite(base, _glow((width, height), (width * 1.0, height * 0.9), 370, _PINK, 70))
    base = Image.alpha_composite(base, _glow((width, height), (width * 0.88, height * 0.03), 260, _GREEN, 54))
    base = Image.alpha_composite(base, _glow((width, height), (width * 0.08, height * 0.98), 300, _GREEN, 46))
    base = Image.alpha_composite(base, _corner_rings((width, height)))
    return Image.alpha_composite(base, _edge_strip((width, height)))


def _footer_dots(draw: ImageDraw.ImageDraw, left: float, center_y: float) -> None:
    """页脚前的三色小圆点，和顶部色条呼应。"""
    for index, color in enumerate(_ACCENTS):
        cx = left + 5 + index * 12
        draw.ellipse(
            (_px(cx - 3), _px(center_y - 3), _px(cx + 3), _px(center_y + 3)),
            fill=(*color, 230),
        )


def _pill(
    deco: ImageDraw.ImageDraw,
    right: float,
    top: float,
    text: str,
    size: float,
    color: tuple[int, int, int],
    height: float = 34,
) -> float:
    """右对齐的描边胶囊：淡色底 + 同色系文字，左侧一枚实心圆点。

    画在装饰层上，文字由调用方另行绘制：胶囊底色是半透明的，必须先把底色整层合成
    到画面上，再让文字落在不透明像素之上，否则文字边缘会被打穿。
    """
    width = _text_width(deco, text, size, 500) + _PILL_PAD_L + _PILL_PAD_R
    left = right - width
    deco.rounded_rectangle(
        (_px(left), _px(top), _px(left + width), _px(top + height)),
        radius=_px(height / 2),
        fill=(*color, 30),
        outline=(*color, 145),
        width=max(1, _px(0.9)),
    )
    dot_y = top + height / 2
    deco.ellipse(
        (
            _px(left + _PILL_DOT_LEFT),
            _px(dot_y - _PILL_DOT),
            _px(left + _PILL_DOT_LEFT + _PILL_DOT * 2),
            _px(dot_y + _PILL_DOT),
        ),
        fill=(*color, 255),
    )
    return left + _PILL_PAD_L


def _brand_mark(deco: ImageDraw.ImageDraw) -> None:
    """左上角品牌标：圆角底 + 四角星，画在装饰层。"""
    left, top, side = _PAD, _PAD, 48
    deco.rounded_rectangle(
        (_px(left), _px(top), _px(left + side), _px(top + side)),
        radius=_px(14),
        fill=(*_BLUE, 34),
        outline=(*_BLUE, 140),
        width=max(1, _px(1.1)),
    )
    cx, cy = left + side / 2, top + side / 2
    outer, inner = 13.6, 4.8
    points = []
    for index in range(8):
        angle = math.pi / 4 * index - math.pi / 2
        radius = outer if index % 2 == 0 else inner
        points.append((_px(cx + radius * math.cos(angle)), _px(cy + radius * math.sin(angle))))
    deco.polygon(points, fill=(*_ink(_BLUE), 255))


def _header(
    draw: ImageDraw.ImageDraw,
    *,
    title: str,
    subtitle: str,
    badge: str,
    badge_color: tuple[int, int, int],
    badge_x: float,
) -> None:
    """标题区：品牌英文副标 + 大标题 + 说明；徽章文字位置由 `_pill` 返回值给出。"""
    brand_x = _PAD + 62
    _spaced_text(draw, brand_x, _PAD + 4, 'TODAY WAIFU', 11.5, _TEXT_FAINT, 500, spacing=2.4)
    _spaced_text(draw, brand_x, _PAD + 24, 'POINTS CARD', 8.8, _TEXT_FAINT, 500, spacing=1.8)
    _text(draw, badge_x, _PAD + 17, badge, 14.5, _ink(badge_color), 630, anchor='lm')
    _text(draw, _PAD, 108, title, 46, _TEXT, 700)
    _text(draw, _PAD, 170, subtitle, 15, _TEXT_DIM, 500)


def _avatar(
    target: Image.Image,
    left: float,
    top: float,
    diameter: float,
    data: bytes | None,
    fallback: tuple[int, int, int],
    label: str,
) -> None:
    """把头像裁成圆形贴到装饰层上；字节缺失或解码失败时退回首字占位圆。

    非方形头像先居中裁成正方形再缩放，直接拉伸会把脸压扁。返回的圆片四周是透明的，
    必须贴在装饰层（随后整层合成），贴到主图上会把圆角区域的底色打穿。
    """
    side = _px(diameter)
    circle = Image.new('RGB', (side, side), fallback)
    if data:
        try:
            with Image.open(io.BytesIO(data)) as raw:
                source = raw.convert('RGB')
            edge = min(source.size)
            circle = source.crop(
                (
                    (source.width - edge) // 2,
                    (source.height - edge) // 2,
                    (source.width + edge) // 2,
                    (source.height + edge) // 2,
                )
            ).resize((side, side), Image.LANCZOS)
        except (OSError, ValueError):
            data = None
    mask = Image.new('L', (side, side), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, side - 1, side - 1), fill=255)
    piece = Image.new('RGBA', (side, side), (0, 0, 0, 0))
    piece.paste(circle, (0, 0), mask)
    if not data:
        text = str(label or '').strip()[:1] or '?'
        ImageDraw.Draw(piece).text(
            (side / 2, side / 2),
            text,
            font=_font(int(side * 0.46), 630),
            fill=(*_ink(fallback), 255),
            anchor='mm',
        )
    target.paste(piece, (_px(left), _px(top)), piece)


def _wrap_text(text: str, size: float, max_width: float) -> list[str]:
    """按像素宽度逐字折行。

    中文没有空格可切，只能一字一字量；按字数折行会在「M」「W」这类宽字形上溢出，
    按像素量才和实际排版一致。
    """
    lines: list[str] = []
    current = ''
    for char in str(text or ''):
        if current and _text_width_plain(current + char, size) > max_width:
            lines.append(current)
            current = char
        else:
            current += char
    if current:
        lines.append(current)
    return lines


def _save(image: Image.Image) -> bytes:
    """降采样到最终尺寸并编码为 PNG；optimize 压住体积，避免顶到官机上传上限。"""
    target = (image.width // _SCALE, image.height // _SCALE)
    buffer = io.BytesIO()
    image.resize(target, Image.LANCZOS).save(buffer, format='PNG', optimize=True)
    return buffer.getvalue()


def render_balance_card(
    *,
    balance: int,
    daily_reward: int,
    spend_rows: Sequence[tuple[str, str]],
    footer: str,
    note: str = '',
) -> bytes:
    """「我的积分」卡片：余额为主体，下面是当前真正扣分的入口与单价。

    `spend_rows` 是 (名称, 金额文案) 序列，金额由调用方现读配置——渲染层不认识任何
    配置项，改价只需要调用方换参数。

    `note` 是放不进网格的规则说明（如「第 1 次免费、每天最多 N 次」）：塞进卡片会被
    挤断，单起一块提示区反而读得完整。
    """
    rows = list(spend_rows)
    panel_top = _CONTENT_TOP
    panel_height = 244
    panel_bottom = panel_top + panel_height
    section_y = panel_bottom + 40
    grid_top = section_y + 46
    card_height = 68
    row_gap = 16
    column_gap = 18
    grid_rows = (len(rows) + 1) // 2
    grid_bottom = grid_top + grid_rows * card_height + max(0, grid_rows - 1) * row_gap
    column_width = (_WIDTH - _PAD * 2 - column_gap) / 2

    # 规则说明先折行再定高度：它按实际配置拼出来，长度会随「每天最多 N 次」这类数字变化，
    # 固定一行会让长文案直接顶出画布右边界（被裁掉的正是「主人免费」这句）。
    note_text_x = _PAD + 40
    note_max_width = _WIDTH - _PAD - 22 - note_text_x
    note_lines = _wrap_text(note, 15, note_max_width) if note else []
    note_top = grid_bottom + 32
    note_height = 52 + len(note_lines) * 26 if note_lines else 0
    footer_y = (note_top + note_height if note_lines else grid_bottom) + 40
    height = int(footer_y + 38)
    size = (_WIDTH * _SCALE, height * _SCALE)

    image = _background(*size)
    image = Image.alpha_composite(image, _shadow(size, (_PAD, panel_top, _WIDTH - _PAD, panel_bottom), _RADIUS))
    image = Image.alpha_composite(image, _panel(size, (_PAD, panel_top, _WIDTH - _PAD, panel_bottom), _RADIUS))

    # 半透明装饰层：全部先画在这里，整层合成完成后再写文字。
    deco = Image.new('RGBA', size, (0, 0, 0, 0))
    deco_draw = ImageDraw.Draw(deco)
    _brand_mark(deco_draw)

    # 余额面板内的装饰：右下角双环 + 底部三色分段条，撑出层次。
    ring_cx, ring_cy = _WIDTH - _PAD - 96, panel_top + 138
    for radius, color, alpha, width in ((58, _BLUE, 58, 2.4), (42, _PINK, 44, 1.8)):
        deco_draw.ellipse(
            (
                _px(ring_cx - radius),
                _px(ring_cy - radius),
                _px(ring_cx + radius),
                _px(ring_cy + radius),
            ),
            outline=(*color, alpha),
            width=max(1, _px(width)),
        )
    deco_draw.ellipse(
        (
            _px(ring_cx - 6),
            _px(ring_cy - 6),
            _px(ring_cx + 6),
            _px(ring_cy + 6),
        ),
        fill=(*_GREEN, 170),
    )
    bar_y = panel_bottom - 34
    bar_left, bar_right = _PAD + 30, _WIDTH - _PAD - 30
    bar_gap = 8
    bar_total = bar_right - bar_left - bar_gap * 2
    segment_widths = (bar_total * 0.48, bar_total * 0.30, bar_total * 0.22)
    cursor = bar_left
    for segment_width, color in zip(segment_widths, _ACCENTS):
        deco_draw.rounded_rectangle(
            (_px(cursor), _px(bar_y), _px(cursor + segment_width), _px(bar_y + 5)),
            radius=_px(2.5),
            fill=(*color, 190),
        )
        cursor += segment_width + bar_gap

    reward_right = _WIDTH - _PAD - 30
    reward_top = panel_top + 30
    reward_x = _pill(deco_draw, reward_right, reward_top, f'每日 +{daily_reward}', 14.5, _GREEN, 34)
    badge_right = _WIDTH - _PAD
    badge_x = _pill(deco_draw, badge_right, _PAD, '余额', 14.5, _BLUE)

    for index in range(len(rows)):
        column = index % 2
        grid_row = index // 2
        card_x = _PAD + column * (column_width + column_gap)
        card_y = grid_top + grid_row * (card_height + row_gap)
        deco_draw.rounded_rectangle(
            (_px(card_x), _px(card_y), _px(card_x + column_width), _px(card_y + card_height)),
            radius=_px(16),
            fill=_CARD_FILL,
            outline=_CARD_EDGE,
            width=max(1, _px(0.8)),
        )
        dot_y = card_y + card_height / 2
        deco_draw.ellipse(
            (_px(card_x + 22), _px(dot_y - 5), _px(card_x + 32), _px(dot_y + 5)),
            fill=(*_ACCENTS[index % 3], 235),
        )
    if note_lines:
        deco_draw.rounded_rectangle(
            (_px(_PAD), _px(note_top), _px(_WIDTH - _PAD), _px(note_top + note_height)),
            radius=_px(18),
            fill=_CARD_FILL,
            outline=_CARD_EDGE,
            width=max(1, _px(0.8)),
        )
        deco_draw.rounded_rectangle(
            (_px(_PAD + 20), _px(note_top + 20), _px(_PAD + 24.5), _px(note_top + note_height - 20)),
            radius=_px(2.2),
            fill=(*_BLUE, 225),
        )
    deco_draw.line(
        (_px(_PAD), _px(footer_y - 18), _px(_WIDTH - _PAD), _px(footer_y - 18)),
        fill=_HAIRLINE,
        width=max(1, _px(0.7)),
    )
    image = Image.alpha_composite(image, deco)
    draw = ImageDraw.Draw(image, 'RGBA')

    _header(
        draw,
        title='我的积分',
        subtitle='跨群共用 · 每天首次抽卡累积',
        badge='余额',
        badge_color=_BLUE,
        badge_x=badge_x,
    )
    _text(draw, _PAD + 30, panel_top + 32, '当前余额', 14.5, _TEXT_DIM, 500)
    amount = f'{balance:,}'
    _text(draw, _PAD + 28, panel_top + 52, amount, 82, _TEXT, 700)
    _text(
        draw,
        _PAD + 44 + _text_width(draw, amount, 82, 700),
        panel_top + 124,
        '分',
        18,
        _ink(_BLUE),
        500,
        anchor='ls',
    )
    _text(draw, _PAD + 30, panel_top + 162, '跨天累积 · 不会过期 · 退费原路返回', 14, _TEXT_FAINT, 500)
    _text(draw, reward_x, reward_top + 17, f'每日 +{daily_reward}', 14.5, _ink(_GREEN), 630, anchor='lm')

    _text(draw, _PAD, section_y, '消耗方式', 19, _TEXT, 700)
    _text(draw, _WIDTH - _PAD, section_y + 10, '按次扣分 · 主人免费', 14, _TEXT_FAINT, 500, anchor='rm')
    for index, (label, cost) in enumerate(rows):
        column = index % 2
        grid_row = index // 2
        card_x = _PAD + column * (column_width + column_gap)
        card_center = grid_top + grid_row * (card_height + row_gap) + card_height / 2
        accent = _ACCENTS[index % 3]
        price_width = _text_width(draw, cost, 17, 630)
        _text(
            draw,
            card_x + 44,
            card_center,
            _fit_text(draw, label, 17, column_width - 44 - 22 - price_width - 14, 500),
            17,
            _TEXT_DIM,
            500,
            anchor='lm',
        )
        _text(draw, card_x + column_width - 22, card_center, cost, 17, _ink(accent), 630, anchor='rm')

    for index, line in enumerate(note_lines):
        _text(draw, note_text_x, note_top + 26 + index * 26, line, 15, _TEXT_DIM, 500)

    _footer_dots(draw, _PAD, footer_y + 5.5)
    _spaced_text(draw, _PAD + 42, footer_y, footer, 11.5, _TEXT_FAINT, 500, spacing=1.5)
    return _save(image)


# 排名卡的玻璃质感配色：底色是暮色蓝紫到暖粉的梦幻渐变，面板是半透明白色磨砂玻璃。
_GLASS_TEXT = (30, 32, 46)
_GLASS_TEXT_DIM = (60, 64, 82)
_GLASS_AVATAR_TINTS = (
    (176, 200, 244),
    (242, 190, 222),
    (186, 226, 208),
    (206, 198, 242),
    (244, 216, 182),
    (190, 222, 234),
)


def _vertical_stops(width: int, height: int, stops: Sequence[tuple[int, int, int]]) -> Image.Image:
    """多色标竖直渐变：暮色天幕背景的底。"""
    height = max(1, height)
    column = Image.new('RGB', (1, height))
    last = len(stops) - 1
    pixels = []
    for y in range(height):
        position = y / max(1, height - 1) * last
        index = min(int(position), max(0, last - 1))
        ratio = position - index
        start, end = stops[index], stops[min(last, index + 1)]
        pixels.append(tuple(round(start[c] + (end[c] - start[c]) * ratio) for c in range(3)))
    column.putdata(pixels)
    return column.resize((max(1, width), height), Image.BILINEAR)


def _soft_blob(
    image: Image.Image,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int],
    alpha: int,
) -> None:
    """在逻辑分辨率上画一团边缘羽化的柔光：只分配光斑包围盒大小的小图，省时省内存。"""
    pad = int(radius * 1.15) + 8
    left, top = max(0, int(cx - pad)), max(0, int(cy - pad))
    right, bottom = min(image.width, int(cx + pad)), min(image.height, int(cy + pad))
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return
    layer = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    layer_draw = ImageDraw.Draw(layer)
    local_x, local_y = cx - left, cy - top
    steps = 18
    for index in range(steps, 1, -1):
        ring = radius * index / steps
        opacity = int(alpha * (1 - index / steps) ** 1.5)
        if opacity <= 0:
            continue
        layer_draw.ellipse(
            (local_x - ring, local_y - ring, local_x + ring, local_y + ring),
            fill=(*color, opacity),
        )
    layer = layer.filter(ImageFilter.GaussianBlur(max(1.0, radius * 0.1)))
    image.alpha_composite(layer, (left, top))


def _photo_background(width: int, height: int, data: bytes) -> Image.Image | None:
    """把一张老婆立绘铺成整卡背景：等比放大铺满、居中偏上裁切，再压一层暮色与暗角。

    背景图负责提供「玻璃后面透出的真实画面」，所以整张不糊——只有玻璃面板覆盖的区域
    才由 `_glass_panel` 先模糊再叠白。整幅薄薄叠一层蓝紫暮色统一色调，顶部与底部再各
    压一道暗角：白色标题、白色页脚压在亮色立绘上也要读得清。解码失败、像素超限或
    图像损坏时返回 None，调用方回退到默认渐变背景，绝不让配图问题拖垮排行榜。
    """
    try:
        with Image.open(io.BytesIO(data)) as opened:
            if opened.width * opened.height > _MAX_DECODE_PIXELS:
                return None
            image = ImageOps.exif_transpose(opened)
            if image.mode != 'RGB':
                image = image.convert('RGB')
            # centering 的 y=0.36：立绘的脸通常在画面上半部，从偏上处裁切不容易切到脸。
            fitted = ImageOps.fit(image, (width, height), method=Image.LANCZOS, centering=(0.5, 0.36))
            base = fitted.convert('RGBA')
    except Exception:  # noqa: BLE001 - 背景只是装饰，坏图/超大图一律回退默认背景
        return None

    shade = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    shade_draw = ImageDraw.Draw(shade)
    for y in range(height):
        ratio = y / max(1, height - 1)
        top = max(0.0, 1.0 - ratio / 0.2) ** 1.3
        bottom = max(0.0, (ratio - 0.86) / 0.14) ** 1.3
        alpha = int(24 + 150 * top + 120 * bottom)
        if alpha > 0:
            shade_draw.line((0, y, width, y), fill=(24, 20, 62, alpha))
    return Image.alpha_composite(base, shade)


def _glass_background(width: int, height: int) -> Image.Image:
    """梦幻暮色背景：渐变色带 + 多团柔光 + 散景光斑，给磨砂玻璃提供可透出的层次。

    玻璃面板全靠背景透出来的色块才像玻璃；纯色底上叠半透明白只会变成普通灰白块。
    背景在逻辑 1x 分辨率上绘制完再放大到绘制分辨率，柔光和模糊便宜很多。
    """
    logical_w, logical_h = max(1, width // _SCALE), max(1, height // _SCALE)
    base = _vertical_stops(
        logical_w,
        logical_h,
        (
            (50, 62, 164),
            (86, 76, 196),
            (148, 98, 204),
            (214, 130, 180),
            (248, 184, 168),
        ),
    ).convert('RGBA')
    for center, radius, color, alpha in (
        ((logical_w * 0.08, logical_h * 0.07), 250, (112, 212, 250), 170),
        ((logical_w * 0.94, logical_h * 0.13), 270, (255, 124, 186), 160),
        ((logical_w * 0.26, logical_h * 0.34), 220, (255, 174, 122), 110),
        ((logical_w * 0.88, logical_h * 0.42), 240, (136, 112, 255), 150),
        ((logical_w * 0.14, logical_h * 0.66), 250, (64, 198, 220), 130),
        ((logical_w * 0.84, logical_h * 0.76), 280, (255, 142, 168), 145),
        ((logical_w * 0.44, logical_h * 0.95), 260, (255, 206, 146), 130),
    ):
        _soft_blob(base, center[0], center[1], radius, color, alpha)

    # 散景：大小不一的半透明圆斑，让背景有「照片虚化」的呼吸感。
    bokeh = Image.new('RGBA', (logical_w, logical_h), (0, 0, 0, 0))
    bokeh_draw = ImageDraw.Draw(bokeh)
    seed = 20261216
    for index in range(24):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        bx = (seed % 1000) / 1000 * logical_w
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        by = (seed % 1000) / 1000 * logical_h
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        radius = 6 + (seed % 100) / 100 * 34
        alpha = 18 + (seed % 36)
        color = (255, 255, 255) if index % 3 else (255, 236, 246)
        bokeh_draw.ellipse((bx - radius, by - radius, bx + radius, by + radius), fill=(*color, alpha))
    bokeh = bokeh.filter(ImageFilter.GaussianBlur(2.2))
    base = Image.alpha_composite(base, bokeh)

    # 顶部压一层很轻的暗色渐变，保证白色标题在亮色光斑上也够清楚。
    shade = Image.new('RGBA', (logical_w, logical_h), (0, 0, 0, 0))
    shade_draw = ImageDraw.Draw(shade)
    for y in range(logical_h):
        alpha = int(66 * (1 - y / max(1, logical_h - 1)) ** 1.35)
        if alpha > 0:
            shade_draw.line((0, y, logical_w, y), fill=(18, 20, 56, alpha))
    base = Image.alpha_composite(base, shade)
    return base.resize((width, height), Image.LANCZOS)


def _glass_panel(
    canvas: Image.Image,
    box: tuple[float, float, float, float],
    radius: float,
    *,
    tint_alpha: int = 102,
    blur: float = 15,
    border_alpha: int = 150,
) -> None:
    """磨砂玻璃面板：先模糊面板底下的背景，再叠半透明白与白色描边。

    直接画 `rgba(255,255,255,.4)` 圆角矩形只会得到一块平涂浅灰；先模糊背后的色块
    再混白，才有 `backdrop-filter: blur()` 的毛玻璃透明感。
    """
    x0, y0, x1, y1 = (_px(value) for value in box)
    width, height = max(1, x1 - x0), max(1, y1 - y0)
    # 背景本身是柔和光斑，先缩小四倍再高斯模糊再放大，效果等同且快一个数量级。
    region = canvas.crop((x0, y0, x1, y1))
    small_w, small_h = max(1, width // 4), max(1, height // 4)
    region = (
        region.resize((small_w, small_h), Image.BILINEAR)
        .filter(ImageFilter.GaussianBlur(max(1.0, _px(blur) / 4)))
        .resize((width, height), Image.BILINEAR)
    )
    region = Image.alpha_composite(
        region,
        Image.new('RGBA', (width, height), (255, 255, 255, tint_alpha)),
    )
    mask = Image.new('L', (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=_px(radius), fill=255)
    region.putalpha(mask)
    canvas.alpha_composite(region, (x0, y0))
    border = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle(
        (0, 0, width - 1, height - 1),
        radius=_px(radius),
        outline=(255, 255, 255, border_alpha),
        width=max(1, _px(1.3)),
    )
    canvas.alpha_composite(border, (x0, y0))


def render_rank_card(
    *,
    title: str,
    subtitle: str,
    rows: Sequence[RankEntry],
    footer: str,
    empty_hint: str = '',
    me_note: str = '',
    me_name: str = '',
    me_points: int | None = None,
    me_rank: int | None = None,
    me_avatar: bytes | None = None,
    background: bytes | None = None,
) -> bytes:
    """「积分排行」卡片：完全按排行模板的「透明感」重做——磨砂玻璃 + 大字榜单。

    背景默认是自带的暮色渐变与柔光散景；传入 `background`（一张老婆立绘字节）时改用
    立绘铺满，上面浮三块半透明磨砂玻璃面板——面板下的立绘被模糊、透色，面板之间与卡片
    边缘仍能看到原图：顶部个人成绩卡（头像 + 名称 / 积分 / 排名）、排行说明卡、榜单卡。
    榜单每行是「第N名 + 头像 + 名字 + 粉紫渐变积分」，行间用淡白细线分隔；
    自己的行额外叠一层白色玻璃高亮。前三名的「第N名」与积分数字走同一套粉紫渐变。

    自己不在榜内时由调用方传入 `me_name/me_points/me_rank/me_avatar`，个人卡照样能显示；
    都没传时退回榜单里的 `is_me` 行。`me_note` 只在名次或积分缺失时作为补充说明
    展示（如查询失败、还没有积分），避免与个人卡里的名次积分重复；顶部副标题已经
    给出榜单范围，排行说明卡只列指令提示与这条补充说明，不再重复副标题。
    """
    entries = list(rows)
    me_row = next((entry for entry in entries if entry.is_me), None)
    display_name = me_name or (me_row.name if me_row is not None else '')
    display_points = me_points if me_points is not None else (me_row.points if me_row is not None else None)
    display_rank = me_rank if me_rank is not None else (me_row.rank if me_row is not None else None)
    display_avatar = me_avatar if me_avatar is not None else (me_row.avatar if me_row is not None else None)
    has_me = bool(display_name) or display_points is not None or display_rank is not None
    if display_rank is not None:
        rank_text = f'第 {display_rank} 名'
    elif display_points:  # 有分但名次算不出来（全服榜查询失败）：不能写成「未上榜」骗人。
        rank_text = '暂未算出'
    elif display_points is None:  # 积分本身也没查出来，同样不能断定未上榜。
        rank_text = '暂未算出'
    else:
        rank_text = '未上榜'

    margin = _PAD

    # 排行说明先按实际宽度折行再算卡片高度，长文案不会顶出玻璃面板。
    desc_bullets: list[str] = ['发送「积分排行」看本群榜 ·「积分总榜」看全服榜']
    if me_note and (display_rank is None or not display_points):
        desc_bullets.append(me_note)
    bullet_size = 16.5
    bullet_line_h = 26
    bullet_text_x = margin + 46
    bullet_max_width = _WIDTH - margin - 26 - bullet_text_x
    wrapped_bullets = [_wrap_text(item, bullet_size, bullet_max_width) for item in desc_bullets]
    desc_title_h = 36
    desc_height = 22 + desc_title_h + sum(len(lines) for lines in wrapped_bullets) * bullet_line_h + 16

    gap = 16
    personal_height = 160 if has_me else 0
    personal_box = (margin, 150, _WIDTH - margin, 150 + personal_height) if has_me else None
    desc_top = 150 + personal_height + gap if has_me else 150
    desc_box = (margin, desc_top, _WIDTH - margin, desc_top + desc_height)

    row_height = 92
    list_top = desc_top + desc_height + gap
    list_pad = 14
    list_height = list_pad * 2 + len(entries) * row_height if entries else 112
    list_box = (margin, list_top, _WIDTH - margin, list_top + list_height)
    footer_y = list_top + list_height + 28
    height = int(footer_y + 34)
    size = (_WIDTH * _SCALE, int(height * _SCALE))

    inner_left = margin + 26
    inner_right = _WIDTH - margin - 26
    avatar_size = 58
    avatar_left = inner_left + 84
    name_left = avatar_left + avatar_size + 18
    score_size = 40

    photo = _photo_background(*size, background) if background is not None else None
    canvas = photo if photo is not None else _glass_background(*size)
    # 立绘背景色彩、明暗都不受控，面板要多盖一点白、多糊一点才压得住深色正文；
    # 默认渐变背景本身够干净，保持原来的通透度。
    panel_style: dict[str, int | float] = {'tint_alpha': 108, 'blur': 10} if photo is not None else {}
    if personal_box:
        _glass_panel(canvas, personal_box, 26, **panel_style)
    _glass_panel(canvas, desc_box, 24, **panel_style)
    _glass_panel(canvas, list_box, 28, **panel_style)

    # 装饰层：标题阴影、自己那行的白色玻璃高亮、分隔线、头像白圈、说明圆点。
    # 半透明像素必须画在这一层再整体合成，直接画到成品画布上会把像素 alpha 打穿。
    deco = Image.new('RGBA', size, (0, 0, 0, 0))
    deco_draw = ImageDraw.Draw(deco)

    deco_draw.text(
        (int(_px(_WIDTH / 2) + _px(1.2)), int(_px(46 + 2.6))),
        title,
        font=_font(_px(44), 700),
        fill=(18, 20, 54, 140),
        anchor='mt',
    )

    p_avatar = 104
    p_left = margin + 28
    p_top = (personal_box[1] + (personal_height - p_avatar) / 2) if personal_box else 0
    if personal_box:
        deco_draw.ellipse(
            (
                _px(p_left - 4),
                _px(p_top - 4),
                _px(p_left + p_avatar + 4),
                _px(p_top + p_avatar + 4),
            ),
            fill=(255, 255, 255, 205),
        )

    cursor_y = desc_top + 22 + desc_title_h
    for lines in wrapped_bullets:
        for line_index in range(len(lines)):
            dot_y = cursor_y + line_index * bullet_line_h + bullet_line_h / 2
            deco_draw.ellipse(
                (_px(margin + 29 - 3.2), _px(dot_y - 3.2), _px(margin + 29 + 3.2), _px(dot_y + 3.2)),
                fill=(58, 62, 82, 225),
            )
        cursor_y += len(lines) * bullet_line_h

    row_tops: list[float] = []
    for index, entry in enumerate(entries):
        row_top = list_top + list_pad + index * row_height
        row_tops.append(row_top)
        row_center = row_top + row_height / 2
        if index > 0:
            deco_draw.line(
                (_px(inner_left), _px(row_top), _px(inner_right), _px(row_top)),
                fill=(255, 255, 255, 100),
                width=max(1, _px(1.2)),
            )
        if entry.is_me:
            deco_draw.rounded_rectangle(
                (
                    _px(inner_left - 10),
                    _px(row_top + 6),
                    _px(inner_right + 10),
                    _px(row_top + row_height - 6),
                ),
                radius=_px(18),
                fill=(255, 255, 255, 74),
                outline=(255, 255, 255, 190),
                width=max(1, _px(1.4)),
            )
        avatar_top = row_center - avatar_size / 2
        deco_draw.ellipse(
            (
                _px(avatar_left - 2.4),
                _px(avatar_top - 2.4),
                _px(avatar_left + avatar_size + 2.4),
                _px(avatar_top + avatar_size + 2.4),
            ),
            outline=(255, 255, 255, 225),
            width=max(1, _px(1.8)),
        )
    canvas = Image.alpha_composite(canvas, deco)

    # 头像（在文字下层），缺头像时退回首字淡彩圆。
    if personal_box:
        _avatar(
            canvas,
            p_left,
            p_top,
            p_avatar,
            display_avatar,
            _mix(_WHITE, _GLASS_AVATAR_TINTS[0], 0.4),
            display_name,
        )
    for index, entry in enumerate(entries):
        row_center = row_tops[index] + row_height / 2
        _avatar(
            canvas,
            avatar_left,
            row_center - avatar_size / 2,
            avatar_size,
            entry.avatar,
            _mix(_WHITE, _GLASS_AVATAR_TINTS[index % len(_GLASS_AVATAR_TINTS)], 0.36),
            entry.name,
        )

    draw = ImageDraw.Draw(canvas, 'RGBA')

    # 顶部白色艺术标题（阴影已画在装饰层）与副标题；成品画布只用不透明色，避免打穿 alpha。
    _text(draw, _WIDTH / 2, 44, title, 44, _WHITE, 700, anchor='mt')
    _text(draw, _WIDTH / 2, 104, subtitle, 16.5, (255, 255, 255), 560, anchor='mt')

    # 个人成绩卡：三行「名称 / 积分 / 排名」，每行前面一枚粉紫渐变圆点。
    if personal_box:
        label_x = p_left + p_avatar + 28
        line_ys = (personal_box[1] + 42, personal_box[1] + 80, personal_box[1] + 118)
        personal_lines = (
            ('你的名称', display_name or '未知'),
            ('你的积分', f'{display_points:,}' if display_points is not None else '—'),
            ('你的排名', rank_text),
        )
        for line_y, (label, value) in zip(line_ys, personal_lines):
            _gradient_ellipse(canvas, label_x + 5, line_y, 4.2, _GRADIENT, 255)
            label_text = f'{label} :'
            _text(draw, label_x + 20, line_y, label_text, 20.5, _GLASS_TEXT_DIM, 560, anchor='lm')
            label_width = _text_width(draw, label_text, 20.5, 560)
            value_x = label_x + 20 + label_width + 10
            value_max = _WIDTH - margin - 28 - value_x
            value_text = _fit_text(draw, value, 22, max(60, value_max), 680)
            _text(draw, value_x, line_y, value_text, 22, _GLASS_TEXT, 680, anchor='lm')

    # 排行说明卡。
    _text(draw, margin + 26, desc_top + 22, '排行说明', 21, _GLASS_TEXT, 700, anchor='lt')
    cursor_y = desc_top + 22 + desc_title_h
    for lines in wrapped_bullets:
        for line in lines:
            _text(
                draw,
                bullet_text_x,
                cursor_y + bullet_line_h / 2,
                line,
                bullet_size,
                _GLASS_TEXT_DIM,
                560,
                anchor='lm',
            )
            cursor_y += bullet_line_h

    # 榜单卡。
    if not entries:
        _text(
            draw,
            _WIDTH / 2,
            list_top + list_height / 2,
            empty_hint or '还没有人上榜',
            19,
            _GLASS_TEXT,
            600,
            anchor='mm',
        )
    for index, entry in enumerate(entries):
        row_top = row_tops[index]
        row_center = row_top + row_height / 2
        is_top = entry.rank <= 3
        rank_label = f'第{entry.rank}名'
        if is_top:
            # 前三名：名次也用粉紫渐变字，比后面的深色名次更亮眼。
            _gradient_text(canvas, inner_left, row_center, rank_label, 24.5, _GRADIENT, 700, 'lm')
        else:
            _text(draw, inner_left, row_center, rank_label, 23, _GLASS_TEXT, 680, anchor='lm')

        score_text = f'{entry.points:,}'
        score_width = _text_width(draw, score_text, score_size, 700)
        highlighted = is_top or entry.is_me
        name_size = 25.5 if highlighted else 24.5
        name_weight = 700 if highlighted else 620
        name_max = inner_right - name_left - score_width - 18
        name = _fit_text(draw, entry.name, name_size, max(60, name_max), name_weight)
        _text(draw, name_left, row_center, name, name_size, _GLASS_TEXT, name_weight, anchor='lm')

        # 积分数字全榜统一粉→紫渐变（参考模板的渐变数值）；前三名多一档名字字号/字重与渐变名次。
        _gradient_text(canvas, inner_right, row_center, score_text, score_size, _GRADIENT, 700, 'rm')

    # 页脚。
    _text(draw, _WIDTH / 2, footer_y, footer, 13.5, _WHITE, 560, anchor='mt')
    return _save(canvas)
