# 分配老婆支持按游戏：指令词、目标反查与池子选择。
#
# 背景：分配原本只会读鸣潮池（`_load_candidates('wife')` 写死），用户上传的终末地/白银之城
# 角色根本分配不到。现在按命令词里的游戏名选池子，且兼容两种写法：
# `分配终末地老婆 @对方 莱万汀`（命令词带游戏）与 `分配老婆 终末地 莱万汀`（游戏名在参数里）。
#
# 这里的风险都在「静默选错池」：串到鸣潮池只会回「未找到该角色」，用户以为角色没上传成功。
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAILY_PATH = ROOT / 'TodayWaifu' / 'daily.py'
TARGETS_PATH = ROOT / 'TodayWaifu' / 'custom_targets.py'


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
        raise AssertionError(f'{path.name} 中找不到 {name}')
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


def _targets():
    import sys
    import importlib.util

    spec = importlib.util.spec_from_file_location('todaywaifu_targets_for_assign', TARGETS_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class AssignWordsTests(unittest.TestCase):
    def setUp(self) -> None:
        targets = _targets()
        namespace: dict = {
            'CUSTOM_ROLE_TARGETS': targets.CUSTOM_ROLE_TARGETS,
            'custom_role_target': targets.custom_role_target,
            # 战双老婆不在目标表里，靠这张补登记表参与「分配战双老婆」的解析
            '_EXTRA_ASSIGN_HEADS': (('战双', 'pgr'),),
        }
        self.assign_words = _extract_function(DAILY_PATH, '_assign_words', namespace)
        self.namespace = namespace

    def test_wuwa_keeps_legacy_words(self) -> None:
        # 老用户敲了半年的「分配老婆」不能因为新增多游戏支持而失效
        self.assertIn('分配老婆', self.assign_words('wife'))
        self.assertIn('分配今日老婆', self.assign_words('wife'))
        self.assertIn('分配鸣潮老婆', self.assign_words('wife'))

    def test_other_targets_are_named_by_display_title(self) -> None:
        # 每条新指令都必须自带游戏名，否则多条命令会争抢同一段前缀
        self.assertEqual(self.assign_words('endfield')[0], '分配终末地老婆')
        self.assertEqual(self.assign_words('nte')[0], '分配异环老婆')
        self.assertEqual(self.assign_words('silver')[0], '分配白银之城老婆')
        for key in ('nte', 'endfield', 'silver'):
            for word in self.assign_words(key):
                self.assertTrue(word.startswith('分配'), word)
                self.assertNotEqual(word, '分配老婆', key)

    def test_pgr_wife_assign_words_exist(self) -> None:
        # 战双老婆不在目标表里：词表必须单独补，否则「分配战双老婆」没有触发器
        self.assertEqual(self.assign_words('pgr')[0], '分配战双老婆')
        self.assertIn('分配今日战双老婆', self.assign_words('pgr'))


class AssignTargetRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        targets = _targets()
        namespace: dict = {
            'CUSTOM_ROLE_TARGETS': targets.CUSTOM_ROLE_TARGETS,
            'custom_role_target': targets.custom_role_target,
            # 战双老婆不在目标表里，靠这张补登记表参与「分配战双老婆」的解析
            '_EXTRA_ASSIGN_HEADS': (('战双', 'pgr'),),
        }
        self.split = _extract_function(DAILY_PATH, '_split_assign_game', namespace)
        self.routing = _extract_function(DAILY_PATH, '_assign_target_from_command', namespace)

    def test_command_word_selects_game(self) -> None:
        # core 会把实际命中的命令词放在 ev.command，按它反查目标最可靠
        self.assertEqual(self.routing('分配终末地老婆'), 'endfield')
        self.assertEqual(self.routing('分配异环老婆'), 'nte')
        self.assertEqual(self.routing('分配白银之城老婆'), 'silver')
        self.assertEqual(self.routing('分配鸣潮老婆'), 'wife')

    def test_husband_command_word_selects_husband_pool(self) -> None:
        # 只比游戏名时「分配异环老公」会被异环老婆截走；必须按「游戏名+称呼」整体匹配
        self.assertEqual(self.routing('分配异环老公', 'husband'), 'nte_husband')
        self.assertEqual(self.routing('分配今日终末地老公', 'husband'), 'endfield_husband')
        self.assertEqual(self.routing('分配鸣潮老公', 'husband'), 'husband')
        self.assertEqual(self.routing('分配白银之城老公', 'husband'), 'silver_husband')

    def test_bare_command_falls_back_to_given_default(self) -> None:
        self.assertEqual(self.routing('分配老婆'), 'wife')
        self.assertEqual(self.routing('分配今日老婆'), 'wife')
        self.assertEqual(self.routing(''), 'wife')
        self.assertEqual(self.routing('分配老公', 'husband'), 'husband')
        self.assertEqual(self.routing('', 'husband'), 'husband')

    def test_game_name_in_argument_is_honoured(self) -> None:
        # 「分配老婆 终末地 莱万汀」：游戏名落在参数里，若当角色名去查永远查不到
        self.assertEqual(self.split('终末地 莱万汀', 'wife'), ('endfield', '莱万汀'))
        self.assertEqual(self.split('白银之城的 薇薇安', 'wife'), ('silver', '薇薇安'))
        self.assertEqual(self.split('异环 阮·梅', 'nte'), ('nte', '阮·梅'))

    def test_plain_role_name_is_untouched(self) -> None:
        self.assertEqual(self.split('莱万汀', 'wife'), ('wife', '莱万汀'))
        # 参数恰好等于游戏名时不能把角色名清空：保持原样，让后面的「未找到」提示照常出现
        self.assertEqual(self.split('终末地', 'endfield'), ('endfield', '终末地'))

    def test_husband_game_names_resolve_inside_husband_targets(self) -> None:
        # 「分配老公 异环 忌炎」必须落到异环老公池；若按游戏名裸匹配会命中异环老婆，
        # 去老婆池里找男角色，最后只会回「未找到」。
        self.assertEqual(self.split('异环 忌炎', 'husband'), ('nte_husband', '忌炎'))
        self.assertEqual(self.split('终末地的 某人', 'husband'), ('endfield_husband', '某人'))
        # 老婆目标里带「老公」的游戏名不应被当成老公池
        self.assertEqual(self.split('异环 今汐', 'nte'), ('nte', '今汐'))

    def test_pgr_wife_routes_from_command_and_from_argument(self) -> None:
        # 战双老婆没有目标登记项：命中词与参数里的游戏名都要能落到 pgr，
        # 否则「分配战双老婆」完全无响应（而同结构的「分配战双老公」是好的）。
        self.assertEqual(self.routing('分配战双老婆'), 'pgr')
        self.assertEqual(self.routing('分配今日战双老婆'), 'pgr')
        self.assertEqual(self.split('战双 露西亚', 'wife'), ('pgr', '露西亚'))
        self.assertEqual(self.split('战双老婆 露西亚', 'wife'), ('pgr', '露西亚'))
        # 参数只写游戏名时不剥空，保持原样交给「未找到」提示
        self.assertEqual(self.split('战双', 'wife'), ('wife', '战双'))


class AssignSourceTests(unittest.TestCase):
    """源码级契约：分配必须按目标取池子，且只有鸣潮清理补偿桶。"""

    def setUp(self) -> None:
        self.source = _read(DAILY_PATH)
        self.targets = _targets()

    def test_all_assign_words_registered_on_one_handler(self) -> None:
        # 全部挂在同一处理器上才能被兼容清单脚本静态识别；
        # 若改成逐游戏闭包注册，清单会以为「分配老婆」这些指令消失了
        namespace: dict = {
            'CUSTOM_ROLE_TARGETS': self.targets.CUSTOM_ROLE_TARGETS,
            'custom_role_target': self.targets.custom_role_target,
        }
        namespace['_assign_words'] = _extract_function(DAILY_PATH, '_assign_words', dict(namespace))
        namespace['_assign_words_for'] = _extract_function(DAILY_PATH, '_assign_words_for', dict(namespace))
        words = _extract_assignment(DAILY_PATH, '_ASSIGN_WORDS', namespace)
        husband_words = _extract_assignment(DAILY_PATH, '_HUSBAND_ASSIGN_WORDS', namespace)
        for target in self.targets.CUSTOM_ROLE_TARGETS.values():
            if target.head_suffix != '老婆':
                continue
            self.assertIn(f'分配{target.title}' if target.key != 'wife' else '分配老婆', words)
        self.assertIn('分配老婆', words)
        self.assertNotIn('分配老公', words)  # 老公有独立的 SV（assign_husband_sv）
        # 老公按游戏分池后，每个游戏都要有独立命令，且不能混进老婆的指令集合
        for target in self.targets.CUSTOM_ROLE_TARGETS.values():
            if target.head_suffix != '老公':
                continue
            self.assertIn(f'分配{target.title}', husband_words)
            self.assertNotIn(f'分配{target.title}', words)

    def test_candidates_are_loaded_by_target(self) -> None:
        block = self.source[self.source.index('async def _send_assign_wife(') :]
        block = block[: block.index('async def _send_assign_husband(')]
        # 写死 'wife' 就会「分配终末地老婆」却去鸣潮池里找，最后报未找到
        self.assertIn('_load_candidates(target)', block)
        self.assertNotIn("_load_candidates('wife')", block)
        self.assertIn('_filter_by_mode(candidates, target)', block)

    def test_record_is_saved_into_target_bucket(self) -> None:
        block = self.source[self.source.index('async def _send_assign_wife(') :]
        block = block[: block.index('async def _send_assign_husband(')]
        self.assertIn('_daily_bucket_name(target)', block)
        # safe_wives 只有鸣潮老婆有「被抢补偿」机制，写进其它池子也无从读取
        self.assertIn("if target == 'wife'", block)


if __name__ == '__main__':
    unittest.main()
