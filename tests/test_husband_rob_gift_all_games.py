# 抢/送老公必须覆盖全部五个游戏池，且只作用于「当前持有的那一个」。
#
# 所守护的故障：老公按游戏分池后，抢/送仍固定按鸣潮池查记录，于是抽到异环老公的人
# 「抢不动/送不掉」——命令命中了处理器，却提示「对方今天还没有老公」。反过来，若只按
# 命令词指定的池判断「自己是否已有老公」，持有终末地老公的人还能再抢一个异环老公，
# 一人一天两个老公，跨池互斥形同虚设。
#
# 这里抽取 rob/gift 的真实实现（不 import gsuid_core，只把外部依赖换成桩），
# 端到端断言：池子按记录解析、抢送计数按组共享、提示文案说对了池名。
import ast
import sys
import asyncio
import unittest
import importlib.util
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'TodayWaifu'
ROB_PATH = PKG / 'rob.py'
GIFT_PATH = PKG / 'gift.py'
STORE_PATH = PKG / 'daily_store.py'
CONST_PATH = PKG / 'constants.py'
KIND_PATH = PKG / 'kind_metadata.py'


def _load_kind_metadata():
    """按文件路径加载真实的元数据表：桶名/标题都从真值源取，避免测试自造映射。"""
    spec = importlib.util.spec_from_file_location('tw_kind_metadata_robgift', KIND_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError('cannot load kind_metadata')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_META = _load_kind_metadata()
HUSBAND_KINDS = tuple(_META.DAILY_HUSBAND_KINDS)
WIFE_KINDS = ('wife', 'nte', 'pgr', 'endfield', 'silver')
ALL_KINDS = (*WIFE_KINDS, *HUSBAND_KINDS, 'loli', 'shota', 'normal')
BUCKETS = {kind: _META.daily_kind_metadata(kind).bucket for kind in ALL_KINDS}
TITLES = {kind: _META.daily_kind_metadata(kind).title for kind in ALL_KINDS}
POOL_GROUPS = {
    **{kind: WIFE_KINDS for kind in WIFE_KINDS},
    **{kind: HUSBAND_KINDS for kind in HUSBAND_KINDS},
}


def _extract(path: Path, name: str, namespace: dict) -> object:
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102
    return namespace[name]


class _FakeRecord:
    """`WifeRecord` 的最小替身：只提供流程真正读到的字段。"""

    def __init__(self, data: dict) -> None:
        self.name = str(data['name'])
        self.role_ids = tuple(str(item) for item in data.get('role_ids') or ())
        self.image = str(data.get('image') or '')

    def to_role(self) -> SimpleNamespace:
        return SimpleNamespace(name=self.name, role_ids=self.role_ids)


def _fake_record_from(data: object) -> _FakeRecord | None:
    """替身 `_record_from_dict`：非字典或名字为空时返回 None，与真实实现的判定一致。"""
    if isinstance(data, dict) and data.get('name'):
        return _FakeRecord(data)
    return None


def _shared_namespace(context: dict, sent: AsyncMock, saved: AsyncMock) -> dict:
    """两个被测模块共用的底层依赖（记录状态判定、桶名、上下文读写）。"""
    namespace: dict = {
        'DailyContext': dict,
        'Bot': object,
        'Event': object,
        'WifeRecord': _FakeRecord,
        'RoleRecordValue': dict,
        'MessageSegment': SimpleNamespace(at=lambda user_id: f'<at {user_id}>'),
        'LOG_PREFIX': '',
        'logger': Mock(),
        'RuntimeError': RuntimeError,
        'DAILY_HUSBAND_KINDS': HUSBAND_KINDS,
        'DAILY_FAVOR_KINDS': (*WIFE_KINDS, *HUSBAND_KINDS),
        '_DAILY_POOL_GROUPS': POOL_GROUPS,
        '_daily_bucket_name': lambda kind: BUCKETS.get(kind, kind),
        '_daily_item_title': lambda kind: TITLES.get(kind, kind),
        '_user_key': lambda ev, user_id=None: str(ev.user_id if user_id is None else user_id),
        '_load_daily_context': AsyncMock(return_value=context),
        '_safe_send': sent,
        '_save_daily_records': saved,
        '_get_balance': AsyncMock(return_value=1000),
        '_spend_points': AsyncMock(return_value=True),
        '_add_points': AsyncMock(),
        'name_from_event': lambda ev, user_id: f'名{user_id}',
        '_husband_available': lambda: True,
        '_cfg_bool': lambda key, default=True: True,
        '_daily_kind_metadata': _META.daily_kind_metadata,
        '_cfg': lambda key: None,
        'random': SimpleNamespace(random=lambda: 0.0),
    }
    namespace['_wife_state'] = _extract(STORE_PATH, '_wife_state', {})
    namespace['_has_active_wife'] = _extract(STORE_PATH, '_has_active_wife', namespace)
    namespace['_wife_origin'] = _extract(STORE_PATH, '_wife_origin', {})
    namespace['_is_secondhand_wife'] = _extract(STORE_PATH, '_is_secondhand_wife', namespace)
    namespace['_is_untouchable_wife'] = _extract(STORE_PATH, '_is_untouchable_wife', namespace)
    namespace['_group_held_kind'] = _extract(STORE_PATH, '_group_held_kind', namespace)
    namespace['_find_held_daily_kind'] = _extract(STORE_PATH, '_find_held_daily_kind', namespace)
    namespace['_daily_pool_label'] = _extract(CONST_PATH, '_daily_pool_label', namespace)
    return namespace


class _Harness(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.context: dict = {bucket: {} for bucket in BUCKETS.values()}
        self.context.update({'rob_attempts': {}, 'cards': {}})
        self.messages: list[object] = []
        self.sent = AsyncMock(side_effect=lambda bot, payload: self.messages.append(payload))
        self.saved = AsyncMock(side_effect=self._save)
        self.lock = asyncio.Lock()
        self.ns = _shared_namespace(self.context, self.sent, self.saved)
        self.ns['_daily_context_lock'] = lambda ev: self.lock
        self.ev = SimpleNamespace(user_id='u2', group_id='100', bot_id='onebot', target='u1')

    async def _save(self, ev, updates):
        for bucket, user_key, record in updates:
            self.context[bucket][user_key] = record


class RobHusbandPerGameTests(_Harness):
    def setUp(self) -> None:
        super().setUp()
        ns = self.ns
        ns['_rob_enabled'] = _extract(ROB_PATH, '_rob_enabled', ns)
        ns['_rob_available'] = _extract(ROB_PATH, '_rob_available', ns)
        ns['_rob_attempt_key'] = _extract(ROB_PATH, '_rob_attempt_key', ns)
        ns['_rob_effective_rate'] = lambda kind, defense=None: 1.0
        ns['_rob_daily_limit'] = lambda: 3
        ns['_rob_cost'] = lambda: 10
        ns['_is_master'] = lambda ev: False
        ns['_is_rob_protected'] = lambda user_id: False
        ns['_get_event_target_user_id'] = lambda ev: str(ev.target or '')
        ns['_has_card'] = lambda context, user_key, card: bool((context.get('cards') or {}).get(user_key, {}).get(card))
        ns['_record_from_dict'] = _fake_record_from
        ns['_record_to_dict'] = lambda record, ev=None, user_id=None: {
            'name': record.name,
            'role_ids': list(record.role_ids),
            'image': record.image,
        }
        ns['_build_rob_success_text'] = Mock(return_value='成功')
        ns['_build_rob_failed_text'] = Mock(return_value='失败')
        ns['_send_rob_result_image'] = AsyncMock()
        ns['_send_rob_result_image'].__call__ = AsyncMock()
        ns['_send_daily_result_image'] = Mock()
        ns['FAVOR_BASELINE'] = 80
        ns['FavorDefense'] = SimpleNamespace
        ns['ROB_FAVOR_LOSS'] = 5
        ns['ROB_FAVOR_LOSS_FAILED'] = 2
        ns['favor_defense'] = lambda favor: SimpleNamespace(rate_delta=0, summary='基准')
        ns['get_role_favor'] = AsyncMock(return_value=80)
        ns['penalize_rob'] = AsyncMock(return_value=70)

        async def _existing(ev, user_id, kind='wife'):
            raw = self.context[BUCKETS[kind]].get(str(user_id))
            return _FakeRecord(raw) if isinstance(raw, dict) and raw.get('name') else None

        ns['_get_existing_daily_record'] = _existing
        self.attempt = _extract(ROB_PATH, '_rob_daily_attempt', ns)

    def _hold(self, kind: str, user_id: str, name: str) -> None:
        self.context[BUCKETS[kind]][user_id] = {'name': name, 'role_ids': ['1'], 'image': 'a.png'}

    async def test_robs_the_pool_the_target_actually_holds(self) -> None:
        # 对方抽的是异环老公，玩家只发「抢老公」：必须落到 nte_husbands，而不是空手而归
        self._hold('nte_husband', 'u1', '白藏')
        await self.attempt(object(), self.ev, 'husband')

        self.assertEqual(self.context['nte_husbands']['u2']['name'], '白藏')
        self.assertEqual(self.context['nte_husbands']['u1']['stolen_by'], 'u2')
        self.assertEqual(self.context['husbands'], {})

    async def test_attempt_counter_is_shared_across_husband_pools(self) -> None:
        # 每天 3 次「抢老公」属于这件事本身：按池各记一份会让换池抢绕过上限
        self._hold('nte_husband', 'u1', '白藏')
        await self.attempt(object(), self.ev, 'husband')
        self.assertEqual(self.context['rob_attempts'], {'husband:u2': 1})

    async def test_robber_holding_another_pool_is_refused(self) -> None:
        # 抢与被抢互斥要按整组判定，否则持有终末地老公的人能再抢一个异环老公
        self._hold('endfield_husband', 'u2', '某男')
        self._hold('nte_husband', 'u1', '白藏')
        await self.attempt(object(), self.ev, 'husband')

        self.assertEqual(self.messages[-1], '你今天已经有终末地老公了，先离婚再抢吧~')
        self.assertNotIn('stolen_by', self.context['nte_husbands']['u1'])
        self.assertEqual(self.context['rob_attempts'], {})

    async def test_missing_target_uses_generic_label(self) -> None:
        # 还没读到记录时不知道对方抽的是哪个游戏，不能先说「鸣潮老公」
        await self.attempt(object(), self.ev, 'husband')
        self.assertEqual(self.messages[-1], '对方今天还没有老公呢~')

    def test_all_husband_pools_share_the_feature_switch(self) -> None:
        self.ns['_husband_available'] = lambda: False
        available = _extract(ROB_PATH, '_rob_available', self.ns)
        for kind in HUSBAND_KINDS:
            self.assertFalse(available(kind), kind)
        # 老婆/萝莉/正太不受「今日老公」开关影响
        self.assertTrue(available('wife'))
        self.assertTrue(available('loli'))


class GiftHusbandPerGameTests(_Harness):
    def setUp(self) -> None:
        super().setUp()
        ns = self.ns
        self.pending: dict[str, dict] = {}
        ns['GIFT_CONFIRM_TIMEOUT_SECONDS'] = 60
        ns['SECONDHAND_GIFT_COST'] = 20
        ns['_context_key'] = lambda ev: f'{ev.bot_id}:{ev.group_id}'
        ns['_gift_pending_key'] = _extract(GIFT_PATH, '_gift_pending_key', ns)
        ns['_get_pending_gift'] = lambda ev, user_id, kind='wife': self.pending.get(
            ns['_gift_pending_key'](ev, user_id, kind)
        )
        ns['_clear_pending_gift'] = lambda ev, user_id, kind='wife': self.pending.pop(
            ns['_gift_pending_key'](ev, user_id, kind), None
        )

        def _set(ev, user_id, giver_id, kind='wife'):
            self.pending[ns['_gift_pending_key'](ev, user_id, kind)] = {
                'giver_id': giver_id,
                'kind': kind,
                'created_at': 0,
            }

        ns['_set_pending_gift'] = _set
        ns['_gift_available'] = lambda kind: True
        ns['_get_event_target_user_id'] = lambda ev: str(ev.target or '')
        ns['_record_from_dict'] = _fake_record_from
        ns['_record_to_dict'] = lambda record, ev=None, user_id=None: {
            'name': record.name,
            'role_ids': list(record.role_ids),
            'image': record.image,
        }
        ns['_build_gift_success_text'] = Mock(return_value='成功')
        ns['_send_gift_result_image'] = AsyncMock()
        ns['penalize_gift'] = AsyncMock()

        async def _existing(ev, user_id, kind='wife'):
            raw = self.context[BUCKETS[kind]].get(str(user_id))
            return _FakeRecord(raw) if isinstance(raw, dict) and raw.get('name') else None

        ns['_get_existing_daily_record'] = _existing
        self.send_gift = _extract(GIFT_PATH, '_send_gift_daily', ns)
        self.accept_gift = _extract(GIFT_PATH, '_accept_gift_daily', ns)

    def _hold(self, kind: str, user_id: str, name: str) -> None:
        self.context[BUCKETS[kind]][user_id] = {'name': name, 'role_ids': ['1'], 'image': 'a.png'}

    def test_pending_key_is_shared_across_husband_pools(self) -> None:
        # 发起时解析出 nte_husband、接受时只有「老公」，键必须归并到同一层
        key = self.ns['_gift_pending_key']
        self.assertEqual(key(self.ev, 'u1', 'husband'), key(self.ev, 'u1', 'nte_husband'))
        self.assertNotEqual(key(self.ev, 'u1', 'husband'), key(self.ev, 'u1', 'wife'))

    async def test_gift_invite_names_the_pool_but_keeps_the_generic_command(self) -> None:
        self._hold('nte_husband', 'u2', '白藏')
        await self.send_gift(object(), self.ev, 'husband')

        text = self.messages[-1][-1]
        self.assertIn('异环老公白藏', text)
        # 注册的命令是「接受老公赠送」，提示里不能拼成「接受异环老公赠送」
        self.assertIn('接受老公赠送', text)
        self.assertEqual(self.pending['onebot:100:husband:u1']['kind'], 'nte_husband')

    async def test_gift_refused_when_target_holds_another_pool(self) -> None:
        self._hold('nte_husband', 'u2', '白藏')
        self._hold('silver_husband', 'u1', '某男')
        await self.send_gift(object(), self.ev, 'husband')

        self.assertEqual(self.messages[-1], '对方今天已经有白银之城老公了，不需要你送哦~')
        self.assertEqual(self.pending, {})

    async def test_accept_moves_the_resolved_pool(self) -> None:
        self._hold('nte_husband', 'u2', '白藏')
        self.ns['_set_pending_gift'](self.ev, 'u1', 'u2', 'nte_husband')

        accept_ev = SimpleNamespace(user_id='u1', group_id='100', bot_id='onebot', target='')
        await self.accept_gift(object(), accept_ev, 'husband')

        self.assertEqual(self.context['nte_husbands']['u1']['name'], '白藏')
        self.assertEqual(self.context['nte_husbands']['u1']['gifted_from'], 'u2')
        self.assertEqual(self.context['nte_husbands']['u2']['gifted_to'], 'u1')
        # 出图的样式与标题按真实池子走，不能回落到鸣潮老公
        self.assertEqual(self.ns['_send_gift_result_image'].await_args.args[-1], 'nte_husband')


if __name__ == '__main__':
    unittest.main()
