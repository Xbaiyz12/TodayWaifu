# 多游戏自定义角色（自定义老婆文件夹）的契约：目标表、指令词、数据隔离与抽取接线。
#
# 各游戏的创建/上传命令来自同一张目标表（`custom_targets.py`）。这套设计的三条关键承诺：
# 1. 指令词互不为前缀——否则短词会吃掉长词，用户「创建异环老婆」时反而命中鸣潮的「创建老婆」；
# 2. 每个游戏独占一份对照表与图堆目录——同名角色（如「露西亚」）不得跨游戏混图；
# 3. 鸣潮必须沿用历史文件名与历史命令词——升级后老用户的素材与习惯不能失效。
# 这些都很容易被一次「顺手重命名」破坏，且破坏后不报错，只表现为素材错乱或命令无响应。
#
# 战双是例外：它早已有自己的图库目录与上传命令，因此「建文件夹」写在 pgr.py 里，
# 不进目标表——本文件下半部分单独锁定那条链路。
import ast
import sys
import unittest
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS_PATH = ROOT / 'TodayWaifu' / 'custom_targets.py'
PGR_PATH = ROOT / 'TodayWaifu' / 'pgr.py'


def _load_targets():
    # 按文件路径独立加载：custom_targets 不依赖 gsuid_core，可在缺依赖的环境中运行
    spec = importlib.util.spec_from_file_location('todaywaifu_custom_targets', TARGETS_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError('cannot load custom_targets module')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class CustomRoleTargetTableTests(unittest.TestCase):
    def test_registered_games_and_pgr_exclusion(self) -> None:
        targets = _load_targets()
        # 顺序即命令注册顺序，也决定了帮助图的展示顺序：先老婆，后按游戏分的老公。
        # 战双老婆刻意不在表内：它已有自己的图库目录与上传命令，再生成一套同名命令会互相争抢。
        # 但战双**老公**在表内：它没有既有目录，素材走独立的自定义图堆。
        self.assertEqual(
            tuple(targets.CUSTOM_ROLE_TARGETS),
            (
                'wife',
                'nte',
                'endfield',
                'silver',
                'husband',
                'nte_husband',
                'pgr_husband',
                'endfield_husband',
                'silver_husband',
            ),
        )
        self.assertEqual(
            [targets.custom_role_target(key).game for key in targets.CUSTOM_ROLE_TARGETS],
            ['鸣潮', '异环', '终末地', '白银之城', '鸣潮', '异环', '战双', '终末地', '白银之城'],
        )
        self.assertNotIn('pgr', targets.CUSTOM_ROLE_TARGETS)

    def test_every_game_has_its_own_husband_target(self) -> None:
        targets = _load_targets()
        husbands = [item for item in targets.CUSTOM_ROLE_TARGETS.values() if item.head_suffix == '老公']
        # 每个游戏一个老公池：五个游戏对应五个目标，少一个就等于该游戏抽不到老公
        self.assertEqual(
            [item.key for item in husbands],
            ['husband', 'nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband'],
        )
        self.assertEqual([item.game for item in husbands], ['鸣潮', '异环', '战双', '终末地', '白银之城'])
        for item in husbands:
            # 命令必须带游戏名（鸣潮的历史词另由 legacy_commands 提供），
            # 否则「创建老公」这样的短词会把其它游戏的命令全部吃掉
            self.assertEqual(item.keyword, item.game)
            self.assertIn(item.keyword, item.create_words[0])
            self.assertIn('老公', item.upload_words[0])
        # 图堆与对照表必须彼此独立：混在一起会让同名男角色在多个游戏间串图
        self.assertEqual(len({item.map_name for item in husbands}), len(husbands))
        self.assertEqual(len({item.pile_name for item in husbands}), len(husbands))

    def test_wuwa_husband_keeps_legacy_words_and_store(self) -> None:
        targets = _load_targets()
        husband = targets.custom_role_target('husband')
        # 鸣潮老公是历史入口：「上传老公图片」这些老命令必须照旧可用
        self.assertEqual(husband.title, '鸣潮老公')
        self.assertEqual(husband.head_suffix, '老公')
        self.assertEqual(husband.create_words[:2], ('创建鸣潮老公', '鸣潮老公创建'))
        self.assertIn('创建老公', husband.create_words)
        self.assertEqual(husband.upload_words[:2], ('上传鸣潮老公图片', '鸣潮老公上传图片'))
        self.assertIn('上传老公图片', husband.upload_words)
        # 独立表与图堆：混进 custom_role_pile 会让同名角色（如「忌炎」）在两个池子里串图
        self.assertEqual(husband.map_name, 'custom_role_map_husband.json')
        self.assertEqual(husband.pile_name, 'custom_role_pile_husband')
        # 删除整角色的正则同样要排除「图片/确认/取消」，否则「删除老公图片」会被整角色命令吃掉
        for pattern in husband.delete_role_patterns:
            for word in ('图片', '确认', '取消'):
                self.assertIn(word, pattern)

    def test_wuwa_keeps_legacy_names_and_commands(self) -> None:
        targets = _load_targets()
        wife = targets.custom_role_target('wife')
        # 老用户的自定义素材就在这两个路径上，改名等于「素材凭空消失」
        self.assertEqual(wife.map_name, 'custom_role_map.json')
        self.assertEqual(wife.pile_name, 'custom_role_pile')
        # 指令统一带「鸣潮」前缀；改名前的老写法作为兼容词排在后面，升级后老用户照旧能用
        self.assertEqual(wife.create_words[:2], ('创建鸣潮老婆', '鸣潮老婆创建'))
        self.assertEqual(wife.upload_words[:2], ('上传鸣潮老婆图片', '鸣潮老婆上传图片'))
        self.assertIn('创建老婆', wife.create_words)
        self.assertIn('上传老婆图片', wife.upload_words)
        # 兼容词只属于鸣潮：给别的游戏补上无前缀别名会让「创建老婆」指向不明确的游戏
        for key in ('nte', 'endfield', 'silver', 'nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband'):
            self.assertEqual(targets.custom_role_target(key).legacy_commands, {}, key)

    def test_every_target_keyword_is_a_game_name(self) -> None:
        targets = _load_targets()
        for item in targets.CUSTOM_ROLE_TARGETS.values():
            # keyword 进的是指令词与提示文案，空串会让命令退回无前缀的旧形态，
            # 多个目标就会争抢同一个短词
            self.assertTrue(item.keyword, item.key)
            self.assertIn(item.keyword, item.create_words[0])
            self.assertIn(item.keyword, item.title)
            self.assertIn(item.head_suffix, item.create_words[0])
            self.assertIn(item.head_suffix, item.title)

    def test_silver_accepts_short_game_name(self) -> None:
        targets = _load_targets()
        # 白银之城全称太长：指令里允许写简称「白银」，命令词与展示后缀都按它再生成一套
        for key, suffix in (('silver', '老婆'), ('silver_husband', '老公')):
            target = targets.custom_role_target(key)
            self.assertEqual(target.keywords, ('白银之城', '白银'))
            self.assertEqual(target.title_aliases, (f'白银{suffix}',))
            # 全称仍排在最前，提示与帮助文档展示的仍是规范写法
            self.assertEqual(target.create_words[0], f'创建白银之城{suffix}')
            self.assertIn(f'创建白银{suffix}', target.create_words)
            self.assertIn(f'上传白银{suffix}图片', target.upload_words)
            self.assertIn(f'查看白银{suffix}图片', target.list_words)
            self.assertIn(f'删除白银{suffix}图片', target.delete_image_words)
            self.assertIn(f'确认删除白银{suffix}', target.confirm_words)
            self.assertIn(f'取消删除白银{suffix}', target.cancel_words)
            self.assertTrue(any(f'删除白银{suffix}' in pattern for pattern in target.delete_role_patterns))
            self.assertTrue(any(f'白银{suffix}删除' in pattern for pattern in target.delete_role_patterns))
        # 没有别名的游戏不应凭空多出命令词
        endfield = targets.custom_role_target('endfield')
        self.assertEqual(endfield.keywords, ('终末地',))
        self.assertEqual(endfield.title_aliases, ())

    def test_each_game_has_an_isolated_data_store(self) -> None:
        targets = _load_targets()
        maps = [item.map_name for item in targets.CUSTOM_ROLE_TARGETS.values()]
        piles = [item.pile_name for item in targets.CUSTOM_ROLE_TARGETS.values()]
        # 共用对照表会让同名角色跨游戏合并，共用图堆会让「露西亚」的图在战双和鸣潮之间串台
        self.assertEqual(len(set(maps)), len(maps))
        self.assertEqual(len(set(piles)), len(piles))
        for item in targets.CUSTOM_ROLE_TARGETS.values():
            if item.key == 'wife':
                continue
            self.assertIn(item.key, item.map_name)
            self.assertIn(item.key, item.pile_name)

    def test_command_words_never_shadow_each_other(self) -> None:
        targets = _load_targets()
        # 空字典即「没有任何词是另一个词的前缀」；非空时列出被遮蔽的长词，便于定位
        self.assertEqual(targets.command_conflicts(), {})

    def test_every_target_exposes_all_seven_command_groups(self) -> None:
        targets = _load_targets()
        for item in targets.CUSTOM_ROLE_TARGETS.values():
            self.assertEqual(
                set(item.commands),
                {'create', 'upload', 'list', 'delete_image', 'confirm', 'cancel', 'delete_role_pattern'},
            )
            for group, words in item.commands.items():
                self.assertTrue(words, f'{item.key}.{group} 不能为空')

    def test_delete_role_pattern_excludes_specific_commands(self) -> None:
        targets = _load_targets()
        for item in targets.CUSTOM_ROLE_TARGETS.values():
            # 鸣潮有新旧两条（带/不带「鸣潮」），每条都必须带同样的负向断言
            self.assertTrue(item.delete_role_patterns)
            for pattern in item.delete_role_patterns:
                # 负向先行断言必须保留「图片/确认/取消」三项：缺任一项时，删除整角色的正则
                # 会先于更具体的命令命中，把「图片」当成角色名删掉整个角色
                for word in ('图片', '确认', '取消'):
                    self.assertIn(word, pattern)


class CustomRoleWiringTests(unittest.TestCase):
    def _source(self, name: str) -> str:
        return (ROOT / 'TodayWaifu' / name).read_text(encoding='utf-8-sig')

    def test_register_loop_binds_every_target(self) -> None:
        source = self._source('custom_role.py')
        self.assertIn('for _target in CUSTOM_ROLE_TARGETS.values():', source)
        self.assertIn('_register_custom_role_commands(_target)', source)
        # 上传必须挂在独立的 image_upload_sv 上，否则会绕开统一的上传权限控制
        self.assertIn('image_upload_sv.on_prefix(target.upload_words', source)
        self.assertIn('custom_role_sv.on_prefix(target.create_words', source)

    def test_register_binds_all_seven_command_groups(self) -> None:
        # 这些注册写在 _register_custom_role_commands 内部，是嵌套函数上的装饰器，
        # 而兼容清单只扫模块顶层函数，因此清单里看不到它们：某条绑定被误删时契约测试
        # 不会报警。这里按指令词组逐条点名，把这条守护补回来。
        source = self._source('custom_role.py')
        for attr in (
            'target.create_words',
            'target.upload_words',
            'target.list_words',
            'target.delete_image_words',
            'target.confirm_words',
            'target.cancel_words',
        ):
            self.assertIn(attr, source)
        # 删除整角色是正则，且鸣潮同时登记带/不带「鸣潮」两条，必须循环逐条绑定
        self.assertIn('for pattern in target.delete_role_patterns:', source)

    def test_daily_handlers_exist_for_new_games(self) -> None:
        source = self._source('daily.py')
        tree = ast.parse(source)
        names = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for game in ('endfield', 'silver'):
            self.assertIn(f'daily_{game}_wife_prefix', names)
            self.assertIn(f'daily_{game}_wife_full', names)
        # 模式字符串必须与 kind_metadata 的 key 一致，否则会抽到空桶
        self.assertIn("mode='endfield'", source)
        self.assertIn("mode='silver'", source)

    def test_custom_only_games_have_no_rob_or_gift(self) -> None:
        metadata = self._source('kind_metadata.py')
        for kind in ('endfield', 'silver'):
            block = metadata.split(f"'{kind}': DailyKindMetadata(")[1].split('),')[0]
            # 这两类没有角色 ID 对照表，抢/送依赖 ID 转移，登记了也只会读到不存在的配置项
            self.assertIn("rob_enabled_key=''", block)
            self.assertIn("gift_enabled_key=''", block)

    def test_divorce_is_available_for_custom_only_games(self) -> None:
        source = self._source('divorce.py')
        # 没有官方图库不等于不需要换：抽到不想要的角色必须有当天退出的出口
        self.assertIn("ENDFIELD_DIVORCE_COMMANDS = ('终末地老婆离婚', '离婚终末地老婆')", source)
        self.assertIn(
            "SILVER_DIVORCE_COMMANDS = (\n"
            "    '白银之城老婆离婚',\n"
            "    '离婚白银之城老婆',\n"
            "    '白银老婆离婚',\n"
            "    '离婚白银老婆',\n"
            ")",
            source,
        )
        self.assertIn("await _send_divorce(bot, ev, 'endfield')", source)
        self.assertIn("await _send_divorce(bot, ev, 'silver')", source)


class PgrFolderCommandTests(unittest.TestCase):
    """战双「建文件夹」独立于目标表：它写的是自己的图库目录，不是自定义图堆。"""

    def _source(self) -> str:
        return (ROOT / 'TodayWaifu' / 'pgr.py').read_text(encoding='utf-8-sig')

    def test_create_command_is_registered_on_custom_role_sv(self) -> None:
        source = self._source()
        # 建目录是写磁盘操作，必须挂在 pm=1 的自定义角色服务上；
        # 若挂到开放的抽取服务，任何群友都能往图库目录里塞文件夹
        self.assertIn('@custom_role_sv.on_prefix(', source)
        self.assertIn("('创建战双老婆', '战双老婆创建')", source)
        # 上传仍只认已存在的目录，两者必须成对存在，否则建完文件夹无法上传
        self.assertIn("('上传战双老婆图片', '战双老婆上传图片')", source)

    def test_folder_name_cannot_escape_gallery_root(self) -> None:
        source = self._source()
        self.assertIn("any(sep in name for sep in ('/', '\\\\'))", source)
        self.assertIn("name in ('.', '..')", source)
        self.assertIn('_PGR_ROLE_NAME_MAX_LEN', source)
        # 目录只允许建在根目录的一级子目录下，不得对用户输入直接拼多级路径
        self.assertIn('(root / name).mkdir', source)

    def test_existing_folder_is_reused(self) -> None:
        source = self._source()
        # 重复创建必须复用原目录：否则会出现大小写不同但指向同一角色的两个文件夹
        self.assertIn('find_named_role_directory(root, name)', source)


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


class PgrFolderCreateBehaviourTests(unittest.TestCase):
    """实际执行建目录逻辑：路径安全不能只靠「源码里有这行字符串」来保证。"""

    def setUp(self) -> None:
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'pgr_wife'
        namespace = {
            'logger': _NullLogger(),
            'LOG_PREFIX': '[test]',
            '_pgr_wife_root': lambda: self.root,
            '_PGR_ROLE_NAME_MAX_LEN': 32,
            # 复用真实的目录匹配实现，避免测试自己再写一份等价逻辑而掩盖行为差异
            'find_named_role_directory': _extract_function(
                ROOT / 'TodayWaifu' / 'folder_gallery.py',
                'find_named_role_directory',
                {},
            ),
        }
        self.create = _extract_function(PGR_PATH, '_create_pgr_role_directory', namespace)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_creates_single_level_folder(self) -> None:
        name, created, error = self.create('露西亚')
        self.assertIsNone(error)
        self.assertTrue(created)
        self.assertEqual(name, '露西亚')
        self.assertTrue((self.root / '露西亚').is_dir())

    def test_rejects_path_separators_and_dot_names(self) -> None:
        for bad in ('../逃逸', 'a/b', 'a\\b', '..', '.', '.hidden', '', '   '):
            name, created, error = self.create(bad)
            self.assertTrue(error, bad)
            self.assertFalse(created, bad)
            self.assertEqual(name, '', bad)
        # 根目录之外不得出现任何新建内容
        self.assertEqual(list(self.root.parent.iterdir()) if self.root.parent.is_dir() else [], [])

    def test_rejects_overlong_name(self) -> None:
        name, created, error = self.create('x' * 40)
        self.assertTrue(error)
        self.assertFalse(created)
        self.assertEqual(name, '')

    def test_second_create_reuses_existing_folder(self) -> None:
        self.create('露西亚')
        name, created, error = self.create('露西亚')
        self.assertIsNone(error)
        self.assertFalse(created)
        self.assertEqual(name, '露西亚')


class _NullLogger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass

    def debug(self, *_args, **_kwargs) -> None:
        pass


if __name__ == '__main__':
    unittest.main()
