# 老公按游戏分池的契约：每个游戏一个抽取入口、一份上传表、一个图堆、一个记录桶。
#
# 背景：初版「今日老公」是跨作品的单一池——鸣潮男角色走官方对照表，其余作品只能把男角色
# 上传进同一个 `custom_role_pile_husband`。结果是「上传异环老公」的图会跟鸣潮的混在一起，
# 「今日老公」抽出来的角色不知道属于哪个游戏，也无法只给某个游戏抽。
#
# 这里锁定四条边界，任一条被改坏都只会静默串池或命令无响应：
# 1. 五个游戏各自一个 kind，桶名/图堆/对照表/文案键互不重复；
# 2. 抽取、分配、列表、离婚、上传都有带游戏名的指令词，且不会互相遮蔽；
# 3. 非鸣潮的老公池只读用户上传，不走鸣潮官方图库，也不会并进对应游戏的老婆池；
# 4. 同性别池内互斥（一天一个老公），但老婆池与老公池互不影响。
import ast
import sys
import unittest
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'TodayWaifu'
DAILY = PKG / 'daily.py'
GALLERY = PKG / 'gallery.py'
CONSTANTS = PKG / 'constants.py'
DIVORCE = PKG / 'divorce.py'
STORE = PKG / 'daily_store.py'
TARGETS = PKG / 'custom_targets.py'
KINDS = PKG / 'kind_metadata.py'


def _source(path: Path) -> str:
    return path.read_text(encoding='utf-8-sig')


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'cannot load {path}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _literal(path: Path, name: str) -> object:
    tree = ast.parse(_source(path))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            return ast.literal_eval(node.value)
    raise AssertionError(f'{path.name} 里没有 {name}')


def _pool_groups(wife_kinds: tuple[str, ...], husband_kinds: tuple[str, ...]) -> dict:
    """执行 daily_store 里构造 `_DAILY_POOL_GROUPS` 的语句，取真实分组。

    此前测试自己拼了一份「老婆一组、老公一组」：把真实分组改成两者同组，
    这组互斥测试照样全绿，等于没测。
    """
    tree = ast.parse(_source(STORE))
    nodes: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            targets = []
        if any(isinstance(target, ast.Name) and target.id == '_DAILY_POOL_GROUPS' for target in targets):
            nodes.append(node)
        elif (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == 'update'
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == '_DAILY_POOL_GROUPS'
        ):
            nodes.append(node)
    if not nodes:
        raise AssertionError('daily_store.py 里找不到 _DAILY_POOL_GROUPS 的构造语句')
    module = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(module)
    # daily_store 的互斥分组用「互斥集」，这里按同一口径注入
    namespace = {
        'DAILY_WIFE_KINDS': wife_kinds,
        'DAILY_MUTEX_WIFE_KINDS': wife_kinds,
        'DAILY_HUSBAND_KINDS': husband_kinds,
    }
    exec(compile(module, str(STORE), 'exec'), namespace)  # noqa: S102
    return namespace['_DAILY_POOL_GROUPS']


def _function(path: Path, name: str, namespace: dict) -> object:
    tree = ast.parse(_source(path))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


class HusbandTargetIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kinds = _load('per_game_kinds', KINDS)
        self.targets = _load('per_game_targets', TARGETS)

    def test_five_games_map_to_five_distinct_kinds(self) -> None:
        # 游戏名 → 模式名的映射是命令、记录桶与素材目录共同的入口，缺一个游戏即少一套命令
        self.assertEqual(
            self.kinds.HUSBAND_GAME_MODES,
            {
                '鸣潮': 'husband',
                '异环': 'nte_husband',
                '战双': 'pgr_husband',
                '终末地': 'endfield_husband',
                '白银之城': 'silver_husband',
            },
        )
        self.assertEqual(
            self.kinds.DAILY_HUSBAND_KINDS,
            ('husband', 'nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband'),
        )

    def test_each_kind_owns_a_bucket_template_and_store(self) -> None:
        buckets = {self.kinds.daily_kind_metadata(kind).bucket for kind in self.kinds.DAILY_HUSBAND_KINDS}
        templates = {self.kinds.daily_kind_metadata(kind).text_template_key for kind in self.kinds.DAILY_HUSBAND_KINDS}
        self.assertEqual(len(buckets), len(self.kinds.DAILY_HUSBAND_KINDS))
        self.assertEqual(len(templates), len(self.kinds.DAILY_HUSBAND_KINDS))

        maps = []
        piles = []
        for kind in self.kinds.DAILY_HUSBAND_KINDS:
            target = self.targets.custom_role_target(kind)
            self.assertEqual(target.key, kind)
            self.assertEqual(target.head_suffix, '老公')
            self.assertEqual(target.keyword, target.game)
            maps.append(target.map_name)
            piles.append(target.pile_name)
        # 共用对照表或图堆会让同名男角色跨游戏串图，这正是本次拆分要解决的问题
        self.assertEqual(len(set(maps)), len(maps))
        self.assertEqual(len(set(piles)), len(piles))

    def test_husband_bucket_names_are_pinned(self) -> None:
        # 只查「互不重复」挡不住两个桶互换：换过之后名字仍唯一，历史记录却全串了。
        expected = {
            'husband': 'husbands',
            'nte_husband': 'nte_husbands',
            'pgr_husband': 'pgr_husbands',
            'endfield_husband': 'endfield_husbands',
            'silver_husband': 'silver_husbands',
        }
        for kind, bucket in expected.items():
            self.assertEqual(self.kinds.daily_kind_metadata(kind).bucket, bucket, kind)

    def test_command_words_never_shadow_across_games(self) -> None:
        self.assertEqual(self.targets.command_conflicts(), {})

    def test_upload_words_carry_the_game_name(self) -> None:
        for kind in self.kinds.DAILY_HUSBAND_KINDS:
            target = self.targets.custom_role_target(kind)
            self.assertIn(target.game, target.upload_words[0], kind)
            self.assertIn(target.game, target.create_words[0], kind)


class HusbandCommandWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kinds = _load('per_game_kinds_cmd', KINDS)
        self.targets = _load('per_game_targets_cmd', TARGETS)
        self.source = _source(DAILY)

    def _husband_words(self, template: str, legacy: tuple[str, ...] = ()) -> tuple[str, ...]:
        namespace = {
            'CUSTOM_ROLE_TARGETS': self.targets.CUSTOM_ROLE_TARGETS,
            'custom_role_target': self.targets.custom_role_target,
            'DAILY_HUSBAND_KINDS': self.kinds.DAILY_HUSBAND_KINDS,
        }
        words = _function(DAILY, '_husband_words', namespace)
        return words(template, legacy)

    def test_daily_words_cover_every_game_and_keep_legacy(self) -> None:
        words = self._husband_words('今日{title}', ('今日老公',))
        self.assertEqual(words[0], '今日老公')
        for game, kind in self.kinds.HUSBAND_GAME_MODES.items():
            expected = f'今日{self.targets.custom_role_target(kind).title}'
            self.assertIn(expected, words, game)
            self.assertIn(game, expected)
        # 白银之城简称「白银」也生成今日老公命令
        self.assertIn('今日白银老公', words)

    def test_list_words_cover_every_game(self) -> None:
        words = self._husband_words('{title}列表', ('老公列表', '查看老公列表'))
        self.assertIn('老公列表', words)
        for kind in self.kinds.DAILY_HUSBAND_KINDS:
            self.assertIn(f'{self.targets.custom_role_target(kind).title}列表', words)
        self.assertIn('白银老公列表', words)

    def test_divorce_words_accept_silver_alias(self) -> None:
        namespace = {
            '_daily_item_title': lambda kind: self.kinds.daily_kind_metadata(kind).title,
            'custom_role_target': self.targets.custom_role_target,
        }
        words = _function(DIVORCE, '_husband_divorce_words', namespace)
        for expected in ('白银之城老公离婚', '白银老公离婚', '离婚白银老公', '今日白银老公离婚'):
            self.assertIn(expected, words('silver_husband'))

    def test_handlers_are_registered_on_the_husband_services(self) -> None:
        # 三条入口共用一个词表：抽取(fullmatch)、指定(prefix)、列表(fullmatch)
        self.assertIn('@daily_husband_sv.on_fullmatch(\n    _HUSBAND_DAILY_WORDS,', self.source)
        self.assertIn('@specify_wife_sv.on_prefix(\n    _HUSBAND_DAILY_WORDS,', self.source)
        self.assertIn('@husband_list_sv.on_fullmatch(\n    _HUSBAND_LIST_WORDS,', self.source)
        # 每个入口都要按命中词反查具体游戏，否则「今日异环老公」会去抽鸣潮池；
        # 裸词的「今日老公」再由 husband_target_for_event 跟随本群默认游戏（见
        # test_husband_follows_group_game），因此这里只查入口都接上了该解析函数
        self.assertGreaterEqual(self.source.count('husband_target_for_event('), 5)
        self.assertNotIn("_assign_target_from_command(getattr(ev, 'command', ''), 'husband')", self.source)

    def test_divorce_has_one_entry_per_game(self) -> None:
        source = _source(DIVORCE)
        self.assertIn('def _husband_divorce_words(kind: str) -> tuple[str, ...]:', source)
        for kind in ('husband', 'nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband'):
            self.assertIn(f"_husband_divorce_words('{kind}')", source)
        # 四家非鸣潮池各有硬编码入口；鸣潮那条是裸词「老公离婚」，跟随本群默认游戏
        for kind in ('nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband'):
            self.assertIn(f"await _send_divorce(bot, ev, '{kind}')", source)
        self.assertIn('husband_target_for_event(', source)

    def test_assign_words_are_split_by_wording(self) -> None:
        text = self.source
        self.assertIn("_ASSIGN_WORDS: tuple[str, ...] = _assign_words_for('老婆')", text)
        self.assertIn("_HUSBAND_ASSIGN_WORDS: tuple[str, ...] = _assign_words_for('老公')", text)


class HusbandPoolSourceTests(unittest.TestCase):
    def test_non_wuwa_husbands_are_custom_only(self) -> None:
        # 这些游戏没有官方男角色对照表，若落进鸣潮图库分支会以「没有对照表」报错
        modes = _literal(GALLERY, '_CUSTOM_ONLY_ROLE_MODES')
        for kind in ('nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband'):
            self.assertIn(kind, modes)

    def test_every_husband_bucket_is_registered_for_cleanup(self) -> None:
        record_kinds = _literal(CONSTANTS, 'ALL_DAILY_RECORD_KINDS')
        kinds = _load('per_game_kinds_const', KINDS)
        for kind in kinds.DAILY_HUSBAND_KINDS:
            self.assertIn(kind, record_kinds)


class HusbandPoolExclusionTests(unittest.IsolatedAsyncioTestCase):
    """同性别池内互斥：一天只能有一个老公，但老婆与老公互不影响。"""

    def setUp(self) -> None:
        kinds = _load('per_game_kinds_store', KINDS)
        wife_kinds = ('wife', 'nte', 'pgr', 'endfield', 'silver')
        all_kinds = (*wife_kinds, *kinds.DAILY_HUSBAND_KINDS)
        buckets = {kind: kinds.daily_kind_metadata(kind).bucket for kind in all_kinds}
        self.context = {bucket: {} for bucket in buckets.values()}
        # 取自 daily_store 的真实分组，而不是测试自己拼一份
        self.pool_groups = _pool_groups(wife_kinds, kinds.DAILY_HUSBAND_KINDS)

        async def load_context(ev):
            return self.context

        namespace = {
            'Event': object,
            '_DAILY_POOL_GROUPS': self.pool_groups,
            '_load_daily_context': load_context,
            '_user_key': lambda ev: ev.user_id,
            '_daily_bucket_name': lambda kind: buckets[kind],
            '_has_active_wife': lambda raw: isinstance(raw, dict) and not raw.get('divorced'),
        }
        self.check = _function(STORE, '_get_other_daily_wife_name', namespace)
        self.buckets = buckets

    def _ev(self):
        from types import SimpleNamespace

        return SimpleNamespace(user_id='u1')

    async def test_second_husband_of_another_game_is_refused(self) -> None:
        self.context[self.buckets['husband']]['u1'] = {'name': '忌炎'}
        self.assertEqual(await self.check(self._ev(), 'nte_husband'), '忌炎')

    async def test_same_kind_is_not_treated_as_conflict(self) -> None:
        # 已持有同一个池的记录时，冲突判定交给「今天已经抽过」的分支，这里不能抢先拦下
        self.context[self.buckets['nte_husband']]['u1'] = {'name': '白藏'}
        self.assertIsNone(await self.check(self._ev(), 'nte_husband'))

    async def test_wife_and_husband_pools_are_independent(self) -> None:
        self.context['wives']['u1'] = {'name': '今汐'}
        self.assertIsNone(await self.check(self._ev(), 'husband'))
        self.context[self.buckets['husband']]['u1'] = {'name': '忌炎'}
        self.assertIsNone(await self.check(self._ev(), 'wife'))


class HusbandHelpTests(unittest.TestCase):
    def test_help_lists_per_game_husband_commands(self) -> None:
        import json

        data = json.loads(_source(ROOT / 'help.json'))
        names = [item['name'] for group in data.values() for item in group['data']]
        for name in ('今日老公', '今日异环老公', '今日战双老公', '今日终末地老公', '今日白银之城老公'):
            self.assertIn(name, names)
        # 上传命令同样按游戏分：每个游戏的说明里点名自己的上传词，
        # 不带游戏名的老词只作为鸣潮的兼容写法保留
        self.assertIn('上传鸣潮老公图片', names)
        upload = next(item for group in data.values() for item in group['data'] if item['name'] == '上传鸣潮老公图片')
        self.assertIn('上传异环老公图片', upload['desc'])
        self.assertIn('分配老公', names)
        assign = next(item for group in data.values() for item in group['data'] if item['name'] == '分配老公')
        self.assertIn('分配异环老公', assign['desc'])


if __name__ == '__main__':
    unittest.main()
