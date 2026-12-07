# 删除单张图片：参数拆分与定位。
#
# 现场问题：用户在群里发「删除终末地老婆图片 菜万汀b7b5dc3f, 8ad82148, eafdda29」——
# 一次贴了三个 ID、ID 与角色名直接粘连、且角色名写成「菜万汀」。旧实现只吃「末尾一个 ID +
# 前面整段当角色名」，于是角色名变成「菜万汀b7b5dc3f, 8ad82148,」，直接回「未找到」。
# 这里锁定两条契约：粘连/多 ID 能拆开；角色名写错时按 ID 反查而不是判死。
import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CUSTOM_ROLE_PATH = ROOT / 'TodayWaifu' / 'custom_role.py'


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
    node = next(
        item
        for item in tree.body
        if isinstance(item, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in item.targets)
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


class _Title:
    def __init__(self, title: str) -> None:
        self.title = title


def _parse_namespace() -> dict:
    namespace: dict = {'re': re}
    # 复用生产实现，避免测试自带一份「宽松版」清洗逻辑而与线上行为脱节
    namespace['_clean_upload_role_name'] = _extract_function(
        CUSTOM_ROLE_PATH, '_clean_upload_role_name', dict(namespace)
    )
    _extract_assignment(CUSTOM_ROLE_PATH, '_ID_TEXT_PATTERN', namespace)
    _extract_assignment(CUSTOM_ROLE_PATH, '_ID_SEPARATOR_PATTERN', namespace)
    return namespace


def _resolve_namespace(
    roles: list[tuple[str, str]],
    images: dict[str, dict[str, Path]],
    known_names: dict[str, tuple[str, ...]],
) -> dict:
    namespace: dict = {'re': re, 'Path': Path}
    namespace['_clean_upload_role_name'] = _extract_function(
        CUSTOM_ROLE_PATH, '_clean_upload_role_name', dict(namespace)
    )
    namespace['custom_role_target'] = lambda key='wife': _Title('终末地老婆')
    namespace['_custom_role_ids_for_name'] = lambda name, target: known_names.get(name, ())
    namespace['_custom_role_image_map'] = lambda role_id, target: images.get(str(role_id), {})
    namespace['_all_custom_roles'] = lambda target: list(roles)
    return namespace


class DeleteImageParseTests(unittest.TestCase):
    def setUp(self) -> None:
        namespace = _parse_namespace()
        self.parse = _extract_function(
            CUSTOM_ROLE_PATH, '_parse_delete_custom_image_text', namespace
        )

    def test_pasted_list_with_glued_ids_and_commas(self) -> None:
        # 现场原样的输入：三个 ID 粘连在角色名后、以逗号分隔
        role_name, ids = self.parse('菜万汀b7b5dc3f, 8ad82148, eafdda29')
        self.assertEqual(role_name, '菜万汀')
        self.assertEqual(ids, ['b7b5dc3f', '8ad82148', 'eafdda29'])

    def test_single_id_after_space(self) -> None:
        self.assertEqual(self.parse('莱万汀 b7b5dc3f'), ('莱万汀', ['b7b5dc3f']))

    def test_id_only_without_role_name(self) -> None:
        # 没写角色名时不报错、也不把 ID 当角色名：交给定位阶段按 ID 反查
        self.assertEqual(self.parse('b7b5dc3f'), ('', ['b7b5dc3f']))

    def test_no_id_returns_role_only(self) -> None:
        self.assertEqual(self.parse('莱万汀'), ('莱万汀', []))

    def test_empty_text(self) -> None:
        self.assertEqual(self.parse('   '), ('', []))

    def test_duplicate_ids_are_dropped(self) -> None:
        # 重复写同一个 ID 只处理一次，否则第二次必然报「未找到」误导用户
        self.assertEqual(self.parse('莱万汀 b7b5dc3f b7b5dc3f'), ('莱万汀', ['b7b5dc3f']))

    def test_upper_case_id_normalized(self) -> None:
        self.assertEqual(self.parse('莱万汀 B7B5DC3F'), ('莱万汀', ['b7b5dc3f']))

    def test_role_name_with_separator_keeps_inner_space(self) -> None:
        # 只剥离角色名与 ID 之间的分隔符，角色名内部的名空格必须保留
        self.assertEqual(self.parse('Ms. 星、b7b5dc3f'), ('Ms. 星', ['b7b5dc3f']))

    def test_trailing_wife_suffix_stripped(self) -> None:
        self.assertEqual(self.parse('莱万汀老婆 b7b5dc3f'), ('莱万汀', ['b7b5dc3f']))


class DeleteImageResolveTests(unittest.TestCase):
    def _resolver(self, roles, images, known_names) -> object:
        namespace = _resolve_namespace(roles, images, known_names)
        return _extract_function(
            CUSTOM_ROLE_PATH, '_resolve_custom_images_for_delete', namespace
        )

    def setUp(self) -> None:
        self.paths = {
            '910015': {
                'b7b5dc3f': Path('pile/910015/a.jpg'),
                '8ad82148': Path('pile/910015/b.png'),
            },
            '910005': {'eafdda29': Path('pile/910005/c.jpg')},
        }
        self.roles = [('910015', '莱万汀'), ('910005', '祀')]
        self.names = {'莱万汀': ('910015',), '祀': ('910005',)}

    def test_deletes_multiple_ids_of_one_role(self) -> None:
        resolve = self._resolver(self.roles, self.paths, self.names)
        role_id, name, found, error = resolve('莱万汀', ['b7b5dc3f', '8ad82148'], 'endfield')
        self.assertIsNone(error)
        self.assertEqual((role_id, name), ('910015', '莱万汀'))
        self.assertEqual(sorted(found), ['8ad82148', 'b7b5dc3f'])

    def test_missing_id_is_left_to_caller(self) -> None:
        # 字典里没有的 ID 不进结果，由调用方逐张汇报，不应整条命令失败
        resolve = self._resolver(self.roles, self.paths, self.names)
        _, _, found, error = resolve('莱万汀', ['b7b5dc3f', 'deadbeef'], 'endfield')
        self.assertIsNone(error)
        self.assertEqual(list(found), ['b7b5dc3f'])

    def test_typo_role_name_resolves_by_id(self) -> None:
        # 现场就是「菜万汀」：ID 能唯一落到莱万汀，就不该判失败
        resolve = self._resolver(self.roles, self.paths, self.names)
        role_id, name, found, error = resolve('菜万汀', ['b7b5dc3f'], 'endfield')
        self.assertIsNone(error)
        self.assertEqual((role_id, name), ('910015', '莱万汀'))

    def test_empty_role_name_resolves_by_id(self) -> None:
        resolve = self._resolver(self.roles, self.paths, self.names)
        role_id, name, found, error = resolve('', ['eafdda29'], 'endfield')
        self.assertIsNone(error)
        self.assertEqual((role_id, name), ('910005', '祀'))

    def test_ids_across_roles_are_refused(self) -> None:
        # 跨角色的 ID 不能猜着删：提示每个 ID 属于谁，让用户分开删
        resolve = self._resolver(self.roles, self.paths, self.names)
        _, _, found, error = resolve('菜万汀', ['b7b5dc3f', 'eafdda29'], 'endfield')
        self.assertIsNotNone(error)
        self.assertEqual(found, {})
        self.assertIn('莱万汀', error)
        self.assertIn('祀', error)

    def test_unknown_id_on_known_role_is_left_to_caller(self) -> None:
        # 角色名对、ID 不存在：不当作整体错误，交给调用方逐张汇报「未找到图片ID」
        resolve = self._resolver(self.roles, self.paths, self.names)
        _, name, found, error = resolve('莱万汀', ['deadbeef'], 'endfield')
        self.assertIsNone(error)
        self.assertEqual(name, '莱万汀')
        self.assertEqual(found, {})

    def test_unknown_ids_report_both_name_and_ids(self) -> None:
        # 角色名也对不上、ID 也不存在：一句话把两者都列出来，否则用户不知道该改哪个
        resolve = self._resolver(self.roles, self.paths, self.names)
        _, _, _, error = resolve('菜万汀', ['deadbeef'], 'endfield')
        self.assertIn('deadbeef', error)
        self.assertIn('菜万汀', error)

    def test_missing_id_argument_gives_usage(self) -> None:
        resolve = self._resolver(self.roles, self.paths, self.names)
        _, name, _, error = resolve('莱万汀', [], 'endfield')
        self.assertEqual(name, '莱万汀')
        self.assertIn('图片ID', error)

    def test_empty_arguments_give_usage(self) -> None:
        resolve = self._resolver(self.roles, self.paths, self.names)
        _, _, _, error = resolve('', [], 'endfield')
        self.assertIn('达妮娅', error)  # 示例文案，用户照着发即可

    def test_invalid_id_format_is_rejected(self) -> None:
        resolve = self._resolver(self.roles, self.paths, self.names)
        _, _, _, error = resolve('莱万汀', ['../../x'], 'endfield')
        self.assertIn('格式错误', error)


class AllRolesTests(unittest.TestCase):
    def test_dirs_missing_from_map_still_listed(self) -> None:
        # 对照表被手工清过时，目录里的角色仍要能按 ID 反查，否则其图片永远删不掉
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            pile = root / 'pile'
            (pile / '910015').mkdir(parents=True)
            (pile / '910099').mkdir(parents=True)
            map_path = root / 'map.json'
            map_path.write_text(
                json.dumps({'910015': '莱万汀'}, ensure_ascii=False), encoding='utf-8'
            )
            namespace: dict = {'Path': Path, 'json': json}
            namespace['_custom_upload_role_map_path'] = lambda target: map_path
            namespace['_custom_upload_role_pile_root'] = lambda target: pile
            namespace['_load_role_map'] = lambda path: json.loads(path.read_text(encoding='utf-8'))
            all_roles = _extract_function(CUSTOM_ROLE_PATH, '_all_custom_roles', namespace)
            self.assertEqual(sorted(all_roles('endfield')), [('910015', '莱万汀'), ('910099', '910099')])


if __name__ == '__main__':
    unittest.main()
