"""战双图片落盘的返回契约。

回归 `TypeError: cannot unpack non-iterable WindowsPath object`：`_save_pgr_image`
标注返回 `tuple[Path, bool] | None`，但一度只 `return path`，导致「上传战双老婆图片」
在解包处直接抛错、整条命令无响应。此处真实调用该函数，锁住「成功时返回可解包的二元组」。
"""

import ast
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PGR_PATH = ROOT / 'TodayWaifu' / 'pgr.py'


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


# 一张最小 PNG：prepare_upload_image 靠魔数识别格式，内容不需要真实可解码
_PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01'
    b'\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
)


class SavePgrImageContractTests(unittest.TestCase):
    def _load(self, tmp: Path):
        namespace: dict[str, object] = {
            'Path': Path,
            'logger': type('L', (), {'info': staticmethod(lambda _m: None)})(),
            'LOG_PREFIX': '[test]',
            'UPLOAD_IMAGE_MAX_BYTES': 8 * 1024 * 1024,
            'prepare_upload_image': lambda source, limit: (source, '.png', False),
            '_unique_pgr_image_path': lambda role_dir, suffix, index: role_dir / f'{index}{suffix}',
        }
        return _extract('_save_pgr_image', namespace)

    def test_success_returns_unpackable_pair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            role_dir = Path(directory)
            save = self._load(role_dir)
            result = save(role_dir, _PNG, 1)
            # 调用方写的是 `path, shrunk = result`，返回单值就会整条命令崩掉
            self.assertIsNotNone(result)
            path, shrunk = result
            self.assertEqual(path, role_dir / '1.png')
            self.assertFalse(shrunk)
            self.assertTrue(path.is_file())

    def test_failure_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            role_dir = Path(directory)
            namespace: dict[str, object] = {
                'Path': Path,
                'logger': type('L', (), {'info': staticmethod(lambda _m: None)})(),
                'LOG_PREFIX': '[test]',
                'UPLOAD_IMAGE_MAX_BYTES': 8 * 1024 * 1024,
                'prepare_upload_image': lambda source, limit: None,
                '_unique_pgr_image_path': lambda role_dir, suffix, index: role_dir / f'{index}{suffix}',
            }
            save = _extract('_save_pgr_image', namespace)
            # 非图片来源必须返回 None 让调用方计入失败，而不是抛错中断整批
            self.assertIsNone(save(role_dir, 'not-an-image', 1))


if __name__ == '__main__':
    unittest.main()
