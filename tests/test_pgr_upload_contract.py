"""战双图片落盘的返回契约。

回归 `TypeError: cannot unpack non-iterable WindowsPath object`：`_save_pgr_image`
一度标注返回 `tuple[Path, bool] | None` 却只 `return path`，导致「上传战双老婆图片」
在解包处直接抛错、整条命令无响应。

上传改为「原图保存、不压缩」后返回值简化为 `Path | None`，此处真实调用该函数，
锁住「成功时返回落盘路径、失败时返回 None」。
"""

import ast
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PGR_PATH = ROOT / 'TodayWaifu' / 'pgr.py'

# 一张最小 PNG：prepare_upload_image 靠魔数识别格式，内容不需要真实可解码
_PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01'
    b'\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
)


def _extract(name: str, namespace: dict[str, object]) -> object:
    tree = ast.parse(PGR_PATH.read_text(encoding='utf-8-sig'))
    node = next(
        item
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(PGR_PATH), 'exec'), namespace)  # noqa: S102
    return namespace[name]


class SavePgrImageContractTests(unittest.TestCase):
    def _namespace(self, prepared) -> dict[str, object]:
        return {
            'Path': Path,
            'logger': type('L', (), {'info': staticmethod(lambda _m: None)})(),
            'LOG_PREFIX': '[test]',
            'upload_image_max_bytes': lambda: 8 * 1024 * 1024,
            'prepare_upload_image': lambda source, limit: prepared,
            '_unique_pgr_image_path': lambda role_dir, suffix, index: role_dir / f'{index}{suffix}',
        }

    def test_success_returns_written_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            role_dir = Path(directory)
            save = _extract('_save_pgr_image', self._namespace((_PNG, '.png')))
            path = save(role_dir, _PNG, 1)
            self.assertEqual(path, role_dir / '1.png')
            self.assertTrue(path.is_file())
            # 落盘内容必须与读到的原图字节一致：上传不做任何压缩
            self.assertEqual(path.read_bytes(), _PNG)

    def test_failure_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            role_dir = Path(directory)
            save = _extract('_save_pgr_image', self._namespace(None))
            # 非图片来源必须返回 None 让调用方计入失败，而不是抛错中断整批
            self.assertIsNone(save(role_dir, 'not-an-image', 1))


if __name__ == '__main__':
    unittest.main()
