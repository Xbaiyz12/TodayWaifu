# 「默认老婆」可切换游戏：配置值 ↔ 抽取模式的映射、关闭时的回落，以及入口接线。
#
# 这个功能有三处容易出错，且都不报错：
# 1. 配置下拉是中文、代码要的是 mode 名（wife/nte/pgr/...），两处清单一旦不同步，
#    某个游戏就会「选得到但抽不到」；
# 2. 所选游戏在控制台被关掉时，若直接按配置抽，普通用户会收到「没有可用角色」甚至无响应；
# 3. 战双有自己的抽取流程，若也塞进 `_send_daily_wife`，扣费与文案会走错分支。
#
# 下面分别锁定映射、回落与分叉；接线部分用源码断言，避免依赖 gsuid_core 完整环境。
import ast
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAILY_PATH = ROOT / 'TodayWaifu' / 'daily.py'
SHARED_PATH = ROOT / 'TodayWaifu' / 'shared.py'
KIND_PATH = ROOT / 'TodayWaifu' / 'kind_metadata.py'
CONFIG_PATH = ROOT / 'config_default.py'
HELP_PATH = ROOT / 'help.json'


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8-sig')


def _extract_function(path: Path, name: str, namespace: dict) -> object:
    tree = ast.parse(_read(path))
    node = next(
        item
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


def _extract_assignment(path: Path, name: str, namespace: dict) -> object:
    """抽出模块级常量（`NAME: T = ...` 或 `NAME = ...`），供被测函数使用同一份真值。"""
    tree = ast.parse(_read(path))
    node = None
    for item in tree.body:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name) and item.target.id == name:
            node = item
            break
        if isinstance(item, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in item.targets
        ):
            node = item
            break
    if node is None:
        raise AssertionError(f'{path.name} 中找不到常量 {name}')
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


class _NullLogger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass

    def debug(self, *_args, **_kwargs) -> None:
        pass


def _load_kind_api() -> dict:
    namespace: dict = {}
    _extract_assignment(KIND_PATH, 'DEFAULT_WIFE_GAME_MODES', namespace)
    _extract_assignment(KIND_PATH, 'DEFAULT_WIFE_GAME', namespace)
    _extract_assignment(KIND_PATH, 'GAME_NAME_ALIASES', namespace)
    _extract_function(KIND_PATH, 'canonical_game_name', namespace)
    _extract_function(KIND_PATH, 'default_wife_mode', namespace)
    _extract_function(KIND_PATH, 'default_wife_game_label', namespace)
    return namespace


class DefaultWifeGameMappingTests(unittest.TestCase):
    def setUp(self) -> None:
        api = _load_kind_api()
        self.modes = api['DEFAULT_WIFE_GAME_MODES']
        self.to_mode = api['default_wife_mode']
        self.to_label = api['default_wife_game_label']

    def test_chinese_label_maps_to_mode(self) -> None:
        self.assertEqual(self.to_mode('鸣潮'), 'wife')
        self.assertEqual(self.to_mode('异环'), 'nte')
        self.assertEqual(self.to_mode('战双'), 'pgr')
        self.assertEqual(self.to_mode('终末地'), 'endfield')
        self.assertEqual(self.to_mode('白银之城'), 'silver')

    def test_game_alias_maps_to_same_mode(self) -> None:
        # 全称太长时用简称；简称与全称必须落到同一个模式与展示名
        self.assertEqual(self.to_mode('白银'), 'silver')
        self.assertEqual(self.to_mode(' 白银 '), 'silver')
        self.assertEqual(self.to_label('silver'), '白银之城')

    def test_mode_name_is_passed_through(self) -> None:
        # 老配置或手改 config.json 可能写成 mode 名，不能因此回落到鸣潮
        for mode in ('wife', 'nte', 'pgr', 'endfield', 'silver'):
            self.assertEqual(self.to_mode(mode), mode)

    def test_unknown_or_empty_falls_back_to_wuwa(self) -> None:
        for raw in ('', '   ', '原神', 'genshin', None):
            self.assertEqual(self.to_mode(raw), 'wife', raw)

    def test_labels_round_trip(self) -> None:
        for label, mode in self.modes.items():
            self.assertEqual(self.to_label(mode), label)

    def test_option_list_covers_every_supported_game(self) -> None:
        # 只列真正有抽取入口的游戏；老公/萝莉/正太各有命令，进这张表只会让「今日老婆」错抽
        self.assertEqual(tuple(self.modes), ('鸣潮', '异环', '战双', '终末地', '白银之城'))


class DefaultWifeModeFallbackTests(unittest.TestCase):
    """所选游戏被关闭时回落鸣潮，而不是让命令失效。"""

    def setUp(self) -> None:
        namespace: dict = {
            'logger': _NullLogger(),
            'LOG_PREFIX': '[test]',
        }
        _extract_assignment(KIND_PATH, 'DEFAULT_WIFE_GAME_MODES', namespace)
        _extract_assignment(KIND_PATH, 'GAME_NAME_ALIASES', namespace)
        _extract_function(KIND_PATH, 'canonical_game_name', namespace)
        _extract_function(KIND_PATH, 'default_wife_mode', namespace)
        _extract_assignment(DAILY_PATH, '_DEFAULT_GAME_ENABLED_KEYS', namespace)
        self.enabled: dict[str, bool] = {}
        self.configured = '鸣潮'
        self.group_override = ''
        namespace['_cfg'] = lambda key: self.configured if key == 'DailyWifeDefaultGame' else None
        namespace['_cfg_bool'] = lambda key, default=False: self.enabled.get(key, default)
        # 群级覆盖单独打桩：抽取模式 = 本群设置优先、未设置时回落全局
        namespace['group_game_raw'] = lambda group_id: self.group_override if group_id else ''
        _extract_function(DAILY_PATH, '_configured_default_game', namespace)
        self.resolve = _extract_function(DAILY_PATH, '_default_wife_mode', namespace)

    def test_group_override_wins_over_global(self) -> None:
        self.enabled['DailyWifeEndfieldEnabled'] = True
        self.configured = '鸣潮'
        self.group_override = '终末地'
        self.assertEqual(self.resolve('10086'), 'endfield')

    def test_group_override_is_ignored_without_group_id(self) -> None:
        # 没有群号（私聊、后台任务）时只能看全局：否则会把某个群的口味当成全服默认
        self.enabled['DailyWifeEndfieldEnabled'] = True
        self.group_override = '终末地'
        self.assertEqual(self.resolve(None), 'wife')

    def test_unset_group_falls_back_to_global(self) -> None:
        self.enabled['DailyWifeSilverEnabled'] = True
        self.group_override = ''
        self.configured = '白银之城'
        self.assertEqual(self.resolve('10086'), 'silver')

    def test_respects_enabled_game(self) -> None:
        for key in ('DailyWifeNteEnabled', 'DailyWifePgrEnabled', 'DailyWifeEndfieldEnabled', 'DailyWifeSilverEnabled'):
            self.enabled[key] = True
        self.configured = '终末地'
        self.assertEqual(self.resolve(), 'endfield')

    def test_falls_back_when_target_game_is_disabled(self) -> None:
        self.enabled['DailyWifeEndfieldEnabled'] = False
        self.configured = '终末地'
        self.assertEqual(self.resolve(), 'wife')

    def test_falls_back_for_each_disabled_game(self) -> None:
        cases = {
            '异环': 'DailyWifeNteEnabled',
            '战双': 'DailyWifePgrEnabled',
            '白银之城': 'DailyWifeSilverEnabled',
        }
        for label, key in cases.items():
            with self.subTest(label=label):
                self.enabled = {key: False}
                self.configured = label
                self.assertEqual(self.resolve(), 'wife')

    def test_wuwa_default_needs_no_switch(self) -> None:
        # 鸣潮没有独立开关：默认值不能因为「找不到开关」而被误判为关闭
        self.configured = '鸣潮'
        self.assertEqual(self.resolve(), 'wife')


class DefaultWifeWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = _read(DAILY_PATH)

    def test_entrypoints_follow_the_configured_game(self) -> None:
        full = self.source.split('async def daily_wife_full', 1)[1].split('@specify_wife_sv', 1)[0]
        self.assertIn('_send_default_daily_wife(bot, ev)', full)

        prefix = self.source.split('async def daily_wife_prefix', 1)[1].split('@daily_wife_sv', 1)[0]
        self.assertIn('_send_default_daily_wife(bot, ev, specified_name)', prefix)
        # 列表的内容是「本群每个人今天抽到的老婆」，群维度、不分作品：_wife_list_items 只在
        # mode == 'husband' 时切桶，传默认游戏名（'nte'/'pgr'…）与不传完全等价，
        # 只会让人误以为列表会按游戏过滤。这里反向锁定，防止这种「看起来对」的写法回潮。
        self.assertNotIn('mode=_default_wife_mode()', prefix)

        wife_list = self.source.split('async def daily_wife_list', 1)[1].split('@default_game_sv', 1)[0]
        self.assertNotIn('mode=_default_wife_mode()', wife_list)

    def test_pgr_has_its_own_branch(self) -> None:
        block = self.source.split('async def _send_default_daily_wife', 1)[1].split('async def _send_wife_list', 1)[0]
        # 战双的扣费与文案在自己的实现里，必须分叉；延迟导入避免 daily ↔ pgr 循环依赖
        self.assertIn('from .pgr import _send_daily_pgr_wife', block)
        self.assertIn("if mode == 'pgr':", block)
        # 延迟导入：写在函数体内，而不是模块顶部
        header = self.source.split('async def _send_default_daily_wife', 1)[0]
        self.assertNotIn('from .pgr import _send_daily_pgr_wife', header)

    def test_commands_are_registered_on_the_admin_service(self) -> None:
        self.assertIn('@default_game_view_sv.on_fullmatch(', self.source)
        self.assertIn('@default_game_sv.on_prefix(', self.source)
        self.assertIn("DailyWifeConfig.set_config('DailyWifeDefaultGame', label)", self.source)
        # 查询与设置必须成对出现，否则用户改完无处确认是否生效
        self.assertIn('async def default_wife_game_view', self.source)
        self.assertIn('async def default_wife_game_set', self.source)

    def test_setting_requires_group_owner_but_viewing_does_not(self) -> None:
        # 「设置」写的是群偏好，群主（pm=2）即可，不必收到超管层。
        # 「查询」必须挂在另一个不设 pm 的服务上：core 对权限不足是静默跳过、不给提示，
        # 若查询也留在 pm=2 的服务里，普通群员发「默认老婆」会像机器人没反应一样。
        shared = _read(SHARED_PATH)
        self.assertIn("default_game_sv = SV('今日老婆-默认游戏', pm=2, priority=2)", shared)
        self.assertIn("default_game_view_sv = SV('今日老婆-默认老婆查询', priority=2)", shared)
        # 本群设置要把群管理（pm=3）也放进来，但不在 SV 上设 pm：权限由处理器内部判定，
        # 这样权限不足的人能得到一句明确提示，而不是被 core 静默丢掉
        self.assertIn("group_game_sv = SV('今日老婆-本群默认游戏', priority=2)", shared)
        self.assertIn("group_game_view_sv = SV('今日老婆-本群默认游戏查询', priority=2)", shared)

    def test_setting_reports_the_effective_game(self) -> None:
        block = self.source.split('async def default_wife_game_set', 1)[1]
        # 设置了却被回落时必须当场说明，否则用户会以为命令没生效；
        # 比较的是归一后的规范名（简称「白银」也会先换成「白银之城」）
        self.assertIn('default_wife_game_label(effective) != label', block)
        self.assertIn('未启用', block)


class DefaultWifeConfigAndHelpTests(unittest.TestCase):
    def test_config_option_matches_the_mapping(self) -> None:
        source = _read(CONFIG_PATH)
        self.assertIn("'DailyWifeDefaultGame': GsStrConfig(", source)
        api = _load_kind_api()
        # 控制台下拉与代码映射必须同源：缺一个游戏就会「选得到但抽不到」
        for label in api['DEFAULT_WIFE_GAME_MODES']:
            self.assertIn(f"'{label}'", source)
        self.assertIn(f"'{api['DEFAULT_WIFE_GAME']}'", source)

    def test_help_mentions_both_commands(self) -> None:
        help_data = json.loads(_read(HELP_PATH))
        names = [item['name'] for group in help_data.values() for item in group['data']]
        self.assertIn('默认老婆', names)
        self.assertIn('设置默认老婆', names)
        # 鸣潮自定义命令已统一加前缀，帮助里不应再出现无前缀的旧写法
        self.assertIn('创建鸣潮老婆', names)
        self.assertNotIn('创建老婆', names)


if __name__ == '__main__':
    unittest.main()
