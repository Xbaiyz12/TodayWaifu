"""「我的积分」的行为契约：只查自己、只在群里、尊重积分总开关。

这三条都不是「写起来顺便」的细节，而是命令能不能用的边界：
- 私聊放行：本插件的记录都挂在群上下文，私聊里查到的数字没有对应群可言，容易让人
  误以为积分按群计算；
- 不判总开关：积分功能关闭后仍回「0 分」，用户会以为自己的积分被清了；
- 挂 pm：core 对权限不足是静默跳过，普通成员发出去只会看到「机器人没反应」。

因此本文件用真实处理器 + 桩跑行为，而不是比对源码文本。
"""

from __future__ import annotations

import ast
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / 'TodayWaifu' / 'my_points.py'
SHARED = ROOT / 'TodayWaifu' / 'shared.py'
USER = '20001'


def _extract_handler(namespace: dict[str, object]):
    """抽出处理器并去掉装饰器：装饰器依赖 gsuid_core 的 SV，测试环境没有。"""
    tree = ast.parse(MODULE.read_text(encoding='utf-8'))
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'my_points':
            node.decorator_list = []
            harness = ast.Module(body=[node], type_ignores=[])
            exec(compile(harness, str(MODULE), 'exec'), namespace)  # noqa: S102
            return namespace['my_points']
    raise AssertionError('my_points.py 里找不到 my_points')


class MyPointsTests(unittest.IsolatedAsyncioTestCase):
    def _build(self, balance: object = 321, economy: bool = True, balance_error: Exception | None = None):
        send = AsyncMock(return_value=[])
        get_balance = AsyncMock(side_effect=balance_error) if balance_error else AsyncMock(return_value=balance)
        handler = _extract_handler(
            {
                '_safe_send': send,
                '_get_balance': get_balance,
                'economy_enabled': lambda: economy,
            }
        )
        return handler, send, get_balance

    def _event(self, group_id: str | None = '100') -> SimpleNamespace:
        return SimpleNamespace(group_id=group_id, user_id=USER, bot_id='onebot')

    async def test_reports_own_balance_in_group(self) -> None:
        handler, send, get_balance = self._build(balance=321)
        await handler(object(), self._event())

        get_balance.assert_awaited_once_with(USER, 'onebot')
        text = send.await_args.args[1]
        self.assertIn('你当前的积分：321', text)
        # 余额是按「用户 × 机器人」存的，跨群共用：文案要说清，否则用户换群看到同一个数
        # 会以为串号
        self.assertIn('跨群共用', text)

    async def test_private_chat_is_refused_without_querying(self) -> None:
        handler, send, get_balance = self._build()
        await handler(object(), self._event(group_id=None))

        get_balance.assert_not_awaited()
        self.assertIn('只能在群里用', send.await_args.args[1])

    async def test_closed_economy_says_so_instead_of_zero(self) -> None:
        # 功能关闭时若照常查库并回「0 分」，用户会以为积分被清空
        handler, send, get_balance = self._build(economy=False)
        await handler(object(), self._event())

        get_balance.assert_not_awaited()
        self.assertIn('已关闭', send.await_args.args[1])

    async def test_database_failure_is_told_to_the_user(self) -> None:
        # _get_balance 已把库异常收敛成用户可读的 RuntimeError；处理器必须转达，
        # 否则异常冒到 SV 层会被吞成「命令无响应」
        error = RuntimeError('查询积分失败，请稍后再试')
        handler, send, _ = self._build(balance_error=error)
        await handler(object(), self._event())

        self.assertEqual(send.await_args.args[1], str(error))

    async def test_zero_balance_is_reported_as_zero(self) -> None:
        # 0 是合法余额（新用户），不能被当成「没有记录」而显示成占位符
        handler, send, _ = self._build(balance=0)
        await handler(object(), self._event())
        self.assertIn('你当前的积分：0', send.await_args.args[1])


class PointsSVAccessTests(unittest.TestCase):
    def test_sv_is_not_guarded_by_pm(self) -> None:
        """查询 SV 不能挂 pm：core 对权限不足是静默跳过，普通成员会以为机器人坏了。"""
        tree = ast.parse(SHARED.read_text(encoding='utf-8-sig'))
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not any(isinstance(target, ast.Name) and target.id == 'points_view_sv' for target in node.targets):
                continue
            call = node.value
            self.assertIsInstance(call, ast.Call, 'points_view_sv 不是一次 SV(...) 调用')
            keywords = {keyword.arg for keyword in call.keywords}
            self.assertNotIn('pm', keywords, 'points_view_sv 挂了 pm，普通成员将收不到任何响应')
            return
        raise AssertionError('shared.py 里找不到 points_view_sv 声明')
