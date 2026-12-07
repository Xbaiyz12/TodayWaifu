# 老公自定义图堆必须真正接进「今日老公」。
#
# 需求是「像上传老婆图一样上传男角色，再抽今日老公」。光加一个 CustomRoleTarget 只解决了
# 命令与落盘；抽卡侧还要求两件事同时成立，否则用户传完图仍然抽不到：
# 1. `_scan_local_candidates` 必须把自定义对照表并入角色表（名字全靠它）；
# 2. 必须把 `custom_role_pile_husband` 作为上传图堆传下去（图片全靠它）。
# 这两处任一处漏掉都不报错，只表现为「今日老公永远只有官方立绘」。
import ast
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
ROLES_PATH = ROOT / 'TodayWaifu' / 'roles.py'
TARGETS_PATH = ROOT / 'TodayWaifu' / 'custom_targets.py'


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


def _targets():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location('todaywaifu_targets_husband_pool', TARGETS_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class HusbandScanWiringTests(unittest.TestCase):
    def test_custom_names_and_pile_reach_the_scanner(self) -> None:
        targets = _targets()
        captured: dict = {}
        candidate = Mock(name='candidate')

        def fake_collect(role_map, pile_root, default_pile_root, upload_pile_root=None):
            captured.update(
                role_map=dict(role_map),
                pile_root=pile_root,
                default_pile_root=default_pile_root,
                upload_pile_root=upload_pile_root,
            )
            return (candidate,)

        namespace: dict = {
            'Path': Path,
            'LOG_PREFIX': '[TodayWaifu]',
            'logger': Mock(),
            # 注解求值需要该名字，实际不参与逻辑
            'RoleCandidate': Mock,
            '_role_map_title': lambda mode: '老公',
            '_role_map_title': lambda mode: '老公',
            # 老公有内置对照表（role_id_map.json 的 husband 段），这里指向任意存在的文件
            '_resolve_role_map_path': lambda mode: MAP_PATH,
            '_resolve_role_pile_root': lambda: None,
            '_resolve_default_role_pile_root': lambda: DEFAULT_PILE,
            '_is_custom_role_target': lambda target: target in targets.CUSTOM_ROLE_TARGETS,
            '_custom_upload_role_pile_root': lambda target: HUSBAND_PILE,
            '_load_role_map': lambda path, mode=None: {'1104': '凌阳'},
            '_load_custom_upload_role_map': lambda target: {'910001': '测试男'} if target == 'husband' else {},
            '_collect_role_candidates': fake_collect,
        }
        scan = _extract_function(ROLES_PATH, '_scan_local_candidates', namespace)

        candidates, error = scan('husband')

        self.assertIsNone(error)
        self.assertEqual(candidates, (candidate,))
        # 自定义对照表必须并进角色表：少了它，910001 这个 ID 没有名字，抽到的图会被归成空名
        self.assertEqual(captured['role_map'].get('910001'), '测试男')
        self.assertEqual(captured['role_map'].get('1104'), '凌阳')
        # 上传图堆必须是老公自己的目录，不能是鸣潮老婆的 custom_role_pile
        self.assertEqual(captured['upload_pile_root'], HUSBAND_PILE)
        self.assertNotEqual(captured['upload_pile_root'].name, 'custom_role_pile')

    def test_target_table_declares_separate_husband_store(self) -> None:
        targets = _targets()
        husband = targets.custom_role_target('husband')
        wife = targets.custom_role_target('wife')
        # 同一份图堆会让同名角色（如「忌炎」）在两个池子里串图
        self.assertNotEqual(husband.pile_name, wife.pile_name)
        self.assertNotEqual(husband.map_name, wife.map_name)


with tempfile.TemporaryDirectory() as _tmp:
    _root = Path(_tmp)
    MAP_PATH = _root / 'role_id_map.json'
    MAP_PATH.write_text('{}', encoding='utf-8')
    DEFAULT_PILE = _root / 'role_pile'
    DEFAULT_PILE.mkdir(exist_ok=True)
    HUSBAND_PILE = _root / 'custom_role_pile_husband'
    HUSBAND_PILE.mkdir(exist_ok=True)


if __name__ == '__main__':
    unittest.main()
