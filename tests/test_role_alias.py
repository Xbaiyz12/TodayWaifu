"""角色别名：存储、解析接入与三条管理指令。

覆盖四层契约：
1. 存储层按 别名 -> 正式名 原子落盘，损坏/缺失按空表处理，别名冲突不覆盖别的角色；
2. ``_normalize_role_name`` 接入别名解析，所有按角色名匹配的入口无需各自处理；
3. 跨池指定老婆、战双按名匹配、分配老婆都能用别名命中正式角色；
4. 管理指令增删只认主人，查看对所有人开放，且反馈区分新增/已存在/被占用/无效。
"""

from __future__ import annotations

import re
import ast
import sys
import json
import tempfile
import unittest
import importlib.util
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'TodayWaifu'


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8-sig')


def _load_alias_module():
    name = 'tw_role_alias_test_module'
    spec = importlib.util.spec_from_file_location(name, PLUGIN / 'role_alias.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


def _extract_function(path: Path, name: str, namespace: dict[str, object]):
    tree = ast.parse(_read(path))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    # 命令处理器挂有 SV 装饰器（注册期副作用），抽取执行时只保留函数体
    node.decorator_list = []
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


class _AliasFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.alias = _load_alias_module()
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / 'role_aliases.json'
        self._original_store_path = self.alias._store_path
        self._original_default_path = self.alias._DEFAULT_STORE_PATH
        self.alias._store_path = lambda: self.path
        self.alias._ALIAS_CACHE.clear()
        self.addCleanup(self._restore_alias_path)

    def _restore_alias_path(self) -> None:
        self.alias._store_path = self._original_store_path
        self.alias._DEFAULT_STORE_PATH = self._original_default_path
        self.alias._ALIAS_CACHE.clear()


class RoleAliasStorageTests(_AliasFixture):
    def test_alias_file_roundtrip_and_resolution(self) -> None:
        self.assertTrue(self.alias.save_role_aliases({'恶势力': '灰姑娘', '厄什栗': '灰姑娘'}))
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.alias.load_role_aliases(), {'恶势力': '灰姑娘', '厄什栗': '灰姑娘'})
        # 空表 / 空串原样返回
        self.assertEqual(self.alias.resolve_role_alias('恶势力'), '灰姑娘')
        self.assertEqual(self.alias.resolve_role_alias('灰姑娘'), '灰姑娘')
        self.assertEqual(self.alias.resolve_role_alias('不存在'), '不存在')
        self.assertEqual(self.alias.resolve_role_alias('   '), '')

    def test_resolution_is_case_insensitive_and_normalizes_dots(self) -> None:
        self.assertTrue(self.alias.save_role_aliases({'Miku': '初音未来·测试'}))
        self.assertEqual(self.alias.resolve_role_alias('miku'), '初音未来·测试')
        self.assertEqual(self.alias.resolve_role_alias(' MIKU '), '初音未来·测试')

    def test_corrupt_file_is_treated_as_empty(self) -> None:
        self.path.write_text('{broken', encoding='utf-8')
        self.assertEqual(self.alias.load_role_aliases(), {})
        self.assertEqual(self.alias.resolve_role_alias('恶势力'), '恶势力')
        # 损坏后的下一次写入应重建为合法 JSON
        self.assertTrue(self.alias.add_role_aliases('灰姑娘', ['恶势力']).saved)
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), {'恶势力': '灰姑娘'})

    def test_normalize_alias_name_strips_quotes_and_normalizes_separator(self) -> None:
        self.assertEqual(self.alias.normalize_alias_name(' "灰姑娘・铃" '), '灰姑娘·铃')
        self.assertEqual(self.alias.normalize_alias_name('a   b'), 'a b')
        self.assertEqual(self.alias.normalize_alias_name(None), '')

    def test_self_alias_and_alias_chains_are_cleaned_on_save(self) -> None:
        self.assertTrue(self.alias.save_role_aliases({'灰姑娘': '灰姑娘'}))
        self.assertEqual(self.alias.load_role_aliases(), {})
        # 手改文件造成的链式别名在解析时也能折叠到最终正式名
        self.path.write_text(
            json.dumps({'A': 'B', 'B': '灰姑娘'}, ensure_ascii=False),
            encoding='utf-8',
        )
        self.alias._ALIAS_CACHE.clear()
        self.assertEqual(self.alias.resolve_role_alias('A'), '灰姑娘')

    def test_add_classifies_added_existing_conflict_and_invalid(self) -> None:
        self.alias.save_role_aliases({'恶势力': '阿芙'})
        result = self.alias.add_role_aliases('灰姑娘', ['恶势力', '厄什栗', '灰姑娘', '恶势力'])
        self.assertTrue(result.saved)
        self.assertEqual(result.added, ['厄什栗'])
        self.assertEqual(result.conflicts, [('恶势力', '阿芙')])
        self.assertEqual(result.invalid, ['灰姑娘'])
        self.assertEqual(self.alias.load_role_aliases(), {'恶势力': '阿芙', '厄什栗': '灰姑娘'})
        # 已被别的角色占用时不覆盖
        self.assertEqual(self.alias.resolve_role_alias('恶势力'), '阿芙')

        again = self.alias.add_role_aliases('灰姑娘', ['厄什栗'])
        self.assertTrue(again.saved)
        self.assertEqual(again.added, [])
        self.assertEqual(again.existing, ['厄什栗'])

        # 正式名本身填成别名时，折叠到真正的正式角色
        chained = self.alias.add_role_aliases('恶势力', ['小芙'])
        self.assertTrue(chained.saved)
        self.assertEqual(self.alias.resolve_role_alias('小芙'), '阿芙')

    def test_add_reports_save_failure(self) -> None:
        blocker = Path(self.tempdir.name) / 'blocker'
        blocker.write_text('x', encoding='utf-8')
        self.alias._store_path = lambda: blocker / 'role_aliases.json'
        result = self.alias.add_role_aliases('灰姑娘', ['恶势力'])
        self.assertFalse(result.saved)
        self.assertEqual(result.added, [])

    def test_remove_specific_all_and_global(self) -> None:
        self.alias.save_role_aliases({'恶势力': '灰姑娘', '厄什栗': '灰姑娘', '小芙': '阿芙'})
        removed, saved = self.alias.remove_role_aliases('灰姑娘', ['恶势力'])
        self.assertTrue(saved)
        self.assertEqual(removed, ['恶势力'])
        self.assertEqual(self.alias.load_role_aliases(), {'厄什栗': '灰姑娘', '小芙': '阿芙'})

        removed, saved = self.alias.remove_role_aliases('灰姑娘', None)
        self.assertTrue(saved)
        self.assertEqual(removed, ['厄什栗'])
        self.assertEqual(self.alias.load_role_aliases(), {'小芙': '阿芙'})

        removed, saved = self.alias.remove_role_aliases(None, ['小芙'])
        self.assertTrue(saved)
        self.assertEqual(removed, ['小芙'])
        self.assertEqual(self.alias.load_role_aliases(), {})

        removed, saved = self.alias.remove_role_aliases(None, ['不存在'])
        self.assertTrue(saved)
        self.assertEqual(removed, [])
        # 两个都为 None 时不得清空整张表
        self.alias.save_role_aliases({'小芙': '阿芙'})
        self.assertEqual(self.alias.remove_role_aliases(None, None), ([], True))
        self.assertEqual(self.alias.load_role_aliases(), {'小芙': '阿芙'})

    def test_grouped_by_role_is_sorted(self) -> None:
        self.alias.save_role_aliases({'厄什栗': '灰姑娘', '恶势力': '灰姑娘', '小芙': '阿芙'})
        grouped = self.alias.role_aliases_by_role()
        self.assertEqual(grouped['灰姑娘'], sorted(['厄什栗', '恶势力'], key=str.casefold))
        self.assertEqual(grouped['阿芙'], ['小芙'])
        self.assertEqual(list(grouped), sorted(grouped, key=str.casefold))


class RoleAliasMatchingTests(_AliasFixture):
    def _normalize(self):
        return _extract_function(
            PLUGIN / 'roles.py',
            '_normalize_role_name',
            {'resolve_role_alias': self.alias.resolve_role_alias},
        )

    def test_normalize_role_name_resolves_alias_for_candidates_and_input(self) -> None:
        self.alias.save_role_aliases({'恶势力': '灰姑娘'})
        normalize = self._normalize()
        self.assertEqual(normalize('恶势力'), '灰姑娘')
        self.assertEqual(normalize('灰姑娘'), '灰姑娘')
        # 与匹配点一致的 casefold 比较：输入别名能命中正式角色候选
        self.assertEqual(normalize('恶势力').casefold(), normalize('灰姑娘').casefold())

    def test_cross_pool_specify_finds_role_by_alias(self) -> None:
        self.alias.save_role_aliases({'恶势力': '灰姑娘'})
        normalize = self._normalize()
        pools: dict[str, tuple[object, ...]] = {
            'wife': (SimpleNamespace(name='今汐', role_ids=('101',), images=('x',)),),
            'silver': (SimpleNamespace(name='灰姑娘', role_ids=('920002',), images=('y',)),),
        }

        async def fake_load(mode: str):
            return pools.get(mode, ()), None

        namespace: dict[str, object] = {
            '_normalize_role_name': normalize,
            '_cfg_bool': lambda key, default=False: True,
            '_load_candidates': fake_load,
        }
        _extract_assignment(PLUGIN / 'daily.py', '_SPECIFY_WIFE_MODE_ORDER', namespace)
        _extract_assignment(PLUGIN / 'daily.py', '_SPECIFY_WIFE_MODE_FLAGS', namespace)
        _extract_function(PLUGIN / 'daily.py', '_specify_mode_enabled', namespace)
        resolve_mode = _extract_function(PLUGIN / 'daily.py', '_resolve_specify_wife_mode', namespace)

        mode, error = self._async_run(resolve_mode('恶势力', 'wife'))
        self.assertEqual((mode, error), ('silver', None))

    def test_pgr_and_assign_matching_accept_alias(self) -> None:
        self.alias.save_role_aliases({'恶势力': '灰姑娘'})
        normalize = self._normalize()
        candidate = SimpleNamespace(name='灰姑娘', role_ids=('920002',), images=('y',))

        pgr_match = _extract_function(
            PLUGIN / 'pgr.py',
            '_pgr_candidates_by_name',
            {'_normalize_role_name': normalize},
        )
        self.assertEqual(pgr_match((candidate,), '恶势力'), (candidate,))

        assign_match = _extract_function(
            PLUGIN / 'daily.py',
            '_find_assignable_wife',
            {'_normalize_role_name': normalize},
        )
        self.assertIs(assign_match((candidate,), '恶势力'), candidate)

    @staticmethod
    def _async_run(coro):
        import asyncio

        return asyncio.run(coro)


class RoleAliasCommandTests(_AliasFixture):
    def setUp(self) -> None:
        super().setUp()
        self.sent: list[str] = []
        self.is_master = True

        async def fake_send(bot, message):
            self.sent.append(message)

        normalize = _extract_function(
            PLUGIN / 'roles.py',
            '_normalize_role_name',
            {'resolve_role_alias': self.alias.resolve_role_alias},
        )
        cmd_path = PLUGIN / 'role_alias_cmd.py'
        namespace: dict[str, object] = {
            're': re,
            '_SEPARATOR': re.compile(r'[,，、;；/|\\\s]+'),
            'normalize_alias_name': self.alias.normalize_alias_name,
        }
        split_arguments = _extract_function(cmd_path, '_split_arguments', namespace)
        namespace.update(
            {
                '_split_arguments': split_arguments,
                '_dynamic_arguments': _extract_function(cmd_path, '_dynamic_arguments', namespace),
                '_safe_send': fake_send,
                '_is_master': lambda ev: self.is_master,
                '_normalize_role_name': normalize,
                '_USAGE': 'USAGE',
                '_SAVE_FAILED': 'SAVE_FAILED',
                'add_role_aliases': self.alias.add_role_aliases,
                'remove_role_aliases': self.alias.remove_role_aliases,
                'load_role_aliases': self.alias.load_role_aliases,
                'role_aliases_by_role': self.alias.role_aliases_by_role,
            }
        )
        self.handlers = {
            name: _extract_function(cmd_path, name, namespace)
            for name in ('add_role_alias', 'remove_role_alias', 'list_role_aliases')
        }
        self.regexes = dict(_extract_assignment(cmd_path, '_ROLE_ALIAS_REGEXES', {}))

    def _run(self, handler_name: str, text: str) -> str:
        import asyncio

        ev = SimpleNamespace(text=text, user_id='1', group_id='1', bot_id='onebot', user_type='group')
        asyncio.run(self.handlers[handler_name](object(), ev))
        return self.sent[-1]

    def _run_dynamic(self, handler_name: str, message: str) -> str:
        """按真实触发方式用正则分组驱动处理器（动态「添加/删除/查看X别名」）。"""
        import asyncio

        matched = None
        for pattern in self.regexes.values():
            found = re.search(pattern, message)
            if found:
                matched = found
                break
        self.assertIsNotNone(matched, f'动态别名正则未命中: {message}')
        assert matched is not None
        ev = SimpleNamespace(
            text='',
            regex_dict=matched.groupdict(),
            user_id='1',
            group_id='1',
            bot_id='onebot',
            user_type='group',
        )
        asyncio.run(self.handlers[handler_name](object(), ev))
        return self.sent[-1]

    def test_add_requires_master(self) -> None:
        self.is_master = False
        message = self._run('add_role_alias', '灰姑娘 恶势力/厄什栗')
        self.assertEqual(message, '只有主人可以添加角色别名。')
        self.assertEqual(self.alias.load_role_aliases(), {})

    def test_add_supports_slash_comma_and_space_separators(self) -> None:
        message = self._run('add_role_alias', '灰姑娘 恶势力/厄什栗，小灰')
        self.assertIn('已为【灰姑娘】添加别名', message)
        self.assertEqual(
            self.alias.load_role_aliases(),
            {'恶势力': '灰姑娘', '厄什栗': '灰姑娘', '小灰': '灰姑娘'},
        )

    def test_add_without_enough_arguments_shows_usage(self) -> None:
        self.assertEqual(self._run('add_role_alias', '灰姑娘'), 'USAGE')
        self.assertEqual(self._run('add_role_alias', ''), 'USAGE')

    def test_add_reports_conflict_existing_and_invalid(self) -> None:
        self.alias.save_role_aliases({'恶势力': '阿芙', '厄什栗': '灰姑娘'})
        message = self._run('add_role_alias', '灰姑娘 恶势力 厄什栗 灰姑娘 新称呼')
        self.assertIn('已为【灰姑娘】添加别名：新称呼', message)
        self.assertIn('本来就属于【灰姑娘】：厄什栗', message)
        self.assertIn('恶势力（属于 阿芙）', message)
        self.assertIn('别名不能与角色名相同：灰姑娘', message)
        self.assertEqual(self.alias.resolve_role_alias('恶势力'), '阿芙')
        self.assertEqual(self.alias.resolve_role_alias('新称呼'), '灰姑娘')

    def test_remove_requires_master(self) -> None:
        self.alias.save_role_aliases({'恶势力': '灰姑娘'})
        self.is_master = False
        message = self._run('remove_role_alias', '灰姑娘 恶势力')
        self.assertEqual(message, '只有主人可以删除角色别名。')
        self.assertEqual(self.alias.load_role_aliases(), {'恶势力': '灰姑娘'})

    def test_remove_for_wrong_role_does_not_touch_other_roles_alias(self) -> None:
        # 首个 token 是未设置别名的角色名时，后面的词仍只属于该角色，不能全局删除别人的别名
        self.alias.save_role_aliases({'恶势力': '阿芙'})
        message = self._run('remove_role_alias', '灰姑娘 恶势力')
        self.assertIn('没有找到要删除的别名', message)
        self.assertEqual(self.alias.load_role_aliases(), {'恶势力': '阿芙'})

    def test_remove_specific_all_and_direct_alias(self) -> None:
        self.alias.save_role_aliases({'恶势力': '灰姑娘', '厄什栗': '灰姑娘', '小芙': '阿芙'})
        self.assertIn('已删除【灰姑娘】的别名：恶势力', self._run('remove_role_alias', '灰姑娘 恶势力'))
        self.assertEqual(self.alias.resolve_role_alias('厄什栗'), '灰姑娘')

        self.assertIn('没有找到要删除的别名', self._run('remove_role_alias', '灰姑娘 恶势力'))
        self.assertIn('已删除别名：小芙', self._run('remove_role_alias', '小芙'))
        self.assertEqual(self.alias.load_role_aliases(), {'厄什栗': '灰姑娘'})

        self.assertIn('已删除【灰姑娘】的别名：厄什栗', self._run('remove_role_alias', '灰姑娘'))
        self.assertEqual(self.alias.load_role_aliases(), {})
        self.assertEqual(self._run('remove_role_alias', '灰姑娘'), '没有找到要删除的别名：灰姑娘')

    def test_view_lists_all_and_single_role_or_alias(self) -> None:
        self.assertEqual(
            self._run('list_role_aliases', ''),
            '还没有为任何角色设置别名。\n'
            '用「添加<角色名>别名 <别名…>」添加，例如：添加灰姑娘别名 恶势力 厄什栗',
        )
        self.alias.save_role_aliases({'恶势力': '灰姑娘', '厄什栗': '灰姑娘', '小芙': '阿芙'})
        overview = self._run('list_role_aliases', '')
        self.assertIn('角色别名（共 2 个角色）', overview)
        self.assertIn('灰姑娘：', overview)
        self.assertIn('阿芙：小芙', overview)
        self.assertEqual(self._run('list_role_aliases', '灰姑娘'), '【灰姑娘】的别名：厄什栗、恶势力')
        self.assertEqual(self._run('list_role_aliases', '恶势力'), '【灰姑娘】的别名：厄什栗、恶势力')
        self.assertEqual(self._run('list_role_aliases', '不存在'), '【不存在】还没有设置别名。')

    def test_dynamic_add_delete_view_commands(self) -> None:
        """「添加灰姑娘别名 恶势力 厄什栗」风格：角色名夹在动词与别名之间。"""
        message = self._run_dynamic('add_role_alias', '添加灰姑娘别名 恶势力 厄什栗')
        self.assertIn('已为【灰姑娘】添加别名：恶势力、厄什栗', message)
        self.assertEqual(self.alias.load_role_aliases(), {'恶势力': '灰姑娘', '厄什栗': '灰姑娘'})

        self.assertEqual(self._run_dynamic('list_role_aliases', '查看灰姑娘别名'), '【灰姑娘】的别名：厄什栗、恶势力')
        # 只删指定别名，其他别名保留
        self.assertIn('已删除【灰姑娘】的别名：恶势力', self._run_dynamic('remove_role_alias', '删除灰姑娘别名 恶势力'))
        self.assertEqual(self.alias.load_role_aliases(), {'厄什栗': '灰姑娘'})
        # 不写别名即清空该角色全部别名
        no_alias = self._run_dynamic('remove_role_alias', '删除灰姑娘别名')
        self.assertIn('已删除【灰姑娘】的别名：厄什栗', no_alias)
        self.assertEqual(self.alias.load_role_aliases(), {})
        self.assertEqual(self._run_dynamic('remove_role_alias', '删除灰姑娘别名'), '【灰姑娘】没有设置任何别名。')

    def test_dynamic_add_without_aliases_shows_usage(self) -> None:
        self.assertEqual(self._run_dynamic('add_role_alias', '添加灰姑娘别名'), 'USAGE')

    def test_dynamic_remove_wrong_role_keeps_other_alias(self) -> None:
        self.alias.save_role_aliases({'恶势力': '阿芙'})
        message = self._run_dynamic('remove_role_alias', '删除灰姑娘别名 恶势力')
        self.assertIn('没有找到要删除的别名', message)
        self.assertEqual(self.alias.load_role_aliases(), {'恶势力': '阿芙'})
        self.assertEqual(self._run_dynamic('remove_role_alias', '删除阿芙别名 恶势力'), '已删除【阿芙】的别名：恶势力')

    def test_dynamic_remove_by_alias_without_aliases_keeps_siblings(self) -> None:
        """「删除<某别名>别名」只删该别名，不把它当成角色引用而清空所属角色的全部别名。"""
        self.alias.save_role_aliases({'恶势力': '灰姑娘', '厄什栗': '灰姑娘'})
        self.assertEqual(self._run_dynamic('remove_role_alias', '删除恶势力别名'), '已删除别名：恶势力')
        self.assertEqual(self.alias.load_role_aliases(), {'厄什栗': '灰姑娘'})

    def test_dynamic_view_unknown_role(self) -> None:
        self.assertEqual(self._run_dynamic('list_role_aliases', '查看灰姑娘别名'), '【灰姑娘】还没有设置别名。')

    def test_dynamic_regexes_do_not_capture_old_style_words_as_role(self) -> None:
        """旧写法由 prefix/fullmatch 先处理；正则本身必须只匹配完整的动态句式。"""
        self.assertIsNone(re.search(self.regexes['add'], '添加该死'))
        self.assertIsNone(re.search(self.regexes['list'], '查看老婆列表'))
        matched = re.search(self.regexes['remove'], '删除灰姑娘别名 恶势力 厄什栗')
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertEqual(matched.groupdict(), {'role': '灰姑娘', 'aliases': '恶势力 厄什栗'})


if __name__ == '__main__':
    unittest.main()
