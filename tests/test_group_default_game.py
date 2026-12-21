# 本群默认老婆游戏：群级覆盖的存取、撤销语义，以及「谁能改」的权限判定。
#
# 这块的风险都在「静默」上：参数写错时若当成撤销词处理，会把别人的设置悄悄删掉；
# 群号取不到时若回落到全局，私聊里一改就改了全服；权限判定若用错方向（>= 而不是 <=），
# 普通群员反而能改。下面分别锁定存储、撤销与权限三处。
import os
import ast
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAILY_PATH = ROOT / 'TodayWaifu' / 'daily.py'
SHARED_PATH = ROOT / 'TodayWaifu' / 'shared.py'
KIND_PATH = ROOT / 'TodayWaifu' / 'kind_metadata.py'
GROUP_GAME_PATH = ROOT / 'TodayWaifu' / 'group_game.py'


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


class _TempStore:
    """把 `_store_path()` 指向临时目录，让存取用例互不干扰、不碰真实数据目录。"""

    def __init__(self) -> None:
        import tempfile

        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / 'group_default_game.json'

    def cleanup(self) -> None:
        self._dir.cleanup()


class GroupGameStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _TempStore()
        self.namespace: dict = {'json': json, 'os': os, 'tempfile': tempfile, 'Path': Path}
        _extract_assignment(KIND_PATH, 'DEFAULT_WIFE_GAME_MODES', self.namespace)
        _extract_assignment(KIND_PATH, 'GAME_NAME_ALIASES', self.namespace)
        _extract_function(KIND_PATH, 'canonical_game_name', self.namespace)
        _extract_assignment(GROUP_GAME_PATH, 'GROUP_GAME_RESET_WORDS', self.namespace)
        self.namespace['_store_path'] = lambda: self.store.path
        self.namespace['GROUP_GAME_FILE_NAME'] = self.store.path.name
        # 顺序即依赖：后面的函数直接调用前面的函数
        self.normalise = _extract_function(GROUP_GAME_PATH, 'normalise_game_label', self.namespace)
        self.load = _extract_function(GROUP_GAME_PATH, 'load_group_games', self.namespace)
        self.raw = _extract_function(GROUP_GAME_PATH, 'group_game_raw', self.namespace)
        self.save = _extract_function(GROUP_GAME_PATH, 'save_group_game', self.namespace)

    def tearDown(self) -> None:
        self.store.cleanup()

    def test_accepts_chinese_label_and_mode_name(self) -> None:
        self.assertEqual(self.normalise('终末地'), '终末地')
        # 手改文件写成 mode 名也要认：否则同一个设置在两种写法下表现不同
        self.assertEqual(self.normalise('endfield'), '终末地')
        self.assertEqual(self.normalise('  战双  '), '战双')

    def test_alias_is_normalised_to_full_game_name(self) -> None:
        # 简称只用于输入，存档、回显与回落判断一律用规范全称
        self.assertEqual(self.normalise('白银'), '白银之城')
        self.assertTrue(self.save('10086', '白银'))
        self.assertEqual(self.raw('10086'), '白银之城')
        payload = json.loads(self.store.path.read_text(encoding='utf-8'))
        self.assertEqual(payload, {'10086': '白银之城'})

    def test_rejects_unknown_game_without_falling_back(self) -> None:
        # 回落成鸣潮会让写错的人以为设置成功了，故这里必须返回空串
        for raw in ('', '   ', '原神', None, '默认', 123):
            self.assertEqual(self.normalise(raw), '', raw)

    def test_save_then_read_round_trip(self) -> None:
        self.assertTrue(self.save('10086', '终末地'))
        self.assertEqual(self.raw('10086'), '终末地')
        # 文件是给人看的一层 JSON：键为群号、值为中文游戏名
        payload = json.loads(self.store.path.read_text(encoding='utf-8'))
        self.assertEqual(payload, {'10086': '终末地'})

    def test_other_groups_are_untouched(self) -> None:
        self.assertTrue(self.save('10086', '终末地'))
        self.assertTrue(self.save('20000', '战双'))
        self.assertEqual(self.raw('10086'), '终末地')
        self.assertEqual(self.raw('20000'), '战双')
        self.assertEqual(self.raw('30000'), '')

    def test_reset_word_removes_only_that_group(self) -> None:
        self.save('10086', '终末地')
        self.save('20000', '战双')
        self.assertTrue(self.save('10086', '默认'))
        self.assertEqual(self.raw('10086'), '')
        self.assertEqual(self.raw('20000'), '战双')

    def test_typo_does_not_delete_existing_setting(self) -> None:
        # 「设置本群老婆 原神」是写错，不是撤销：已有设置必须保留并回报失败
        self.save('10086', '终末地')
        self.assertFalse(self.save('10086', '原神'))
        self.assertEqual(self.raw('10086'), '终末地')

    def test_reset_on_unset_group_is_not_an_error(self) -> None:
        # 本来就没设置，再撤销应视为成功，避免用户看到莫名其妙的「保存失败」
        self.assertTrue(self.save('10086', '跟随全局'))
        self.assertEqual(self.raw('10086'), '')

    def test_empty_group_id_is_rejected(self) -> None:
        self.assertFalse(self.save('', '终末地'))
        self.assertEqual(self.raw(''), '')

    def test_corrupt_file_is_treated_as_unset(self) -> None:
        self.store.path.write_text('{ not json', encoding='utf-8')
        self.assertEqual(self.load(), {})
        self.assertEqual(self.raw('10086'), '')

    def test_invalid_entry_in_file_is_ignored(self) -> None:
        self.store.path.write_text(
            json.dumps({'10086': '原神', '20000': '终末地', '30000': ''}, ensure_ascii=False),
            encoding='utf-8',
        )
        # 坏条目按未设置处理，好条目照常生效：手改错一个字不该让整群失效
        self.assertEqual(self.raw('10086'), '')
        self.assertEqual(self.raw('20000'), '终末地')
        self.assertEqual(self.raw('30000'), '')


class _FakeEvent:
    def __init__(self, user_pm: object = 6) -> None:
        self.user_pm = user_pm


class GroupGamePermissionTests(unittest.TestCase):
    """core 的 pm 是「小于等于即通过」，判定必须按上界写。"""

    def setUp(self) -> None:
        self.namespace: dict = {'Event': object, '_is_master': lambda ev: False}
        self.namespace['_is_group_manager'] = _extract_function(
            SHARED_PATH, '_is_group_manager', self.namespace
        )
        self.can_edit = _extract_function(DAILY_PATH, '_can_edit_group_game', self.namespace)

    def test_group_owner_and_admin_can_edit(self) -> None:
        self.assertTrue(self.can_edit(_FakeEvent(2)))  # 群主
        self.assertTrue(self.can_edit(_FakeEvent(3)))  # 群管理员

    def test_master_and_superuser_can_edit(self) -> None:
        self.assertTrue(self.can_edit(_FakeEvent(0)))
        self.assertTrue(self.can_edit(_FakeEvent(1)))

    def test_plugin_whitelist_can_edit_on_roleless_platform(self) -> None:
        # QQ 官方机器人把群管也报成 pm=6：白名单放行必须与「拉黑群」同口径
        namespace: dict = {'Event': object, '_is_master': lambda ev: True}
        namespace['_is_group_manager'] = _extract_function(
            SHARED_PATH, '_is_group_manager', namespace
        )
        can_edit = _extract_function(DAILY_PATH, '_can_edit_group_game', namespace)
        self.assertTrue(can_edit(_FakeEvent(6)))

    def test_normal_member_cannot_edit(self) -> None:
        self.assertFalse(self.can_edit(_FakeEvent(6)))

    def test_unknown_pm_is_denied(self) -> None:
        # 权限字段缺失或类型异常时按普通成员处理：宁可让管理员再发一次，也不能人人可改
        for pm in (None, '', 'x', object()):
            self.assertFalse(self.can_edit(_FakeEvent(pm)), repr(pm))
        self.assertFalse(self.can_edit(object()))


class GroupGameWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = _read(DAILY_PATH)

    def test_default_wife_uses_group_scope(self) -> None:
        block = self.source.split('async def _send_default_daily_wife', 1)[1].split(
            'async def _send_wife_list', 1
        )[0]
        # 必须把群号传下去：传 None 会让群设置形同虚设（永远读全局）
        self.assertIn('_default_wife_mode(ev.group_id)', block)

    def test_group_commands_are_registered(self) -> None:
        self.assertIn('@group_game_sv.on_prefix(', self.source)
        self.assertIn('@group_game_view_sv.on_fullmatch(', self.source)
        self.assertIn('async def group_wife_game_set', self.source)
        self.assertIn('async def group_wife_game_view', self.source)
        # 裸命令兜底：core 的 prefix 要求消息严格长于命令词，没有这条「设置本群老婆」会没反应
        self.assertIn('group_game_sv.on_fullmatch(', self.source)

    def test_setter_checks_permission_and_group(self) -> None:
        block = self.source.split('async def group_wife_game_set', 1)[1].split(
            '# 裸命令兜底', 1
        )[0]
        self.assertIn('_can_edit_group_game(ev)', block)
        # 私聊先报「只能在群里用」：私聊里 user_pm 也是普通成员，先说权限会误导
        self.assertIn('只能在群里用', block)
        self.assertIn('save_group_game(group_id, label or raw)', block)

    def test_setter_distinguishes_typo_from_reset(self) -> None:
        block = self.source.split('async def group_wife_game_set', 1)[1].split(
            '# 裸命令兜底', 1
        )[0]
        self.assertIn('raw not in GROUP_GAME_RESET_WORDS', block)

    def test_game_word_in_command_is_stripped(self) -> None:
        strip = _extract_function(DAILY_PATH, '_group_game_argument', {'Event': object})
        self.assertEqual(strip(_FakeEventText('游戏 终末地')), '终末地')
        self.assertEqual(strip(_FakeEventText('终末地')), '终末地')
        self.assertEqual(strip(_FakeEventText('')), '')

    def test_services_are_declared_without_pm(self) -> None:
        shared = _read(SHARED_PATH)
        self.assertIn("group_game_sv = SV('今日老婆-本群默认游戏', priority=2)", shared)
        self.assertIn("group_game_view_sv = SV('今日老婆-本群默认游戏查询', priority=2)", shared)


class _FakeEventText:
    def __init__(self, text: str) -> None:
        self.text = text


if __name__ == '__main__':
    unittest.main()
