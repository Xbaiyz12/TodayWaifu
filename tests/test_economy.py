"""好感度与积分机制的核心行为测试。

覆盖点：好感度以 80 为基准、正负对称且修正封顶 ±20%、空角色名不建记录、免费消耗不校验余额。
这些是本次新增机制的对外契约，缺失会导致「玩久了抢不动」或「0 分无法抢第一次」。
"""

import ast
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
FAVOR_PATH = ROOT / 'TodayWaifu' / 'favor.py'
ROB_PATH = ROOT / 'TodayWaifu' / 'rob.py'
POINTS_PATH = ROOT / 'TodayWaifu' / 'points.py'


def _extract_function(path: Path, name: str, namespace: dict[str, object]) -> object:
    """从源码抽取单个顶层函数并注入依赖后执行。"""
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    node = next(
        item
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


def _favor_namespace() -> dict[str, object]:
    """执行 favor.py 中除数据库导入以外的全部顶层代码，直接检验档位表本身。

    仅抽取单个函数不够：档位表 `_FAVOR_TIERS` 与 `FavorDefense` 都是模块级定义，
    必须一起执行，否则测到的是一份与线上不同的表。
    """
    tree = ast.parse(FAVOR_PATH.read_text(encoding='utf-8-sig'))
    body = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == '__future__':
            body.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        else:
            body.append(node)
    module = ast.Module(body=body, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace: dict[str, object] = {
        'dataclass': dataclass,
        '_cfg': lambda _key: None,
        'DEFAULT_FAVOR': 80,
        'DailyWifeFavor': type('FakeFavor', (), {}),
    }
    exec(compile(module, str(FAVOR_PATH), 'exec'), namespace)
    return namespace


class FavorDefenseTests(unittest.TestCase):
    def test_baseline_80_is_neutral(self) -> None:
        favor_defense = _favor_namespace()['favor_defense']
        # 所有角色对所有人默认 80：这一档不加不减，抢夺成功率等于配置值
        self.assertEqual(favor_defense(80).rate_delta, 0.0)
        self.assertIn('相安无事', favor_defense(80).summary)

    def test_tiers_are_symmetric_around_baseline(self) -> None:
        favor_defense = _favor_namespace()['favor_defense']
        # 每 20 点一档、每档 5%，正负两侧镜像：+20 与 -20 的修正大小相同、方向相反
        self.assertEqual(favor_defense(100).rate_delta, -0.05)
        self.assertEqual(favor_defense(60).rate_delta, 0.05)
        self.assertEqual(favor_defense(101).rate_delta, -0.10)
        self.assertEqual(favor_defense(59).rate_delta, 0.10)

    def test_higher_favor_never_eases_the_rob(self) -> None:
        favor_defense = _favor_namespace()['favor_defense']
        values = (0, 19, 21, 40, 41, 59, 60, 61, 79, 80, 81, 100, 101, 120, 140, 161, 400)
        deltas = [favor_defense(favor).rate_delta for favor in values]
        # 单调不增：好感只会让抢夺更难，不会出现「好感涨了反而更好抢」的档位错位
        self.assertEqual(deltas, sorted(deltas, reverse=True))

    def test_delta_never_exceeds_20_percent(self) -> None:
        favor_defense = _favor_namespace()['favor_defense']
        # 这是对外承诺的硬上限：好感度再高也不会出现「抢不动」，再低也不会必中
        for favor in (0, 1, 80, 10**6, -999, None, 'abc'):
            delta = favor_defense(favor).rate_delta
            self.assertGreaterEqual(delta, -0.2)
            self.assertLessEqual(delta, 0.2)

    def test_negative_or_invalid_favor_falls_back_to_zero(self) -> None:
        favor_defense = _favor_namespace()['favor_defense']
        # 脏数据（负数/None/字符串）不得抛错，一律按最低好感度处理
        self.assertEqual(favor_defense(-30).favor, 0)
        self.assertEqual(favor_defense(None).favor, 0)
        self.assertEqual(favor_defense('abc').favor, 0)

    def test_rate_text_keeps_sign_and_direction(self) -> None:
        favor_defense = _favor_namespace()['favor_defense']
        # 提示文案直接复用这两个字段，符号写错会让玩家误判该不该动手
        self.assertEqual(favor_defense(80).rate_text, '0%')
        self.assertEqual(favor_defense(0).rate_text, '+20%')
        self.assertEqual(favor_defense(200).rate_text, '-20%')
        self.assertIn('死心塌地', favor_defense(200).summary)


class RobEffectiveRateTests(unittest.TestCase):
    """抢夺成功率 = 基础值 + 好感度修正：80 点必须原封不动等于基础值。"""

    BASE = 0.5

    def _rate(self, favor: int) -> float:
        favor_defense = _favor_namespace()['favor_defense']
        namespace = {
            'FavorDefense': object,
            '_rob_success_rate': lambda _kind: self.BASE,
            '_ROB_MIN_RATE': 0.05,
            '_ROB_MAX_RATE': 0.95,
        }
        fn = _extract_function(ROB_PATH, '_rob_effective_rate', namespace)
        return fn('wife', favor_defense(favor))

    def test_baseline_80_changes_nothing(self) -> None:
        # 用户要求：80 点不加不减，只有低于或高于 80 才加减概率
        self.assertAlmostEqual(self._rate(80), self.BASE)

    def test_only_deviation_from_80_moves_the_rate(self) -> None:
        self.assertAlmostEqual(self._rate(79), self.BASE + 0.05)
        self.assertAlmostEqual(self._rate(81), self.BASE - 0.05)
        self.assertAlmostEqual(self._rate(0), self.BASE + 0.20)
        self.assertAlmostEqual(self._rate(200), self.BASE - 0.20)


class FavorStorageTests(unittest.IsolatedAsyncioTestCase):
    def _add_favor(self) -> AsyncMock:
        namespace = {
            'DailyWifeFavor': type('FakeFavor', (), {'add_favor': AsyncMock(return_value=7)}),
            'FAVOR_BASELINE': 80,
        }
        return _extract_function(FAVOR_PATH, 'add_role_favor', namespace)

    async def test_empty_role_name_is_ignored(self) -> None:
        fn = self._add_favor()
        # 萝莉/正太没有角色名，不能因此建出空键的记录
        self.assertEqual(await fn('u1', 'onebot', '', -10), 80)


class PointsTests(unittest.IsolatedAsyncioTestCase):
    async def test_free_cost_skips_balance_check(self) -> None:
        namespace: dict[str, object] = {'DailyWifePoints': type('Fake', (), {})}
        spend = _extract_function(POINTS_PATH, '_spend_points', namespace)
        # 免费次数不该触发余额校验，否则 0 分用户连第一次抢都不行
        self.assertTrue(await spend('u1', 'onebot', 0))
        self.assertTrue(await spend('u1', 'onebot', -5))


if __name__ == '__main__':
    unittest.main()
