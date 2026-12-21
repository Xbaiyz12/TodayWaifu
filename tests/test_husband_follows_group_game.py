# 「今日老公」是否跟随「设置本群老婆」那份群设置。
#
# 这块的风险全在「悄悄跑偏」上：群主把本群设成终末地，「今日老婆」抽终末地、而
# 「今日老公」还回鸣潮，界面上看不到任何异常，只有用户自己发现两个称呼指向不同作品。
# 另一头同样是坑：用户在群里明确敲「今日鸣潮老公」，群设置的终末地不能把这句话改掉。
# 下面分别锁定映射表、裸词跟随、显式指定优先，以及五条入口是否真的都接上了。
import ast
import json
import unittest
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'TodayWaifu'
DAILY_PATH = PKG / 'daily.py'
DIVORCE_PATH = PKG / 'divorce.py'
KIND_PATH = PKG / 'kind_metadata.py'
HELP_PATH = ROOT / 'help.json'


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8-sig')


def _extract_function(path: Path, name: str, namespace: dict) -> object:
    tree = ast.parse(_read(path))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


def _extract_assignment(path: Path, name: str, namespace: dict) -> object:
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
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


def _kind_namespace() -> dict:
    """按依赖顺序装配 kind_metadata 的纯函数：映射表 → 反查 → 换算。"""
    namespace: dict = {}
    _extract_assignment(KIND_PATH, 'DEFAULT_WIFE_GAME_MODES', namespace)
    _extract_assignment(KIND_PATH, 'DEFAULT_WIFE_GAME', namespace)
    _extract_assignment(KIND_PATH, 'GAME_NAME_ALIASES', namespace)
    _extract_assignment(KIND_PATH, 'HUSBAND_GAME_MODES', namespace)
    _extract_assignment(KIND_PATH, 'HUSBAND_GAME', namespace)
    _extract_function(KIND_PATH, 'canonical_game_name', namespace)
    _extract_function(KIND_PATH, 'default_wife_mode', namespace)
    _extract_function(KIND_PATH, 'default_wife_game_label', namespace)
    _extract_function(KIND_PATH, 'husband_kind_for_wife_mode', namespace)
    return namespace


def _target(key: str, keyword: str, head_suffix: str) -> SimpleNamespace:
    return SimpleNamespace(key=key, keyword=keyword, head_suffix=head_suffix)


def _assign_namespace() -> dict:
    """装配 _assign_target_from_command 的依赖：目标表 + 表外补登记的战双老婆。

    战双老婆不在 CUSTOM_ROLE_TARGETS 里，靠 _EXTRA_ASSIGN_HEADS 参与匹配；
    这里从源码提取，避免测试自己复制一份后在真值变化时静默脱节。
    """
    namespace: dict = {'CUSTOM_ROLE_TARGETS': _TARGETS}
    _extract_assignment(DAILY_PATH, '_EXTRA_ASSIGN_HEADS', namespace)
    _extract_function(DAILY_PATH, '_assign_target_from_command', namespace)
    return namespace


# 只放测试用得到的几个目标：够覆盖「显式游戏名」「同游戏不同称呼」两种歧义即可
_TARGETS = {
    'wife': _target('wife', '鸣潮', '老婆'),
    'husband': _target('husband', '鸣潮', '老公'),
    'nte_husband': _target('nte_husband', '异环', '老公'),
    'pgr_husband': _target('pgr_husband', '战双', '老公'),
    'endfield_husband': _target('endfield_husband', '终末地', '老公'),
}


class _FakeEvent:
    def __init__(self, group_id: object = '10086') -> None:
        self.group_id = group_id


class HusbandKindMappingTests(unittest.TestCase):
    """wife 模式名 → 老公池名：五个游戏一一对应，未知模式按鸣潮。"""

    def setUp(self) -> None:
        self.api = _kind_namespace()

    def test_every_game_maps_to_its_own_husband_pool(self) -> None:
        mapping = self.api['husband_kind_for_wife_mode']
        for mode, expected in (
            ('wife', 'husband'),
            ('nte', 'nte_husband'),
            ('pgr', 'pgr_husband'),
            ('endfield', 'endfield_husband'),
            ('silver', 'silver_husband'),
        ):
            self.assertEqual(mapping(mode), expected, mode)

    def test_unknown_mode_falls_back_to_wuwa(self) -> None:
        # 设置坏掉（空串/拼错/None）不该让「今日老公」直接抽不出人
        mapping = self.api['husband_kind_for_wife_mode']
        for mode in ('', '原神', None):
            self.assertEqual(mapping(mode), 'husband', repr(mode))

    def test_mapping_stays_in_sync_with_the_game_tables(self) -> None:
        # 两套映射都以游戏名为键：任一处新增游戏而另一处漏了，这里就会失败
        wife_modes = self.api['DEFAULT_WIFE_GAME_MODES']
        husband_modes = self.api['HUSBAND_GAME_MODES']
        self.assertEqual(tuple(wife_modes), tuple(husband_modes))
        self.assertEqual(len(set(husband_modes.values())), len(husband_modes))


class HusbandTargetForEventTests(unittest.TestCase):
    """裸词跟随群设置，写明游戏名以命令为准。"""

    def setUp(self) -> None:
        self.group_ids: list[object] = []
        self.mode = 'wife'
        namespace: dict = {
            'CUSTOM_ROLE_TARGETS': _TARGETS,
            'Event': object,
            **_kind_namespace(),
        }
        namespace['_assign_target_from_command'] = _extract_function(
            DAILY_PATH, '_assign_target_from_command', _assign_namespace()
        )

        def _default_wife_mode(group_id: object = None) -> str:
            # 记下传进来的群号：传 None 会让群设置形同虚设（永远读全服默认）
            self.group_ids.append(group_id)
            return self.mode

        namespace['_default_wife_mode'] = _default_wife_mode
        namespace['_explicit_husband_target'] = _extract_function(
            DAILY_PATH, '_explicit_husband_target', namespace
        )
        self.resolve = _extract_function(DAILY_PATH, 'husband_target_for_event', namespace)

    def test_bare_words_follow_the_group_game(self) -> None:
        for command in ('今日老公', '老公列表', '分配老公', '老公离婚', '今日老公离婚'):
            self.mode = 'endfield'
            self.assertEqual(self.resolve(_FakeEvent('10086'), command), 'endfield_husband', command)

    def test_every_game_is_reachable_from_bare_words(self) -> None:
        for mode, expected in (
            ('wife', 'husband'),
            ('nte', 'nte_husband'),
            ('pgr', 'pgr_husband'),
            ('endfield', 'endfield_husband'),
            ('silver', 'silver_husband'),
        ):
            self.mode = mode
            self.assertEqual(self.resolve(_FakeEvent(), '今日老公'), expected, mode)

    def test_group_id_is_passed_down(self) -> None:
        self.resolve(_FakeEvent('987654'), '今日老公')
        # 必须把群号传下去：不同群可以各自设定，用全局值会让群设置失效
        self.assertEqual(self.group_ids, ['987654'])

    def test_explicit_game_name_wins_over_group_setting(self) -> None:
        self.mode = 'endfield'
        # 用户明确写了鸣潮，群设置的终末地不能把这句话改掉
        self.assertEqual(self.resolve(_FakeEvent(), '今日鸣潮老公'), 'husband')
        self.assertEqual(self.resolve(_FakeEvent(), '今日异环老公'), 'nte_husband')
        self.assertEqual(self.resolve(_FakeEvent(), '分配今日战双老公'), 'pgr_husband')

    def test_explicit_game_name_is_not_confused_by_wife_targets(self) -> None:
        # 「今日异环老公」同时含「异环」，必须靠「游戏名+称呼」整体匹配才不会落到异环老婆
        self.mode = 'wife'
        self.assertEqual(self.resolve(_FakeEvent(), '今日异环老公'), 'nte_husband')


class HusbandWiringTests(unittest.TestCase):
    """五条入口必须都换成新的解析函数，漏一条就会出现新旧行为混杂。"""

    def setUp(self) -> None:
        self.source = _read(DAILY_PATH)
        self.divorce = _read(DIVORCE_PATH)

    def test_no_husband_handler_still_hardcodes_wuwa(self) -> None:
        # 旧写法 `_assign_target_from_command(..., 'husband')` 一律视为漏改
        self.assertNotIn("_assign_target_from_command(getattr(ev, 'command', ''), 'husband')", self.source)
        self.assertNotIn("_assign_target_from_command(getattr(ev, 'command', ''), 'husband')", self.divorce)

    def test_all_five_daily_entries_use_the_resolver(self) -> None:
        ordinary, prefix, listed, assigned, assigned_prefix = (
            self.source.split('async def daily_husband_full', 1)[1].split('@husband_list_sv', 1)[0],
            self.source.split('async def daily_husband_prefix', 1)[1].split('@daily_husband_sv', 1)[0],
            self.source.split('async def daily_husband_list', 1)[1].split('@marry_member_sv', 1)[0],
            self.source.split('async def assign_husband_usage', 1)[1].split('def _husband_words', 1)[0],
            self.source.split('async def assign_husband(', 1)[1].split('@assign_husband_sv', 1)[0],
        )
        for block, name in (
            (ordinary, 'daily_husband_full'),
            (prefix, 'daily_husband_prefix'),
            (listed, 'daily_husband_list'),
            (assigned, 'assign_husband_usage'),
            (assigned_prefix, 'assign_husband'),
        ):
            self.assertIn('husband_target_for_event(', block, name)

    def test_prefix_handler_routes_list_and_divorce_through_the_same_mode(self) -> None:
        # 「今日老公 列表」「今日老公 离婚」共用一个 mode 变量，改一处就都跟着走
        block = self.source.split('async def daily_husband_prefix', 1)[1].split('@daily_husband_sv', 1)[0]
        self.assertIn('mode = husband_target_for_event(', block)
        self.assertIn('_send_divorce(bot, ev, mode)', block)
        self.assertIn('_send_wife_list(bot, ev, mode=mode)', block)

    def test_bare_divorce_follows_the_group_game(self) -> None:
        block = self.divorce.split('async def divorce_husband', 1)[1].split('@divorce_sv', 1)[0]
        self.assertIn('from .daily import husband_target_for_event', block)
        self.assertIn('husband_target_for_event(ev,', block)
        # 直接写死 'husband' 会让群设成终末地的人离不掉自己抽到的老公
        self.assertNotIn("_send_divorce(bot, ev, 'husband')", block)


class EndToEndResolutionTests(unittest.TestCase):
    """把真实的「本群设置 → 生效游戏 → 老公池」三层串起来跑一遍。

    上面的用例把 `_default_wife_mode` 打了桩，这里换成真实现（只桩掉配置与群文件读取），
    确认两段换算拼在一起不出偏差——分层各自正确、接起来错位是最难发现的一类 bug。
    """

    def setUp(self) -> None:
        self.configured = '鸣潮'
        self.group_override = ''
        self.enabled: dict[str, bool] = {'DailyWifeEndfieldEnabled': True}
        namespace: dict = {
            'CUSTOM_ROLE_TARGETS': _TARGETS,
            'Event': object,
            'LOG_PREFIX': '',
            'logger': SimpleNamespace(info=lambda *a, **k: None),
            **_kind_namespace(),
        }
        namespace['_cfg'] = lambda key: self.configured if key == 'DailyWifeDefaultGame' else None
        namespace['_cfg_bool'] = lambda key, default=False: self.enabled.get(key, default)
        namespace['group_game_raw'] = lambda group_id: self.group_override if group_id else ''
        _extract_assignment(DAILY_PATH, '_DEFAULT_GAME_ENABLED_KEYS', namespace)
        _extract_function(DAILY_PATH, '_configured_default_game', namespace)
        namespace['_default_wife_mode'] = _extract_function(DAILY_PATH, '_default_wife_mode', namespace)
        namespace['_assign_target_from_command'] = _extract_function(
            DAILY_PATH, '_assign_target_from_command', _assign_namespace()
        )
        self.explicit = _extract_function(DAILY_PATH, '_explicit_husband_target', namespace)
        self.resolve = _extract_function(DAILY_PATH, 'husband_target_for_event', namespace)

    def test_group_setting_reaches_the_matching_pool(self) -> None:
        self.group_override = '终末地'
        self.assertEqual(self.resolve(_FakeEvent('10086'), '今日老公'), 'endfield_husband')

    def test_unset_group_uses_the_global_default(self) -> None:
        self.group_override = ''
        self.configured = '终末地'
        self.assertEqual(self.resolve(_FakeEvent('10086'), '今日老公'), 'endfield_husband')

    def test_disabled_game_falls_back_exactly_like_the_wife_command(self) -> None:
        # 设置界面已经提示「未启用会回落到鸣潮」，老公就不能偷偷抽终末地老公
        self.group_override = '终末地'
        self.enabled['DailyWifeEndfieldEnabled'] = False
        self.assertEqual(self.resolve(_FakeEvent('10086'), '今日老公'), 'husband')


class GroupSettingCommandTests(unittest.TestCase):
    """设置命令要能按「老公」的心智被找到，但写到同一份数据里。"""

    def setUp(self) -> None:
        self.source = _read(DAILY_PATH)

    def test_setter_accepts_husband_wording(self) -> None:
        block = self.source.split('@group_game_sv.on_prefix(', 1)[1].split('async def group_wife_game_set', 1)[0]
        self.assertIn("'设置本群老公'", block)
        self.assertIn("'设置本群游戏'", block)
        # 老词一个都不能丢：群主记的是「设置本群老婆」
        self.assertIn("'设置本群老婆'", block)

    def test_bare_command_fallback_lists_the_same_words(self) -> None:
        # 裸命令兜底与 prefix 必须同词表，否则「设置本群老公」单发会没反应
        tail = self.source.split('group_game_sv.on_fullmatch(', 1)[1].split('(group_wife_game_set)', 1)[0]
        self.assertIn("'设置本群老公'", tail)
        self.assertIn("'设置本群老婆'", tail)

    def test_global_setter_accepts_husband_wording(self) -> None:
        block = self.source.split('@default_game_sv.on_prefix(', 1)[1].split('async def default_wife_game_set', 1)[0]
        self.assertIn("'设置默认老公'", block)
        self.assertIn("'设置默认老婆'", block)

    def test_one_store_for_both(self) -> None:
        # 老婆与老公共用一份数据：只有一处写盘，没有第二个 key
        self.assertEqual(self.source.count('save_group_game(group_id, label or raw)'), 1)
        self.assertNotIn('save_group_husband_game', self.source)

    def test_help_explains_the_sharing(self) -> None:
        data = json.loads(_read(HELP_PATH))
        items = {item['name']: item['desc'] for group in data.values() for item in group['data']}
        self.assertIn('老公', items['设置默认老婆'])
        self.assertIn('老公', items['本群默认老婆'])
        # 「今日老公」的说明要写清裸词跟随本群设置，否则用户以为只有鸣潮
        self.assertIn('本群默认', items['今日老公'])


if __name__ == '__main__':
    unittest.main()
