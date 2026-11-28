"""整数配置读取必须区分「未设置」与「填 0」。

`int(_cfg(key) or 默认)` 会把 0 当假值回落默认，导致「每日积分=0」「抢老婆免费」
「换老婆免费」在控制台改不出来。这条测试锁住 _cfg_int 的语义。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONSTANTS_PATH = ROOT / 'TodayWaifu' / 'constants.py'


def _load_cfg_int(values: dict[str, object]):
    """抽出 _cfg_int 并注入假的 _cfg。"""
    tree = ast.parse(CONSTANTS_PATH.read_text(encoding='utf-8-sig'))
    node = next(
        item
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == '_cfg_int'
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace: dict[str, object] = {'_cfg': lambda key: values.get(key)}
    exec(compile(module, str(CONSTANTS_PATH), 'exec'), namespace)  # noqa: S102
    return namespace['_cfg_int']


class CfgIntTests(unittest.TestCase):
    def test_explicit_zero_is_kept(self) -> None:
        # 关键回归点：0 必须原样返回，不能回落默认值
        cfg_int = _load_cfg_int({'k': 0})
        self.assertEqual(cfg_int('k', 20), 0)

    def test_zero_string_is_kept(self) -> None:
        # 控制台文本框可能存成字符串 "0"
        cfg_int = _load_cfg_int({'k': '0'})
        self.assertEqual(cfg_int('k', 20), 0)

    def test_empty_falls_back_to_default(self) -> None:
        for empty in (None, '', '   '):
            cfg_int = _load_cfg_int({'k': empty})
            self.assertEqual(cfg_int('k', 20), 20, f'{empty!r} 应回落默认值')

    def test_invalid_falls_back_to_default(self) -> None:
        cfg_int = _load_cfg_int({'k': 'abc'})
        self.assertEqual(cfg_int('k', 20), 20)

    def test_minimum_is_respected(self) -> None:
        # 次数上限不能用 0：minimum=1 时 0 会被抬到 1
        cfg_int = _load_cfg_int({'k': 0})
        self.assertEqual(cfg_int('k', 3, minimum=1), 1)

    def test_bool_false_still_respects_minimum(self) -> None:
        # 回归：bool 分支曾绕过 minimum，配置存成 False 时每日上限变 0，
        # `used >= 0` 恒真会让所有人都抢不了。
        cfg_int = _load_cfg_int({'k': False})
        self.assertEqual(cfg_int('k', 3, minimum=1), 1)

    def test_bool_true_is_one(self) -> None:
        cfg_int = _load_cfg_int({'k': True})
        self.assertEqual(cfg_int('k', 3, minimum=1), 1)

    def test_overflow_values_fall_back(self) -> None:
        # 回归：'inf' / '1e400' 曾抛 OverflowError 冒到命令层，写坏配置不该打挂指令
        for bad in ('inf', '1e400', '-inf'):
            cfg_int = _load_cfg_int({'k': bad})
            self.assertEqual(cfg_int('k', 20), 20, f'{bad} 应回落默认值')


if __name__ == '__main__':
    unittest.main()
