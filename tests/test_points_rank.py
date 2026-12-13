"""「积分排行」的契约：只排本群成员、同分同名次、自己一定出现在结果里。

积分表没有群维度，所以「本群排行」是「当前机器人的积分行 ∩ 本群成员名单」的交集——
这条边界一旦松掉，别的群的余额就会漏进本群榜单，既无意义也泄露他人信息。名次则回答
「有多少人排在我前面」，同分必须同名次；把自己漏掉则会让用户查完仍不知道自己第几。

因此本文件跑真实处理器与真实排序函数，而不是比对源码文本。
"""

from __future__ import annotations

import ast
import unittest
from types import SimpleNamespace
from pathlib import Path
from dataclasses import dataclass
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / 'TodayWaifu' / 'points_rank.py'

USER = '20001'


def _load(names: tuple[str, ...], namespace: dict[str, object]) -> dict[str, object]:
    """抽出指定函数、类与常量并去掉装饰器：装饰器依赖 gsuid_core 的 SV，测试环境没有。

    常量必须一并抽出：``_RANK_LIMIT`` 决定榜单长度，测试若另写一份 10，就等于没有
    校验「前 10 名」这个承诺。
    """
    tree = ast.parse(MODULE.read_text(encoding='utf-8-sig'))
    found: list[ast.stmt] = []
    provided: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            # 函数上的装饰器是 SV 注册，测试环境没有 core，去掉；类上的 @dataclass 必须保留，
            # 否则 RankRow 没有 __init__，构造就失败。
            node.decorator_list = []
            found.append(node)
            provided.add(node.name)
        elif isinstance(node, ast.ClassDef) and node.name in names:
            found.append(node)
            provided.add(node.name)
        elif isinstance(node, ast.Assign):
            targets = {target.id for target in node.targets if isinstance(target, ast.Name)}
            if targets & set(names):
                found.append(node)
                provided |= targets
    missing = set(names) - provided
    if missing:
        raise AssertionError(f'points_rank.py 里找不到 {sorted(missing)}')
    module = ast.Module(body=found, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(MODULE), 'exec'), namespace)  # noqa: S102
    return namespace


class RankRowsTests(unittest.TestCase):
    """排序与名次：纯函数，先钉死口径再谈格式。"""

    def setUp(self) -> None:
        self.ns = _load(
            ('RankRow', '_RANK_LIMIT', '_RANK_NAME_LIMIT', '_rank_rows', '_clip_name', '_format_rank'),
            {'dataclass': dataclass},
        )

    def _rows(self, points: dict[str, int], names: dict[str, str]) -> list[object]:
        return self.ns['_rank_rows'](points, names)  # type: ignore[operator]

    def test_ties_share_rank_and_next_rank_counts_people_above(self) -> None:
        # 甲、乙同分：都算第 1 名；丙前面有两个人，所以是第 3 名而不是第 2 名
        rows = self._rows({'a': 300, 'b': 300, 'c': 100}, {'a': '甲', 'b': '乙', 'c': '丙'})
        self.assertEqual([(row.rank, row.points) for row in rows], [(1, 300), (1, 300), (3, 100)])

    def test_zero_and_negative_balances_do_not_make_the_board(self) -> None:
        # 0 分的人上榜只会把「有人拿到积分」这件事冲淡，负分更不该出现
        self.assertEqual(self._rows({'a': 0, 'b': -5}, {'a': '甲', 'b': '乙'}), [])

    def test_order_is_independent_of_dict_insertion_order(self) -> None:
        # 同分行的先后不能取决于数据库返回顺序：否则同一份数据两次查询给出不同名次，
        # 用户会以为自己的积分变了
        first = self._rows({'a': 100, 'b': 100}, {'a': '甲', 'b': '乙'})
        second = self._rows({'b': 100, 'a': 100}, {'b': '乙', 'a': '甲'})
        self.assertEqual([row.user_id for row in first], [row.user_id for row in second])

    def test_empty_board_points_at_the_daily_gain(self) -> None:
        text = self.ns['_format_rank']([], USER, 20)  # type: ignore[operator]
        self.assertIn('还没有人拿到积分', text)
        self.assertIn('20', text)

    def test_self_inside_the_board_is_marked_in_place(self) -> None:
        rows = self._rows({'a': 300, 'b': 100}, {'a': '甲', 'b': '乙'})
        text = self.ns['_format_rank'](rows, 'b', 20)  # type: ignore[operator]
        self.assertIn('2. 乙 100 分 ← 你', text)
        # 已在前 10 名里，不必再单列一行
        self.assertNotIn('你的名次', text)

    def test_self_outside_the_board_gets_its_own_line(self) -> None:
        # 12 个人，自己排第 12：榜单只列前 10，但必须告诉用户自己是第几
        points = {str(index): 1000 - index for index in range(12)}
        names = {str(index): f'成员{index}' for index in range(12)}
        rows = self._rows(points, names)
        text = self.ns['_format_rank'](rows, '11', 20)  # type: ignore[operator]
        self.assertIn('你的名次：第 12 名（989 分）', text)
        board = text.split('你的名次', 1)[0]
        self.assertNotIn('成员10', board, '第 11 名不该出现在只列前 10 的榜单里')

    def test_board_caps_at_the_configured_limit(self) -> None:
        points = {str(index): 1000 - index for index in range(30)}
        names = {str(index): f'成员{index}' for index in range(30)}
        text = self.ns['_format_rank'](self._rows(points, names), 'x', 20)  # type: ignore[operator]
        self.assertIn('共 30 人上榜，显示前 10 名', text)
        self.assertEqual(len([line for line in text.splitlines() if line[:1].isdigit()]), 10)

    def test_long_name_is_clipped_but_still_recognisable(self) -> None:
        long_name = '这是一个非常非常长的群名片名字'
        rows = self._rows({'a': 10}, {'a': long_name})
        text = self.ns['_format_rank'](rows, 'a', 20)  # type: ignore[operator]
        self.assertIn('…', text)
        self.assertNotIn(long_name, text)


class PointsRankCommandTests(unittest.IsolatedAsyncioTestCase):
    """处理器边界：私聊/关闭/空名单/库异常，以及「只查本群成员」。"""

    def _build(
        self,
        *,
        members: tuple[SimpleNamespace, ...] = (),
        points: dict[str, int] | None = None,
        economy: bool = True,
        error: Exception | None = None,
    ) -> tuple[dict[str, object], dict[str, AsyncMock]]:
        send = AsyncMock(return_value=[])
        get_map = AsyncMock(side_effect=error) if error else AsyncMock(return_value=points or {})
        namespace = _load(
            (
                'RankRow',
                '_RANK_LIMIT',
                '_RANK_NAME_LIMIT',
                '_rank_rows',
                '_clip_name',
                '_format_rank',
                '_send_points_rank',
            ),
            {
                'dataclass': dataclass,
                '_safe_send': send,
                'economy_enabled': lambda: economy,
                '_load_group_member_candidates': AsyncMock(return_value=members),
                '_user_key': lambda ev, user_id=None: str(ev.user_id if user_id is None else user_id),
                'name_from_event': lambda ev, user_id=None: '我',
                '_get_points_map': get_map,
                'daily_points': lambda: 20,
                'Bot': object,
                'Event': object,
            },
        )
        return namespace, {'send': send, 'get_map': get_map}

    def _event(self, group_id: str | None = '100') -> SimpleNamespace:
        return SimpleNamespace(group_id=group_id, user_id=USER, bot_id='onebot')

    def _member(self, user_id: str, name: str) -> SimpleNamespace:
        return SimpleNamespace(user_id=user_id, name=name)

    async def test_private_chat_is_refused_without_reading_members(self) -> None:
        namespace, mocks = self._build()
        await namespace['_send_points_rank'](object(), self._event(group_id=None))  # type: ignore[operator]

        mocks['get_map'].assert_not_awaited()
        self.assertIn('只能在群里用', mocks['send'].await_args.args[1])

    async def test_closed_economy_says_so_instead_of_an_empty_board(self) -> None:
        namespace, mocks = self._build(economy=False)
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        mocks['get_map'].assert_not_awaited()
        self.assertIn('已关闭', mocks['send'].await_args.args[1])

    async def test_missing_member_list_is_explained(self) -> None:
        namespace, mocks = self._build(members=())
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        mocks['get_map'].assert_not_awaited()
        self.assertIn('成员名单', mocks['send'].await_args.args[1])

    async def test_board_only_counts_current_group_members(self) -> None:
        # 只查「成员 ID」这一批：外群用户的积分行不会进入榜单
        namespace, mocks = self._build(
            members=(self._member('1', '甲'), self._member('2', '乙')),
            points={'1': 300, '2': 100},
        )
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        queried = set(mocks['get_map'].await_args.args[0])
        self.assertEqual(queried, {'1', '2', str(USER)})
        text = mocks['send'].await_args.args[1]
        self.assertIn('1. 甲 300 分', text)
        self.assertIn('2. 乙 100 分', text)

    async def test_caller_is_counted_even_when_member_cache_misses_them(self) -> None:
        # 成员名单有 60 秒缓存：刚进群发第一条消息时自己可能还不在名单里，
        # 但「我第几」正是用户第一眼看的那一行
        namespace, mocks = self._build(members=(self._member('2', '乙'),), points={str(USER): 50})
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        self.assertIn(str(USER), set(mocks['get_map'].await_args.args[0]))
        self.assertIn('← 你', mocks['send'].await_args.args[1])

    async def test_database_failure_is_told_to_the_user(self) -> None:
        # _get_points_map 已把库异常收敛成用户可读的 RuntimeError；处理器必须转达，
        # 否则异常冒到 SV 层会被吞成「命令无响应」
        error = RuntimeError('查询积分排行失败，请稍后再试')
        namespace, mocks = self._build(members=(self._member('1', '甲'),), error=error)
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        self.assertEqual(mocks['send'].await_args.args[1], str(error))


if __name__ == '__main__':
    unittest.main()
