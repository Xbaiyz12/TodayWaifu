"""「强娶」：按艾特 / QQ 号指定群友，官机用 openid 艾特。

随机路径（「娶群友」）可以在取不到头像时换下一个候选，指定路径没有备选，因此三类拒绝
都必须说得清楚：本群查不到这个人、这个人的头像拿不到、今天已经娶过别人。这里跑真实
函数验证这些分支真的走到，而不是匹配源码文本。

另外两处必须成立，否则用户会白丢当天的名额：头像**先取到再落库**；并发落库时以先写
的为准（重复点同一个人按幂等处理，不重新写、不重新下载）。

强娶消耗积分（缺省 30），因此扣费时序同样是契约：任何拒绝分支都不能先扣分，头像取不到
不能扣，并发下别人先落库或写库失败必须原额退回——用户看不到的后台写库失败，就是一次
「扣了分没娶到」。
"""

from __future__ import annotations

import ast
import asyncio
import logging
import unittest
from types import SimpleNamespace
from pathlib import Path
from dataclasses import dataclass
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
DAILY_PATH = ROOT / 'TodayWaifu' / 'daily.py'
MEMBERS_PATH = ROOT / 'TodayWaifu' / 'members.py'
STORE_PATH = ROOT / 'TodayWaifu' / 'daily_store.py'
DISPLAY_PATH = ROOT / 'TodayWaifu' / 'display_name.py'

USER = '30002'
TARGET = '40001'
AVATAR_URL = f'https://q1.qlogo.cn/g?b=qq&nk={TARGET}&s=640'


class _DatabaseError(Exception):
    """代替 sqlalchemy.exc.SQLAlchemyError：测试环境不装驱动，只验证分支。"""


def _extract(path: Path, names: tuple[str, ...], namespace: dict[str, object]) -> None:
    """把指定函数摘进命名空间（模块级 import 不可解析，依赖由调用方注入）。"""
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            body.append(node)
    missing = set(names) - {getattr(node, 'name', '') for node in body}
    if missing:
        raise AssertionError(f'{path.name} 中找不到: {sorted(missing)}')
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.Module(body=[future, *body], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102


def _extract_constants(path: Path, names: tuple[str, ...], namespace: dict[str, object]) -> None:
    """摘取模块级常量赋值，避免测试里另抄一份字面量。"""
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in names:
                exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), namespace)
                found.add(target.id)
    missing = set(names) - found
    if missing:
        raise AssertionError(f'{path.name} 中找不到常量: {sorted(missing)}')


def _ev(group_id: str | None = '100') -> SimpleNamespace:
    return SimpleNamespace(user_id=USER, group_id=group_id, bot_id='onebot', bot_self_id='999000')


class MemberLookupTests(unittest.IsolatedAsyncioTestCase):
    """`_member_by_user_id`：先认本群名单，再按 (群, 用户) 精确查库。"""

    def _build(
        self,
        listed: tuple[object, ...] = (),
        row: object = None,
        error: Exception | None = None,
    ) -> tuple[dict[str, object], AsyncMock]:
        namespace: dict[str, object] = {}
        _extract_constants(
            DISPLAY_PATH,
            ('_PLACEHOLDER_VALUES', '_ID_HEAD_KEEP', '_ID_TAIL_KEEP', '_ID_KEEP_WHOLE'),
            namespace,
        )
        _extract(DISPLAY_PATH, ('usable_name', 'placeholder_name'), namespace)
        _extract(
            MEMBERS_PATH,
            ('_valid_member_text', '_qq_avatar_url', '_resolve_member_avatar', '_member_by_user_id'),
            namespace,
        )
        select = AsyncMock(side_effect=error) if error else AsyncMock(return_value=row)
        namespace.update(_DOMAIN)
        namespace.update(
            {
                '_load_group_member_candidates': AsyncMock(return_value=listed),
                'CoreUser': SimpleNamespace(base_select_data=select),
                'SQLAlchemyError': _DatabaseError,
                'logger': logging.getLogger('test_marry_member'),
                'LOG_PREFIX': '[test]',
            }
        )
        return namespace, select

    async def test_group_list_wins_so_the_nickname_is_what_the_group_sees(self) -> None:
        member = SimpleNamespace(name='本群群名片', user_id=TARGET, avatar='')
        namespace, select = self._build(listed=(member,))

        found = await namespace['_member_by_user_id'](_ev(), TARGET)

        self.assertEqual(found.name, '本群群名片')
        # 数字 ID 没有平台头像时用 QQ 头像接口兜底，否则后续下载会因空地址直接放弃
        self.assertEqual(found.avatar, AVATAR_URL)
        select.assert_not_awaited()

    async def test_group_list_avatar_is_resolved_to_a_public_url(self) -> None:
        member = SimpleNamespace(name='群友', user_id=TARGET, avatar='https://example.com/a.png')
        namespace, _ = self._build(listed=(member,))

        found = await namespace['_member_by_user_id'](_ev(), TARGET)

        self.assertEqual(found.avatar, 'https://example.com/a.png')

    async def test_member_missing_from_list_is_looked_up_by_group_and_user(self) -> None:
        # 名单是「说过话的人」的快照（Core 每 60 秒批量刷写），刚进群的人只能查库
        row = SimpleNamespace(user_name='库里的昵称', user_icon='')
        namespace, select = self._build(row=row)

        found = await namespace['_member_by_user_id'](_ev(), TARGET)

        self.assertEqual(found.name, '库里的昵称')
        self.assertEqual(found.avatar, AVATAR_URL)
        select.assert_awaited_once_with(user_id=TARGET, group_id='100')

    async def test_openid_without_icon_reports_no_avatar(self) -> None:
        # 官机 openid 没有 QQ 号接口可兜底：拿不到头像就是空串，由调用方明确拒绝
        openid = 'A1B2C3D4E5F60718293A4B5C6D7E8F90'
        row = SimpleNamespace(user_name='官机群友', user_icon='')
        namespace, _ = self._build(row=row)

        found = await namespace['_member_by_user_id'](_ev(), openid)

        self.assertEqual(found.name, '官机群友')
        self.assertEqual(found.avatar, '')

    async def test_unknown_user_is_not_invented(self) -> None:
        namespace, _ = self._build(row=None)

        self.assertIsNone(await namespace['_member_by_user_id'](_ev(), TARGET))

    async def test_database_failure_degrades_to_not_found(self) -> None:
        namespace, _ = self._build(error=_DatabaseError('boom'))

        self.assertIsNone(await namespace['_member_by_user_id'](_ev(), TARGET))

    async def test_private_chat_has_no_member_list(self) -> None:
        namespace, select = self._build(row=None)

        self.assertIsNone(await namespace['_member_by_user_id'](_ev(group_id=None), TARGET))
        select.assert_not_awaited()


def _store_namespace() -> dict[str, object]:
    """真实的记录序列化/还原，避免测试另写一份结构。"""
    namespace: dict[str, object] = {}
    _extract(STORE_PATH, ('_record_to_dict', '_record_from_dict'), namespace)
    namespace.update(
        {
            '_is_valid_image_ref': lambda ref: bool(ref),
            '_today_key': lambda: '2026-12-14',
            '_user_key': lambda ev, user_id=None: str(user_id or ev.user_id),
            'name_from_event': lambda ev, user_id=None: f'name-{user_id or ev.user_id}',
            'time': __import__('time'),
            'logger': logging.getLogger('test_marry_member'),
            'LOG_PREFIX': '[test]',
        }
    )
    return namespace


def _marry_record(name: str = '别人的群友', target: str = '88888', image: str = AVATAR_URL) -> dict[str, object]:
    return {
        'name': name,
        'role_ids': ['群友'],
        'image': image,
        'record_type': 'member',
        'target_user_id': target,
    }


class StrongMarryCommandTests(unittest.IsolatedAsyncioTestCase):
    """`_send_marry_member_by_target`：拒绝的理由要准，成功时先取头像再落库。"""

    def _build(
        self,
        *,
        enabled: bool = True,
        target: str | None = TARGET,
        contexts: list[dict[str, dict[str, object]]] | None = None,
        member: object = None,
        avatar: bytes | None = b'avatar-bytes',
        cost: int = 30,
        balance: int = 100,
        free: bool = False,
        spend_ok: bool = True,
        balance_error: Exception | None = None,
        save_error: Exception | None = None,
    ) -> tuple[dict[str, object], dict[str, AsyncMock]]:
        safe_send = AsyncMock()
        save = AsyncMock(side_effect=save_error) if save_error else AsyncMock()
        show = AsyncMock()
        send_avatar = AsyncMock()
        lookup = AsyncMock(return_value=member)
        fetch = AsyncMock(return_value=avatar)
        get_balance = AsyncMock(side_effect=balance_error) if balance_error else AsyncMock(return_value=balance)
        spend = AsyncMock(return_value=spend_ok)
        add = AsyncMock(return_value=True)
        queue = list(contexts or [{}])
        load = AsyncMock(side_effect=lambda ev: queue.pop(0) if len(queue) > 1 else queue[0])
        namespace = _store_namespace()
        namespace.update(
            {
                '_marry_member_enabled': lambda: enabled,
                '_safe_send': safe_send,
                '_get_event_target_user_id': lambda ev: target,
                '_daily_context_lock': lambda ev: asyncio.Lock(),
                '_load_daily_context': load,
                '_show_marry_member': show,
                '_member_by_user_id': lookup,
                '_fetch_member_avatar_bytes': fetch,
                '_save_daily_records': save,
                '_build_member_text': lambda member, mode='daily': f'你娶到的群友是{member.name}',
                '_cfg': lambda key: True,
                '_send_plain_member_avatar': send_avatar,
                'WifeRecord': WIFE_RECORD,
                '_marry_member_cost': lambda: cost,
                '_is_specify_free': lambda ev: free,
                '_get_balance': get_balance,
                '_spend_points': spend,
                '_add_points': add,
            }
        )
        _extract(DAILY_PATH, ('_send_marry_member_by_target',), namespace)
        mocks = {
            'safe_send': safe_send,
            'save': save,
            'show': show,
            'lookup': lookup,
            'fetch': fetch,
            'send_avatar': send_avatar,
            'load': load,
            'balance': get_balance,
            'spend': spend,
            'add': add,
        }
        return namespace, mocks

    async def test_feature_switch_off_is_silent(self) -> None:
        namespace, mocks = self._build(enabled=False)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        mocks['safe_send'].assert_not_awaited()
        mocks['save'].assert_not_awaited()

    async def test_private_chat_is_refused(self) -> None:
        namespace, mocks = self._build()

        await namespace['_send_marry_member_by_target'](object(), _ev(group_id=None))

        self.assertIn('群聊', mocks['safe_send'].await_args.args[1])

    async def test_missing_target_shows_how_to_specify_one(self) -> None:
        namespace, mocks = self._build(target=None)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        message = mocks['safe_send'].await_args.args[1]
        self.assertIn('艾特', message)
        self.assertIn('QQ', message)
        # 用法提示要先说清价格：等用户选好人再告诉他付不起，等于白挑一次
        self.assertIn('30 积分', message)
        self.assertIn('主人免费', message)

    async def test_self_target_is_refused(self) -> None:
        namespace, mocks = self._build(target=USER)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertIn('强娶自己', mocks['safe_send'].await_args.args[1])
        mocks['lookup'].assert_not_awaited()

    async def test_bot_target_is_refused(self) -> None:
        namespace, mocks = self._build(target='999000')

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertIn('强娶自己', mocks['safe_send'].await_args.args[1])

    async def test_divorced_today_is_refused(self) -> None:
        namespace, mocks = self._build(
            contexts=[{'marry_members': {USER: {**_marry_record(), 'divorced': True}}}]
        )

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertIn('离婚', mocks['safe_send'].await_args.args[1])
        mocks['lookup'].assert_not_awaited()
        mocks['save'].assert_not_awaited()

    async def test_someone_else_today_blocks_the_command(self) -> None:
        namespace, mocks = self._build(contexts=[{'marry_members': {USER: _marry_record()}}])

        await namespace['_send_marry_member_by_target'](object(), _ev())

        message = mocks['safe_send'].await_args.args[1]
        self.assertIn('每天只能娶一个', message)
        self.assertIn('别人的群友', message)
        mocks['lookup'].assert_not_awaited()
        mocks['save'].assert_not_awaited()

    async def test_same_member_again_is_idempotent(self) -> None:
        record = _marry_record(name='同一个人', target=TARGET)
        namespace, mocks = self._build(contexts=[{'marry_members': {USER: record}}])

        await namespace['_send_marry_member_by_target'](object(), _ev())

        mocks['show'].assert_awaited_once()
        mocks['lookup'].assert_not_awaited()
        mocks['save'].assert_not_awaited()
        # 重复发同一个人只是把已有记录再展示一次，不能再扣一次分
        mocks['spend'].assert_not_awaited()

    async def test_unknown_member_is_reported_instead_of_substituted(self) -> None:
        namespace, mocks = self._build(member=None)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertIn('没有找到这位群友', mocks['safe_send'].await_args.args[1])
        mocks['save'].assert_not_awaited()
        mocks['spend'].assert_not_awaited()

    async def test_member_without_avatar_is_refused_before_download(self) -> None:
        member = SimpleNamespace(name='无头像', user_id=TARGET, avatar='')
        namespace, mocks = self._build(member=member)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertIn('头像', mocks['safe_send'].await_args.args[1])
        mocks['fetch'].assert_not_awaited()
        mocks['save'].assert_not_awaited()

    async def test_download_failure_does_not_burn_the_daily_slot(self) -> None:
        member = SimpleNamespace(name='群友', user_id=TARGET, avatar=AVATAR_URL)
        namespace, mocks = self._build(member=member, avatar=None)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertIn('头像', mocks['safe_send'].await_args.args[1])
        mocks['save'].assert_not_awaited()
        mocks['send_avatar'].assert_not_awaited()
        # 头像没取到就还没扣分：先扣再下载，图床抽风一次就白扣 30
        mocks['spend'].assert_not_awaited()

    async def test_success_saves_record_then_sends_prefetched_avatar(self) -> None:
        member = SimpleNamespace(name='被强娶的人', user_id=TARGET, avatar=AVATAR_URL)
        namespace, mocks = self._build(member=member)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        mocks['fetch'].assert_awaited_once()
        mocks['save'].assert_awaited_once()
        updates = mocks['save'].await_args.args[1]
        bucket, key, record = updates[0]
        self.assertEqual((bucket, key), ('marry_members', USER))
        self.assertEqual(record['name'], '被强娶的人')
        self.assertEqual(record['target_user_id'], TARGET)
        # 记录里存的必须是可再解析的头像地址，否则下次展示会退化成「头像失效」
        self.assertEqual(record['image'], AVATAR_URL)
        # 发送复用刚下载的字节：再取一次既慢又多一个失败点
        mocks['send_avatar'].assert_awaited_once()
        self.assertEqual(mocks['send_avatar'].await_args.args[1], b'avatar-bytes')
        # 成功路径按配置价扣一次，且文案里要写明扣了多少：扣了分不吭声等于暗扣
        mocks['spend'].assert_awaited_once_with(USER, 'onebot', 30)
        self.assertIn('已消耗 30 积分', mocks['send_avatar'].await_args.args[2])

    async def test_insufficient_balance_is_refused_before_downloading_avatar(self) -> None:
        member = SimpleNamespace(name='被强娶的人', user_id=TARGET, avatar=AVATAR_URL)
        namespace, mocks = self._build(member=member, balance=5)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        message = mocks['safe_send'].await_args.args[1]
        self.assertIn('30 积分', message)
        self.assertIn('5 分', message)
        self.assertIn('主人免费', message)
        # 余额不足时不该白跑图床，也不该扣分、落库
        mocks['fetch'].assert_not_awaited()
        mocks['spend'].assert_not_awaited()
        mocks['save'].assert_not_awaited()
        mocks['send_avatar'].assert_not_awaited()

    async def test_balance_lookup_failure_is_told_to_the_user(self) -> None:
        # _get_balance 已把库异常收敛成 RuntimeError；转达给用户，而不是冒到 SV 层变「没反应」
        error = RuntimeError('查询积分失败，请稍后再试')
        member = SimpleNamespace(name='被强娶的人', user_id=TARGET, avatar=AVATAR_URL)
        namespace, mocks = self._build(member=member, balance_error=error)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertEqual(mocks['safe_send'].await_args.args[1], str(error))
        mocks['save'].assert_not_awaited()
        mocks['spend'].assert_not_awaited()

    async def test_spend_failure_does_not_write_the_record(self) -> None:
        member = SimpleNamespace(name='被强娶的人', user_id=TARGET, avatar=AVATAR_URL)
        namespace, mocks = self._build(member=member, spend_ok=False)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertIn('兑换失败', mocks['safe_send'].await_args.args[1])
        mocks['save'].assert_not_awaited()
        mocks['send_avatar'].assert_not_awaited()

    async def test_free_config_skips_balance_and_charge(self) -> None:
        # 配置改 0（或积分功能关闭）时必须完全不碰积分：否则「免费」版本反而查库报错
        member = SimpleNamespace(name='被强娶的人', user_id=TARGET, avatar=AVATAR_URL)
        namespace, mocks = self._build(member=member, cost=0)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        mocks['balance'].assert_not_awaited()
        mocks['spend'].assert_not_awaited()
        mocks['save'].assert_awaited_once()
        self.assertEqual(mocks['send_avatar'].await_args.args[2], '你娶到的群友是被强娶的人')

    async def test_master_is_free_even_with_zero_balance(self) -> None:
        # 主人与「指定老婆」同一口径免费：余额 0 也能娶，且不从账上扣
        member = SimpleNamespace(name='被强娶的人', user_id=TARGET, avatar=AVATAR_URL)
        namespace, mocks = self._build(member=member, balance=0, free=True)

        await namespace['_send_marry_member_by_target'](object(), _ev())

        mocks['balance'].assert_not_awaited()
        mocks['spend'].assert_not_awaited()
        mocks['save'].assert_awaited_once()
        self.assertEqual(mocks['send_avatar'].await_args.args[2], '你娶到的群友是被强娶的人')

    async def test_master_is_still_bound_by_the_daily_slot(self) -> None:
        # 免费不是豁免每日一个：判定顺序错了会让主人一天换好几个
        namespace, mocks = self._build(free=True, contexts=[{'marry_members': {USER: _marry_record()}}])

        await namespace['_send_marry_member_by_target'](object(), _ev())

        self.assertIn('每天只能娶一个', mocks['safe_send'].await_args.args[1])
        mocks['save'].assert_not_awaited()
        mocks['spend'].assert_not_awaited()

    async def test_concurrent_write_keeps_the_first_record(self) -> None:
        member = SimpleNamespace(name='被强娶的人', user_id=TARGET, avatar=AVATAR_URL)
        first_written = _marry_record(name='先落库的', target='77777')
        namespace, mocks = self._build(
            member=member,
            contexts=[{}, {'marry_members': {USER: first_written}}],
        )

        await namespace['_send_marry_member_by_target'](object(), _ev())

        mocks['save'].assert_not_awaited()
        mocks['show'].assert_awaited_once()
        self.assertEqual(mocks['send_avatar'].await_count, 0)
        # 这一单没生效，扣掉的积分要原额退回
        mocks['add'].assert_awaited_once_with(USER, 'onebot', 30)

    async def test_write_failure_refunds_the_points_and_reports_the_error(self) -> None:
        member = SimpleNamespace(name='被强娶的人', user_id=TARGET, avatar=AVATAR_URL)
        boom = RuntimeError('db down')
        namespace, mocks = self._build(member=member, save_error=boom)

        with self.assertRaises(RuntimeError):
            await namespace['_send_marry_member_by_target'](object(), _ev())

        # 已扣分但记录没落库：必须退回，否则用户明天还在为一个看不见的结果买单
        mocks['add'].assert_awaited_once_with(USER, 'onebot', 30)
        mocks['send_avatar'].assert_not_awaited()


class MarryMemberCostTests(unittest.TestCase):
    """单价读取：缺省 30、管理员改价生效、配置 0 与积分总开关关闭都免费。

    开关关闭必须免费：那时没有任何积分来源，照价收费等于让「强娶」永久不可用。
    """

    def _cost(self, *, economy: bool = True, configured: object = None) -> tuple[int, list[tuple[str, int, int]]]:
        calls: list[tuple[str, int, int]] = []

        def cfg_int(key: str, default: int = 0, minimum: int = 0) -> int:
            calls.append((key, default, minimum))
            if configured is None:
                return default
            return max(minimum, configured)  # type: ignore[arg-type]

        namespace: dict[str, object] = {}
        _extract_constants(DAILY_PATH, ('_MARRY_MEMBER_COST_DEFAULT',), namespace)
        _extract(DAILY_PATH, ('_marry_member_cost',), namespace)
        namespace.update({'economy_enabled': lambda: economy, '_cfg_int': cfg_int})
        return namespace['_marry_member_cost'](), calls  # type: ignore[operator]

    def test_default_is_thirty(self) -> None:
        cost, calls = self._cost()
        self.assertEqual(cost, 30)
        # 单价必须来自配置项，否则控制台改价改不动
        self.assertEqual(calls, [('DailyWifeMarryMemberCost', 30, 0)])

    def test_configured_price_wins(self) -> None:
        cost, _ = self._cost(configured=88)
        self.assertEqual(cost, 88)

    def test_zero_price_is_free(self) -> None:
        cost, _ = self._cost(configured=0)
        self.assertEqual(cost, 0)

    def test_closed_economy_is_free_without_reading_config(self) -> None:
        cost, calls = self._cost(economy=False, configured=88)
        self.assertEqual(cost, 0)
        self.assertEqual(calls, [])


class StrongMarryRegistrationTests(unittest.TestCase):
    """命令必须以 prefix + fullmatch 成对注册。

    只挂 fullmatch 的话，「强娶 123456」这类带 QQ 号的消息（正文不再等于命令词）根本
    不会命中；只挂 prefix 的话，裸命令词连用法提示都给不出来。抢夺当初踩的就是这个坑。
    """

    def _registered(self) -> dict[str, list[tuple[str, tuple[str, ...]]]]:
        tree = ast.parse(DAILY_PATH.read_text(encoding='utf-8-sig'))
        found: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call) or not decorator.args:
                    continue
                func = decorator.func
                if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)):
                    continue
                if func.value.id != 'marry_member_sv' or func.attr not in {'on_prefix', 'on_fullmatch'}:
                    continue
                first = decorator.args[0]
                words = []
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    words = [first.value]
                elif isinstance(first, ast.Tuple):
                    words = [item.value for item in first.elts if isinstance(item, ast.Constant)]
                found.setdefault(func.attr, []).append((node.name, tuple(words)))
        return found

    def test_strong_marry_is_registered_for_both_shapes(self) -> None:
        registered = self._registered()

        prefixes = [words for _, words in registered.get('on_prefix', [])]
        fullmatches = [words for _, words in registered.get('on_fullmatch', [])]
        self.assertTrue(any('强娶' in words for words in prefixes), prefixes)
        self.assertTrue(any('强娶' in words for words in fullmatches), fullmatches)


def _domain_classes() -> dict[str, object]:
    """真实领域 dataclass（不依赖 GsCore），只摘取类定义。"""
    namespace: dict[str, object] = {'dataclass': dataclass}
    module = ast.parse((ROOT / 'TodayWaifu' / 'domain.py').read_text(encoding='utf-8-sig'))
    body = [
        node
        for node in module.body
        if isinstance(node, ast.ClassDef) and node.name in {'WifeRecord', 'MemberCandidate', 'RoleCandidate'}
    ]
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    built = ast.Module(body=[future, *body], type_ignores=[])
    ast.fix_missing_locations(built)
    exec(compile(built, 'domain.py', 'exec'), namespace)  # noqa: S102
    return namespace


_DOMAIN = _domain_classes()
WIFE_RECORD = _DOMAIN['WifeRecord']


if __name__ == '__main__':
    unittest.main()
