"""拉黑群：名单存储、SV 静默拦截与群主/管理员指令。

拉黑的效果是「整个插件在本群静默」：core 在匹配阶段就按 SV 的 black_list 丢弃事件，
因此不抽卡、不扣积分、也不回「没反应」。这条链路有一个例外：拉黑群自身的 SV 不能被
拦——被拉黑的群里只有它还能回话，否则拉黑后就只剩改配置文件能解开。

存储与指令按既有惯例分别验证：存储模块用替身配置按路径加载，指令用真实源码 AST
抽出并注入桩。另锁住两个容易踩的边界：权限只认本群（不能填别人的群号），以及追加
黑名单必须整体替换 list 而不是就地 extend（否则会写进 core 的持久化配置）。
"""

from __future__ import annotations

import ast
import sys
import json
import types
import unittest
import importlib.util
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'TodayWaifu'
CMD_PATH = PLUGIN / 'group_block_cmd.py'
STORE_PATH = PLUGIN / 'group_blocklist.py'
SHARED_PATH = PLUGIN / 'shared.py'

GROUP = '666666'
OTHER_GROUP = '777777'
# QQ 官方机器人没有数字群号，事件里的 group_id 是 32 位十六进制 group_openid
OFFICIAL_GROUP = 'C323B3F02ABC51812D15213A9F97A79D'


# ── 存储模块：替身配置 + 按文件路径加载 ─────────────────────────────────────


def _make_package(name: str, path: Path) -> types.ModuleType:
    package = types.ModuleType(name)
    setattr(package, '__path__', [str(path)])
    sys.modules[name] = package
    return package


def _load_store_module(fake_config: object):
    """加载 group_blocklist：把 `..daily_wife_config` 指向替身配置后清理干净。"""
    outer_name = 'tw_outer_block'
    parent_name = f'{outer_name}.tw_plugin'
    config_name = f'{outer_name}.daily_wife_config'
    module_name = f'{parent_name}.group_blocklist'
    created = [outer_name, parent_name, config_name, module_name]
    saved = {name: sys.modules.pop(name, None) for name in created}
    saved.pop(outer_name, None)

    _make_package(outer_name, PLUGIN.parent)
    _make_package(parent_name, PLUGIN)
    config_module = types.ModuleType(config_name)
    setattr(config_module, 'DailyWifeConfig', fake_config)
    sys.modules[config_name] = config_module
    try:
        spec = importlib.util.spec_from_file_location(module_name, STORE_PATH)
        if spec is None or spec.loader is None:
            raise RuntimeError('cannot load group_blocklist.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        for name in created:
            sys.modules.pop(name, None)
        for name, original in saved.items():
            if original is not None:
                sys.modules[name] = original


class _FakeConfig:
    def __init__(self) -> None:
        self.data: object = []
        self.allow_write = True
        self.writes = 0

    def get_config(self, key: str) -> SimpleNamespace:
        return SimpleNamespace(data=self.data)

    def set_config(self, key: str, value: object) -> bool:
        if not self.allow_write:
            return False
        self.data = value
        self.writes += 1
        return True


class GroupBlocklistStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = _FakeConfig()
        self.module = _load_store_module(self.config)

    def test_console_string_with_mixed_separators_is_parsed(self) -> None:
        self.config.data = '111111, 222222，333333;444444\n555555'
        self.assertEqual(
            self.module.load_blocked_groups(),
            ['111111', '222222', '333333', '444444', '555555'],
        )

    def test_invalid_entries_are_ignored_and_duplicates_deduped(self) -> None:
        # 手填备注、空行、非数字或过短的串都不该被当成群号写进拦截集合
        self.config.data = ['666666', ' 666666 ', 'abc', '1234', '1234567890123456', '', None]
        self.assertEqual(self.module.load_blocked_groups(), ['666666'])

    def test_add_appends_and_persists(self) -> None:
        self.config.data = ['111111']

        added = self.module.add_blocked_group(GROUP)

        self.assertEqual(added, [GROUP])
        self.assertEqual(self.config.data, ['111111', GROUP])

    def test_add_existing_is_not_counted_again(self) -> None:
        self.config.data = [GROUP]

        self.assertEqual(self.module.add_blocked_group(GROUP), [])
        self.assertEqual(self.config.writes, 0)

    def test_add_rejects_non_group_number(self) -> None:
        self.assertEqual(self.module.add_blocked_group('abc'), [])
        self.assertEqual(self.config.data, [])

    def test_qq_official_group_openid_is_accepted_as_group_id(self) -> None:
        # 官机群没有数字群号：只认纯数字会让官机里发「拉黑群」被判成非法群号并回保存失败
        self.config.data = []

        added = self.module.add_blocked_group(OFFICIAL_GROUP)

        self.assertEqual(added, [OFFICIAL_GROUP])
        self.assertEqual(self.config.data, [OFFICIAL_GROUP])
        self.assertTrue(self.module.is_group_blocked(OFFICIAL_GROUP))

    def test_qq_official_openid_can_be_removed_and_keeps_case(self) -> None:
        self.config.data = [OFFICIAL_GROUP]

        removed = self.module.remove_blocked_group(f' {OFFICIAL_GROUP} ')

        self.assertEqual(removed, [OFFICIAL_GROUP])
        self.assertEqual(self.config.data, [])
        self.assertFalse(self.module.is_group_blocked(OFFICIAL_GROUP))

    def test_remove_drops_only_the_target(self) -> None:
        self.config.data = ['111111', GROUP, '222222']

        removed = self.module.remove_blocked_group(GROUP)

        self.assertEqual(removed, [GROUP])
        self.assertEqual(self.config.data, ['111111', '222222'])

    def test_remove_missing_is_not_counted(self) -> None:
        self.config.data = ['111111']

        self.assertEqual(self.module.remove_blocked_group(GROUP), [])
        self.assertEqual(self.config.writes, 0)

    def test_add_write_failure_reports_nothing_added(self) -> None:
        # 落盘被拒绝时若返回新增，指令会回「已拉黑」而磁盘没有任何变化
        self.config.allow_write = False

        self.assertEqual(self.module.add_blocked_group(GROUP), [])
        self.assertFalse(self.module.is_group_blocked(GROUP))

    def test_remove_write_failure_reports_nothing_removed(self) -> None:
        self.config.data = [GROUP]
        self.config.allow_write = False

        self.assertEqual(self.module.remove_blocked_group(GROUP), [])
        self.assertEqual(self.config.data, [GROUP])

    def test_is_group_blocked_normalises_int_and_whitespace(self) -> None:
        self.config.data = [GROUP]

        self.assertTrue(self.module.is_group_blocked(int(GROUP)))
        self.assertTrue(self.module.is_group_blocked(f' {GROUP} '))
        self.assertFalse(self.module.is_group_blocked(None))
        self.assertFalse(self.module.is_group_blocked(OTHER_GROUP))


# ── AST 抽取工具 ────────────────────────────────────────────────────────────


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


def _extract(path: Path, names: tuple[str, ...], namespace: dict[str, object]) -> None:
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            node.decorator_list = []
            body.append(node)
    missing = set(names) - {getattr(node, 'name', '') for node in body}
    if missing:
        raise AssertionError(f'{path.name} 中找不到: {sorted(missing)}')
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.Module(body=[future, *body], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102


# ── 权限判定 ────────────────────────────────────────────────────────────────


class GroupManagerPermissionTests(unittest.TestCase):
    def _fn(self, *, core_masters: list[str] | None = None, whitelist: list[str] | None = None):
        namespace: dict[str, object] = {
            'core_config': SimpleNamespace(
                get_config=lambda key: list(core_masters or []) if key == 'masters' else []
            ),
            'whitelist_ids': lambda: set(whitelist or []),
        }
        _extract(SHARED_PATH, ('_is_master', '_is_group_manager'), namespace)
        return namespace['_is_group_manager']

    def test_owner_admin_master_superuser_pass(self) -> None:
        is_manager = self._fn()
        for pm in (0, 1, 2, 3):
            self.assertTrue(is_manager(SimpleNamespace(user_pm=pm, user_id='10001')), pm)

    def test_ordinary_member_is_refused(self) -> None:
        is_manager = self._fn()
        self.assertFalse(is_manager(SimpleNamespace(user_pm=6, user_id='10001')))

    def test_plugin_whitelist_grants_manager_rights_on_roleless_platform(self) -> None:
        # QQ 官方机器人所有成员都是 pm=6：主人名单内的管理员必须能通过，否则永远报没权限
        is_manager = self._fn(whitelist=['OFFICIAL_ADMIN'])
        self.assertTrue(is_manager(SimpleNamespace(user_pm=6, user_id='OFFICIAL_ADMIN')))

    def test_core_master_is_granted_even_when_pm_is_member(self) -> None:
        is_manager = self._fn(core_masters=['MASTER'])
        self.assertTrue(is_manager(SimpleNamespace(user_pm=6, user_id='MASTER')))

    def test_other_members_are_still_refused_with_whitelist_configured(self) -> None:
        is_manager = self._fn(core_masters=['MASTER'], whitelist=['OFFICIAL_ADMIN'])
        self.assertFalse(is_manager(SimpleNamespace(user_pm=6, user_id='STRANGER')))

    def test_missing_or_broken_pm_fails_closed(self) -> None:
        is_manager = self._fn()
        self.assertFalse(is_manager(SimpleNamespace(user_id='10001')))
        self.assertFalse(is_manager(SimpleNamespace(user_pm='abc', user_id='10001')))
        self.assertFalse(is_manager(SimpleNamespace(user_pm=None, user_id='10001')))


# ── SV 静默拦截 ─────────────────────────────────────────────────────────────


class _FakeSV:
    def __init__(self, name: str, black_list: list[str] | None = None) -> None:
        self.name = name
        self.black_list = list(black_list or [])


class ApplyBlockedGroupsTests(unittest.TestCase):
    def _build(self, *, blocked: set[str], sVs: list[_FakeSV]):
        manage = _FakeSV('今日老婆-拉黑群')
        svs = [*sVs, manage]
        sl = SimpleNamespace(
            plugins={'TodayWaifu': object()},
            detail_lst={},
        )
        # detail_lst 以插件实例为键：用同一对象塞进去
        sl.detail_lst[sl.plugins['TodayWaifu']] = svs
        namespace: dict[str, object] = {
            'SL': sl,
            'group_block_sv': manage,
            'blocked_group_ids': lambda: set(blocked),
        }
        _extract_constants(CMD_PATH, ('_PLUGIN_NAME', '_APPLIED_ATTR'), namespace)
        _extract(CMD_PATH, ('_plugin_svs', 'apply_blocked_groups'), namespace)
        return namespace, svs, manage

    def test_marks_every_plugin_sv_except_the_management_one(self) -> None:
        daily_sv = _FakeSV('今日老婆-每日抽取')
        rob_sv = _FakeSV('今日老婆-抢老婆')
        namespace, svs, manage = self._build(blocked={GROUP}, sVs=[daily_sv, rob_sv])

        namespace['apply_blocked_groups']()

        self.assertIn(GROUP, daily_sv.black_list)
        self.assertIn(GROUP, rob_sv.black_list)
        # 管理 SV 是恢复通道：被拉黑的群里只有它还能回话
        self.assertNotIn(GROUP, manage.black_list)

    def test_replaces_list_instead_of_mutating_core_owned_list(self) -> None:
        """core 的插件配置与 sv.black_list 共用同一 list：就地 extend 会污染配置。"""
        original = ['888888']
        sv = _FakeSV('今日老婆-每日抽取')
        sv.black_list = original
        namespace, _, _ = self._build(blocked={GROUP}, sVs=[sv])

        namespace['apply_blocked_groups']()

        self.assertEqual(original, ['888888'])
        self.assertEqual(sv.black_list, ['888888', GROUP])

    def test_owner_configured_entry_survives_unblock(self) -> None:
        sv = _FakeSV('今日老婆-每日抽取', ['888888'])
        namespace, _, _ = self._build(blocked={GROUP}, sVs=[sv])

        namespace['apply_blocked_groups']()
        namespace['blocked_group_ids'] = lambda: set()
        namespace['apply_blocked_groups']()

        # 解除拉黑只撤销本插件追加的群号，主人自己配在 SV 上的不能被顺手删掉
        self.assertEqual(sv.black_list, ['888888'])

    def test_owner_entry_for_same_group_is_not_removed_by_unblock(self) -> None:
        sv = _FakeSV('今日老婆-每日抽取', [GROUP])
        namespace, _, _ = self._build(blocked={GROUP}, sVs=[sv])

        namespace['apply_blocked_groups']()
        namespace['blocked_group_ids'] = lambda: set()
        namespace['apply_blocked_groups']()

        # 这个群本来就是主人配的黑名单，插件解除只清自己加的，不越权删主人的
        self.assertEqual(sv.black_list, [GROUP])

    def test_repeated_apply_is_idempotent(self) -> None:
        sv = _FakeSV('今日老婆-每日抽取')
        namespace, _, _ = self._build(blocked={GROUP}, sVs=[sv])

        namespace['apply_blocked_groups']()
        namespace['apply_blocked_groups']()

        self.assertEqual(sv.black_list, [GROUP])


# ── 指令行为 ────────────────────────────────────────────────────────────────


def _ev(
    *,
    group_id: str | None = GROUP,
    text: str = '',
    user_type: str = 'group',
) -> SimpleNamespace:
    return SimpleNamespace(
        group_id=group_id,
        text=text,
        user_type=user_type,
        user_id='10001',
        bot_id='onebot',
    )


class GroupBlockCommandTests(unittest.IsolatedAsyncioTestCase):
    def _build(
        self,
        *,
        manager: bool = True,
        official: bool = False,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        blocked: set[str] | None = None,
    ):
        safe_send = AsyncMock()
        apply = Mock()
        add_mock = Mock(return_value=add or [])
        remove_mock = Mock(return_value=remove or [])
        state = blocked if blocked is not None else set()
        namespace: dict[str, object] = {
            '_safe_send': safe_send,
            '_is_group_manager': lambda ev: manager,
            '_is_official_qq_event': lambda ev: official,
            'add_blocked_group': add_mock,
            'remove_blocked_group': remove_mock,
            'is_group_blocked': lambda gid: str(gid) in state,
            'apply_blocked_groups': apply,
        }
        _extract_constants(
            CMD_PATH, ('_OWN_GROUP_WORDS', '_SAVE_FAILED', '_OFFICIAL_ROLE_HINT'), namespace
        )
        _extract(
            CMD_PATH,
            (
                '_command_argument',
                '_group_target',
                '_permission_denied',
                'block_current_group',
                'unblock_current_group',
            ),
            namespace,
        )
        return namespace, {
            'send': safe_send,
            'apply': apply,
            'add': add_mock,
            'remove': remove_mock,
        }

    async def test_block_refuses_ordinary_member_without_touching_storage(self) -> None:
        namespace, mocks = self._build(manager=False)

        await namespace['block_current_group'](object(), _ev())

        self.assertIn('群主或群管理员', mocks['send'].await_args.args[1])
        self.assertNotIn('主人白名单', mocks['send'].await_args.args[1])
        mocks['add'].assert_not_called()
        mocks['apply'].assert_not_called()

    async def test_official_bot_refusal_explains_whitelist_workaround(self) -> None:
        # 官机拿不到群身份，真正的群管需要知道能让主人怎么授权，否则永远卡在「没权限」
        namespace, mocks = self._build(manager=False, official=True)

        await namespace['block_current_group'](object(), _ev())

        message = mocks['send'].await_args.args[1]
        self.assertIn('群主或群管理员', message)
        self.assertIn('添加主人白名单', message)
        self.assertIn('无法自动识别', message)
        mocks['add'].assert_not_called()

    async def test_block_refuses_private_chat(self) -> None:
        namespace, mocks = self._build()

        await namespace['block_current_group'](object(), _ev(group_id=None, user_type='direct'))

        self.assertIn('只能在群里', mocks['send'].await_args.args[1])
        mocks['add'].assert_not_called()

    async def test_block_refuses_another_group_number(self) -> None:
        # 群主权限只覆盖本群：填别的群号必须拒绝，不能把别人的群拉黑
        namespace, mocks = self._build()

        await namespace['block_current_group'](object(), _ev(text=OTHER_GROUP))

        self.assertIn('只能拉黑当前这个群', mocks['send'].await_args.args[1])
        mocks['add'].assert_not_called()

    async def test_block_accepts_own_group_number_and_own_group_words(self) -> None:
        for text in (GROUP, '本群', ''):
            with self.subTest(text=text):
                namespace, mocks = self._build(add=[GROUP])
                await namespace['block_current_group'](object(), _ev(text=text))
                mocks['add'].assert_called_once_with(GROUP)

    async def test_block_accepts_qq_official_openid_group(self) -> None:
        for text in ('', OFFICIAL_GROUP):
            with self.subTest(text=text):
                namespace, mocks = self._build(add=[OFFICIAL_GROUP])
                await namespace['block_current_group'](
                    object(), _ev(group_id=OFFICIAL_GROUP, text=text)
                )
                mocks['add'].assert_called_once_with(OFFICIAL_GROUP)
                mocks['apply'].assert_called_once()
                self.assertIn('不再响应', mocks['send'].await_args.args[1])

    async def test_block_openid_is_synced_into_sv_black_list(self) -> None:
        # 拦截依赖 core 的 sv.black_list：openid 必须原样写入，否则官机群里拉不黑
        sv = _FakeSV('今日老婆-每日抽取')
        namespace, svs, manage = ApplyBlockedGroupsTests()._build(
            blocked={OFFICIAL_GROUP}, sVs=[sv]
        )

        namespace['apply_blocked_groups']()

        self.assertEqual(sv.black_list, [OFFICIAL_GROUP])
        self.assertEqual(manage.black_list, [])

    async def test_block_success_reports_silence_and_how_to_recover(self) -> None:
        namespace, mocks = self._build(add=[GROUP])

        await namespace['block_current_group'](object(), _ev())

        mocks['add'].assert_called_once_with(GROUP)
        mocks['apply'].assert_called_once()
        message = mocks['send'].await_args.args[1]
        self.assertIn('不再响应', message)
        self.assertIn('解除拉黑群', message)

    async def test_block_already_blocked_is_idempotent(self) -> None:
        namespace, mocks = self._build(add=[], blocked={GROUP})

        await namespace['block_current_group'](object(), _ev())

        self.assertIn('已经在拉黑名单', mocks['send'].await_args.args[1])
        mocks['apply'].assert_not_called()

    async def test_block_write_failure_is_reported_as_failure(self) -> None:
        namespace, mocks = self._build(add=[], blocked=set())

        await namespace['block_current_group'](object(), _ev())

        self.assertIn('保存失败', mocks['send'].await_args.args[1])
        # 保存没成功就不能把群静默掉
        mocks['apply'].assert_not_called()

    async def test_unblock_refuses_ordinary_member(self) -> None:
        namespace, mocks = self._build(manager=False, blocked={GROUP})

        await namespace['unblock_current_group'](object(), _ev())

        self.assertIn('群主或群管理员', mocks['send'].await_args.args[1])
        mocks['remove'].assert_not_called()
        mocks['apply'].assert_not_called()

    async def test_unblock_success_restores_the_group(self) -> None:
        namespace, mocks = self._build(remove=[GROUP], blocked={GROUP})

        await namespace['unblock_current_group'](object(), _ev())

        mocks['remove'].assert_called_once_with(GROUP)
        mocks['apply'].assert_called_once()
        self.assertIn('恢复正常', mocks['send'].await_args.args[1])

    async def test_unblock_not_blocked_is_reported(self) -> None:
        namespace, mocks = self._build(remove=[], blocked=set())

        await namespace['unblock_current_group'](object(), _ev())

        self.assertIn('不在拉黑名单', mocks['send'].await_args.args[1])
        mocks['apply'].assert_not_called()

    async def test_unblock_write_failure_is_reported_as_failure(self) -> None:
        namespace, mocks = self._build(remove=[], blocked={GROUP})

        await namespace['unblock_current_group'](object(), _ev())

        self.assertIn('保存失败', mocks['send'].await_args.args[1])
        mocks['apply'].assert_not_called()


# ── 注册与配置契约 ──────────────────────────────────────────────────────────


class GroupBlockRegistrationTests(unittest.TestCase):
    def _decorators(self) -> dict[str, list[tuple[str, ...]]]:
        tree = ast.parse(CMD_PATH.read_text(encoding='utf-8-sig'))
        found: dict[str, list[tuple[str, ...]]] = {}
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call) or not decorator.args:
                    continue
                func = decorator.func
                if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)):
                    continue
                if func.value.id != 'group_block_sv' or func.attr not in {'on_prefix', 'on_fullmatch'}:
                    continue
                first = decorator.args[0]
                words: tuple[str, ...] = ()
                if isinstance(first, ast.Name):
                    words = (first.id,)
                elif isinstance(first, ast.Tuple):
                    words = tuple(item.value for item in first.elts if isinstance(item, ast.Constant))
                found.setdefault(func.attr, []).append(words)
        return found

    def test_block_and_unblock_registered_for_both_shapes(self) -> None:
        """裸命令词靠 fullmatch 兜底，带参数靠 prefix；少一边就会「有的写法没反应」。"""
        found = self._decorators()

        self.assertIn(('ADD_COMMANDS',), found.get('on_fullmatch', []))
        self.assertIn(('ADD_COMMANDS',), found.get('on_prefix', []))
        self.assertIn(('REMOVE_COMMANDS',), found.get('on_fullmatch', []))
        self.assertIn(('REMOVE_COMMANDS',), found.get('on_prefix', []))

    def test_import_syncs_existing_blocklist_on_startup(self) -> None:
        """导入即同步：上次拉黑的群要在第一条消息进来前就被拦住。"""
        source = CMD_PATH.read_text(encoding='utf-8-sig')
        self.assertIn('\napply_blocked_groups()', source)

    def test_management_sv_exists_in_shared(self) -> None:
        source = SHARED_PATH.read_text(encoding='utf-8-sig')
        self.assertIn("group_block_sv = SV('今日老婆-拉黑群'", source)

    def test_help_lists_both_commands(self) -> None:
        help_data = json.loads((ROOT / 'help.json').read_text(encoding='utf-8'))
        names = {row['name'] for row in help_data.get('拉黑群', {}).get('data', [])}
        self.assertEqual(names, {'拉黑群', '解除拉黑群'})

    def test_config_default_declares_blocked_groups_list(self) -> None:
        tree = ast.parse((ROOT / 'config_default.py').read_text(encoding='utf-8-sig'))
        keys: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                keys.add(node.value)
        self.assertIn('DailyWifeBlockedGroups', keys)


if __name__ == '__main__':
    unittest.main()
