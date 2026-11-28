"""二手老婆的抢夺契约：抢来的可以被再次抢走，别人送的与补偿的不行。

所守护的故障：`_is_secondhand_wife` 最初把「抢来」也算作「到手即终结」，于是群里第一个
抢到的人能长期占坑，同一条记录再也不流动。玩家要求抢来的老婆能继续易手，判定因此拆成
两个谓词：
- `_is_secondhand_wife`：仍是二手（送人时要加钱），但不再阻止抢夺；
- `_is_untouchable_wife`：真正抢不动的，只有别人送的与补偿发放的。

daily_store.py 依赖 gsuid_core，这里只抽取三个纯函数执行 + 对 rob.py 做 AST 断言：
「哪一类记录能被抢」的语义既要有行为断言，也要锁住调用点用的是哪一个谓词。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STORE_PATH = ROOT / 'TodayWaifu' / 'daily_store.py'
ROB_PATH = ROOT / 'TodayWaifu' / 'rob.py'

_PREDICATES = ('_wife_origin', '_is_secondhand_wife', '_is_untouchable_wife')


def _predicate_namespace() -> dict[str, object]:
    """执行 daily_store.py 里三个纯判定函数（不触发 gsuid_core 导入）。"""
    tree = ast.parse(STORE_PATH.read_text(encoding='utf-8-sig'))
    body = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in _PREDICATES
    ]
    module = ast.Module(body=body, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace: dict[str, object] = {}
    exec(compile(module, str(STORE_PATH), 'exec'), namespace)
    return namespace


class SecondhandPredicateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ns = _predicate_namespace()

    def test_robbed_record_is_still_robbable(self) -> None:
        robbed = {'name': '露西亚', 'stolen_from': 'u1'}
        # 抢来的仍是「二手」（送人要加钱），但抢不动名单里没有它
        self.assertTrue(self.ns['_is_secondhand_wife'](robbed))
        self.assertFalse(self.ns['_is_untouchable_wife'](robbed))

    def test_gifted_and_safe_records_are_locked(self) -> None:
        gifted = {'name': '露西亚', 'gifted_from': 'u1'}
        safe = {'name': '露西亚', 'safe': True}
        for record in (gifted, safe):
            self.assertTrue(self.ns['_is_untouchable_wife'](record))

    def test_self_drawn_record_is_robbable(self) -> None:
        record = {'name': '露西亚'}
        self.assertFalse(self.ns['_is_secondhand_wife'](record))
        self.assertFalse(self.ns['_is_untouchable_wife'](record))

    def test_chain_robbery_keeps_only_the_latest_origin(self) -> None:
        # A→B 抢来后再被 C 抢走：记录只应指向本次来源，不会因为「上一手也是抢的」被判死
        rewritten = {'name': '露西亚', 'stolen_from': 'B', 'stolen_by': 'C'}
        self.assertEqual(self.ns['_wife_origin'](rewritten), 'robbed')
        self.assertFalse(self.ns['_is_untouchable_wife'](rewritten))


class RobUsesUntouchablePredicateTests(unittest.TestCase):
    def test_rob_checks_untouchable_not_secondhand(self) -> None:
        tree = ast.parse(ROB_PATH.read_text(encoding='utf-8-sig'))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, 'id', '') == '_is_untouchable_wife'
        ]
        # 免费路径与「再抢」付费路径各一处：漏掉任一处，二手拦截就会在另一条路上复活
        self.assertEqual(len(calls), 2)

    def test_rob_no_longer_imports_secondhand_predicate(self) -> None:
        tree = ast.parse(ROB_PATH.read_text(encoding='utf-8-sig'))
        imported = {
            alias.name
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module == 'shared'
            for alias in node.names
        }
        # 旧谓词若还挂在 rob 的导入表里，说明某条分支仍在用它拦截抢来的记录
        self.assertIn('_is_untouchable_wife', imported)
        self.assertNotIn('_is_secondhand_wife', imported)


if __name__ == '__main__':
    unittest.main()
