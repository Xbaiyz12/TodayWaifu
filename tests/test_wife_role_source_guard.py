# 鸣潮自定义角色的准入：只能为 XutheringWavesUID 还没有图的角色「创建」。
#
# 鸣潮的立绘素材由另一个插件（XutheringWavesUID）随其 data 目录分发：默认立绘在
# resource/role_pile，用户改过的在 custom_role_pile。本插件的自定义角色只是「那份数据
# 还没有图」的补充。这条边界向两侧都可能被改坏，且都不报错：
#
# 1. 拦得太松：对已有立绘的角色再建一份自定义目录，抽取时自定义图堆优先，官方立绘被
#    悄悄盖掉，用户只会觉得「图怎么变了」；
# 2. 拦得太死：按「对照表里有 ID」而不是「确实有图片文件」判断，新收录但立绘未跟进的
#    角色就永远补不了图——而上传补图正是这类角色唯一的出路。
#
# 因此下面按「有图片文件才算已有来源」的行为来锁定，并单独验证上传通道不受该限制。
import ast
import json
import unittest
import threading
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
ROLES_PATH = ROOT / 'TodayWaifu' / 'roles.py'
CUSTOM_ROLE_PATH = ROOT / 'TodayWaifu' / 'custom_role.py'
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'}


def _extract_function(path: Path, name: str, namespace: dict) -> object:
    """从源码抽出单个顶层函数并注入依赖执行，避免为测试引入 gsuid_core。"""
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    node = next(
        item
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace.setdefault('Path', Path)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


class _NullLogger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass

    def debug(self, *_args, **_kwargs) -> None:
        pass

    def exception(self, *_args, **_kwargs) -> None:
        pass


class WifeRoleSourceImageTests(unittest.TestCase):
    """`_wife_role_source_images` 只认图片文件，不认对照表条目。"""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.custom_root = root / 'custom_role_pile'
        self.default_root = root / 'role_pile'
        self.custom_root.mkdir()
        self.default_root.mkdir()
        self.role_ids: dict[str, tuple[str, ...]] = {}
        namespace = {
            'IMAGE_EXTENSIONS': IMAGE_EXTENSIONS,
            '_resolve_role_pile_root': lambda: self.custom_root,
            '_resolve_default_role_pile_root': lambda: self.default_root,
            '_wife_role_ids_by_name': lambda name: self.role_ids.get(name, ()),
            '_role_images': _extract_function(
                ROLES_PATH,
                '_role_images',
                {'IMAGE_EXTENSIONS': IMAGE_EXTENSIONS},
            ),
        }
        self.probe = _extract_function(ROLES_PATH, '_wife_role_source_images', namespace)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_illustration_counts_as_existing_source(self) -> None:
        self.role_ids['散华'] = ('1102',)
        (self.default_root / 'role_pile_1102.png').write_bytes(b'x')
        self.assertEqual(len(self.probe('散华')), 1)

    def test_custom_role_pile_counts_as_existing_source(self) -> None:
        self.role_ids['散华'] = ('1102',)
        role_dir = self.custom_root / '1102'
        role_dir.mkdir()
        (role_dir / 'a.png').write_bytes(b'x')
        (role_dir / 'b.webp').write_bytes(b'x')
        # 非图片文件不应被当成立绘，否则一个空目录里放个说明文件就能挡住创建
        (role_dir / 'readme.txt').write_text('x', encoding='utf-8')
        self.assertEqual(len(self.probe('散华')), 2)

    def test_role_with_id_but_no_image_is_not_blocked(self) -> None:
        # 新角色常先收录进对照表、立绘后到；此时必须有图才算「已有来源」，
        # 否则用户无法为它上传补图
        self.role_ids['莉莉'] = ('1512',)
        self.assertEqual(self.probe('莉莉'), ())

    def test_unknown_role_has_no_source(self) -> None:
        self.assertEqual(self.probe('查无此人'), ())

    def test_missing_roots_are_tolerated(self) -> None:
        self.role_ids['散华'] = ('1102',)
        self.custom_root = None
        self.default_root = None
        self.assertEqual(self.probe('散华'), ())


class CreateGuardBehaviourTests(unittest.TestCase):
    """`_create_or_get_custom_role` 的实际拦截行为。"""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.map_path = self.root / 'custom_role_map.json'
        self.invalidated = 0
        self.source_images: dict[str, tuple[str, ...]] = {}
        self.create = self._build()

    def _pile_for(self, target: str) -> Path:
        # 每个游戏一个独立图堆，与 custom_targets 的隔离约定一致
        return self.root / f'custom_role_pile_{target}'

    def _build(self) -> object:
        def invalidate() -> None:
            self.invalidated += 1

        def load_map(path: Path) -> dict[str, str]:
            if not path.is_file():
                return {}
            return json.loads(path.read_text(encoding='utf-8'))

        def write_map(path: Path, data: dict[str, str]) -> None:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')

        namespace = {
            'LOG_PREFIX': '[test]',
            'logger': _NullLogger(),
            # 实现被拆成「加锁包装 + 实际逻辑」两层：测试按函数名抽取源码执行，
            # 故把锁与被包装的实现一并注入，否则包装层拿到的是未定义名。
            '_ROLE_MAP_LOCK': threading.RLock(),
            'custom_role_target': lambda key: _Target(key),
            '_clean_upload_role_name': lambda raw: str(raw or '').strip(),
            '_custom_upload_role_map_path': lambda target: self.map_path,
            '_custom_upload_role_pile_root': lambda target: self._pile_for(target),
            '_load_role_map': load_map,
            '_write_custom_role_map': write_map,
            '_role_ids_by_name': lambda role_map, name: tuple(
                key for key, value in role_map.items() if value == name
            ),
            '_next_custom_role_id': lambda role_map, pile_root: '9001',
            '_invalidate_candidate_cache': invalidate,
            '_wife_role_source_images': lambda name: self.source_images.get(name, ()),
        }
        namespace['_create_or_get_custom_role_locked'] = _extract_function(
            CUSTOM_ROLE_PATH,
            '_create_or_get_custom_role_locked',
            namespace,
        )
        return _extract_function(CUSTOM_ROLE_PATH, '_create_or_get_custom_role', namespace)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_rejects_role_covered_by_xwuid_data(self) -> None:
        self.source_images['散华'] = ('/data/XutheringWavesUID/resource/role_pile/role_pile_1102.png',)
        role_id, created, error = self.create('散华')
        self.assertEqual(role_id, '')
        self.assertFalse(created)
        self.assertIn('XutheringWavesUID', error or '')
        # 提示必须给出下一步动作，否则用户只知道「不行」却不知道怎么办
        self.assertIn('上传老婆图片', error or '')
        # 被拒绝时不得落盘：既不能建目录，也不能写进对照表
        self.assertFalse(self.map_path.exists())
        self.assertFalse((self._pile_for('wife') / '9001').exists())
        self.assertEqual(self.invalidated, 0)

    def test_allows_role_without_source_images(self) -> None:
        role_id, created, error = self.create('未知角色')
        self.assertIsNone(error)
        self.assertTrue(created)
        self.assertEqual(role_id, '9001')
        self.assertEqual(json.loads(self.map_path.read_text(encoding='utf-8')), {'9001': '未知角色'})
        self.assertTrue((self._pile_for('wife') / '9001').is_dir())
        self.assertEqual(self.invalidated, 1)

    def test_upload_path_can_replace_existing_role_images(self) -> None:
        self.source_images['散华'] = ('/data/XutheringWavesUID/resource/role_pile/role_pile_1102.png',)
        role_id, created, error = self.create('散华', 'wife', True)
        self.assertIsNone(error)
        self.assertTrue(created)
        self.assertTrue((self._pile_for('wife') / '9001').is_dir())

    def test_other_games_are_not_gated_by_wuwa_data(self) -> None:
        # 异环等游戏没有 XutheringWavesUID 的数据，探测不应被调用到它们身上
        self.source_images['散华'] = ('/whatever.png',)
        role_id, created, error = self.create('散华', 'nte')
        self.assertIsNone(error)
        self.assertTrue(created)
        self.assertTrue((self._pile_for('nte') / '9001').is_dir())

    def test_existing_custom_role_is_reused_before_the_gate(self) -> None:
        # 先创建（此时没有来源图），再「变成」已有来源：老用户的素材必须继续可用，
        # 否则升级后他自己的角色会突然创建失败
        self.create('散华')
        self.source_images['散华'] = ('/whatever.png',)
        role_id, created, error = self.create('散华')
        self.assertIsNone(error)
        self.assertFalse(created)
        self.assertEqual(role_id, '9001')


class _Target:
    def __init__(self, key: str) -> None:
        self.key = key
        self.title = '老婆' if key == 'wife' else key


class SourceMergeWeightTests(unittest.TestCase):
    """本插件图堆与 XWUID 自定义目录同权重，默认立绘只是兜底。

    这两件事很容易被一次「顺手优化」写成 if/elif，那样就变成「本插件盖掉 XWUID」，
    表现为同一角色在两边都传过图时，其中一份永远抽不到——不报错，只是图悄悄少了。
    """

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.upload_root = root / 'custom_role_pile'
        self.pile_root = root / 'xwuid_custom_role_pile'
        self.default_root = root / 'role_pile'
        for path in (self.upload_root, self.pile_root, self.default_root):
            path.mkdir()
        namespace = {
            'IMAGE_EXTENSIONS': IMAGE_EXTENSIONS,
            'RoleCandidate': SimpleNamespace,
            'logger': _NullLogger(),
            'LOG_PREFIX': '[test]',
            '_is_excluded_role': lambda _name: False,
            '_role_id_sort_key': _extract_function(ROLES_PATH, '_role_id_sort_key', {}),
            '_role_images': _extract_function(
                ROLES_PATH,
                '_role_images',
                {'IMAGE_EXTENSIONS': IMAGE_EXTENSIONS},
            ),
        }
        self.collect = _extract_function(ROLES_PATH, '_collect_role_candidates', namespace)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _collect_one(self):
        candidates = self.collect({'1102': '散华'}, self.pile_root, self.default_root, self.upload_root)
        self.assertEqual(len(candidates), 1)
        return candidates[0]

    def test_both_custom_sources_are_in_the_same_pool(self) -> None:
        for root, name in ((self.upload_root, 'from_plugin.png'), (self.pile_root, 'from_xwuid.png')):
            role_dir = root / '1102'
            role_dir.mkdir()
            (role_dir / name).write_bytes(b'x')
        (self.default_root / 'role_pile_1102.png').write_bytes(b'x')

        images = self._collect_one().images
        joined = ' '.join(images)
        self.assertIn('from_plugin.png', joined)
        self.assertIn('from_xwuid.png', joined)
        # 有自定义图时默认立绘不参与：它是兜底，不是第三个候选
        self.assertNotIn('role_pile_1102.png', joined)

    def test_default_illustration_is_used_only_when_no_custom_images(self) -> None:
        (self.default_root / 'role_pile_1102.png').write_bytes(b'x')
        images = self._collect_one().images
        self.assertEqual(len(images), 1)
        self.assertIn('role_pile_1102.png', images[0])

    def test_upload_only_still_suppresses_default(self) -> None:
        role_dir = self.upload_root / '1102'
        role_dir.mkdir()
        (role_dir / 'from_plugin.png').write_bytes(b'x')
        (self.default_root / 'role_pile_1102.png').write_bytes(b'x')
        images = self._collect_one().images
        self.assertEqual(len(images), 1)
        self.assertIn('from_plugin.png', images[0])


class CreateGuardWiringTests(unittest.TestCase):
    def test_upload_handler_bypasses_the_gate(self) -> None:
        source = CUSTOM_ROLE_PATH.read_text(encoding='utf-8-sig')
        upload_block = source.split('async def _send_upload_custom_wife_images', 1)[1]
        upload_block = upload_block.split('async def _send_custom_wife_image_list', 1)[0]
        # 第三个位置参数为 allow_existing_source：上传必须显式传 True，
        # 否则「给已有立绘的角色换图」会被创建限制连带堵死
        self.assertIn('_create_or_get_custom_role,\n        role_name,\n        mode.key,\n        True,', upload_block)

    def test_create_handler_keeps_the_default_gate(self) -> None:
        source = CUSTOM_ROLE_PATH.read_text(encoding='utf-8-sig')
        create_block = source.split('async def _send_create_custom_wife_role', 1)[1]
        create_block = create_block.split('async def _send_upload_custom_wife_images', 1)[0]
        self.assertNotIn('True,', create_block)


if __name__ == '__main__':
    unittest.main()
