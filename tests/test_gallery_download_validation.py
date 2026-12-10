"""图库下载的内容校验契约：坏图与解压炸弹不得进入缓存或发送链路。

图库返回的字节不能直接当作图片使用。格式不在白名单、结构损坏，或像素数超过
解码上限（`image_shrink.MAX_DECODE_PIXELS`，约 40MP）时，`_download_image_sync`
必须在落盘前抛出 RuntimeError，让发送层回退本地图片；否则坏字节会被 base64 后发进
群里，超大图则会在解码时占掉数百 MB 内存。

「抛错」与「不落盘」是两件事：缓存写入发生在下载函数返回之后，只要未来有人把
`write_url_cache` 挪进 `_download_image_sync` 或改成先写后校验，坏图就会长期驻留
磁盘、每次命中都重复失败。因此本文件两条都测。

gallery.py 依赖 gsuid_core，测试环境无法整包导入，故沿用同目录其它测试的做法：
从源码抽出被测函数，注入桩后独立执行。校验函数 `detect_image_suffix` 从
image_input.py 独立加载，保证测的是真实实现而非替身。
"""

from __future__ import annotations

import io
import ast
import asyncio
import unittest
import importlib.util
from pathlib import Path
from urllib.error import URLError, HTTPError
from unittest.mock import Mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
GALLERY = ROOT / 'TodayWaifu' / 'gallery.py'
IMAGE_INPUT = ROOT / 'TodayWaifu' / 'image_input.py'

# 拉取桩的可变返回值：每个用例先改写它，再调用被测函数
FETCH = {'payload': b''}
# 落盘桩的调用记录：用来断言「被拒的图没有写进缓存」
WRITES: list[tuple[str, str, bytes]] = []


def _load_detect():
    spec = importlib.util.spec_from_file_location('twf_image_input_download_test', IMAGE_INPUT)
    if spec is None or spec.loader is None:
        raise AssertionError('无法加载 image_input 模块')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.detect_image_suffix


detect_image_suffix = _load_detect()


class _GalleryReason(RuntimeError):
    """与 gallery.py 同名类同基类：被测函数依赖它能被 RuntimeError 分支捕获。"""


def _extract(node_type: type, name: str, namespace: dict[str, object]):
    """从 gallery.py 抽出单个函数，注入桩后编译执行。"""
    tree = ast.parse(GALLERY.read_text(encoding='utf-8'))
    for node in tree.body:
        if isinstance(node, node_type) and node.name == name:
            harness = ast.Module(body=[node], type_ignores=[])
            exec(compile(harness, str(GALLERY), 'exec'), namespace)  # noqa: S102
            return namespace[name]
    raise AssertionError(f'gallery.py 里找不到 {name}')


def _load_download_sync():
    return _extract(
        ast.FunctionDef,
        '_download_image_sync',
        {
            'HTTPError': HTTPError,
            'URLError': URLError,
            'TimeoutError': TimeoutError,
            'GalleryReason': _GalleryReason,
            'IMAGE_HTTP_TIMEOUT_SECONDS': 8,
            'MAX_IMAGE_RESPONSE_BYTES': 10 * 1024 * 1024,
            'MAX_DECODE_PIXELS': 40_000_000,
            '_http_get_with_retry': lambda url, timeout=None, max_bytes=None: FETCH['payload'],
            '_auth_error_reason': lambda exc, what='': 'auth',
            'detect_image_suffix': detect_image_suffix,
        },
    )


download_sync = _load_download_sync()


async def _run_blocking(func, *args, **kwargs):  # noqa: ANN001, ANN202
    """`executor.run_blocking` 的同义替身：同步执行后返回，语义等价于线程池投递。"""
    return func(*args, **kwargs)


def _load_download_image(download_impl):
    """加载 `_download_image`：缓存读命中/未命中与并发合并都在这里，落盘顺序由它决定。"""
    return _extract(
        ast.AsyncFunctionDef,
        '_download_image',
        {
            'asyncio': asyncio,
            'logger': Mock(),
            'LOG_PREFIX': '[TodayWaifu]',
            'run_blocking': _run_blocking,
            '_gallery_image_cache_root': lambda: ROOT,
            'read_url_cache': lambda root, url: None,
            'write_url_cache': lambda root, url, data: WRITES.append((str(root), url, data)),
            '_IMAGE_INFLIGHT': {},
            '_IMAGE_DOWNLOAD_SEMAPHORE': asyncio.Semaphore(1),
            '_download_image_sync': download_impl,
        },
    )


def _png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    # 纯色图压缩后体积极小，但像素数由头部声明，足以触发像素上限分支
    Image.new('L', (width, height)).save(buffer, format='PNG')
    return buffer.getvalue()


class GalleryDownloadValidationTests(unittest.TestCase):
    def test_valid_image_passes_through_unchanged(self) -> None:
        payload = _png(64, 64)
        FETCH['payload'] = payload
        self.assertEqual(download_sync('https://gallery.example/a.png'), payload)

    def test_non_image_payload_is_rejected(self) -> None:
        # 图库故障或 CDN 错误页可能返回 HTML/JSON：这些字节发进群里只会显示成裂图
        FETCH['payload'] = b'<html>upstream error</html>' * 100
        with self.assertRaises(RuntimeError) as ctx:
            download_sync('https://gallery.example/a.png')
        self.assertIn('不是可用图片', str(ctx.exception))

    def test_pixel_bomb_is_rejected_before_caching(self) -> None:
        # 7000x7000 = 49MP > 上传/解码上限（40MP）：压缩后只有几十 KB，单看体积完全正常，
        # 只能靠像素数识别。函数必须在返回前拒绝，不能交给下游解码。
        FETCH['payload'] = _png(7000, 7000)
        with self.assertRaises(RuntimeError) as ctx:
            download_sync('https://gallery.example/a.png')
        self.assertIn('不是可用图片', str(ctx.exception))

    def test_truncated_image_is_rejected(self) -> None:
        payload = _png(512, 512)
        # 截断结构损坏的图片：保证不会把半截文件写入磁盘缓存
        FETCH['payload'] = payload[: len(payload) // 3]
        with self.assertRaises(RuntimeError):
            download_sync('https://gallery.example/a.png')


class GalleryDownloadCacheTests(unittest.IsolatedAsyncioTestCase):
    """被拒的图不得进缓存：否则每次命中都重复失败，且永远不会重新下载。

    只断言「抛错」是不够的——抛错之后仍可能有别的路径把字节写盘。这里直接对
    落盘桩计数，同时用一张合法图确认「确实会写」，否则断言恒为真、形同虚设。
    """

    async def test_rejected_payload_is_never_written_to_cache(self) -> None:
        WRITES.clear()
        FETCH['payload'] = b'<html>upstream error</html>' * 100
        download_image = _load_download_image(download_sync)
        with self.assertRaises(RuntimeError):
            await download_image('https://gallery.example/a.png')
        self.assertEqual(WRITES, [], '坏图被写进了磁盘缓存')

    async def test_valid_payload_is_written_exactly_once(self) -> None:
        WRITES.clear()
        payload = _png(64, 64)
        FETCH['payload'] = payload
        download_image = _load_download_image(download_sync)
        self.assertEqual(await download_image('https://gallery.example/a.png'), payload)
        self.assertEqual(len(WRITES), 1, '合法图必须在返回前落盘一次')
        self.assertEqual(WRITES[0][2], payload)


if __name__ == '__main__':
    unittest.main()
