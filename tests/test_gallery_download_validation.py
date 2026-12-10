"""图库下载的内容校验契约：坏图与解压炸弹不得进入缓存或发送链路。

图库返回的字节不能直接当作图片使用。格式不在白名单、结构损坏，或像素数超过
`MAX_IMAGE_PIXELS` 时，`_download_image_sync` 必须在落盘前抛出 RuntimeError，
让发送层回退本地图片；否则坏字节会被 base64 后发进群里，超大图则会在解码时
占掉数百 MB 内存。

gallery.py 依赖 gsuid_core，测试环境无法整包导入，故沿用同目录其它测试的做法：
从源码抽出被测函数，注入桩后独立执行。校验函数 `detect_image_suffix` 从
image_input.py 独立加载，保证测的是真实实现而非替身。
"""

from __future__ import annotations

import io
import ast
import unittest
import importlib.util
from pathlib import Path
from urllib.error import URLError, HTTPError

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
GALLERY = ROOT / 'TodayWaifu' / 'gallery.py'
IMAGE_INPUT = ROOT / 'TodayWaifu' / 'image_input.py'

# 拉取桩的可变返回值：每个用例先改写它，再调用被测函数
FETCH = {'payload': b''}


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


def _load_download_sync():
    source = GALLERY.read_text(encoding='utf-8')
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == '_download_image_sync':
            harness = ast.Module(body=[node], type_ignores=[])
            namespace = {
                'HTTPError': HTTPError,
                'URLError': URLError,
                'TimeoutError': TimeoutError,
                'GalleryReason': _GalleryReason,
                'IMAGE_HTTP_TIMEOUT_SECONDS': 8,
                'MAX_IMAGE_RESPONSE_BYTES': 10 * 1024 * 1024,
                '_http_get_with_retry': lambda url, timeout=None, max_bytes=None: FETCH['payload'],
                '_auth_error_reason': lambda exc, what='': 'auth',
                'detect_image_suffix': detect_image_suffix,
            }
            exec(compile(harness, str(GALLERY), 'exec'), namespace)  # noqa: S102
            return namespace['_download_image_sync']
    raise AssertionError('gallery.py 里找不到 _download_image_sync')


download_sync = _load_download_sync()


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


if __name__ == '__main__':
    unittest.main()
