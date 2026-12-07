"""上传图片的接收阈值：按原图保存，只拦「大到无法安全处理」的输入。

背景：2026-09-27 一次「上传战双老婆图片 赛琳娜」6 张图里 3 张失败——1 张撞体积上限，
2 张超宽壁纸（13670x7215 / 8681x4134）撞像素上限。

契约（2026-12 变更）：`prepare_upload_image` **不再压缩、缩放或转码**，用户传什么就存
什么；体积上限只决定「多大的原图允许入库」，超出即整张拒收。像素上限仍用独立的
`UPLOAD_MAX_PIXELS` 防解压炸弹；`detect_image_suffix` 与 `read_image_bytes` 默认按
严格的 `MAX_IMAGE_PIXELS`，供图库与发送路径使用。
"""

import ast
import tempfile
import unittest
import importlib.util
from types import ModuleType
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'TodayWaifu'
IMAGE_INPUT = PACKAGE / 'image_input.py'
CONSTANTS = PACKAGE / 'constants.py'

# 该模块只依赖 Pillow 与标准库，可独立加载，无需拉起整个包
UPLOAD_BYTES = 32 * 1024 * 1024


def _load_image_input() -> ModuleType:
    spec = importlib.util.spec_from_file_location('twf_image_input_under_test', IMAGE_INPUT)
    if spec is None or spec.loader is None:
        raise AssertionError('无法加载 image_input 模块')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _constant_value(name: str) -> int:
    """从 constants.py 的顶层赋值取出数值（只接受字面量算术表达式）。

    直接断言源码里的字符串会把「格式化写法」也锁死；取值后再比数值，
    改的是默认值本身才失败。
    """
    tree = ast.parse(CONSTANTS.read_text(encoding='utf-8-sig'))
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id == name:
            return eval(compile(ast.Expression(node.value), str(CONSTANTS), 'eval'), {}, {})  # noqa: S307
    raise AssertionError(f'{name} 未在 constants.py 中定义')


def _upload_call_passes_config_limits(path: Path) -> bool:
    """判定文件是否用配置值作上传体积上限。

    只看源码里出没出现 `upload_image_max_bytes` 会被 import 行满足，故按 AST 检查：
    文件里必须有该函数的调用，且每处 `prepare_upload_image` 的第二个实参都不是
    硬编码常量（允许直接调用，也允许先取到局部变量再传入）。
    """
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    configured = any(
        isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'upload_image_max_bytes'
        for node in ast.walk(tree)
    )
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and len(node.args) >= 2
        and (getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)) == 'prepare_upload_image'
    ]
    if not configured or not calls:
        return False
    return all(not isinstance(call.args[1], ast.Constant) for call in calls)


def _load_upload_limit(configured: int):
    """从 constants.py 抽出 upload_image_max_bytes 并注入配置桩。

    constants 依赖 gsuid_core 无法整包导入，故只编译这一个函数；它引用到的
    `_cfg_int` 与两个常量由调用方注入。
    """
    tree = ast.parse(CONSTANTS.read_text(encoding='utf-8-sig'))
    node = next(
        item
        for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == 'upload_image_max_bytes'
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        'UPLOAD_IMAGE_MAX_BYTES': _constant_value('UPLOAD_IMAGE_MAX_BYTES'),
        '_UPLOAD_IMAGE_MAX_MB_CEILING': _constant_value('_UPLOAD_IMAGE_MAX_MB_CEILING'),
        '_cfg_int': lambda key, default=0, minimum=0: configured,
    }
    exec(compile(module, str(CONSTANTS), 'exec'), namespace)  # noqa: S102
    return namespace['upload_image_max_bytes']


class UploadLimitConfigTests(unittest.TestCase):
    """配置值的边界：0/非法回落默认，离谱值必须被硬顶夹住。"""

    def test_zero_or_invalid_falls_back_to_default(self) -> None:
        # 0 在界面上是「填坏了」而不是「不限制」：无上限会让取图按 GB 预分配缓冲
        self.assertEqual(_load_upload_limit(0)(), _constant_value('UPLOAD_IMAGE_MAX_BYTES'))

    def test_configured_value_is_honored(self) -> None:
        self.assertEqual(_load_upload_limit(128)(), 128 * 1024 * 1024)

    def test_absurd_value_is_clamped_to_ceiling(self) -> None:
        # 手改 config.json 可以绕过界面的 max=512，这里必须再夹一次
        ceiling = _constant_value('_UPLOAD_IMAGE_MAX_MB_CEILING')
        self.assertEqual(_load_upload_limit(100_000)(), ceiling * 1024 * 1024)


class UploadLimitContractTests(unittest.TestCase):
    def test_upload_pixel_limit_is_laxer_than_the_strict_one(self) -> None:
        module = _load_image_input()
        self.assertGreater(
            module.UPLOAD_MAX_PIXELS,
            module.MAX_IMAGE_PIXELS,
            '上传上限必须比图库/发送路径更宽松，否则超宽壁纸照样传不上来',
        )

    def test_upload_byte_limit_defaults_to_64mb(self) -> None:
        self.assertEqual(_constant_value('UPLOAD_IMAGE_MAX_BYTES'), 64 * 1024 * 1024)
        # 上限必须可调：原图不做压缩，用户只能通过调大这个上限来接受更大的图
        config = (ROOT / 'config_default.py').read_text(encoding='utf-8')
        self.assertIn("'DailyWifeUploadImageMaxMB'", config)
        self.assertIn('upload_image_max_bytes', CONSTANTS.read_text(encoding='utf-8'))

    def test_every_upload_entrypoint_passes_the_upload_limits(self) -> None:
        for name in ('custom_role.py', 'loli.py', 'pgr.py', 'review.py'):
            path = PACKAGE / name
            self.assertTrue(
                _upload_call_passes_config_limits(path),
                f'{name} 的 prepare_upload_image 第二个实参必须是 upload_image_max_bytes()',
            )

    def test_no_entrypoint_compresses_uploaded_images(self) -> None:
        # 上传按原图保存：这条契约靠「不再出现压缩分支」保证，故源码层面直接锁死
        module_source = IMAGE_INPUT.read_text(encoding='utf-8')
        for token in ('_shrink_upload_image', 'UPLOAD_MAX_EDGE', 'UPLOAD_JPEG_QUALITIES'):
            self.assertNotIn(token, module_source, f'上传路径仍在压缩图片：{token}')

    def test_detect_suffix_accepts_a_wider_limit(self) -> None:
        """2000 万像素：默认（图库路径）拒绝，显式放宽后通过。"""
        module = _load_image_input()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'wide.jpg'
            Image.new('RGB', (5000, 4000), (12, 34, 56)).save(path, 'JPEG', quality=85)
            data = path.read_bytes()
            self.assertEqual(
                module.detect_image_suffix(data, str(path)),
                '',
                '默认参数必须保持严格，图库/发送路径不能被放宽',
            )
            self.assertEqual(
                module.detect_image_suffix(data, str(path), module.UPLOAD_MAX_PIXELS),
                '.jpg',
                '上传路径应接受超宽幅面',
            )

    def test_prepare_upload_image_keeps_the_original_bytes(self) -> None:
        """超宽原图应原样落盘：既不拒收，也不被重编码。"""
        module = _load_image_input()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'wide.jpg'
            Image.new('RGB', (5000, 4000), (12, 34, 56)).save(path, 'JPEG', quality=85)
            payload = path.read_bytes()
            prepared = module.prepare_upload_image(str(path), UPLOAD_BYTES)
            self.assertEqual(
                prepared,
                (payload, '.jpg'),
                '上传必须返回与源文件完全一致的原图字节',
            )

    def test_upload_still_blocks_an_insane_pixel_count(self) -> None:
        """放宽不等于取消：仍然要拦住远超上传上限的尺寸（防解压炸弹）。"""
        module = _load_image_input()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'huge.jpg'
            Image.new('RGB', (12000, 12000), (12, 34, 56)).save(path, 'JPEG', quality=60)
            self.assertIsNone(
                module.prepare_upload_image(str(path), UPLOAD_BYTES),
                '1.44 亿像素超过上传上限，必须拒绝',
            )


if __name__ == '__main__':
    unittest.main()
