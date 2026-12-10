"""「我的积分」的行为契约：只查自己、只在群里、尊重积分总开关。

这三条都不是「写起来顺便」的细节，而是命令能不能用的边界：
- 私聊放行：本插件的记录都挂在群上下文，私聊里查到的数字没有对应群可言，容易让人
  误以为积分按群计算；
- 不判总开关：积分功能关闭后仍回「0 分」，用户会以为自己的积分被清了；
- 挂 pm：core 对权限不足是静默跳过，普通成员发出去只会看到「机器人没反应」。

余额回复里列出的「消耗方式」同样算契约：它是一条命令索引，写出一条不存在的命令等于
教用户发无效消息，写死金额则会在管理员改价后变成错误信息。因此这里同时校验「只列真实
存在的入口」与「金额来自配置」。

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


def _extract(names: tuple[str, ...], namespace: dict[str, object]) -> dict[str, object]:
    """抽出指定函数并去掉装饰器：装饰器依赖 gsuid_core 的 SV，测试环境没有。"""
    tree = ast.parse(MODULE.read_text(encoding='utf-8'))
    found: list[ast.AST] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            node.decorator_list = []
            found.append(node)
    missing = set(names) - {node.name for node in found}  # type: ignore[attr-defined]
    if missing:
        raise AssertionError(f'my_points.py 里找不到 {sorted(missing)}')
    exec(compile(ast.Module(body=found, type_ignores=[]), str(MODULE), 'exec'), namespace)  # noqa: S102
    return namespace


class MyPointsTests(unittest.IsolatedAsyncioTestCase):
    def _build(
        self,
        balance: object = 321,
        economy: bool = True,
        balance_error: Exception | None = None,
        *,
        specify: int = 100,
        reroll: int = 10,
        rob: int = 10,
        lock: int = 50,
        secondhand: int = 20,
        gain: int = 20,
        limit: int = 3,
    ):
        send = AsyncMock(return_value=[])
        get_balance = AsyncMock(side_effect=balance_error) if balance_error else AsyncMock(return_value=balance)
        namespace = _extract(
            ('_spend_hint', 'my_points'),
            {
                '_safe_send': send,
                '_get_balance': get_balance,
                'economy_enabled': lambda: economy,
                # 只认「指定老婆」这一个键：其它键走 default，与真实 _cfg_int 行为一致
                '_cfg_int': lambda key, default=0, minimum=0: specify if key == 'DailyWifeSpecifyCost' else default,
                'daily_points': lambda: gain,
                '_reroll_cost': lambda: reroll,
                '_rob_cost': lambda: rob,
                '_rob_daily_limit': lambda: limit,
                '_LOCK_WIFE_COST': lock,
                'SECONDHAND_GIFT_COST': secondhand,
            },
        )
        return namespace['my_points'], send, get_balance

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

    async def test_reply_lists_every_real_spend_path(self) -> None:
        """回复里的消耗清单必须完整，且不能出现没有实现的命令。

        文案一度写「可用于指定老婆、换老婆、抢老婆再抢」，后来又改成把「再抢老公/萝莉/
        正太」单列一行——两步都是错的：所有条目共用同一句「抢 X」，第 2 次起自动扣费，
        另立词表只是同一入口的第二写法，现已整体删除。这里锁住「不出现再抢」与四条
        真实扣费点，防止有人再把重复入口加回来并写进文案。
        """
        handler, send, _ = self._build()
        await handler(object(), self._event())
        text = send.await_args.args[1]

        for entry in ('指定老婆', '换老婆', '抢', '锁定老婆', '转送'):
            self.assertIn(entry, text, f'消耗清单漏了「{entry}」')
        self.assertNotIn('再抢', text, '已删除「再抢」命令，文案不能再宣传它')
        # 抢夺规则要写全：用户最常问的就是「第几次开始扣钱」「一天能抢几次」
        self.assertIn('第 1 次免费', text)
        self.assertIn('每天最多 3 次', text)

    async def test_amounts_follow_config(self) -> None:
        """金额必须现读配置：写死会在管理员改价后变成错误信息。"""
        handler, send, _ = self._build(specify=55, reroll=33, rob=7, lock=77, secondhand=9, gain=44, limit=5)
        await handler(object(), self._event())
        text = send.await_args.args[1]

        self.assertIn('指定老婆 55 分', text)
        self.assertNotIn('指定老婆 100', text)
        self.assertIn('换老婆 33 分', text)
        self.assertIn('抢 7 分/次', text)
        self.assertIn('每天最多 5 次', text)
        self.assertIn('锁定老婆 77 分', text)
        self.assertIn('别人送的老婆 9 分', text)
        # 每日产出也走配置，别写死 20
        self.assertIn('+44', text)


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
