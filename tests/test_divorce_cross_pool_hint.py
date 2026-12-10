# 「同一天内改了本群默认游戏」时，离婚命令该给什么提示。
#
# 每日记录按 Asia/Shanghai 的日期分片存，跨天自然清空，所以「昨天抽的今天离不掉」
# 并不存在。真正残留的窗口只有同一天：早上群设置是鸣潮、抽了鸣潮老公，中午管理员
# 改成终末地，此时「老公离婚」按终末地查，会得到「你今天没有可以离婚的终末地老公」。
# 这里锁定的是：这种时候要提示该敲哪一句，而不是跨池自动离婚，也不能跨性别组提示。
import re
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'TodayWaifu'
DIVORCE_PATH = PKG / 'divorce.py'
CONSTANTS_PATH = PKG / 'constants.py'
KIND_PATH = PKG / 'kind_metadata.py'

_TITLES = {
    'wife': '老婆',
    'nte': '异环老婆',
    'pgr': '战双老婆',
    'endfield': '终末地老婆',
    'silver': '白银之城老婆',
    'husband': '鸣潮老公',
    'nte_husband': '异环老公',
    'pgr_husband': '战双老公',
    'endfield_husband': '终末地老公',
    'silver_husband': '白银之城老公',
}


def _real_buckets() -> dict[str, str]:
    """从 kind_metadata 抓真实桶名。

    此前测试里手写了一套 'ntes'/'pgrs'，与真值 'nte_wives' 不符：测试自洽，
    却永远发现不了桶名映射的漂移，等于把这个提示的接线测成了空中楼阁。
    """
    text = _read(KIND_PATH)
    return dict(re.findall(r"'(\w+)': DailyKindMetadata\(\s*\n\s*bucket='([^']+)'", text))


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


def _wife_state(raw: object) -> str:
    """与 daily_store._wife_state 同口径的替身：判定优先级离婚 → 被抢 → 送出 → 持有。"""
    if not isinstance(raw, dict):
        return 'owned'
    if raw.get('divorced'):
        return 'divorced'
    if raw.get('stolen_by'):
        return 'lost_stolen'
    if raw.get('gifted_to'):
        return 'lost_gifted'
    return 'owned'


def _namespace() -> dict:
    buckets = _real_buckets()
    namespace: dict = {
        '_daily_item_title': lambda kind: _TITLES[kind],
        '_daily_bucket_name': lambda kind: buckets[kind],
        '_wife_state': _wife_state,
    }
    _extract_assignment(CONSTANTS_PATH, 'DAILY_WIFE_KINDS', namespace)
    _extract_assignment(CONSTANTS_PATH, 'DAILY_MUTEX_WIFE_KINDS', namespace)
    _extract_assignment(KIND_PATH, 'HUSBAND_GAME_MODES', namespace)
    namespace['DAILY_HUSBAND_KINDS'] = tuple(namespace['HUSBAND_GAME_MODES'].values())
    _extract_function(DIVORCE_PATH, '_sibling_divorce_kinds', namespace)
    _extract_function(DIVORCE_PATH, '_divorce_hint', namespace)
    return namespace


def _record(name: str, **extra: object) -> dict:
    return {'name': name, **extra}


class SiblingGroupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ns = _namespace()

    def test_husband_kinds_only_group_with_husband_kinds(self) -> None:
        siblings = self.ns['_sibling_divorce_kinds']('husband')
        self.assertEqual(siblings, self.ns['DAILY_HUSBAND_KINDS'])
        # 老婆池不能混进来：跨组提示与用户当下意图无关
        self.assertNotIn('wife', siblings)
        self.assertNotIn('endfield', siblings)

    def test_wife_kinds_group_with_wife_kinds(self) -> None:
        siblings = self.ns['_sibling_divorce_kinds']('endfield')
        # 用互斥集：普通老婆也占「一天一个老婆」的名额，提示必须覆盖到它
        self.assertEqual(siblings, self.ns['DAILY_MUTEX_WIFE_KINDS'])
        self.assertIn('normal', siblings)
        self.assertNotIn('endfield_husband', siblings)

    def test_types_outside_both_groups_have_no_siblings(self) -> None:
        # 萝莉/正太不属于老婆组也不属于老公组，提示留空
        for kind in ('loli', 'shota'):
            self.assertEqual(self.ns['_sibling_divorce_kinds'](kind), ())


class DivorceHintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ns = _namespace()
        self.hint = self.ns['_divorce_hint']

    def _context(self, **buckets: dict) -> dict:
        # 未给出的桶保持缺省，验证实现不会因 KeyError 崩掉
        return {name: value for name, value in buckets.items()}

    def test_hint_points_at_the_pool_actually_held(self) -> None:
        context = self._context(husbands={'u1': _record('忌炎')})
        text = self.hint(context, 'u1', 'endfield_husband')
        self.assertIn('鸣潮老公', text)
        self.assertIn('「鸣潮老公离婚」', text)
        # 不能因此把本池说成有记录
        self.assertNotIn('终末地老公', text)

    def test_wife_side_gets_the_same_hint(self) -> None:
        context = self._context(wives={'u1': _record('今汐')})
        text = self.hint(context, 'u1', 'endfield')
        self.assertIn('「老婆离婚」', text)

    def test_no_hint_when_the_pool_itself_holds_a_record(self) -> None:
        context = self._context(endfield_husbands={'u1': _record('白藏')})
        self.assertEqual(self.hint(context, 'u1', 'endfield_husband'), '')

    def test_no_hint_across_gender_groups(self) -> None:
        # 只有老婆、敲的是「老公离婚」：组间独立，不该冒出老婆的提示
        context = self._context(wives={'u1': _record('今汐')})
        self.assertEqual(self.hint(context, 'u1', 'husband'), '')

    def test_divorced_and_stolen_records_do_not_hint(self) -> None:
        for extra in ({'divorced': True}, {'stolen_by': 'u2'}, {'gifted_to': 'u2'}):
            context = self._context(husbands={'u1': _record('忌炎', **extra)})
            self.assertEqual(self.hint(context, 'u1', 'endfield_husband'), '', extra)

    def test_blank_record_is_not_a_hint(self) -> None:
        context = self._context(husbands={'u1': _record('  ')})
        self.assertEqual(self.hint(context, 'u1', 'endfield_husband'), '')

    def test_other_members_records_are_ignored(self) -> None:
        context = self._context(husbands={'u2': _record('忌炎')})
        self.assertEqual(self.hint(context, 'u1', 'endfield_husband'), '')

    def test_legacy_multiple_records_are_all_listed(self) -> None:
        # 组内互斥保证正常只有一个；历史数据若有多个，全部列出避免只提示一半
        context = self._context(
            husbands={'u1': _record('忌炎')},
            nte_husbands={'u1': _record('白藏')},
        )
        text = self.hint(context, 'u1', 'endfield_husband')
        self.assertIn('「鸣潮老公离婚」', text)
        self.assertIn('「异环老公离婚」', text)


class WiringTests(unittest.TestCase):
    def test_empty_branch_uses_the_hint(self) -> None:
        source = _read(DIVORCE_PATH)
        block = source.split('async def _send_divorce', 1)[1]
        self.assertIn(
            "response = f'你今天没有可以离婚的{item_title}。' + _divorce_hint(context, user_key, kind)",
            block,
        )

    def test_hint_never_mutates_records(self) -> None:
        # 只提示、不改数据：_divorce_hint 体内不允许出现写盘调用
        source = _read(DIVORCE_PATH)
        body = source.split('def _divorce_hint', 1)[1].split('\nasync def ', 1)[0]
        for forbidden in ('_save_daily_records', "record['divorced']", 'penalize_divorce'):
            self.assertNotIn(forbidden, body)


if __name__ == '__main__':
    unittest.main()
