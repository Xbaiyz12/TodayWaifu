"""每日奖励的发放标记必须跨群共享：同一个人当天只发一份。

标记曾落在「群上下文」里，而每日记录以 (日期, bot, 群) 分片存储，于是「每人每天首次」
实际变成了「每人每群首次」：同一个人换着群抽三次就能领三份积分。

这里跑真实的 `_grant_daily_reward`，用一个按 (日期, bot, 分区) 存取的内存表模拟记录层。
断言的是「换一个群之后是否还发」——只看 `_reward_key` 是否相等证明不了这一点：
键相等但落库分区带着群号时，两条命令依然各写各的。
"""

from __future__ import annotations

import ast
import asyncio
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
REWARD_PATH = ROOT / 'TodayWaifu' / 'daily_reward.py'

WIFE_KINDS = ('wife', 'nte', 'pgr', 'endfield', 'silver')
HUSBAND_KINDS = ('husband', 'nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband')
MUTEX_WIFE_KINDS = (*WIFE_KINDS, 'normal')

REWARD_BUCKET = 'daily_rewards'
REWARD_SCOPE = '__reward__'


class _FakeRecordStore:
    """按 `DailyWifeRecord.apply_rows` 的签名存 (day, bot, scope, bucket, key) → 值。"""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str, str, str], object] = {}
        self.scopes: list[str] = []

    async def get_context(self, day: str, bot_id: str, scope: str) -> dict[str, dict[str, object]]:
        self.scopes.append(scope)
        bucket: dict[str, object] = {}
        for (row_day, row_bot, row_scope, row_bucket, key), value in self.rows.items():
            if (row_day, row_bot, row_scope) == (day, bot_id, scope) and row_bucket == REWARD_BUCKET:
                bucket[key] = value
        return {REWARD_BUCKET: bucket} if bucket else {}

    async def apply_rows(self, upserts: list[tuple], deletes: list[tuple]) -> None:
        for day, bot_id, scope, bucket, key, value in upserts:
            self.rows[(day, bot_id, scope, bucket, key)] = value
        for day, bot_id, scope, bucket, key in deletes:
            self.rows.pop((day, bot_id, scope, bucket, key), None)


def _extract(namespace: dict[str, object]) -> None:
    tree = ast.parse(REWARD_PATH.read_text(encoding='utf-8-sig'))
    names = {
        '_reward_group',
        '_reward_key',
        '_reward_scope_key',
        '_load_reward_markers',
        '_write_reward_marker',
        '_grant_daily_reward',
        '_clear_reward_marker',
        '_daily_reward_text',
        '_DAILY_REWARD_BUCKET',
        '_REWARD_SCOPE',
        '_REWARD_MARKER_LOCK',
        '_FAVOR_KINDS',
    }
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            body.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in names for t in targets):
                body.append(node)
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.Module(body=[future, *body], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(REWARD_PATH), 'exec'), namespace)  # noqa: S102


class DailyRewardScopeTests(unittest.IsolatedAsyncioTestCase):
    def _namespace(
        self,
        store: _FakeRecordStore,
        add_points: AsyncMock,
    ) -> dict[str, object]:
        namespace: dict[str, object] = {
            'asyncio': asyncio,
            'Event': object,
            'logger': Mock(),
            'LOG_PREFIX': '[TodayWaifu]',
            'DailyWifeRecord': store,
            '_today_key': lambda: '2026-01-01',
            '_user_key': lambda ev: str(ev.user_id),
            'DAILY_MUTEX_WIFE_KINDS': MUTEX_WIFE_KINDS,
            'DAILY_HUSBAND_KINDS': HUSBAND_KINDS,
            'DAILY_FAVOR_KINDS': MUTEX_WIFE_KINDS,
            'economy_enabled': lambda: True,
            'daily_points': lambda: 20,
            'daily_favor_gain': lambda: 10,
            '_add_points': add_points,
            'reward_daily_favor': AsyncMock(return_value=0),
        }
        _extract(namespace)
        return namespace

    async def _grant(self, namespace: dict[str, object], group_id: str, kind: str) -> tuple[int, int]:
        ev = SimpleNamespace(user_id='10001', group_id=group_id, bot_id='onebot')
        return await namespace['_grant_daily_reward'](ev, kind, '今汐')

    async def test_only_one_grant_across_groups(self) -> None:
        store = _FakeRecordStore()
        add_points = AsyncMock(return_value=True)
        namespace = self._namespace(store, add_points)

        first = await self._grant(namespace, '200', 'wife')
        second = await self._grant(namespace, '300', 'wife')

        self.assertEqual(first, (20, 0))
        # 换群抽第二次：标记是跨群共享的，不能再发一份
        self.assertEqual(second, (0, 0))
        add_points.assert_awaited_once()
        # 分区不能带群号，否则每个群各有一份标记
        self.assertEqual(set(store.scopes), {REWARD_SCOPE})
        self.assertEqual(
            [key for key in store.rows if key[2] != REWARD_SCOPE],
            [],
            '发放标记落进了群分区',
        )

    async def test_same_group_pools_share_one_grant(self) -> None:
        store = _FakeRecordStore()
        add_points = AsyncMock(return_value=True)
        namespace = self._namespace(store, add_points)

        await self._grant(namespace, '200', 'wife')
        # 组内换游戏（含普通老婆）不能再领一次
        for kind in ('endfield', 'normal', 'silver'):
            self.assertEqual(await self._grant(namespace, '200', kind), (0, 0), kind)
        add_points.assert_awaited_once()

    async def test_husband_group_is_granted_separately(self) -> None:
        store = _FakeRecordStore()
        add_points = AsyncMock(return_value=True)
        namespace = self._namespace(store, add_points)

        self.assertEqual(await self._grant(namespace, '200', 'wife'), (20, 0))
        # 老婆与老公是两份奖励：两组互不影响
        self.assertEqual(await self._grant(namespace, '200', 'husband'), (20, 0))
        self.assertEqual(add_points.await_count, 2)
        self.assertEqual(len(store.rows), 2)

    async def test_marker_is_rolled_back_when_points_fail(self) -> None:
        store = _FakeRecordStore()
        add_points = AsyncMock(return_value=False)
        namespace = self._namespace(store, add_points)

        self.assertEqual(await self._grant(namespace, '200', 'wife'), (0, 0))
        # 发积分失败必须撤销标记，否则用户当天再也领不到这份奖励
        self.assertEqual(store.rows, {})
        # 撤销后允许重试
        add_points.return_value = True
        self.assertEqual(await self._grant(namespace, '200', 'wife'), (20, 0))


if __name__ == '__main__':
    unittest.main()
