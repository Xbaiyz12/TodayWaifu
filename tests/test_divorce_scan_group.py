# 裸词「离婚」要能离掉当天持有的任意一个老婆。
#
# 老婆组内互斥（一人一天最多一个），所以「离所有老婆」不会离错人；而不这样做时，
# 管理员同一天改过本群默认游戏，用户就离不掉上午抽到的那个——他得先猜出该敲哪句
# 带游戏名的写法。显式命令（「异环老婆离婚」）仍只看自己那个池。
import re
import ast
import asyncio
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'TodayWaifu'
DIVORCE_PATH = PKG / 'divorce.py'
STORE_PATH = PKG / 'daily_store.py'
KIND_PATH = PKG / 'kind_metadata.py'

WIFE_KINDS = ('wife', 'nte', 'pgr', 'endfield', 'silver')
HUSBAND_KINDS = ('husband', 'nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband')

TITLES = {
    'wife': '老婆',
    'nte': '异环老婆',
    'pgr': '战双老婆',
    'endfield': '终末地老婆',
    'silver': '白银之城老婆',
    'husband': '鸣潮老公',
    'nte_husband': '异环老公',
    'pgr_husband': '战双老公',
    'endfield_husband': '终末地老公',
    'silver_husband': '白银之城老公',
}


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8-sig')


def _buckets() -> dict[str, str]:
    return dict(re.findall(r"'(\w+)': DailyKindMetadata\(\s*\n\s*bucket='([^']+)'", _read(KIND_PATH)))


def _extract(path: Path, name: str, namespace: dict) -> object:
    tree = ast.parse(_read(path))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102
    return namespace[name]


class DivorceScanGroupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.buckets = _buckets()
        self.context: dict = {bucket: {} for bucket in self.buckets.values()}
        self.context.update({'safe_wives': {}, 'marry_members': {}})
        self.messages = AsyncMock()
        self.saved = AsyncMock(side_effect=self._save)
        namespace: dict = {
            'LOG_PREFIX': '',
            'logger': Mock(),
            'Bot': object,
            'Event': object,
            'DailyContext': dict,
            'time': SimpleNamespace(time=lambda: 123),
            '_user_key': lambda ev: ev.user_id,
            '_safe_send': self.messages,
            '_set_card': AsyncMock(),
            '_daily_bucket_name': lambda kind: self.buckets[kind],
            '_daily_item_title': lambda kind: TITLES[kind],
            '_load_daily_context': AsyncMock(return_value=self.context),
            '_save_daily_records': self.saved,
            '_divorce_result_name': lambda kind, name: name,
            '_divorce_hint': lambda context, user_key, kind: '',
            'penalize_divorce': AsyncMock(),
            'DAILY_WIFE_KINDS': WIFE_KINDS,
            'DAILY_HUSBAND_KINDS': HUSBAND_KINDS,
            'DAILY_FAVOR_KINDS': (*WIFE_KINDS, *HUSBAND_KINDS),
            '_daily_context_lock': lambda ev: asyncio.Lock(),
        }
        namespace['_wife_state'] = _extract(STORE_PATH, '_wife_state', {})
        namespace['_has_active_wife'] = _extract(STORE_PATH, '_has_active_wife', namespace)
        # 池查找的实现在 daily_store（「抢/送老公」共用同一份），divorce 的
        # `_find_owned_daily_kind` 只是转调；这里两处都抽出来，保证测的是真实链路。
        namespace['_DAILY_POOL_GROUPS'] = {
            **{kind: WIFE_KINDS for kind in WIFE_KINDS},
            **{kind: HUSBAND_KINDS for kind in HUSBAND_KINDS},
        }
        namespace['_group_held_kind'] = _extract(STORE_PATH, '_group_held_kind', namespace)
        namespace['_find_held_daily_kind'] = _extract(STORE_PATH, '_find_held_daily_kind', namespace)
        namespace['_sibling_divorce_kinds'] = _extract(DIVORCE_PATH, '_sibling_divorce_kinds', namespace)
        namespace['_find_owned_daily_kind'] = _extract(DIVORCE_PATH, '_find_owned_daily_kind', namespace)
        self.namespace = namespace
        self.send = _extract(DIVORCE_PATH, '_send_divorce', namespace)
        self.find = namespace['_find_owned_daily_kind']
        self.bot = object()
        self.ev = SimpleNamespace(user_id='u1', group_id='100', command='离婚', text='', bot_id='onebot')

    async def _save(self, ev, updates):
        for bucket, user_key, record in updates:
            self.context[bucket][user_key] = record

    def test_bucket_names_match_kind_metadata(self) -> None:
        # 用假桶名会让这整组测试与真实存储脱节，先锁住映射
        self.assertEqual(self.buckets['wife'], 'wives')
        self.assertEqual(self.buckets['nte'], 'nte_wives')
        self.assertEqual(self.buckets['pgr'], 'pgr_wives')
        self.assertEqual(self.buckets['silver_husband'], 'silver_husbands')

    def test_find_prefers_the_held_pool(self) -> None:
        self.context['wives']['u1'] = {'name': '今汐'}
        self.assertEqual(self.find(self.context, 'u1', 'wife'), 'wife')
        self.assertEqual(self.find(self.context, 'u1', 'endfield'), 'wife')

    def test_find_returns_the_only_held_pool(self) -> None:
        self.context['nte_wives']['u1'] = {'name': '白藏'}
        self.assertEqual(self.find(self.context, 'u1', 'wife'), 'nte')

    def test_find_ignores_divorced_records(self) -> None:
        self.context['nte_wives']['u1'] = {'name': '白藏', 'divorced': True}
        self.assertEqual(self.find(self.context, 'u1', 'wife'), 'wife')

    def test_find_never_crosses_gender_groups(self) -> None:
        # 只有老公时，裸词「离婚」不能去离老公
        self.context['husbands']['u1'] = {'name': '忌炎'}
        self.assertEqual(self.find(self.context, 'u1', 'wife'), 'wife')

    async def test_bare_divorce_targets_the_pool_actually_held(self) -> None:
        self.context['nte_wives']['u1'] = {'name': '白藏'}
        await self.send(self.bot, self.ev, 'wife', scan_group=True)
        self.assertTrue(self.context['nte_wives']['u1'].get('divorced'))
        self.assertNotIn('divorced', self.context['wives'].get('u1', {}))
        self.messages.assert_awaited_once_with(self.bot, '已经和今天的异环老婆离婚：白藏。')

    async def test_explicit_command_keeps_its_own_pool(self) -> None:
        # 「异环老婆离婚」走的是 scan_group=False，不能因为别的池有记录就去离它
        self.context['nte_wives']['u1'] = {'name': '白藏'}
        await self.send(self.bot, self.ev, 'endfield')
        self.assertFalse(self.context['nte_wives']['u1'].get('divorced'))
        self.messages.assert_awaited_once_with(self.bot, '你今天没有可以离婚的终末地老婆。')

    async def test_member_command_does_not_scan_pools(self) -> None:
        # 「离婚群友」的目标在 marry_members，不能顺带去离老婆
        self.ev.command = '离婚群友'
        self.context['wives']['u1'] = {'name': '今汐'}
        await self.send(self.bot, self.ev, 'wife', scan_group=True)
        self.assertFalse(self.context['wives']['u1'].get('divorced'))
        self.messages.assert_awaited_once_with(self.bot, '你今天没有可以离婚的群友。')


if __name__ == '__main__':
    unittest.main()
