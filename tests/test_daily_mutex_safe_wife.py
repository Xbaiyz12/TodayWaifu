"""池间互斥必须把「被抢补偿老婆」（safe_wives）算进去。

safe_wives 是鸣潮池被抢后重抽出来的补偿记录，它不占任何池桶，但用户当天确实持有它。
互斥判定若只遍历池桶，会留下一组互相矛盾的后果：

1. 被抢之后换个游戏再抽，能再拿一个老婆 —— 一天两个；
2. 卡在 safe_wives 里的那个谁也操作不了 —— 裸词「离婚」按池桶找持有记录，找不到，
   于是既离不掉也抽不了新的（被自己的补偿记录锁死）。

本文件用真实的 `_group_held_kind` / `_get_other_daily_wife_name` /
`_ensure_daily_wife_record` / `_send_assign_wife` 跑行为，而不是匹配源码文本：
这类缺陷的表现是「函数返回了错的东西」，源码里有 `'safe_wives'` 并不代表分支走对了。
"""

from __future__ import annotations

import ast
import asyncio
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
DAILY_PATH = ROOT / 'TodayWaifu' / 'daily.py'
STORE_PATH = ROOT / 'TodayWaifu' / 'daily_store.py'

USER = '30002'
# 互斥组取自 constants.DAILY_MUTEX_WIFE_KINDS 的形状：不含老公池
WIFE_GROUP = ('wife', 'nte', 'pgr', 'endfield', 'silver')
HUSBAND_GROUP = ('husband', 'nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband')
GROUPS = {**{kind: WIFE_GROUP for kind in WIFE_GROUP}, **{kind: HUSBAND_GROUP for kind in HUSBAND_GROUP}}
BUCKETS = {
    'wife': 'wives',
    'nte': 'nte_wives',
    'pgr': 'pgr_wives',
    'endfield': 'endfield_wives',
    'silver': 'silver_wives',
    'husband': 'husbands',
    'nte_husband': 'nte_husbands',
    'pgr_husband': 'pgr_husbands',
    'endfield_husband': 'endfield_husbands',
    'silver_husband': 'silver_husbands',
}


def _has_active(raw: object) -> bool:
    """有效持有：有名字、未被抢走、未离婚、未送出。"""
    if not isinstance(raw, dict) or not str(raw.get('name') or '').strip():
        return False
    return not any(raw.get(key) for key in ('stolen_by', 'stolen_by_name', 'divorced', 'gifted_to'))


def _wife_state(raw: object) -> str:
    if not isinstance(raw, dict):
        return 'none'
    if raw.get('divorced'):
        return 'divorced'
    if raw.get('gifted_to') or raw.get('gifted_to_name'):
        return 'lost_gifted'
    if raw.get('stolen_by') or raw.get('stolen_by_name'):
        return 'lost_stolen'
    return 'owned' if str(raw.get('name') or '').strip() else 'none'


def _extract(path: Path, names: tuple[str, ...], namespace: dict[str, object]) -> None:
    """把指定的几个函数/常量摘进同一命名空间，保留原文件的延迟注解语义。"""
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            body.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in names for t in targets):
                body.append(node)
    found = {
        node.name
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        else getattr(node.targets[0] if isinstance(node, ast.Assign) else node.target, 'id', '')
        for node in body
    }
    missing = set(names) - found
    if missing:
        raise AssertionError(f'{path.name} 中找不到: {sorted(missing)}')
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.Module(body=[future, *body], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102


def _context(**overrides: object) -> dict[str, dict[str, object]]:
    """一份「什么都没有」的当日上下文，再叠加用例外场景需要的桶。"""
    context: dict[str, dict[str, object]] = {bucket: {} for bucket in BUCKETS.values()}
    context['safe_wives'] = {}
    context['rob_attempts'] = {}
    context['marry_members'] = {}
    for bucket, value in overrides.items():
        context[bucket] = value  # type: ignore[assignment]
    return context


def _store_namespace(context: dict[str, dict[str, object]], ev: object) -> dict[str, object]:
    payload: dict[str, object] = {
        '_DAILY_POOL_GROUPS': GROUPS,
        '_daily_bucket_name': lambda kind: BUCKETS[kind],
        '_daily_item_title': lambda kind: '老婆',
        '_has_active_wife': _has_active,
        '_user_key': lambda event, user_id=None: str(user_id or event.user_id),
        '_load_daily_context': AsyncMock(return_value=context),
        '_daily_context_lock': lambda event: asyncio.Lock(),
        'logger': Mock(),
        'LOG_PREFIX': '[TodayWaifu]',
        'Event': object,
        'DailyContext': dict,
        'str': str,
    }
    return payload


class GroupHeldKindTests(unittest.IsolatedAsyncioTestCase):
    """裸词命令（离婚/抢夺/赠送）靠 `_group_held_kind` 找到用户当天持有的那个池。"""

    def _held(self, context: dict[str, dict[str, object]], kind: str) -> str | None:
        namespace = _store_namespace(context, object())
        _extract(STORE_PATH, ('_group_held_kind',), namespace)
        return namespace['_group_held_kind'](context, USER, kind)

    def test_safe_wife_counts_as_holding_the_wuwa_pool(self) -> None:
        # 被抢后重抽的补偿记录不落 wives 桶，但它是当天的老婆；不认它，「离婚」就无对象可操作
        context = _context(safe_wives={USER: {'name': '今汐'}})
        self.assertEqual(self._held(context, 'wife'), 'wife')
        # 从其它游戏池发起同样要能定位到它，否则被抢后换游戏就绕过了互斥
        self.assertEqual(self._held(context, 'nte'), 'wife')
        self.assertEqual(self._held(context, 'silver'), 'wife')

    def test_husband_group_ignores_safe_wife(self) -> None:
        # 老婆组的补偿记录不能影响老公组：两组互不影响，用户可以同时各有一个
        context = _context(safe_wives={USER: {'name': '今汐'}})
        self.assertIsNone(self._held(context, 'husband'))

    def test_bucket_record_still_wins(self) -> None:
        context = _context(nte_wives={USER: {'name': '安可'}})
        self.assertEqual(self._held(context, 'wife'), 'nte')

    def test_stolen_or_divorced_records_do_not_count(self) -> None:
        # 已离手的记录不占名额，否则被抢之后永远抽不了新的
        context = _context(safe_wives={USER: {'name': '今汐', 'divorced': True}})
        self.assertIsNone(self._held(context, 'wife'))


class HeldDailyPoolTests(unittest.IsolatedAsyncioTestCase):
    """裸词「今日老婆」在已持有别的游戏池时，要回到持有池重复展示而不是撞互斥。"""

    async def _resolve(self, context: dict[str, dict[str, object]], mode: str) -> str:
        ev = SimpleNamespace(user_id=USER, group_id='100', bot_id='onebot')
        namespace = _store_namespace(context, ev)
        _extract(STORE_PATH, ('_group_held_kind', '_find_held_daily_kind'), namespace)
        _extract(DAILY_PATH, ('_held_daily_pool',), namespace)
        return await namespace['_held_daily_pool'](ev, mode)

    async def test_specified_wife_from_other_game_resolves_to_its_pool(self) -> None:
        # 用户「今日老婆 法索」抽到了白银之城老婆，再发裸词「今日老婆」时应展示她
        context = _context(silver_wives={USER: {'name': '法索'}})
        self.assertEqual(await self._resolve(context, 'wife'), 'silver')

    async def test_no_record_keeps_default_pool(self) -> None:
        self.assertEqual(await self._resolve(_context(), 'endfield'), 'endfield')

    async def test_safe_wife_resolves_to_wuwa_pool(self) -> None:
        context = _context(safe_wives={USER: {'name': '今汐'}})
        self.assertEqual(await self._resolve(context, 'silver'), 'wife')

    async def test_specified_husband_from_other_game_resolves_to_its_pool(self) -> None:
        context = _context(nte_husbands={USER: {'name': '忌炎'}})
        self.assertEqual(await self._resolve(context, 'husband'), 'nte_husband')


class OtherWifeNameTests(unittest.IsolatedAsyncioTestCase):
    """抽取入口的互斥提示：`_get_other_daily_wife_name` 决定要不要回「你今天已经有X了」。"""

    async def _name(self, context: dict[str, dict[str, object]], kind: str) -> str | None:
        ev = SimpleNamespace(user_id=USER, group_id='100', bot_id='onebot')
        namespace = _store_namespace(context, ev)
        _extract(STORE_PATH, ('_get_other_daily_wife_name',), namespace)
        return await namespace['_get_other_daily_wife_name'](ev, kind)

    async def test_safe_wife_blocks_other_game_pools(self) -> None:
        context = _context(safe_wives={USER: {'name': '今汐'}})
        self.assertEqual(await self._name(context, 'nte'), '今汐')
        self.assertEqual(await self._name(context, 'pgr'), '今汐')

    async def test_safe_wife_does_not_block_its_own_pool(self) -> None:
        # requested_kind == 'wife' 时不能拦：补偿的复用/重抽由主流程处理，
        # 这里返回名字会让用户被自己刚拿到的补偿老婆挡在门外
        context = _context(safe_wives={USER: {'name': '今汐'}})
        self.assertIsNone(await self._name(context, 'wife'))

    async def test_divorced_safe_wife_does_not_block(self) -> None:
        context = _context(safe_wives={USER: {'name': '今汐', 'divorced': True}})
        self.assertIsNone(await self._name(context, 'nte'))


class EnsureRecordMutexTests(unittest.IsolatedAsyncioTestCase):
    """写入前的最终复核：锁内命中同组记录或补偿老婆时必须不写库。"""

    def _namespace(
        self,
        context: dict[str, dict[str, object]],
        save: AsyncMock,
    ) -> dict[str, object]:
        role = SimpleNamespace(name='安可', role_ids=('1505',), images=('https://example.com/anke.png',))
        record = SimpleNamespace(
            name='安可',
            image='https://example.com/anke.png',
            record_type='role',
            to_role=lambda: role,
            to_member=Mock(),
        )
        ev = SimpleNamespace(user_id=USER, group_id='100', bot_id='onebot')
        namespace = _store_namespace(context, ev)
        namespace.update(
            {
                'WifeRecord': object,
                'RoleCandidate': object,
                'RoleRecordValue': dict,
                'random': Mock(),
                '_DAILY_POOL_GROUPS': GROUPS,
                '_daily_pool_group': lambda kind: GROUPS[kind],
                '_wife_state': _wife_state,
                '_record_from_dict': lambda raw: SimpleNamespace(name=raw.get('name'), image='x'),
                '_record_to_dict': lambda rec, event, key: {'name': rec.name, 'image': rec.image, 'user_id': key},
                '_save_daily_record': save,
                '_cfg_bool': lambda key, default=False: True,
                '_roll_group_member_wife': AsyncMock(return_value=None),
                '_load_candidates': AsyncMock(return_value=((role,), None)),
                '_filter_by_mode': lambda candidates, kind: candidates,
                '_pick_role_record': lambda candidates, rng: record,
                '_daily_rng': lambda event, key, salt='': Mock(),
            }
        )
        return namespace

    async def _run(self, context: dict[str, dict[str, object]]) -> tuple[object, list[str], AsyncMock]:
        save = AsyncMock()
        namespace = self._namespace(context, save)
        _extract(DAILY_PATH, ('_ensure_daily_wife_record',), namespace)
        ev = SimpleNamespace(user_id=USER, group_id='100', bot_id='onebot')
        conflict: list[str] = []
        result = await namespace['_ensure_daily_wife_record'](ev, mode='nte', conflict=conflict)
        return result, conflict, save

    async def test_refuses_when_a_safe_wife_is_held(self) -> None:
        # 核心回归：被抢后重抽的补偿老婆占着「今天已经有老婆」的名额
        result, conflict, save = await self._run(_context(safe_wives={USER: {'name': '今汐'}}))
        self.assertEqual(result, (None, False))
        self.assertEqual(conflict, ['今汐（补偿）'])
        save.assert_not_awaited()

    async def test_refuses_when_another_pool_record_exists(self) -> None:
        result, conflict, save = await self._run(_context(pgr_wives={USER: {'name': '露西亚'}}))
        self.assertEqual(result, (None, False))
        self.assertEqual(conflict, ['露西亚'])
        save.assert_not_awaited()

    async def test_writes_when_nothing_is_held(self) -> None:
        # 反向约束：拦截不能过度，没有持有记录时必须照常落库
        result, conflict, save = await self._run(_context())
        record, created = result  # type: ignore[misc]
        self.assertTrue(created)
        self.assertEqual(record.name, '安可')
        self.assertEqual(conflict, [])
        save.assert_awaited_once()
        args = save.await_args.args
        self.assertEqual(args[1], 'nte_wives')

    async def test_divorced_safe_wife_does_not_block(self) -> None:
        result, conflict, save = await self._run(_context(safe_wives={USER: {'name': '今汐', 'divorced': True}}))
        self.assertTrue(result[1])  # type: ignore[index]
        self.assertEqual(conflict, [])
        save.assert_awaited_once()


class AssignReplacesSiblingPoolsTests(unittest.IsolatedAsyncioTestCase):
    """分配任何老婆池都要清掉对方同组其它池与补偿桶，否则一人两个老婆。"""

    def _build(
        self,
        context: dict[str, dict[str, object]],
        role_name: str = '守岸人',
        kind_title: str = '老婆',
    ) -> tuple[dict[str, object], dict[str, object]]:
        role = SimpleNamespace(name=role_name, role_ids=('1409',))
        record = SimpleNamespace(name=role_name, image='https://example.com/role.png')
        load_candidates = AsyncMock(return_value=((role,), None))
        save = AsyncMock()
        mocks: dict[str, object] = {
            'load_candidates': load_candidates,
            'save': save,
            'send_image': AsyncMock(),
            'safe_send': AsyncMock(),
        }
        namespace = _store_namespace(context, object())
        namespace.update(
            {
                'random': Mock(),
                '_get_event_target_user_id': lambda ev: USER,
                '_assignment_role_name': lambda ev, target: role_name,
                '_split_assign_game': lambda name, target: (target, name),
                '_assign_words': lambda kind: (f'分配{kind_title}',),
                '_daily_kind_metadata': lambda kind: SimpleNamespace(title=kind_title, bucket=BUCKETS[kind]),
                '_daily_pool_group': lambda kind: GROUPS[kind],
                '_load_candidates': load_candidates,
                '_filter_by_mode': lambda candidates, kind: candidates,
                '_find_assignable_wife': lambda candidates, name: role,
                '_pick_role_record': lambda candidates, rng: record,
                '_record_to_dict': lambda rec, event, key: {'name': rec.name, 'image': rec.image},
                'name_from_event': lambda ev: '群管理A',
                '_save_daily_records': save,
                '_send_role_image': mocks['send_image'],
                '_safe_send': mocks['safe_send'],
            }
        )
        _extract(DAILY_PATH, ('_send_assign_wife',), namespace)
        return namespace, mocks

    async def test_assignment_clears_sibling_buckets_and_safe_wife(self) -> None:
        context = _context(
            nte_wives={USER: {'name': '安可'}},
            safe_wives={USER: {'name': '今汐'}},
        )
        namespace, mocks = self._build(context)
        ev = SimpleNamespace(user_id='20001', group_id='100', user_pm=3, bot_id='onebot')

        await namespace['_send_assign_wife'](object(), ev, target='wife')

        mocks['save'].assert_awaited_once()
        upserts = mocks['save'].await_args.args[1]
        deletes = mocks['save'].await_args.args[2]
        self.assertEqual([row[0] for row in upserts], ['wives'])
        self.assertIn(('nte_wives', USER), deletes)
        self.assertIn(('safe_wives', USER), deletes)
        # 替换结果要告诉操作者，否则对方的老婆凭空消失，只会被当成 bug 报上来
        text = mocks['send_image'].await_args.args[3]
        self.assertIn('已替换掉', text)
        self.assertIn('今汐（补偿）', text)

    async def test_assignment_reads_the_requested_game_pool(self) -> None:
        # 写死 'wife' 会让「分配终末地老婆」去鸣潮池里找人，最后只会回「未找到」
        namespace, mocks = self._build(_context(), role_name='莱万汀', kind_title='终末地老婆')
        ev = SimpleNamespace(user_id='20001', group_id='100', user_pm=3, bot_id='onebot')

        await namespace['_send_assign_wife'](object(), ev, target='endfield')

        mocks['load_candidates'].assert_awaited_once_with('endfield')
        self.assertEqual(mocks['save'].await_args.args[1][0][0], 'endfield_wives')


if __name__ == '__main__':
    unittest.main()
