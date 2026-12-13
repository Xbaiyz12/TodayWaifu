"""积分类命令的卡片渲染：把已经算好的数据排版成 PNG 字节。

文字消息在群里会被刷走，数字与名次挤在一行文字里也很难扫读，因此「我的积分」与
「积分排行」改为渲染成卡片图。本模块只做排版：不查库、不读配置、不发消息，名次与
文案由调用方算好传入，渲染层不做任何业务判断。

配色刻意压低对比：底色是偏冷的深灰蓝，正文用米白而不是纯白，三个点缀色（雾蓝、
灰粉、灰绿）只出现在关键数字、徽章与进度条上。所有元素先按 2 倍尺寸绘制再降采样，
否则细线、圆角与进度条在手机缩略图里会糊成一团。

绘制必须分三层：PIL 在 RGBA 图上 `draw` 带 alpha 的填充**不做混合**，而是把 alpha
直接写进像素。半透明元素若直接画在主图上，会同时改掉底色、并把那块区域「打穿」成
半透明像素——自己那一行的高亮正是这样把名字糊掉的。因此顺序固定为「背景 → 面板 →
半透明装饰层合成 → 文字」，文字永远只画在不透明像素的最上层。

字体优先取 GsCore 自带的 MiSans 可变字体；取不到时按平台回落系统字体，再取不到
就退回 PIL 内置位图字体——那种情况下中文会显示成方块，但至少不会让命令报错。
"""

from __future__ import annotations

import io
from typing import Sequence
from pathlib import Path
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont, ImageFilter

# 逻辑坐标按 460 宽设计，绘制时统一放大 _SCALE 倍再降采样。
_SCALE = 2
_WIDTH = 520
_PAD = 32
_RADIUS = 18

# 深灰蓝底 + 米白正文 + 雾蓝/灰粉/灰绿三色点缀。
_BG_TOP = (50, 56, 70)
_BG_BOTTOM = (33, 36, 46)
_PANEL_TOP = (62, 68, 85)
_PANEL_BOTTOM = (50, 55, 70)
_PANEL_ALPHA = 232
_PANEL_EDGE = (92, 100, 120, 150)
_TEXT = (231, 227, 220)
_TEXT_DIM = (152, 158, 172)
_TEXT_FAINT = (118, 124, 139)
_BLUE = (141, 163, 199)
_PINK = (204, 161, 163)
_GREEN = (159, 183, 161)
_HAIRLINE = (255, 255, 255, 26)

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


def _lighten(color: tuple[int, int, int], ratio: float) -> tuple[int, int, int]:
    """把点缀色往白里提一点。

    胶囊是「淡色底 + 同色系文字」，文字若直接用点缀色本身，在深底上会和胶囊底色连成
    一片、几乎读不出来，因此文字统一提亮、底色统一压到很低的透明度。
    """
    return tuple(min(255, round(channel + (255 - channel) * ratio)) for channel in color)  # type: ignore[return-value]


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
    spacing: float = 1.6,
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


def _panel(size: tuple[int, int], box: tuple[float, float, float, float], radius: float) -> Image.Image:
    """圆角面板：上下微渐变而不是纯色，配合背景光晕才有「玻璃片」的层次。"""
    x0, y0, x1, y1 = (_px(value) for value in box)
    width, height = max(1, x1 - x0), max(1, y1 - y0)
    gradient = _vertical_gradient(width, height, _PANEL_TOP, _PANEL_BOTTOM)
    mask = Image.new('L', (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=_px(radius), fill=_PANEL_ALPHA)
    layer = Image.new('RGBA', size, (0, 0, 0, 0))
    layer.paste(gradient, (x0, y0), mask)
    ImageDraw.Draw(layer).rounded_rectangle(
        (x0, y0, x1, y1),
        radius=_px(radius),
        outline=_PANEL_EDGE,
        width=max(1, _px(0.5)),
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


def _background(width: int, height: int) -> Image.Image:
    base = _vertical_gradient(width, height, _BG_TOP, _BG_BOTTOM).convert('RGBA')
    base = Image.alpha_composite(base, _glow((width, height), (width * 0.06, height * 0.0), 210, _BLUE, 58))
    base = Image.alpha_composite(base, _glow((width, height), (width * 1.0, height * 0.94), 250, _PINK, 42))
    return Image.alpha_composite(base, _glow((width, height), (width * 0.88, height * 0.04), 160, _GREEN, 28))


def _pill(
    deco: ImageDraw.ImageDraw,
    right: float,
    top: float,
    text: str,
    size: float,
    color: tuple[int, int, int],
    height: float = 19,
) -> float:
    """右对齐的描边胶囊：淡色底 + 提亮的同色文字，左侧一枚实心圆点。

    画在装饰层上，文字由调用方另行绘制：胶囊底色是半透明的，必须先把底色整层合成
    到画面上，再让文字落在不透明像素之上，否则文字边缘会被打穿。
    """
    padding_left, padding_right = 19, 11
    width = _text_width(deco, text, size, 500) + padding_left + padding_right
    left = right - width
    deco.rounded_rectangle(
        (_px(left), _px(top), _px(left + width), _px(top + height)),
        radius=_px(height / 2),
        fill=(*color, 38),
        outline=(*color, 150),
        width=max(1, _px(0.5)),
    )
    dot_y = top + height / 2
    deco.ellipse(
        (_px(left + 10), _px(dot_y - 1.7), _px(left + 13.4), _px(dot_y + 1.7)),
        fill=(*color, 240),
    )
    return left + padding_left


def _label_x(right: float, text: str, size: float, color: tuple[int, int, int], height: float = 19) -> float:
    """胶囊文字的左边界；只算位置，不画任何东西，供文字层使用。"""
    width = _text_width_plain(text, size) + 19 + 11
    return right - width + 19


def _text_width_plain(text: str, size: float) -> float:
    font = _font(_px(size), 500)
    return font.getlength(text) / _SCALE


def _mix(base: tuple[int, int, int], tint: tuple[int, int, int], ratio: float) -> tuple[int, int, int]:
    return tuple(round(base[i] + (tint[i] - base[i]) * ratio) for i in range(3))  # type: ignore[return-value]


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
        text = (str(label or '').strip()[:1] or '?')
        ImageDraw.Draw(piece).text(
            (side / 2, side / 2),
            text,
            font=_font(int(side * 0.46), 630),
            fill=_lighten(fallback, 0.55),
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
    """降采样到最终尺寸并编码为 PNG；optimize 让渐变底不至于把体积顶到官机上限。"""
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

    `note` 是放不进表格的规则说明（如「第 1 次免费、每天最多 N 次」）：塞进左列会被
    挤断，单起一行反而读得完整。
    """
    rows = list(spend_rows)
    panel_top = 118
    panel_bottom = panel_top + 132
    section_y = panel_bottom + 26
    rows_y = section_y + 26
    rows_bottom = rows_y + len(rows) * 30
    # 规则说明先折行再定高度：它按实际配置拼出来，长度会随「每天最多 N 次」这类数字变化，
    # 固定一行会让长文案直接顶出画布右边界（被裁掉的正是「主人免费」这句）。
    note_lines = _wrap_text(note, 9.5, _WIDTH - _PAD * 2) if note else []
    note_y = rows_bottom + 20
    footer_y = note_y + (len(note_lines) * 17 + 8 if note_lines else 0)
    height = int(footer_y + 30)
    size = (_WIDTH * _SCALE, height * _SCALE)

    image = _background(*size)
    image = Image.alpha_composite(image, _panel(size, (_PAD, panel_top, _WIDTH - _PAD, panel_bottom), _RADIUS))

    # 半透明装饰层：全部先画在这里，整层合成完成后再写文字。
    deco = Image.new('RGBA', size, (0, 0, 0, 0))
    deco_draw = ImageDraw.Draw(deco)
    section_label_width = _text_width_plain('消耗方式', 12.5)
    deco_draw.line(
        (_px(_PAD + section_label_width + 12), _px(section_y + 9), _px(_WIDTH - _PAD), _px(section_y + 9)),
        fill=_HAIRLINE,
        width=max(1, _px(0.5)),
    )
    deco_draw.line(
        (_px(_PAD), _px(rows_bottom + 14), _px(_WIDTH - _PAD), _px(rows_bottom + 14)),
        fill=_HAIRLINE,
        width=max(1, _px(0.5)),
    )
    reward_x = _pill(deco_draw, _WIDTH - _PAD - 18, panel_top + 16, f'每日 +{daily_reward}', 10, _GREEN, 18)
    badge_x = _pill(deco_draw, _WIDTH - _PAD, _PAD - 11, '余额', 10.5, _BLUE)
    for index in range(len(rows)):
        dot_top = rows_y + index * 30 + 4.4
        deco_draw.ellipse(
            (_px(_PAD + 1), _px(dot_top), _px(_PAD + 5.4), _px(dot_top + 4.4)),
            fill=(*(_BLUE, _PINK, _GREEN)[index % 3], 240),
        )
    image = Image.alpha_composite(image, deco)
    draw = ImageDraw.Draw(image, 'RGBA')

    _spaced_text(draw, _PAD, _PAD - 6, 'TODAY WAIFU', 8.5, _TEXT_FAINT, 500, spacing=1.5)
    _text(draw, badge_x, _PAD - 11 + 9.5, '余额', 10.5, _lighten(_BLUE, 0.66), 630, anchor='lm')
    _text(draw, _PAD, 54, '我的积分', 31, _TEXT, 700)
    _text(draw, _PAD, 90, '跨群共用 · 每天首次抽卡累积', 10.5, _TEXT_DIM, 500)

    _text(draw, _PAD + 20, panel_top + 18, '当前余额', 10, _TEXT_DIM, 500)
    amount = f'{balance:,}'
    _text(draw, _PAD + 20, panel_top + 34, amount, 50, _TEXT, 700)
    _text(
        draw,
        _PAD + 24 + _text_width(draw, amount, 50, 700),
        panel_top + 76,
        '分',
        12,
        _lighten(_BLUE, 0.2),
        500,
        anchor='ls',
    )
    _text(draw, reward_x, panel_top + 25, f'每日 +{daily_reward}', 10, _lighten(_GREEN, 0.66), 630, anchor='lm')
    _text(draw, _PAD + 20, panel_top + 96, '跨天累积 · 不会过期 · 退费原路返回', 10, _TEXT_FAINT, 500)

    _text(draw, _PAD, section_y, '消耗方式', 12.5, _TEXT, 630)
    for index, (label, cost) in enumerate(rows):
        offset = rows_y + index * 30
        _text(draw, _PAD + 14, offset, _fit_text(draw, label, 11, 250), 11, _TEXT, 500)
        _text(draw, _WIDTH - _PAD, offset, cost, 10.5, _PINK, 500, anchor='rt')

    for index, line in enumerate(note_lines):
        _text(draw, _PAD, note_y + index * 17, line, 9.5, _TEXT_FAINT, 500)

    _spaced_text(draw, _PAD, footer_y, footer, 8.5, _TEXT_FAINT, 500, spacing=1.2)
    return _save(image)


def render_rank_card(
    *,
    title: str,
    subtitle: str,
    rows: Sequence[RankEntry],
    footer: str,
    empty_hint: str = '',
    me_note: str = '',
) -> bytes:
    """「积分排行」卡片：前若干名逐行列出，自己不在榜内时底部单列一条名次。"""
    entries = list(rows)
    row_height = 34
    head_height = 30
    list_top = 122
    rows_top = list_top + head_height
    list_bottom = rows_top + (len(entries) * row_height + 12 if entries else 44)
    note_top = list_bottom + 14
    note_height = 40 if me_note else 0
    height = int(note_top + note_height + 44)
    size = (_WIDTH * _SCALE, height * _SCALE)

    inner_left = _PAD + 16
    inner_right = _WIDTH - _PAD - 16
    rank_right = inner_left + 28
    avatar_size = 24
    avatar_left = rank_right + 14
    name_left = avatar_left + avatar_size + 10
    score_right = inner_right
    bar_left = name_left + 124
    bar_width = score_right - 90 - bar_left
    top_points = max((entry.points for entry in entries), default=0)

    image = _background(*size)
    image = Image.alpha_composite(image, _panel(size, (_PAD, list_top, _WIDTH - _PAD, list_bottom), _RADIUS))
    if me_note:
        image = Image.alpha_composite(
            image,
            _panel(size, (_PAD, note_top, _WIDTH - _PAD, note_top + note_height), 12),
        )

    deco = Image.new('RGBA', size, (0, 0, 0, 0))
    deco_draw = ImageDraw.Draw(deco)
    deco_draw.line(
        (_px(inner_left), _px(list_top + head_height - 2), _px(inner_right), _px(list_top + head_height - 2)),
        fill=_HAIRLINE,
        width=max(1, _px(0.5)),
    )
    deco_draw.line(
        (_px(_PAD), _px(note_top + note_height + 12), _px(_WIDTH - _PAD), _px(note_top + note_height + 12)),
        fill=_HAIRLINE,
        width=max(1, _px(0.5)),
    )
    for index, entry in enumerate(entries):
        row_top = rows_top + index * row_height
        row_center = row_top + row_height / 2
        accent = (_BLUE, _PINK, _GREEN)[entry.rank - 1] if entry.rank <= 3 else _TEXT_FAINT

        if entry.is_me:
            # 自己那行：左侧竖条 + 极淡底，扫榜时第一眼就能定位。
            deco_draw.rounded_rectangle(
                (_px(inner_left - 8), _px(row_top - 1), _px(inner_right + 8), _px(row_top + row_height - 5)),
                radius=_px(7),
                fill=(*_BLUE, 30),
            )
            deco_draw.rounded_rectangle(
                (_px(inner_left - 8), _px(row_top + 5), _px(inner_left - 6), _px(row_top + row_height - 11)),
                radius=_px(1),
                fill=(*_BLUE, 225),
            )

        avatar_top = row_center - avatar_size / 2
        _avatar(deco, avatar_left, avatar_top, avatar_size, entry.avatar, _mix(_PANEL_BOTTOM, accent, 0.26), entry.name)
        deco_draw.ellipse(
            (
                _px(avatar_left),
                _px(avatar_top),
                _px(avatar_left + avatar_size),
                _px(avatar_top + avatar_size),
            ),
            outline=(*accent, 120) if entry.rank <= 3 else (255, 255, 255, 42),
            width=max(1, _px(0.5)),
        )

        if bar_width <= 20 or top_points <= 0:
            continue
        track_h = 4.4
        # 槽底压到几乎看不见：槽比进度条还亮的话，短条反而更显眼，读起来是反的。
        deco_draw.rounded_rectangle(
            (_px(bar_left), _px(row_center - track_h / 2), _px(bar_left + bar_width), _px(row_center + track_h / 2)),
            radius=_px(track_h / 2),
            fill=(255, 255, 255, 18),
        )
        bar_color = accent if entry.rank <= 3 else _lighten(accent, 0.18)
        filled = max(track_h, bar_width * entry.points / top_points)
        deco_draw.rounded_rectangle(
            (_px(bar_left), _px(row_center - track_h / 2), _px(bar_left + filled), _px(row_center + track_h / 2)),
            radius=_px(track_h / 2),
            fill=(*bar_color, 205),
        )
    if me_note:
        deco_draw.rounded_rectangle(
            (_px(_PAD + 8), _px(note_top + 11), _px(_PAD + 10.4), _px(note_top + note_height - 11)),
            radius=_px(1.2),
            fill=(*_BLUE, 225),
        )
    badge_x = _pill(deco_draw, _WIDTH - _PAD, _PAD - 11, '排行', 10.5, _PINK)
    image = Image.alpha_composite(image, deco)
    draw = ImageDraw.Draw(image, 'RGBA')

    _spaced_text(draw, _PAD, _PAD - 6, 'TODAY WAIFU', 8.5, _TEXT_FAINT, 500, spacing=1.5)
    _text(draw, badge_x, _PAD - 11 + 9.5, '排行', 10.5, _lighten(_PINK, 0.66), 630, anchor='lm')
    _text(draw, _PAD, 54, title, 31, _TEXT, 700)
    _text(draw, _PAD, 90, subtitle, 10.5, _TEXT_DIM, 500)

    # 表头：三列各对齐到自己的列，否则用户要猜哪个数字是名次、哪个是分数。
    head_y = list_top + 15
    _text(draw, rank_right, head_y, '名次', 9.5, _TEXT_FAINT, 500, anchor='rm')
    _text(draw, name_left, head_y, '成员', 9.5, _TEXT_FAINT, 500, anchor='lm')
    _text(draw, score_right, head_y, '积分', 9.5, _TEXT_FAINT, 500, anchor='rm')

    if not entries:
        _text(draw, inner_left, rows_top + 12, empty_hint or '还没有人上榜', 11, _TEXT_DIM, 500)
    for index, entry in enumerate(entries):
        row_top = rows_top + index * row_height
        row_center = row_top + row_height / 2
        accent = (_BLUE, _PINK, _GREEN)[entry.rank - 1] if entry.rank <= 3 else _TEXT_FAINT
        _text(draw, rank_right, row_center, f'{entry.rank:02d}', 12.5, accent, 700, anchor='rm')

        name = _fit_text(draw, entry.name, 11, bar_left - name_left - 10, 500)
        name_color = _TEXT if entry.is_me or entry.rank <= 3 else _TEXT_DIM
        name_weight = 630 if entry.is_me or entry.rank == 1 else 500
        _text(draw, name_left, row_center, name, 11, name_color, name_weight, anchor='lm')

        score_color = _TEXT if entry.is_me or entry.rank <= 3 else _TEXT_DIM
        _text(
            draw,
            score_right,
            row_center,
            f'{entry.points:,}',
            11.5,
            score_color,
            630 if entry.is_me or entry.rank <= 3 else 500,
            anchor='rm',
        )

    if me_note:
        _text(draw, _PAD + 20, note_top + note_height / 2, me_note, 11, _lighten(_BLUE, 0.62), 500, anchor='lm')

    _spaced_text(draw, _PAD, note_top + note_height + 26, footer, 8.5, _TEXT_FAINT, 500, spacing=1.2)
    return _save(image)
