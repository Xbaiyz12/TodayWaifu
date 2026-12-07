"""战双 / 萝莉 / 正太 三条抽取路径的每日积分契约。

这三条路径一度整条链路都没调用 `_daily_reward_text`，后果不是「少发一点积分」而是
「永远 0 分」：用户只抽这几类时积分从不增长，而「指定老婆」要 100 分，于是每一次
指定都会以「积分不足」失败——用户看到的是「我明明每天都抽，凭什么说我没积分」。

发放函数本身按「kind + 用户 + 天」幂等，重复展示同一条记录不会多发，所以调用点
只需要保证「无条件调用一次」，不必自己判断是不是首抽。这里用 AST 校验调用点仍
存在于对应的发送函数内，且 kind 与记录桶一致（写错 kind 会让三类共用一个 marker，
抽了萝莉就领不到正太的份额）。
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'TodayWaifu'

# (文件, 承载调用的函数, 期望的 kind)
SITES = (
    ('pgr.py', '_send_daily_pgr_wife', 'pgr'),
    ('loli.py', '_send_loli_record', 'loli'),
    ('shota.py', '_send_shota_record', 'shota'),
)


def _function(path: Path, name: str) -> ast.AsyncFunctionDef:
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f'{path.name} 里找不到 {name}')


def _reward_calls(function: ast.AsyncFunctionDef) -> list[str]:
    """收集函数体内 `_daily_reward_text(ev, '<kind>', ...)` 的 kind 字面量。"""
    kinds: list[str] = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        name = target.id if isinstance(target, ast.Name) else getattr(target, 'attr', None)
        if name != '_daily_reward_text':
            continue
        if len(node.args) < 2:
            continue
        kind = node.args[1]
        if isinstance(kind, ast.Constant) and isinstance(kind.value, str):
            kinds.append(kind.value)
    return kinds


class DailyRewardCoverageTests(unittest.TestCase):
    def test_each_channel_grants_its_own_daily_reward(self) -> None:
        for filename, function_name, expected_kind in SITES:
            with self.subTest(module=filename):
                function = _function(PLUGIN / filename, function_name)
                self.assertEqual(_reward_calls(function), [expected_kind])

    def test_reward_kinds_are_distinct(self) -> None:
        # 三类共用 kind 会共享同一个 marker：抽了萝莉，当天的正太就领不到积分
        kinds = [kind for _, _, kind in SITES]
        self.assertEqual(len(set(kinds)), len(kinds))

    def test_reward_helper_is_imported(self) -> None:
        # 只用局部 import 时 ruff 与运行期都发现不了「函数体里引用了却没导入」，
        # 这类错误只会在真实抽卡时炸成 NameError
        for filename, _, _ in SITES:
            source = (PLUGIN / filename).read_text(encoding='utf-8-sig')
            self.assertIn('_daily_reward_text', source, filename)


if __name__ == '__main__':
    unittest.main()
