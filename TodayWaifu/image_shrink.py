"""图片体积压缩，以及压缩结果的磁盘缓存。

零点高峰的 CPU 消耗集中在 Pillow 的解码与 WebP 编码：实测单张 8.9MB 立绘压到 2MB
需 1.3 秒，8 张并行在 4 核机器上需 3.8 秒，该进程（连同 Core 与其它插件）的 CPU
会被同时抢占。这段耗时全部位于 C 实现内部，用 Cython 重写 Python 层无法收回任何
时间，因此只能压缩「工作量」：

- 按 (原图内容哈希, 阈值, 格式) 将压缩结果落盘缓存：同一张图只压一次，后续发送
  仅需一次读盘；预热阶段顺带完成压缩，使 00:00 直接命中。
- 先按体积比例估算目标边长再编码，通常 1~2 次编码即可达标，而非逐档尝试
  （旧实现最坏需 30 次）。
- 以线程信号量限制并发压缩数量，为 Core 保留 CPU 核。

本模块只依赖标准库与 Pillow，可独立加载（测试用 importlib 直接加载）。
"""

from __future__ import annotations

import io
import os
import math
import hashlib
import tempfile
import threading
from pathlib import Path

from PIL import Image, features

# 不做边长上限：**只按体积收敛**。能压进阈值就保留原始分辨率（8000px 立绘仍是 8000px），
# 压不进去才按体积比逐档缩边。此前的 MAX_SIDE=1920/3840 会在体积还富余时先砍分辨率，
# 用户看到的就是「原图 9.6MB、发出来 200KB」。
# 下限 640 用于兜底，避免极端阈值下边长被反复折半到不可读。
MIN_SIDE = 640
# 质量档从高到低逐个尝试：先用高保真档，不达标才降一档。
# 旧档 (85, 65, 45) 的问题是一步跨 20 个点——85 差一点达标就直接掉到 65，画质断崖；
# 45 更是肉眼可见的涂抹感。收窄间隔后，多数图片停在 85/80，很少走到 72。
QUALITIES = (90, 85, 80, 72)

# 估算目标边长时预留的余量：体积与像素数并非严格线性，按等比例估算会略微高估可压缩幅度
_SIZE_SAFETY = 0.9

# 超过这个像素数（约 16MP，比 4K 一帧还大一倍）就不再拿原尺寸试编码，改为先估边长。
# 分界依据是耗时：16MP 的一次 WebP 编码在 1 秒出头，试错成本可接受；35MP 的单次编码
# 要二十秒以上，必须先用预编码标定压缩率，否则「保住像素」会变成「首屏等半分钟」。
_GUESS_ABOVE_PIXELS = 16_000_000

# 标定用探针边长：1024 长边的一次编码约 50 毫秒，足以反映这张图的纹理与平色比例。
# 探针比原图小，单位像素开销偏高，故反推出的边长天然偏保守——宁可少留几像素，不超时。
_PROBE_SIDE = 1024

# 解码前的像素上限（约 40MP；8K 一帧约 33MP，仍在范围内）。图库下载侧直接复用本常量
# （gallery._download_image_sync），本地图与自定义上传图也由这里兜住：超过后
# 「解码 + 转 RGB/RGBA」可占数百 MB，并发 2 张即可压垮进程。此时原样返回、交由发送端
# 处理，宁可单张发送失败，也不能在压缩线程里 OOM 拖垮整个机器人。
MAX_DECODE_PIXELS = 40_000_000

# 同时进行的压缩数量上限：至少为 1，最多占用一半 CPU 核，避免压缩把全部核占满而饿死 Core
MAX_CONCURRENT_SHRINKS = max(1, (os.cpu_count() or 2) // 2)
_SHRINK_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_SHRINKS)

SHRINK_CACHE_PREFIX = 'shrink_'

# 压缩策略指纹：进缓存键。
# 只按「内容哈希 + 阈值 + 格式」做键时，调整质量档或收敛方式后旧条目仍然命中，
# 等于新策略对已压过的图片完全不生效（用户会看到「参数改了但图还是糊的」）。
# 把收敛方式与质量档编进去，策略一变自动换一套键，旧条目自然失效。
_POLICY_TAG = f'v2-volumecap-{"_".join(str(q) for q in QUALITIES)}'


def _output_format() -> str:
    # 优先 WebP：同等画质下体积更小，且保留 alpha 通道；不支持时才退回 JPEG
    #
    # 必须用 features.check 判定编解码器，不能用 `'WEBP' in Image.SAVE`：Pillow 11 起
    # 该注册表的键由大写格式名改成了小写扩展名，旧写法在新版上恒为 False，压缩会静默
    # 退化成 JPEG——体积偏大，且 `_prepare` 会把透明区域合成白底（立绘边缘出现白边）。
    return 'WEBP' if features.check('webp') else 'JPEG'


def _prepare(opened: Image.Image, fmt: str) -> Image.Image:
    has_alpha = opened.mode in ('RGBA', 'LA', 'PA') or (opened.mode == 'P' and 'transparency' in opened.info)
    if fmt == 'WEBP':
        # WebP 支持 alpha，保留透明通道
        return opened.convert('RGBA' if has_alpha else 'RGB')
    if has_alpha:
        # JPEG 会丢 alpha，合成到白底，避免透明区域变黑
        rgba = opened.convert('RGBA')
        working = Image.new('RGB', rgba.size, (255, 255, 255))
        working.paste(rgba, mask=rgba.split()[-1])
        return working
    return opened.convert('RGB')


def _encode(image: Image.Image, fmt: str, quality: int) -> bytes:
    # method=4 是 WebP 编码耗时与体积的折中档；JPEG 开启 optimize 换取更小体积
    buffer = io.BytesIO()
    if fmt == 'WEBP':
        image.save(buffer, format='WEBP', quality=quality, method=4)
    else:
        image.save(buffer, format='JPEG', quality=quality, optimize=True)
    return buffer.getvalue()


def _resized(image: Image.Image, side: int) -> Image.Image:
    # 未超限时直接复用原对象，省去一次整图拷贝；thumbnail 就地缩放，故先复制
    if max(image.size) <= side:
        return image
    copy = image.copy()
    copy.thumbnail((side, side))
    return copy


def _estimate_side(image: Image.Image, limit: int, fmt: str) -> int:
    """用 1024 长边的预编码标定「每像素多少字节」，反推能压进阈值的边长。

    不能用原图字节数当依据：无损 PNG 的字节/像素比可以是 WebP 输出的十倍以上
    （实测 3342×5270 的插画 PNG 10.1MB，WebP 全尺寸只有 813KB），拿它估算会把
    本来够用的图白白缩小一半。探针编码一次约 50 毫秒，比全尺寸试错快两个数量级。
    """
    max_side = max(image.size)
    probe = _resized(image, _PROBE_SIDE)
    pixels = probe.size[0] * probe.size[1]
    data = _encode(probe, fmt, QUALITIES[0])
    if pixels <= 0 or not data:
        return max_side
    bytes_per_pixel = len(data) / pixels
    target_pixels = limit * _SIZE_SAFETY / bytes_per_pixel
    scale = math.sqrt(target_pixels / (image.size[0] * image.size[1]))
    return max(MIN_SIDE, min(max_side, int(max_side * min(scale, 1.0))))


def shrink_image_bytes(raw: bytes, limit: int) -> bytes:
    """把图片压到 `limit` 字节以内；无需压缩、动图、解码失败或压不动时原样返回。

    原样返回是为保证发送链路不被压缩失败拖累：动图逐帧压缩代价过高且会丢失动画，
    解码异常（含 DecompressionBombError）说明数据不可用或存在风险，二者都应交由
    调用方按原图处理。`limit` 非正数视为不限制体积，直接放行。
    """
    if limit <= 0 or len(raw) <= limit:
        return raw
    fmt = _output_format()
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            if opened.width * opened.height > MAX_DECODE_PIXELS:
                return raw
            if bool(getattr(opened, 'is_animated', False)):
                return raw
            working = _prepare(opened, fmt)
    except Exception:
        # 解码失败（含 DecompressionBombError）一律原样返回，不影响发送
        return raw

    # 从原始边长起步：能压进阈值就原分辨率直出，一个像素都不缩。
    # 但超大图不能直接拿原尺寸试编码——8000×4398 那张实测单次全尺寸 WebP q90 就要
    # 二十多秒，为了一次试探把首屏拖死。故超过 _GUESS_ABOVE_PIXELS 时先用探针标定
    # 压缩率、估一条边长再试；小图没有这个顾虑，直接全尺寸上。
    max_side = max(working.size)
    if working.size[0] * working.size[1] > _GUESS_ABOVE_PIXELS:
        side = _estimate_side(working, limit, fmt)
    else:
        side = max_side
    # 估算偏保守时允许放大一次：压完还剩一半以上余量，说明这条边长给低了，按比例涨回去。
    can_grow = side < max_side
    # 首轮只试最高画质：绝大多数图片在这一档就达标，逐档降质是收敛失败后才走的路。
    ladder = QUALITIES[:1]
    while True:
        candidate = _resized(working, side)
        data = b''
        for quality in ladder:
            data = _encode(candidate, fmt, quality)
            if len(data) <= limit:
                break
        else:
            # 本档全部超限：先降画质重试；已经在最小边长上仍压不进去，说明这张图压不动
            # （噪点极密或尺寸畸形），原样返回交给发送端按通道上限处理。
            if side <= MIN_SIDE:
                return raw
            ladder = QUALITIES
            # 体积大致与像素数成正比：按最后一档（最低画质）的结果估算下一轮边长，
            # 至少缩小 20%，保证循环快速收敛。data 为空只可能发生在编码异常，
            # 此时按 0.8 保守收缩而不是除零。
            ratio = math.sqrt(limit / len(data) * _SIZE_SAFETY) if data else 0.8
            side = max(MIN_SIDE, int(side * min(ratio, 0.8)))
            continue

        # 达标。此前这里把 `continue` 写在了 for 循环内，放大后的边长会立刻被下面的
        # 「至少缩小 20%」再乘 0.8，等于白放大一轮；把放大挪到达标分支的末尾、
        # 重新进入 while，才是「按余量涨回去再编一次」的原意。
        if can_grow and len(data) * 2 < limit:
            can_grow = False
            bigger = min(max_side, int(side * math.sqrt(limit / len(data) * _SIZE_SAFETY)))
            if bigger > side:
                side = bigger
                ladder = QUALITIES[:1]
                continue
        return data


def shrink_cache_path(cache_root: Path, raw: bytes, limit: int) -> Path:
    # 键包含内容哈希、阈值、策略指纹与输出格式：任一变化都代表不同的压缩结果，不可互相复用
    digest = hashlib.sha256(raw).hexdigest()
    return cache_root / f'{SHRINK_CACHE_PREFIX}{_output_format().lower()}_{_POLICY_TAG}_{limit}_{digest}'


def _write_atomic(path: Path, data: bytes) -> None:
    # 同目录临时文件 + 原子替换：并发读者永远看到完整的旧内容或新内容，不会读到半截文件
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, 'wb') as file:
            file.write(data)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def shrink_image_cached(raw: bytes, limit: int, cache_root: Path | None) -> bytes:
    """带磁盘缓存与并发上限的压缩（阻塞，须在线程池里调用）。

    缓存仅用于加速：读写失败都退回直接压缩，不影响发送。
    原图本身已达标时不落盘，避免无意义地复制一份。
    并发上限的作用是限制同一时刻的解码与编码数量，防止压缩占满 CPU 而拖慢 Core；
    阻塞语义要求调用方在线程池中执行，否则会卡住事件循环。
    """
    if limit <= 0 or len(raw) <= limit:
        return raw
    path = shrink_cache_path(cache_root, raw, limit) if cache_root is not None else None
    if path is not None:
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path.read_bytes()
        except OSError:
            pass
    with _SHRINK_SLOTS:
        data = shrink_image_bytes(raw, limit)
    if path is not None and data is not raw:
        try:
            _write_atomic(path, data)
        except OSError:
            pass
    return data
