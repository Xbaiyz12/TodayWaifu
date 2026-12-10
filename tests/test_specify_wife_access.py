"""指定老婆、分配老婆/老公与图片上传的权限契约：统一由 GsCore `SV` 层默认 `pm=1` 托管。

插件不再维护独立的白名单配置项或处理器内二次鉴权门：
1. 四个管理/特权 `SV`（指定老婆、分配老婆、分配老公、图片上传）默认 `pm=1`（仅主人），
   普通随机抽取 `SV` 保持默认 `pm=6`（全员可用）。
2. 当管理员在 GsCore 网页控制台调低对应 `SV` 的 `pm` 或配置 `SV` 白名单放行非主人用户时，
   处理器内部不得再以主人身份或旧白名单拦截请求。
"""

from __future__ import annotations

import ast
import asyncio
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
SHARED_PATH = ROOT / 'TodayWaifu' / 'shared.py'
DAILY_PATH = ROOT / 'TodayWaifu' / 'daily.py'


class _FakeSV:
    """复刻 GsCore `SV` 默认 `pm=6` 的构造语义，防止桩对象掩盖默认权限。"""

    def __init__(self, name: str = '', pm: int = 6, priority: int = 5, **kwargs: object) -> None:
        self.name = name
        self.pm = pm
        self.priority = priority
        self.kwargs = kwargs


def _load_shared_svs() -> dict[str, _FakeSV]:
    tree = ast.parse(SHARED_PATH.read_text(encoding='utf-8-sig'))
    sv_assigns = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == 'SV'
    ]
    module = ast.Module(body=sv_assigns, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace: dict[str, object] = {'SV': _FakeSV}
    exec(compile(module, str(SHARED_PATH), 'exec'), namespace)  # noqa: S102
    return {key: value for key, value in namespace.items() if isinstance(value, _FakeSV)}


def _extract_async_function(path: Path, name: str, namespace: dict[str, object]):
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.Module(body=[future, function], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102
    return namespace[name]


class PrivilegedSvAccessTests(unittest.IsolatedAsyncioTestCase):
    def test_privileged_services_default_to_pm1_while_daily_draws_stay_open(self) -> None:
        svs = _load_shared_svs()
        for sv_var in (
            'specify_wife_sv',
            'assign_wife_sv',
            'assign_husband_sv',
            'custom_role_sv',
            'loli_manage_sv',
        ):
            with self.subTest(sv=sv_var):
                self.assertEqual(svs[sv_var].pm, 1)
                self.assertEqual(svs[sv_var].priority, 2)

        # 上传对所有人开放（pm=6），准入改由审核队列把关；审核设置仍留在超管层
        self.assertEqual(svs['image_upload_sv'].pm, 6)
        self.assertEqual(svs['review_sv'].pm, 6)
        self.assertEqual(svs['review_admin_sv'].pm, 1)
        self.assertEqual(svs['review_view_sv'].pm, 6)

        for open_sv in (
            'daily_wife_sv',
            'daily_husband_sv',
            'daily_nte_wife_sv',
            'pgr_wife_sv',
            'daily_normal_wife_sv',
        ):
            with self.subTest(sv=open_sv):
                self.assertEqual(svs[open_sv].pm, 6)

    async def test_specify_handler_allows_non_master_once_sv_permits_entry(self) -> None:
        """管理员把 `specify_wife_sv` 调低权限放行普通成员后，处理器必须直接执行指定角色。"""
        role = SimpleNamespace(name='今汐', role_ids=('1304',), images=('https://example.com/jinxi.png',))
        chosen = SimpleNamespace(
            name='今汐',
            record_type='role',
            image='https://example.com/jinxi.png',
            to_role=lambda: role,
        )
        # 第二个返回值是「本次是否新建」：True 表示这条记录由本次写入，指定费用保留
        ensure_record = AsyncMock(return_value=(chosen, True))
        send_record = AsyncMock()
        safe_send = AsyncMock()
        namespace: dict[str, object] = {
            'LOG_PREFIX': '[TodayWaifu]',
            'logger': Mock(),
            '_daily_item_title': lambda mode: '老婆',
            '_is_master': lambda ev: False,
            '_is_specify_free': lambda ev: False,
            '_cfg': lambda key: None,
            '_cfg_int': lambda key, default=0, minimum=0: default,
            '_get_balance': AsyncMock(return_value=1000),
            '_spend_points': AsyncMock(return_value=True),
            '_add_points': AsyncMock(),
            '_daily_reward_text': AsyncMock(return_value=''),
            '_cfg_bool': lambda key, default=False: False,
            '_normalize_role_name': lambda name: name.strip(),
            '_load_candidates': AsyncMock(return_value=((role,), None)),
            '_get_other_daily_wife_name': AsyncMock(return_value=None),
            '_load_daily_context': AsyncMock(return_value={'wives': {}, 'safe_wives': {}}),
            '_user_key': lambda ev: str(ev.user_id),
            '_daily_bucket_name': lambda mode: 'wives',
            '_wife_state': lambda raw: 'none',
            '_ensure_daily_wife_record': ensure_record,
            '_send_record_image': send_record,
            '_safe_send': safe_send,
        }
        handler = _extract_async_function(DAILY_PATH, '_send_daily_wife', namespace)
        ev = SimpleNamespace(user_id='30001', group_id='100', user_pm=6, bot_id='onebot')

        await handler(object(), ev, mode='wife', specified_name='今汐')

        safe_send.assert_not_awaited()
        ensure_record.assert_awaited_once_with(ev, mode='wife', specified_role=role, conflict=[])
        send_record.assert_awaited_once()

    async def test_assign_wife_handler_allows_non_master_once_sv_permits_entry(self) -> None:
        """管理员把 `assign_wife_sv` 调低权限放行非主人后，分配处理器不得再在内部拦截。"""
        role = SimpleNamespace(name='今汐', role_ids=('1304',))
        chosen = SimpleNamespace(name='今汐', image='https://example.com/jinxi.png')
        save_records = AsyncMock()
        send_role = AsyncMock()
        safe_send = AsyncMock()
        lock = asyncio.Lock()
        namespace: dict[str, object] = {
            'LOG_PREFIX': '[TodayWaifu]',
            'logger': Mock(),
            'random': Mock(),
            '_get_event_target_user_id': lambda ev: '30002',
            '_assignment_role_name': lambda ev, target: '今汐',
            # 分配已按游戏拆词：这里桩成鸣潮，验证的是「SV 放行后处理器不再内部拦截」
            '_assign_words': lambda key: ('分配老婆', '分配今日老婆'),
            '_split_assign_game': lambda name, target: (target, name),
            'custom_role_target': lambda key: SimpleNamespace(key=key, title='鸣潮老婆', keyword='鸣潮'),
            '_daily_kind_metadata': lambda key: SimpleNamespace(title='老婆', bucket='wives'),
            '_daily_bucket_name': lambda mode: 'wives',
            # 分配现在会在锁内清掉同组其它池与补偿桶，需要分组函数与上下文读取
            '_daily_pool_group': lambda kind: ('wife', 'nte', 'pgr', 'endfield', 'silver', 'normal'),
            '_load_daily_context': AsyncMock(return_value={'wives': {}}),
            '_has_active_wife': lambda raw: isinstance(raw, dict) and bool(raw.get('name')),
            '_load_candidates': AsyncMock(return_value=((role,), None)),
            '_filter_by_mode': lambda candidates, mode: candidates,
            '_find_assignable_wife': lambda candidates, name: role,
            '_pick_role_record': lambda candidates, rng: chosen,
            '_record_to_dict': lambda record, ev, key: {'name': record.name, 'image': record.image},
            '_user_key': lambda ev: str(ev.user_id),
            'name_from_event': lambda ev: '群管理A',
            '_daily_context_lock': lambda ev: lock,
            '_save_daily_records': save_records,
            '_send_role_image': send_role,
            '_safe_send': safe_send,
        }
        handler = _extract_async_function(DAILY_PATH, '_send_assign_wife', namespace)
        ev = SimpleNamespace(user_id='20001', group_id='100', user_pm=3)

        await handler(object(), ev)

        safe_send.assert_not_awaited()
        save_records.assert_awaited_once()
        send_role.assert_awaited_once()


class SpecifyChargeRefundTests(unittest.IsolatedAsyncioTestCase):
    """指定费用必须与「本次是否真的抽到了指定角色」绑定。

    扣费在锁外、落库在锁内，同一用户并发两条「今日老婆 X」时，后到的那条会拿到
    先落库的记录。判据必须是「本次有没有新建」，而不是「记录名是否等于指定名」：
    两次都指定同一角色时名字当然相等，名字比较识别不出「这次什么都没抽到」。
    """

    def _run_setup(
        self,
        ensure_result: tuple[object, bool],
        conflict: tuple[str, ...] | None = None,
    ) -> tuple[dict[str, object], dict[str, object]]:
        role = SimpleNamespace(name='今汐', role_ids=('1304',))

        async def _ensure(ev: object, **kwargs: object) -> tuple[object, bool]:
            # 锁内复核命中时，真实实现会往调用方传入的 conflict 列表里补名字
            target = kwargs.get('conflict')
            if conflict and isinstance(target, list):
                target.extend(conflict)
                return None, False
            return ensure_result

        mocks: dict[str, object] = {
            'ensure': AsyncMock(side_effect=_ensure),
            'add_points': AsyncMock(),
            'spend_points': AsyncMock(return_value=True),
            'get_balance': AsyncMock(return_value=1000),
            'safe_send': AsyncMock(return_value=['已回复']),
            'send_image': AsyncMock(),
            'reward_text': AsyncMock(return_value=''),
        }
        namespace: dict[str, object] = {
            'LOG_PREFIX': '[TodayWaifu]',
            'logger': Mock(),
            'random': Mock(),
            '_daily_item_title': lambda mode: '老婆',
            '_is_master': lambda ev: False,
            '_is_specify_free': lambda ev: False,
            '_cfg': lambda key: None,
            '_cfg_int': lambda key, default=0, minimum=0: default,
            '_get_balance': mocks['get_balance'],
            '_spend_points': mocks['spend_points'],
            '_add_points': mocks['add_points'],
            '_daily_reward_text': mocks['reward_text'],
            '_cfg_bool': lambda key, default=False: False,
            '_normalize_role_name': lambda name: name.strip(),
            '_load_candidates': AsyncMock(return_value=((role,), None)),
            '_get_other_daily_wife_name': AsyncMock(return_value=None),
            '_load_daily_context': AsyncMock(return_value={'wives': {}, 'safe_wives': {}}),
            '_user_key': lambda ev: str(ev.user_id),
            '_daily_bucket_name': lambda mode: 'wives',
            '_wife_state': lambda raw: 'none',
            '_ensure_daily_wife_record': mocks['ensure'],
            '_send_record_image': mocks['send_image'],
            '_safe_send': mocks['safe_send'],
        }
        return namespace, mocks

    async def test_refunds_and_stops_when_record_was_not_created_by_this_call(self) -> None:
        """并发连点里抢输的那次：退费、只回一句说明、不再重复发图。"""
        role = SimpleNamespace(name='今汐', role_ids=('1304',))
        existing = SimpleNamespace(
            name='今汐',
            record_type='role',
            image='https://example.com/jinxi.png',
            to_role=lambda: role,
        )
        namespace, mocks = self._run_setup((existing, False))
        handler = _extract_async_function(DAILY_PATH, '_send_daily_wife', namespace)
        ev = SimpleNamespace(user_id='30001', group_id='100', user_pm=6, bot_id='onebot')

        result = await handler(object(), ev, mode='wife', specified_name='今汐')

        mocks['spend_points'].assert_awaited_once()
        mocks['add_points'].assert_awaited_once_with('30001', 'onebot', 100)
        # 抢赢那次已经发过图与奖励文案，这里再发一遍会让用户以为又抽到一个新的
        mocks['send_image'].assert_not_awaited()
        mocks['reward_text'].assert_not_awaited()
        sent = mocks['safe_send'].await_args.args[1]
        self.assertIn('已退回', sent)
        self.assertEqual(result, ['已回复'])

    async def test_keeps_the_charge_when_this_call_created_the_record(self) -> None:
        """正常路径不得退费：退费判据若写成「无条件退回」，指定就变成免费。"""
        role = SimpleNamespace(name='今汐', role_ids=('1304',))
        created_record = SimpleNamespace(
            name='今汐',
            record_type='role',
            image='https://example.com/jinxi.png',
            to_role=lambda: role,
        )
        namespace, mocks = self._run_setup((created_record, True))
        handler = _extract_async_function(DAILY_PATH, '_send_daily_wife', namespace)
        ev = SimpleNamespace(user_id='30001', group_id='100', user_pm=6, bot_id='onebot')

        await handler(object(), ev, mode='wife', specified_name='今汐')

        mocks['spend_points'].assert_awaited_once()
        mocks['add_points'].assert_not_awaited()
        mocks['send_image'].assert_awaited_once()

    async def test_refunds_when_the_locked_recheck_found_another_pool_record(self) -> None:
        """锁内复核发现同组已有记录：退费并回「你今天已经有X了」。"""
        namespace, mocks = self._run_setup((None, False), conflict=('异环老婆·安可',))
        handler = _extract_async_function(DAILY_PATH, '_send_daily_wife', namespace)
        ev = SimpleNamespace(user_id='30001', group_id='100', user_pm=6, bot_id='onebot')

        await handler(object(), ev, mode='wife', specified_name='今汐')

        mocks['add_points'].assert_awaited_once_with('30001', 'onebot', 100)
        sent = mocks['safe_send'].await_args.args[1]
        self.assertIn('异环老婆·安可', sent)
        self.assertIn('不要贪心', sent)
        mocks['send_image'].assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
