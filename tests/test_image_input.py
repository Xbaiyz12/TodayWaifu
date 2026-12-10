# 图片输入的准入契约：文件名与声明后缀都不构成类型证明，只有真实解码成功才算图片。
#
# 背景（a982e77「harden image input and atomic record writes」）：改动前 detect_image_suffix 仅比对
# 魔数前缀并信任来源后缀，read_image_bytes 也以 validate=False 解码、按扩展名接受输入，
# 于是「名字是 .png、内容不是图片」的载荷可以一路进入落盘与后续处理，直到 Pillow 在更
# 晚的环节抛错，故障点远离根因。该提交改为一律以 Pillow 实际解码判定，并在解码前按
# base64 长度预估拦截，避免为超限载荷分配整块解码缓冲。
#
# 因此本文件守护：三类来源（消息段 / image_list / image）合并去重且保持原序（顺序会影响
# 落盘命名）、缺少可选字段的事件按「无图片」处理（b36eaa8）、非图片载荷在读入阶段即被
# 拒绝、合法的 PNG/JPEG/WEBP 不被误杀，以及 image_hash_id 的取值保持向后兼容。
import ast
import base64
import unittest
import importlib.util
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / 'TodayWaifu' / 'image_input.py'


def _load_module():
    # 以独立模块名直接加载源码文件：插件模块依赖 gsuid_core，整包导入不可行；
    # 同时不写入 sys.modules，保证每个用例拿到的是未受前一用例影响的模块状态
    spec = importlib.util.spec_from_file_location('todaywaifu_image_input', MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError('cannot load image_input module')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ImageInputTests(unittest.TestCase):
    def test_collect_image_refs_deduplicates_in_original_order(self) -> None:
        # 同一张图可能在 content 与 image_list 中重复上报，去重是必需的；但顺序同样
        # 不可交换：调用方按出现次序落盘文件名，重排会让同一次上传得出不同结果
        image_input = _load_module()
        event = SimpleNamespace(
            content=[SimpleNamespace(type='image', data=' a '), SimpleNamespace(type='text', data='x')],
            image_list=['a', 'b'],
            image='c',
        )
        self.assertEqual(image_input.collect_image_refs(event), ('a', 'b', 'c'))

    def test_collect_image_refs_allows_missing_optional_event_fields(self) -> None:
        # b36eaa8：部分适配器上报的事件不含 image / image_list 字段，早先的属性直读会
        # 抛 AttributeError 并中断整条命令；缺字段须等价于「没有图片」而非报错
        image_input = _load_module()
        event = SimpleNamespace(content=[SimpleNamespace(type='image', data=' a ')])
        self.assertEqual(image_input.collect_image_refs(event), ('a',))

    def test_detect_image_suffix_rejects_signature_only_data(self) -> None:
        # 仅凭魔数前缀不足以证明载荷可用：必须以真实解码成功为准，否则截断或伪造的
        # 数据会被当作合法图片接受，错误推迟到下游才暴露
        image_input = _load_module()
        self.assertEqual(image_input.detect_image_suffix(b'\x89PNG\r\n\x1a\nrest', 'fake.jpg'), '')
        self.assertEqual(image_input.detect_image_suffix(b'RIFFxxxxWEBPrest', 'fake.jpg'), '')

    def test_read_image_bytes_rejects_encoded_payload_before_decode(self) -> None:
        # 超限载荷必须在解码前拦截。解码本身会一次性分配与载荷等长的缓冲，若先解码
        # 后判长度，max_bytes 对内存峰值不再具备约束力；此处以「b64decode 从未被调用」
        # 证明拦截确实发生在解码之前
        image_input = _load_module()
        encoded = 'base64://' + ('A' * 10000)
        with patch.object(image_input.base64, 'b64decode', side_effect=AssertionError):
            self.assertIsNone(image_input.read_image_bytes(encoded, 64))

    def test_read_image_bytes_validates_actual_image_not_extension(self) -> None:
        # 扩展名可由调用方任意伪造，因此两条输入路径（本地路径与 base64 引用）都必须
        # 以内容判定：声明为 png 而内容不是图片时一律拒绝，不允许任一入口放宽
        image_input = _load_module()
        self.assertIsNone(image_input.read_image_bytes('fake.png', 1024))
        self.assertIsNone(image_input.read_image_bytes('base64://' + base64.b64encode(b'not png').decode(), 1024))

    def test_read_image_bytes_preserves_valid_png_jpeg_webp(self) -> None:
        image_input = _load_module()
        # Use Pillow-generated fixtures to avoid relying on signature-only bytes.
        # 校验加严后最直接的风险是误杀合法输入，故对三种真实编码各验证一次，并断言
        # 返回后缀与实际格式一致：该后缀决定落盘文件名，错配会让后续读取找不到文件
        from io import BytesIO

        from PIL import Image

        for fmt, suffix in (('PNG', '.png'), ('JPEG', '.jpg'), ('WEBP', '.webp')):
            buf = BytesIO()
            Image.new('RGB', (2, 2), 'red').save(buf, format=fmt)
            encoded = 'base64://' + base64.b64encode(buf.getvalue()).decode()
            result = image_input.read_image_bytes(encoded, 1024 * 1024)
            self.assertIsNotNone(result)
            self.assertEqual(result[1], suffix)

    def test_image_hash_id_uses_filename_for_backward_compatibility(self) -> None:
        # 摘要取自文件名（不含目录）并截断为 8 位十六进制，该取值已随记录写入历史数据：
        # 摘要改取内容或纳入目录前缀都会让既有引用全部失效。此处的固定期望值即兼容契约，
        # 有意固化为常量以便任何改动都会立即失败
        image_input = _load_module()
        self.assertEqual(image_input.image_hash_id(Path('/tmp/example.png')), 'ca75a0b8')


class UploadImageTests(unittest.TestCase):
    """上传路径的准入：按原图保存，绝不重编码。

    直发图片会被平台压成几百 KB，而「引用一条消息里的图」拿到的往往是对方发出的
    原始文件——手机截图常见 2176x3840 的 PNG，20MB 起步。旧实现会在超限时把它压成
    长边 2560 的 JPEG 再入库，画质、透明通道与动画都被无声丢弃（用户视角就是
    「上传后变糊」）。现在的契约是：能安全解码且不超过体积上限的图片原样落盘，
    超过上限则整张拒收，由调用方计入失败。
    """

    def test_image_under_limits_is_byte_identical(self) -> None:
        # 上传即原图：返回的字节必须与源文件完全一致，不能有任何重编码
        image_input = _load_module()
        from io import BytesIO

        from PIL import Image

        buffer = BytesIO()
        Image.new('RGB', (40, 30), 'red').save(buffer, format='PNG')
        payload = buffer.getvalue()
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'small.png'
            path.write_bytes(payload)
            result = image_input.prepare_upload_image(str(path), 1024 * 1024)
        self.assertEqual(result, (payload, '.png'))

    def test_oversized_bytes_are_rejected_not_compressed(self) -> None:
        # 体积超限时宁可失败也不能偷偷压成 JPEG：压缩是有损的，且会让文件名后缀
        # 与用户上传的格式不一致，事后无从追溯
        image_input = _load_module()
        from io import BytesIO

        from PIL import Image

        buffer = BytesIO()
        Image.effect_noise((600, 600), 64).convert('RGB').save(buffer, format='PNG')
        payload = buffer.getvalue()
        self.assertGreater(len(payload), 40_000, '构造的样本必须确实超过上限')
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'big.png'
            path.write_bytes(payload)
            self.assertIsNone(image_input.prepare_upload_image(str(path), 40_000))

    def test_long_edge_is_kept_as_is(self) -> None:
        # 原图上传不再限制长边：800x200 的图体积很小，必须原样返回而不是被缩到 200
        image_input = _load_module()
        from io import BytesIO

        from PIL import Image

        buffer = BytesIO()
        Image.new('RGB', (800, 200), 'blue').save(buffer, format='PNG')
        payload = buffer.getvalue()
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'wide.png'
            path.write_bytes(payload)
            result = image_input.prepare_upload_image(str(path), 1024 * 1024)
        self.assertEqual(result, (payload, '.png'))

    def test_transparent_pixels_survive(self) -> None:
        # 旧实现把透明区合成到白底再转 JPEG；原图上传必须保留 alpha 与 PNG 格式
        image_input = _load_module()
        from io import BytesIO

        from PIL import Image

        buffer = BytesIO()
        Image.new('RGBA', (120, 120), (0, 0, 0, 0)).save(buffer, format='PNG')
        payload = buffer.getvalue()
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'alpha.png'
            path.write_bytes(payload)
            result = image_input.prepare_upload_image(str(path), 1024 * 1024)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result[1], '.png')
        with Image.open(BytesIO(result[0])) as opened:
            self.assertEqual(opened.getpixel((0, 0))[3], 0, '透明通道不得被填成白底')

    def test_pixel_bomb_is_rejected_before_decoding(self) -> None:
        # 像素远超上限时必须直接拒收：这类图连解码都会长时间占住 CPU 与内存
        image_input = _load_module()
        from io import BytesIO

        from PIL import Image

        buffer = BytesIO()
        Image.new('RGB', (300, 300), 'green').save(buffer, format='PNG')
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'wide.png'
            path.write_bytes(buffer.getvalue())
            original = image_input.UPLOAD_MAX_PIXELS
            image_input.UPLOAD_MAX_PIXELS = 100
            try:
                self.assertIsNone(image_input.prepare_upload_image(str(path), 1024 * 1024))
            finally:
                image_input.UPLOAD_MAX_PIXELS = original

    def test_non_image_and_missing_source_return_none(self) -> None:
        # 失败语义与 read_image_bytes 一致：调用方只需区分可用与不可用
        image_input = _load_module()
        with TemporaryDirectory() as tmp:
            broken = Path(tmp) / 'broken.png'
            broken.write_bytes(b'not an image')
            self.assertIsNone(image_input.prepare_upload_image(str(broken), 1024 * 1024))
            self.assertIsNone(image_input.prepare_upload_image(str(Path(tmp) / 'none.png'), 1024 * 1024))
        self.assertIsNone(image_input.prepare_upload_image('', 1024 * 1024))

    def test_truncated_http_response_is_swallowed(self) -> None:
        # 连接中途断开时 read() 抛 IncompleteRead（HTTPException，不属于 OSError）：
        # 不接住会一路冒到命令层，表现成「上传没反应」而不是「这张图失败」
        image_input = _load_module()
        from http.client import HTTPResponse, IncompleteRead

        class _BrokenResponse(HTTPResponse):
            def __init__(self) -> None:
                pass

            def read(self, _amt=None):  # noqa: ANN001
                raise IncompleteRead(b'partial', 1024)

            def close(self) -> None:
                pass

        with patch.object(image_input._NO_PROXY_OPENER, 'open', return_value=_BrokenResponse()):
            self.assertIsNone(image_input.prepare_upload_image('https://example.com/a.jpg', 64 * 1024 * 1024))


class ImageExtensionContractTests(unittest.TestCase):
    """扩展名白名单必须在三条路径上一致：识别、读取、上传。

    图库会下发 AVIF（Pillow 11+ 可解），constants.IMAGE_EXTENSIONS 决定「本地目录里
    哪些文件算图片」，image_input 则自己维护一份同名清单（本模块按文件路径被单独加载，
    无法 import 包内常量）。此前只改了 constants 那份，于是同一张 AVIF：图库下发的能
    抽到、能发出，用户自己上传的却被判「不是可用图片」，而且拒收文案不带原因。

    这类漂移不会报错、只会安静地少支持一种格式，故用一致性断言锁住两份清单。
    """

    @staticmethod
    def _avif_bytes() -> bytes:
        from io import BytesIO

        from PIL import Image

        if 'AVIF' not in Image.SAVE:
            raise unittest.SkipTest('当前 Pillow 未编译 AVIF 支持')
        buffer = BytesIO()
        Image.new('RGB', (16, 16), 'red').save(buffer, format='AVIF')
        return buffer.getvalue()

    def test_read_path_accepts_avif(self) -> None:
        # 识别与读取必须同时放行：只让 detect_image_suffix 认出而不让 read_image_bytes
        # 返回，结果仍是「上传失败」，用户看不到任何差别
        image_input = _load_module()
        payload = self._avif_bytes()
        self.assertEqual(image_input.detect_image_suffix(payload, 'a.avif'), '.avif')
        encoded = 'base64://' + base64.b64encode(payload).decode()
        result = image_input.read_image_bytes(encoded, 1024 * 1024)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result[1], '.avif')

    def test_upload_keeps_avif_bytes_unchanged(self) -> None:
        image_input = _load_module()
        payload = self._avif_bytes()
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.avif'
            path.write_bytes(payload)
            self.assertEqual(image_input.prepare_upload_image(str(path), 1024 * 1024), (payload, '.avif'))

    def test_extension_list_matches_constants(self) -> None:
        # 反向也测：constants 增删格式时，上传/读取入口必须同步，否则又是一半支持
        constants = (ROOT / 'TodayWaifu' / 'constants.py').read_text(encoding='utf-8-sig')
        declared: set[str] | None = None
        for node in ast.parse(constants).body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == 'IMAGE_EXTENSIONS' for target in node.targets
            ):
                declared = set(ast.literal_eval(node.value))
                break
        self.assertIsNotNone(declared, 'constants.py 里找不到 IMAGE_EXTENSIONS 字面量')
        self.assertEqual(_load_module().IMAGE_EXTENSIONS, declared)
