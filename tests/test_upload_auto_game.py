"""上传图片无需写游戏名：按角色名自动定位游戏池并分发。

覆盖三层契约：
1. ``resolve_upload_role_mode`` 的优先级：自定义对照表/战双目录优先于官方对照表，
   同层本群默认游戏优先，查不到时回落默认池；
2. ``_send_auto_upload_images`` 解析角色名后分发给对应游戏的上传流程，缺少角色名或图片
   时给出「上传老婆图片/上传老公图片」的用法提示；
3. 分类（老婆/老公）彼此独立，老公上传不会命中老婆池，反之亦然。
"""

from __future__ import annotations

import re
import ast
import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'TodayWaifu'


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8-sig')


def _extract_function(path: Path, name: str, namespace: dict[str, object]):
    tree = ast.parse(_read(path))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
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


class ResolveUploadRoleModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.pgr_root = Path(self.tempdir.name)
        self.aliases = {'恶势力': '灰姑娘'}
        self.custom_maps: dict[str, dict[str, str]] = {}
        self.official_maps: dict[str, dict[str, str]] = {}

        def normalize(name: str) -> str:
            cleaned = str(name).replace('・', '·').replace('•', '·').strip()
            return self.aliases.get(cleaned, cleaned)

        path = PLUGIN / 'roles.py'
        namespace: dict[str, object] = {
            '_pgr_wife_root': lambda: self.pgr_root,
            '_normalize_role_name': normalize,
            '_load_custom_upload_role_map': lambda mode: self.custom_maps.get(mode, {}),
            '_load_mode_role_map': lambda mode: self.official_maps.get(mode, {}),
        }
        for const in ('_WIFE_UPLOAD_MODE_ORDER', '_HUSBAND_UPLOAD_MODE_ORDER', '_OFFICIAL_UPLOAD_MODE_KEYS'):
            _extract_assignment(path, const, namespace)
        for func in (
            '_upload_mode_order',
            '_pgr_upload_role_match',
            '_has_custom_upload_role',
            '_has_official_upload_role',
            'resolve_upload_role_mode',
        ):
            _extract_function(path, func, namespace)
        self.resolve = namespace['resolve_upload_role_mode']

    def test_custom_role_map_finds_game_without_game_name(self) -> None:
        self.custom_maps['silver'] = {'920002': '灰姑娘'}
        self.assertEqual(self.resolve('灰姑娘', 'wife', 'wife'), 'silver')

    def test_alias_resolves_to_canonical_role_and_game(self) -> None:
        self.custom_maps['silver'] = {'920002': '灰姑娘'}
        self.assertEqual(self.resolve('恶势力', 'wife', 'wife'), 'silver')

    def test_official_map_finds_game_for_never_uploaded_role(self) -> None:
        self.official_maps['wife'] = {'1304': '今汐'}
        self.assertEqual(self.resolve('今汐', 'wife', 'silver'), 'wife')

    def test_pgr_directory_is_recognized(self) -> None:
        (self.pgr_root / '露西亚').mkdir()
        self.assertEqual(self.resolve('露西亚', 'wife', 'wife'), 'pgr')

    def test_custom_role_wins_over_other_pools_official_map(self) -> None:
        self.official_maps['wife'] = {'1001': '灰姑娘'}
        self.custom_maps['silver'] = {'920002': '灰姑娘'}
        self.assertEqual(self.resolve('灰姑娘', 'wife', 'wife'), 'silver')

    def test_default_game_wins_inside_same_tier(self) -> None:
        self.custom_maps['wife'] = {'900001': '露西亚'}
        (self.pgr_root / '露西亚').mkdir()
        self.assertEqual(self.resolve('露西亚', 'wife', 'pgr'), 'pgr')
        self.assertEqual(self.resolve('露西亚', 'wife', 'wife'), 'wife')

    def test_unknown_role_falls_back_to_default_pool(self) -> None:
        self.assertEqual(self.resolve('新角色', 'wife', 'silver'), 'silver')
        self.assertEqual(self.resolve('新角色', 'wife', ''), 'wife')
        self.assertEqual(self.resolve('新角色', 'husband', 'silver_husband'), 'silver_husband')
        self.assertEqual(self.resolve('新角色', 'husband', ''), 'husband')

    def test_husband_pools_are_resolved_independently_from_wife_pools(self) -> None:
        self.custom_maps['silver'] = {'920002': '灰姑娘'}
        self.custom_maps['silver_husband'] = {'930001': '灰姑娘'}
        self.assertEqual(self.resolve('灰姑娘', 'husband', 'husband'), 'silver_husband')
        self.official_maps['husband'] = {'1404': '忌炎'}
        self.assertEqual(self.resolve('灰衣', 'husband', 'husband'), 'husband')
        self.assertEqual(self.resolve('忌炎', 'husband', 'nte_husband'), 'husband')


class AutoUploadHandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sent: list[str] = []
        self.dispatch: list[tuple[object, object, str, str | None]] = []
        self.resolver_calls: list[tuple[str, str, str]] = []
        self.default_mode_calls: list[str] = []
        self.images = ('img://1',)
        self.resolved = 'silver'

        async def fake_send(bot, message):
            self.sent.append(message)

        async def fake_blocking(func, *args):
            return func(*args)

        async def fake_upload_custom(bot, ev, target='wife', role_name=None):
            self.dispatch.append((bot, ev, target, role_name))
            return None

        path = PLUGIN / 'custom_role.py'
        namespace: dict[str, object] = {
            're': re,
            '_safe_send': fake_send,
            '_upload_image_refs': lambda ev: self.images,
            '_auto_upload_default_mode': lambda ev, family: (
                self.default_mode_calls.append(family) or ('silver' if family == 'wife' else 'silver_husband')
            ),
            'run_blocking': fake_blocking,
            'resolve_upload_role_mode': lambda role_name, family, default_mode: (
                self.resolver_calls.append((role_name, family, default_mode)) or self.resolved
            ),
            '_normalize_role_name': lambda name: {'恶势力': '灰姑娘'}.get(str(name).strip(), str(name).strip()),
            '_send_upload_custom_wife_images': fake_upload_custom,
        }
        _extract_function(path, '_clean_upload_role_name', namespace)
        self.handler = _extract_function(path, '_send_auto_upload_images', namespace)

    def _run(self, text: str, family: str = 'wife', command: str = '') -> None:
        ev = SimpleNamespace(text=text, command=command, group_id='100')
        asyncio.run(self.handler(object(), ev, family))

    def test_wife_upload_dispatches_to_resolved_game(self) -> None:
        self._run('灰姑娘', 'wife')
        self.assertEqual(self.default_mode_calls, ['wife'])
        self.assertEqual(self.resolver_calls, [('灰姑娘', 'wife', 'silver')])
        self.assertEqual(self.dispatch[0][2], 'silver')
        self.assertEqual(self.dispatch[0][3], '灰姑娘')
        self.assertEqual(self.sent, [])

    def test_husband_upload_uses_husband_family_and_default_mode(self) -> None:
        self.resolved = 'silver_husband'
        self._run('忌炎', 'husband')
        self.assertEqual(self.default_mode_calls, ['husband'])
        self.assertEqual(self.resolver_calls, [('忌炎', 'husband', 'silver_husband')])
        self.assertEqual(self.dispatch[0][2], 'silver_husband')

    def test_missing_role_uses_bare_usage_without_game_name(self) -> None:
        self._run('', 'wife')
        self.assertIn('上传老婆图片', self.sent[-1])
        self.assertNotIn('鸣潮', self.sent[-1])
        self._run('', 'husband')
        self.assertIn('上传老公图片', self.sent[-1])
        self.assertNotIn('鸣潮', self.sent[-1])
        self.assertEqual(self.dispatch, [])

    def test_missing_image_prompts_attach_image(self) -> None:
        self.images = ()
        self._run('灰姑娘', 'wife')
        self.assertIn('请同时发送图片和命令', self.sent[-1])
        self.assertIn('上传老婆图片 灰姑娘', self.sent[-1])
        self.assertEqual(self.dispatch, [])

    def test_pgr_result_is_delegated_to_pgr_upload_flow(self) -> None:
        source = _read(PLUGIN / 'custom_role.py')
        function = source.split('async def _send_auto_upload_images', 1)[1].split(
            'async def _send_upload_custom_wife_images', 1
        )[0]
        self.assertIn("if target == 'pgr':", function)
        self.assertIn('from .pgr import _send_upload_pgr_wife_images', function)
        self.assertIn('_send_upload_pgr_wife_images(bot, ev, _normalize_role_name(role_name))', function)


class UploadWiringSourceTests(unittest.TestCase):
    def test_legacy_bare_upload_words_route_to_auto_resolver(self) -> None:
        source = _read(PLUGIN / 'custom_role.py')
        block = source.split('async def upload(bot: Bot, ev: Event)', 1)[1].split('async def image_list', 1)[0]
        self.assertIn("key in ('wife', 'husband')", block)
        self.assertIn("target.legacy_commands.get(\n            'upload', ()\n        )", block)
        self.assertIn('_send_auto_upload_images(bot, ev,', block)
        # 显式带游戏名的词仍走原游戏，不能被自动解析改写
        self.assertIn('_send_upload_custom_wife_images(bot, ev, key)', block)

    def test_upload_entry_normalizes_role_name(self) -> None:
        source = _read(PLUGIN / 'custom_role.py')
        block = source.split('async def _send_upload_custom_wife_images', 1)[1]
        self.assertIn(
            '_normalize_role_name(_clean_upload_role_name(raw_name, strip_wife_suffix=True))',
            block.split('if not role_name:', 1)[0],
        )

    def test_pgr_upload_accepts_alias_via_normalized_fallback(self) -> None:
        source = _read(PLUGIN / 'pgr.py')
        block = source.split('async def _send_upload_pgr_wife_images', 1)[1].split(
            'async def _finalize_reviewed_pgr_upload', 1
        )[0]
        self.assertIn('find_named_role_directory(_pgr_wife_root(), role_name)', block)
        self.assertIn('canonical_name = _normalize_role_name(role_name)', block)
        self.assertIn('find_named_role_directory(_pgr_wife_root(), canonical_name)', block)

    def test_help_mentions_bare_upload_without_game_name(self) -> None:
        import json

        data = json.loads(_read(ROOT / 'help.json'))
        entries = {item['name']: item for group in data.values() for item in group['data']}
        self.assertIn('上传老婆图片', entries['上传鸣潮老婆图片']['desc'])
        self.assertEqual(entries['上传鸣潮老婆图片']['eg'], '上传老婆图片 灰姑娘')
        self.assertIn('上传老公图片', entries['上传鸣潮老公图片']['desc'])
        self.assertEqual(entries['上传鸣潮老公图片']['eg'], '上传老公图片 忌炎')


if __name__ == '__main__':
    unittest.main()
