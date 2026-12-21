"""「今日老婆 角色名」跨作品指定：不用写游戏名，自动在已开启的作品池里找到角色。

覆盖三处契约：
1. 解析顺序：默认游戏优先、只查已开启的池，找不到时才继续扫其余池；
2. 错误语义：默认池加载失败要保留原始原因（图库令牌/鉴权），不能被「未找到角色」盖掉；
3. 分发：解析出的作品池要带着角色名交给对应实现（战双走自己的分支）。
"""

from __future__ import annotations

import ast
import sys
import unittest
from types import ModuleType, SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
DAILY_PATH = ROOT / 'TodayWaifu' / 'daily.py'
ROLES_PATH = ROOT / 'TodayWaifu' / 'roles.py'


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8-sig')


def _extract_function(path: Path, name: str, namespace: dict[str, object]):
    tree = ast.parse(_read(path))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.Module(body=[future, node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102
    return namespace[name]


def _extract_assignment(path: Path, name: str, namespace: dict[str, object]):
    tree = ast.parse(_read(path))
    for item in tree.body:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name) and item.target.id == name:
            node = item
            break
        if isinstance(item, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in item.targets
        ):
            node = item
            break
    else:
        raise AssertionError(f'{path.name} 中找不到常量 {name}')
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102
    return namespace[name]


def _role(name: str):  # noqa: ANN202 - 最小候选桩
    return SimpleNamespace(name=name, role_ids=('id-' + name,))


class SpecifyCrossPoolResolveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.loaded: list[str] = []
        self.pools: dict[str, tuple[tuple[object, ...] | None, str | None]] = {}
        self.enabled: dict[str, bool] = {
            'DailyWifeNteEnabled': True,
            'DailyWifePgrEnabled': True,
            'DailyWifeEndfieldEnabled': True,
            'DailyWifeSilverEnabled': True,
        }
        namespace: dict[str, object] = {
            '_normalize_role_name': _extract_function(
                ROLES_PATH, '_normalize_role_name', {'resolve_role_alias': lambda name: name}
            ),
            '_cfg_bool': lambda key, default=False: self.enabled.get(key, default),
            '_load_candidates': self._load,
        }
        _extract_assignment(DAILY_PATH, '_SPECIFY_WIFE_MODE_ORDER', namespace)
        _extract_assignment(DAILY_PATH, '_SPECIFY_WIFE_MODE_FLAGS', namespace)
        _extract_function(DAILY_PATH, '_specify_mode_enabled', namespace)
        self.resolve = _extract_function(DAILY_PATH, '_resolve_specify_wife_mode', namespace)

    async def _load(self, mode: str):
        self.loaded.append(mode)
        if mode in self.pools:
            return self.pools[mode]
        return (), None

    def _pool(self, mode: str, *names: str) -> None:
        self.pools[mode] = (tuple(_role(name) for name in names), None)

    async def test_default_pool_is_checked_first_and_short_circuits(self) -> None:
        self._pool('wife', '今汐')
        self._pool('silver', '阿芙')

        mode, error = await self.resolve('今汐', 'wife')

        self.assertEqual((mode, error), ('wife', None))
        # 默认池命中后不再加载其它池：常见路径与原来一样只查一个池
        self.assertEqual(self.loaded, ['wife'])

    async def test_role_is_found_in_another_enabled_pool_without_game_name(self) -> None:
        self._pool('wife', '今汐')
        self._pool('silver', '阿芙')

        mode, error = await self.resolve('阿芙', 'wife')

        self.assertEqual((mode, error), ('silver', None))
        self.assertEqual(self.loaded, ['wife', 'nte', 'pgr', 'endfield', 'silver'])

    async def test_default_game_other_than_wuwa_is_still_checked_first(self) -> None:
        self._pool('pgr', '露西亚')
        self._pool('wife', '今汐')

        mode, error = await self.resolve('今汐', 'pgr')

        self.assertEqual((mode, error), ('wife', None))
        self.assertEqual(self.loaded, ['pgr', 'wife'])

    async def test_disabled_pool_is_never_loaded(self) -> None:
        self.enabled['DailyWifeSilverEnabled'] = False
        self._pool('wife', '今汐')
        self._pool('silver', '阿芙')

        mode, error = await self.resolve('阿芙', 'wife')

        self.assertEqual(mode, 'wife')
        self.assertIn('阿芙', error or '')
        self.assertNotIn('silver', self.loaded)

    async def test_default_pool_load_error_is_preserved(self) -> None:
        # 图库令牌失效/鉴权失败不能被「未找到角色」盖住，否则用户会去改角色名
        self.pools['wife'] = (None, '图库令牌失效，请检查配置')

        mode, error = await self.resolve('阿芙', 'wife')

        self.assertEqual((mode, error), ('wife', '图库令牌失效，请检查配置'))

    async def test_other_pool_error_is_skipped_and_search_continues(self) -> None:
        self.pools['nte'] = (None, '异环图源暂时不可用')
        self._pool('silver', '阿芙')

        mode, error = await self.resolve('阿芙', 'wife')

        self.assertEqual((mode, error), ('silver', None))

    async def test_name_match_normalizes_dot_variants_and_case(self) -> None:
        self._pool('silver', 'Alice・Bell')

        mode, error = await self.resolve('alice•bell', 'wife')

        self.assertEqual((mode, error), ('silver', None))

    async def test_not_found_reports_character_name(self) -> None:
        self._pool('wife', '今汐')

        mode, error = await self.resolve('不存在', 'wife')

        self.assertEqual(mode, 'wife')
        self.assertEqual(error, '未找到名为“不存在”的老婆角色。')


class SpecifyCrossPoolDispatchTests(unittest.IsolatedAsyncioTestCase):
    def _load_dispatch(self, namespace: dict[str, object]):
        return _extract_function(DAILY_PATH, '_send_default_daily_wife', namespace)

    async def test_resolved_pool_receives_specified_name(self) -> None:
        calls: dict[str, object] = {}

        async def _resolve(name: str, default: str):
            calls['resolve'] = (name, default)
            return 'silver', None

        async def _send_daily_wife(bot, ev, mode='wife', specified_name=''):  # noqa: ANN001, ANN202
            calls['dispatch'] = (mode, specified_name)
            return 'rendered'

        async def _safe_send(bot, message):  # noqa: ANN001, ANN202
            calls['sent'] = message

        ns = {
            '_default_wife_mode': lambda group_id=None: 'wife',
            '_resolve_specify_wife_mode': _resolve,
            '_send_daily_wife': _send_daily_wife,
            '_safe_send': _safe_send,
        }
        handler = self._load_dispatch(ns)
        ev = SimpleNamespace(group_id='100')

        result = await handler(object(), ev, '阿芙')

        self.assertEqual(result, 'rendered')
        self.assertEqual(calls['resolve'], ('阿芙', 'wife'))
        self.assertEqual(calls['dispatch'], ('silver', '阿芙'))
        self.assertNotIn('sent', calls)

    async def test_resolution_error_is_sent_without_drawing(self) -> None:
        sent: list[str] = []

        async def _resolve(name: str, default: str):
            return 'wife', f'未找到名为“{name}”的老婆角色。'

        async def _send_daily_wife(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            raise AssertionError('未找到角色时不应继续抽取')

        async def _safe_send(bot, message):  # noqa: ANN001, ANN202
            sent.append(message)
            return ['sent']

        ns = {
            '_default_wife_mode': lambda group_id=None: 'wife',
            '_resolve_specify_wife_mode': _resolve,
            '_send_daily_wife': _send_daily_wife,
            '_safe_send': _safe_send,
        }
        handler = self._load_dispatch(ns)
        ev = SimpleNamespace(group_id='100')

        result = await handler(object(), ev, '不存在')

        self.assertEqual(result, ['sent'])
        self.assertEqual(sent, ['未找到名为“不存在”的老婆角色。'])

    async def test_blank_name_keeps_default_game_dispatch(self) -> None:
        calls: dict[str, object] = {}

        async def _resolve(*args):  # noqa: ANN002, ANN202
            raise AssertionError('没有指定角色名时不应做跨池解析')

        async def _held(ev, mode):  # noqa: ANN001, ANN202
            calls['held'] = mode
            return mode

        async def _send_daily_wife(bot, ev, mode='wife', specified_name=''):  # noqa: ANN001, ANN202
            calls['dispatch'] = (mode, specified_name)
            return 'ok'

        async def _safe_send(bot, message):  # noqa: ANN001, ANN202
            raise AssertionError('正常抽取不应发送错误文案')

        ns = {
            '_default_wife_mode': lambda group_id=None: 'endfield',
            '_resolve_specify_wife_mode': _resolve,
            '_held_daily_pool': _held,
            '_send_daily_wife': _send_daily_wife,
            '_safe_send': _safe_send,
        }
        handler = self._load_dispatch(ns)
        ev = SimpleNamespace(group_id='100')

        result = await handler(object(), ev)

        self.assertEqual(result, 'ok')
        self.assertEqual(calls['dispatch'], ('endfield', ''))
        self.assertEqual(calls['held'], 'endfield')

    async def test_blank_name_reuses_pool_holding_todays_wife(self) -> None:
        """指定过别的游戏老婆后再发「今日老婆」，应回到持有池展示，而不是撞互斥回「不要贪心」。"""
        calls: dict[str, object] = {}

        async def _resolve(*args):  # noqa: ANN002, ANN202
            raise AssertionError('没有指定角色名时不应做跨池解析')

        async def _held(ev, mode):  # noqa: ANN001, ANN202
            calls['held'] = mode
            return 'silver'

        async def _send_daily_wife(bot, ev, mode='wife', specified_name=''):  # noqa: ANN001, ANN202
            calls['dispatch'] = (mode, specified_name)
            return 'rendered'

        async def _safe_send(bot, message):  # noqa: ANN001, ANN202
            raise AssertionError('已持有今日老婆时不应发送「不要贪心」')

        ns = {
            '_default_wife_mode': lambda group_id=None: 'wife',
            '_resolve_specify_wife_mode': _resolve,
            '_held_daily_pool': _held,
            '_send_daily_wife': _send_daily_wife,
            '_safe_send': _safe_send,
        }
        handler = self._load_dispatch(ns)
        ev = SimpleNamespace(group_id='100')

        result = await handler(object(), ev)

        self.assertEqual(result, 'rendered')
        self.assertEqual(calls['held'], 'wife')
        self.assertEqual(calls['dispatch'], ('silver', ''))

    async def test_pgr_resolution_routes_to_pgr_handler(self) -> None:
        pgr_calls: list[tuple[object, object, str]] = []
        wife_calls: list[object] = []

        async def _resolve(name: str, default: str):
            return 'pgr', None

        async def _send_daily_wife(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            wife_calls.append((args, kwargs))

        async def _safe_send(bot, message):  # noqa: ANN001, ANN202
            raise AssertionError('不应发送错误文案')

        fake_pkg = ModuleType('spec_cross_pool_fake_pkg')
        fake_pkg.__path__ = []  # type: ignore[attr-defined]
        fake_pgr = ModuleType('spec_cross_pool_fake_pkg.pgr')

        async def _send_daily_pgr_wife(bot, ev, specified_name=''):  # noqa: ANN001, ANN202
            pgr_calls.append((bot, ev, specified_name))

        fake_pgr._send_daily_pgr_wife = _send_daily_pgr_wife  # type: ignore[attr-defined]
        ns = {
            '_default_wife_mode': lambda group_id=None: 'wife',
            '_resolve_specify_wife_mode': _resolve,
            '_send_daily_wife': _send_daily_wife,
            '_safe_send': _safe_send,
            '__name__': 'spec_cross_pool_fake_pkg.daily',
            '__package__': 'spec_cross_pool_fake_pkg',
        }
        ev = SimpleNamespace(group_id='100')
        bot = object()

        with patch.dict(sys.modules, {'spec_cross_pool_fake_pkg': fake_pkg, 'spec_cross_pool_fake_pkg.pgr': fake_pgr}):
            handler = self._load_dispatch(ns)
            result = await handler(bot, ev, '露西亚')

        self.assertIsNone(result)
        self.assertEqual(pgr_calls, [(bot, ev, '露西亚')])
        self.assertEqual(wife_calls, [])


class SpecifyPoolMatchingTests(unittest.IsolatedAsyncioTestCase):
    """解析选中作品池后，抽取处理器必须按同一口径匹配角色名并落库。"""

    async def test_processor_matches_normalized_name_in_selected_pool(self) -> None:
        role = SimpleNamespace(name='阿芙・铃', role_ids=('s-1',))
        chosen = SimpleNamespace(
            name='阿芙·铃',
            record_type='role',
            image='https://example.com/afu.png',
            to_role=lambda: role,
        )
        ensure_record = AsyncMock(return_value=(chosen, True))
        send_record = AsyncMock()
        safe_send = AsyncMock()
        namespace: dict[str, object] = {
            'LOG_PREFIX': '[TodayWaifu]',
            'logger': Mock(),
            '_daily_item_title': lambda mode: '白银之城老婆',
            '_is_master': lambda ev: False,
            '_is_specify_free': lambda ev: False,
            '_cfg': lambda key: None,
            '_cfg_int': lambda key, default=0, minimum=0: default,
            '_get_balance': AsyncMock(return_value=1000),
            '_spend_points': AsyncMock(return_value=True),
            '_add_points': AsyncMock(),
            '_daily_reward_text': AsyncMock(return_value=''),
            '_cfg_bool': lambda key, default=False: False,
            '_normalize_role_name': _extract_function(
                ROLES_PATH, '_normalize_role_name', {'resolve_role_alias': lambda name: name}
            ),
            '_load_candidates': AsyncMock(return_value=((role,), None)),
            '_get_other_daily_wife_name': AsyncMock(return_value=None),
            '_load_daily_context': AsyncMock(return_value={'silver_wives': {}, 'safe_wives': {}}),
            '_user_key': lambda ev: str(ev.user_id),
            '_daily_bucket_name': lambda mode: 'silver_wives',
            '_wife_state': lambda raw: 'none',
            '_ensure_daily_wife_record': ensure_record,
            '_send_record_image': send_record,
            '_safe_send': safe_send,
        }
        handler = _extract_function(DAILY_PATH, '_send_daily_wife', namespace)
        ev = SimpleNamespace(user_id='30001', group_id='100', user_pm=6, bot_id='onebot')

        await handler(object(), ev, mode='silver', specified_name='阿芙•铃')

        safe_send.assert_not_awaited()
        ensure_record.assert_awaited_once_with(ev, mode='silver', specified_role=role, conflict=[])
        send_record.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
