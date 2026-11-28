"""换老婆的状态复核契约：删除记录必须发生在 `_daily_context_lock` 内，且复合失败要退分。

所守护的故障：扣费与删除之间的窗口里，老婆可能被抢走或被送出。旧实现扣完分就直接删记录，
于是被抢的人可以花积分把「被抢」状态连同 stolen_by 留痕一起抹掉，重抽一个全新的老婆，
绕过「被抢后只能补偿重抽一次」的限制。

本文件不执行被测代码（divorce.py 依赖 gsuid_core），只做 AST 结构断言：这类「某调用必须
位于某个临界区内」的约束无法从运行时行为稳定观测，用静态形式锁定更直接。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIVORCE_PATH = ROOT / 'TodayWaifu' / 'divorce.py'


def _reroll_function() -> ast.AsyncFunctionDef:
    tree = ast.parse(DIVORCE_PATH.read_text(encoding='utf-8-sig'))
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == '_send_reroll_wife'
    )


def _lock_blocks(fn: ast.AsyncFunctionDef) -> list[ast.AsyncWith]:
    """取出函数内所有以 `_daily_context_lock(...)` 为上下文的 async with 块。"""
    blocks = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.AsyncWith):
            continue
        for item in node.items:
            call = item.context_expr
            if isinstance(call, ast.Call) and getattr(call.func, 'id', '') == '_daily_context_lock':
                blocks.append(node)
    return blocks


class RerollRecheckTests(unittest.TestCase):
    def test_delete_is_guarded_by_context_lock(self) -> None:
        fn = _reroll_function()
        deletes = [
            node
            for node in ast.walk(fn)
            if isinstance(node, ast.Call)
            and getattr(node.func, 'id', '') == '_save_daily_records'
            and any(keyword.arg == 'deletes' for keyword in node.keywords)
        ]
        # 只应存在一处删除调用：删两次意味着锁内外各删一次，复核形同虚设
        self.assertEqual(len(deletes), 1)
        delete = deletes[0]

        guarded = any(
            any(inner is delete for inner in ast.walk(block)) for block in _lock_blocks(fn)
        )
        self.assertTrue(guarded, '删除每日记录必须发生在 _daily_context_lock 内')

    def test_state_is_rechecked_inside_the_lock(self) -> None:
        fn = _reroll_function()
        blocks = _lock_blocks(fn)
        self.assertTrue(blocks, '换老婆缺少临界区')
        # 锁内必须重新读状态：只沿用锁外读到的 current，等于没有复核
        rechecked = any(
            isinstance(node, ast.Call) and getattr(node.func, 'id', '') == '_wife_state'
            for block in blocks
            for node in ast.walk(block)
        )
        self.assertTrue(rechecked, '锁内必须重新校验老婆状态')

    def test_failed_recheck_refunds_points(self) -> None:
        source = DIVORCE_PATH.read_text(encoding='utf-8-sig')
        # 复核不通过时退分：否则用户为一次没有生效的操作付费
        self.assertIn('_add_points(ev.user_id, ev.bot_id, _reroll_cost())', source)


if __name__ == '__main__':
    unittest.main()
