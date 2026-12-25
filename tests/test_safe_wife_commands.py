"""补偿老婆（safe_wives）必须能被「换老婆」操作，其余命令要给出说得通的理由。

被抢后重抽的补偿记录只存在 ``safe_wives`` 桶里，不占任何池桶。旧实现的「换老婆」只看
``_daily_bucket_name('wife')``，于是被抢过的用户被告知「你今天还没有老婆」——而列表里
明明显示着「今汐(补)」，他只能先离婚再抽，一步的活变成两步。同类问题在「锁定老婆」上
是白扣 50 分给一个查不到记录的锁（``_wife_state(None)`` 返回 ``'owned'`` 让「还没抽过」
被当成「已持有」），在「赠送」与「抢夺」上则把「补偿持有」说成「已经不在身边」。

本文件跑真实函数而不是匹配源码文本：缺陷形态是「分支走错了」，源码里出现
``'safe_wives'`` 并不代表逻辑正确。
"""

from __future__ import annotations

import ast
import asyncio
import logging
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
DIVORCE_PATH = ROOT / 'TodayWaifu' / 'divorce.py'
STORE_PATH = ROOT / 'TodayWaifu' / 'daily_store.py'
ROB_PATH = ROOT / 'TodayWaifu' / 'rob.py'
GIFT_PATH = ROOT / 'TodayWaifu' / 'gift.py'

USER = '30002'
# 只保留被测代码实际用到的桶名，其余按需在用例里补齐。
WIFE_KINDS = ('wife', 'nte', 'pgr', 'endfield', 'silver')
BUCKETS = {
    'wife': 'wives',
    'loli': 'lolis',
    'nte': 'nte_wives',
    'pgr': 'pgr_wives',
    'endfield': 'endfield_wives',
    'silver': 'silver_wives',
}


def _extract(path: Path, names: tuple[str, ...], namespace: dict[str, object], *, drop_imports: bool = False) -> None:
    """把指定函数摘进命名空间。

    ``drop_imports`` 用于摘取函数体内含相对导入的实现（如 ``_send_reroll_wife`` 里的
    ``from .daily import _send_daily_wife``）：这些导入在测试环境不可解析，摘掉后由
    命名空间直接注入同名替身。
    """
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            if drop_imports:
                node.body = [item for item in node.body if not isinstance(item, ast.ImportFrom)]
            body.append(node)
    found = {node.name for node in body}
    missing = set(names) - found
    if missing:
        raise AssertionError(f'{path.name} 中找不到: {sorted(missing)}')
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.Module(body=[future, *body], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102


def _store_helpers() -> dict[str, object]:
    """真实的状态判定与持有池解析，取自 daily_store.py 而非本文件另写一份。"""
    namespace: dict[str, object] = {}
    _extract(
        STORE_PATH,
        ('_wife_state', '_has_active_wife', '_active_safe_wife', '_group_held_kind', '_find_held_daily_kind'),
        namespace,
    )
    namespace['_DAILY_POOL_GROUPS'] = {kind: WIFE_KINDS for kind in WIFE_KINDS}
    return namespace


def _ev() -> SimpleNamespace:
    return SimpleNamespace(user_id=USER, group_id='100', bot_id='onebot')


def _stolen_with_safe() -> dict[str, dict[str, object]]:
    """被抢之后的标准形态：池桶留痕（stolen_by），真正的老婆在 safe_wives。"""
    return {
        'wives': {USER: {'name': '今汐', 'stolen_by': '999', 'stolen_by_name': '抢的人'}},
        'safe_wives': {USER: {'name': '守岸人', 'safe': True}},
    }


class ActiveSafeWifeTests(unittest.TestCase):
    def test_active_record_is_returned(self) -> None:
        helpers = _store_helpers()
        record = helpers['_active_safe_wife']({'safe_wives': {USER: {'name': '守岸人', 'safe': True}}}, USER)
        self.assertEqual(record, {'name': '守岸人', 'safe': True})

    def test_lost_or_missing_record_is_not_held(self) -> None:
        helpers = _store_helpers()
        for context in (
            {'safe_wives': {}},
            {'safe_wives': {USER: {'name': '守岸人', 'divorced': True}}},
            {'safe_wives': {USER: {'name': ''}}},
            {'safe_wives': {USER: {'name': '守岸人', 'gifted_to': '888'}}},
            {},
        ):
            self.assertIsNone(helpers['_active_safe_wife'](context, USER))


class RerollSafeWifeTests(unittest.IsolatedAsyncioTestCase):
    """换老婆：当前老婆可能在池桶，也可能是补偿记录，两种都要能换。"""

    def _build(
        self,
        contexts: list[dict[str, dict[str, object]]],
        *,
        balance: int = 100,
        spend_ok: bool = True,
    ) -> tuple[dict[str, object], dict[str, AsyncMock]]:
        save = AsyncMock()
        safe_send = AsyncMock()
        send_daily = AsyncMock()
        send_pgr = AsyncMock()
        set_card = AsyncMock()
        spend = AsyncMock(return_value=spend_ok)
        add_points = AsyncMock()
        load = AsyncMock(side_effect=contexts)
        namespace = _store_helpers()
        namespace.update(
            {
                '_user_key': lambda ev, user_id=None: str(user_id or ev.user_id),
                '_load_daily_context': load,
                '_daily_bucket_name': lambda kind: BUCKETS[kind],
                '_load_candidates': AsyncMock(return_value=((object(),), None)),
                '_filter_by_mode': lambda candidates, kind: candidates,
                '_get_balance': AsyncMock(return_value=balance),
                '_spend_points': spend,
                '_add_points': add_points,
                '_daily_context_lock': lambda ev: asyncio.Lock(),
                '_save_daily_records': save,
                '_set_card': set_card,
                '_safe_send': safe_send,
                '_send_daily_wife': send_daily,
                '_send_daily_pgr_wife': send_pgr,
                '_reroll_cost': lambda: 10,
                'Bot': object,
                'Event': object,
            }
        )
        _extract(DIVORCE_PATH, ('_send_reroll_wife',), namespace, drop_imports=True)
        mocks = {
            'save': save,
            'safe_send': safe_send,
            'send_daily': send_daily,
            'send_pgr': send_pgr,
            'set_card': set_card,
            'spend': spend,
            'add_points': add_points,
            'load': load,
        }
        return namespace, mocks

    async def test_compensation_wife_can_be_rerolled(self) -> None:
        context = _stolen_with_safe()
        namespace, mocks = self._build([context, context])

        await namespace['_send_reroll_wife'](object(), _ev())

        mocks['spend'].assert_awaited_once()
        mocks['save'].assert_awaited_once()
        deletes = mocks['save'].await_args.kwargs['deletes']
        # 两条都要删：留着被抢留痕，重抽会再次命中补偿分支，换来的还是「(补)」
        self.assertIn(('wives', USER), deletes)
        self.assertIn(('safe_wives', USER), deletes)
        mocks['send_daily'].assert_awaited_once()
        mocks['add_points'].assert_not_awaited()

    async def test_no_wife_at_all_does_not_charge(self) -> None:
        namespace, mocks = self._build([{'wives': {}, 'safe_wives': {}}])

        await namespace['_send_reroll_wife'](object(), _ev())

        mocks['spend'].assert_not_awaited()
        mocks['save'].assert_not_awaited()
        self.assertIn('还没有老婆', mocks['safe_send'].await_args.args[1])

    async def test_reroll_only_deletes_its_own_bucket(self) -> None:
        context: dict[str, dict[str, object]] = {'wives': {USER: {'name': '安可'}}, 'safe_wives': {}}
        namespace, mocks = self._build([context, context])

        await namespace['_send_reroll_wife'](object(), _ev())

        deletes = mocks['save'].await_args.kwargs['deletes']
        self.assertEqual(deletes, [('wives', USER)])

    async def test_wife_from_other_game_is_rerolled_in_same_pool(self) -> None:
        # 用户持有的是异环老婆时，「换老婆」必须能换掉它，并仍在异环池里重抽，
        # 而不是查鸣潮池回一句「你今天还没有老婆」。
        context: dict[str, dict[str, object]] = {
            'nte_wives': {USER: {'name': '早雾'}},
            'safe_wives': {},
        }
        namespace, mocks = self._build([context, context])

        await namespace['_send_reroll_wife'](object(), _ev())

        mocks['spend'].assert_awaited_once()
        deletes = mocks['save'].await_args.kwargs['deletes']
        self.assertEqual(deletes, [('nte_wives', USER)])
        mocks['send_daily'].assert_awaited_once()
        self.assertEqual(mocks['send_daily'].await_args.args[2], 'nte')
        mocks['send_pgr'].assert_not_awaited()

    async def test_pgr_wife_is_rerolled_through_pgr_flow(self) -> None:
        context: dict[str, dict[str, object]] = {
            'pgr_wives': {USER: {'name': '露西亚'}},
            'safe_wives': {},
        }
        namespace, mocks = self._build([context, context])

        await namespace['_send_reroll_wife'](object(), _ev())

        deletes = mocks['save'].await_args.kwargs['deletes']
        self.assertEqual(deletes, [('pgr_wives', USER)])
        mocks['send_pgr'].assert_awaited_once()
        mocks['send_daily'].assert_not_awaited()

    async def test_points_are_refunded_when_state_changed_before_delete(self) -> None:
        # 扣费与删除之间老婆被抢走：必须退分，且不能把补偿记录也一并删掉（那是人家的新老婆）
        namespace, mocks = self._build([_stolen_with_safe(), {'wives': {}, 'safe_wives': {}}])

        await namespace['_send_reroll_wife'](object(), _ev())

        mocks['save'].assert_not_awaited()
        mocks['add_points'].assert_awaited_once()
        self.assertIn('积分已退回', mocks['safe_send'].await_args.args[1])


class LockSafeWifeTests(unittest.IsolatedAsyncioTestCase):
    """锁定老婆：补偿老婆本就不参与抢夺，不能让它白扣 50 分。"""

    def _build(self, context: dict[str, dict[str, object]]) -> tuple[dict[str, object], dict[str, AsyncMock]]:
        spend = AsyncMock(return_value=True)
        safe_send = AsyncMock()
        namespace = _store_helpers()
        namespace.update(
            {
                '_user_key': lambda ev, user_id=None: str(user_id or ev.user_id),
                '_load_daily_context': AsyncMock(return_value=context),
                '_daily_bucket_name': lambda kind: BUCKETS[kind],
                '_has_card': lambda context, key, card: False,
                '_get_card_state': lambda context, key: {},
                '_daily_context_lock': lambda ev: asyncio.Lock(),
                '_save_daily_context': AsyncMock(),
                '_get_balance': AsyncMock(return_value=100),
                '_spend_points': spend,
                '_add_points': AsyncMock(),
                '_safe_send': safe_send,
                '_LOCK_WIFE_COST': 50,
                'Bot': object,
                'Event': object,
            }
        )
        _extract(ROB_PATH, ('_send_lock_wife',), namespace)
        return namespace, {'spend': spend, 'safe_send': safe_send}

    async def test_safe_wife_gets_an_explanation_and_no_charge(self) -> None:
        namespace, mocks = self._build(_stolen_with_safe())

        await namespace['_send_lock_wife'](object(), _ev())

        mocks['spend'].assert_not_awaited()
        self.assertIn('补偿', mocks['safe_send'].await_args.args[1])

    async def test_no_wife_never_charges(self) -> None:
        # 回归：`_wife_state(None)` 返回 'owned'，旧实现因此给「还没抽过」的用户扣了 50 分
        namespace, mocks = self._build({'wives': {}, 'safe_wives': {}})

        await namespace['_send_lock_wife'](object(), _ev())

        mocks['spend'].assert_not_awaited()
        self.assertIn('还没有老婆', mocks['safe_send'].await_args.args[1])


class GiftKindBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """补偿只存在于老婆池：萝莉/正太/老公被判成 lost_stolen 时不能套用老婆的补偿文案。

    可达路径：抽萝莉 → 萝莉被抢（池桶留痕 lost_stolen，萝莉不在互斥组，不影响抽老婆）
    → 抽老婆 → 老婆被抢 → safe_wives 出现补偿记录。此时「送萝莉」命中的仍是萝莉的
    留痕记录，与那张补偿老婆毫无关系，旧实现却会回「你现在这个萝莉是被抢补偿来的」。
    """

    def _build(self, context: dict[str, dict[str, object]]) -> tuple[dict[str, object], AsyncMock]:
        safe_send = AsyncMock()
        namespace = _store_helpers()
        namespace.update(
            {
                '_daily_pool_label': lambda kind: '萝莉' if kind == 'loli' else '老婆',
                '_gift_available': lambda kind: True,
                'logger': logging.getLogger('test_safe_wife_commands'),
                'LOG_PREFIX': '[test]',
                '_get_event_target_user_id': lambda ev: '40001',
                '_user_key': lambda ev, user_id=None: str(user_id or ev.user_id),
                '_load_daily_context': AsyncMock(return_value=context),
                '_group_held_kind': lambda context, key, kind: None,
                '_get_existing_daily_record': AsyncMock(return_value=object()),
                '_daily_bucket_name': lambda kind: BUCKETS[kind],
                '_safe_send': safe_send,
                'DAILY_HUSBAND_KINDS': (),
                'Bot': object,
                'Event': object,
            }
        )
        _extract(GIFT_PATH, ('_send_gift_daily',), namespace, drop_imports=True)
        return namespace, safe_send

    async def test_lost_loli_is_not_reported_as_compensation(self) -> None:
        # 萝莉被抢留痕 + 另一张补偿老婆并存：文案必须说的是萝莉被抢，不能扯到补偿
        context: dict[str, dict[str, object]] = {
            'lolis': {USER: {'name': '小萝莉', 'stolen_by': '999', 'stolen_by_name': '抢的人'}},
            'safe_wives': {USER: {'name': '守岸人', 'safe': True}},
        }
        namespace, safe_send = self._build(context)

        await namespace['_send_gift_daily'](object(), _ev(), 'loli')

        message = safe_send.await_args.args[1]
        self.assertNotIn('补偿', message, '萝莉的补偿机制不存在，不能套用老婆的文案')
        self.assertIn('已经被抢走了', message)

    async def test_wife_pool_still_reports_compensation(self) -> None:
        namespace, safe_send = self._build(_stolen_with_safe())

        await namespace['_send_gift_daily'](object(), _ev(), 'wife')

        message = safe_send.await_args.args[1]
        self.assertIn('补偿', message)
        self.assertIn('不能送出', message)


def _find_if(node: ast.AST, predicate: object) -> ast.If:
    for child in ast.walk(node):
        if isinstance(child, ast.If) and predicate(child.test):  # type: ignore[operator]
            return child
    raise AssertionError('找不到目标分支')


def _calls_with_arg(test: ast.AST, func_name: str, arg_name: str) -> bool:
    """判定形如 `_wife_state(target_data) != 'owned'`。"""
    if not isinstance(test, ast.Compare):
        return False
    left = test.left
    if not (isinstance(left, ast.Call) and getattr(left.func, 'id', '') == func_name):
        return False
    return bool(left.args) and getattr(left.args[0], 'id', '') == arg_name


def _name_eq_constant(test: ast.AST, name: str, value: object) -> bool:
    """判定形如 `state == 'lost_stolen'`。"""
    if not isinstance(test, ast.Compare):
        return False
    if not (isinstance(test.left, ast.Name) and test.left.id == name):
        return False
    return any(isinstance(item, ast.Constant) and item.value == value for item in test.comparators)


def _called_in(node: ast.AST, name: str) -> bool:
    return any(
        isinstance(child, ast.Call) and getattr(child.func, 'id', '') == name for child in ast.walk(node)
    )


def _strings_in(node: ast.AST) -> str:
    return ' '.join(
        child.value for child in ast.walk(node) if isinstance(child, ast.Constant) and isinstance(child.value, str)
    )


class OtherCommandsMessageTests(unittest.TestCase):
    """抢夺与赠送：补偿持有的用户不该被告知「已经不在身边」。"""

    def _function(self, path: Path, name: str) -> ast.AsyncFunctionDef:
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        return next(
            node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name
        )

    def test_rob_explains_why_a_compensation_wife_cannot_be_stolen(self) -> None:
        branch = _find_if(
            self._function(ROB_PATH, '_rob_daily_attempt'),
            lambda test: _calls_with_arg(test, '_wife_state', 'target_data'),
        )
        self.assertTrue(_called_in(branch, '_active_safe_wife'), '抢夺必须区分「被抢留痕」与「补偿持有」')
        self.assertIn('不参与抢夺', _strings_in(branch))

    def test_gift_explains_why_a_compensation_wife_cannot_be_given(self) -> None:
        branch = _find_if(
            self._function(GIFT_PATH, '_send_gift_daily'),
            lambda test: _name_eq_constant(test, 'state', 'lost_stolen'),
        )
        self.assertTrue(_called_in(branch, '_active_safe_wife'), '赠送必须区分「被抢留痕」与「补偿持有」')
        self.assertIn('不能送出', _strings_in(branch))


if __name__ == '__main__':
    unittest.main()
