"""分配老公：命令入口、SV 默认权限与记录桶必须与分配老婆对称。"""

from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED_PATH = ROOT / 'TodayWaifu' / 'shared.py'
DAILY_PATH = ROOT / 'TodayWaifu' / 'daily.py'
HELP_PATH = ROOT / 'help.json'


class _FakeSV:
    """复刻 GsCore `SV` 默认 `pm=6` 的构造语义，防止桩对象掩盖默认权限。"""

    def __init__(self, name: str = '', pm: int = 6, priority: int = 5, **kwargs: object) -> None:
        self.name = name
        self.pm = pm
        self.priority = priority


def _source(path: Path) -> str:
    return path.read_text(encoding='utf-8-sig')


def _function_source(path: Path, name: str) -> str:
    tree = ast.parse(_source(path))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.unparse(node)
    raise AssertionError(f'{path.name} 里没有 {name}')


def _load_assign_husband_sv() -> _FakeSV:
    tree = ast.parse(_source(SHARED_PATH))
    sv_assign = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == 'assign_husband_sv' for t in node.targets)
    )
    module = ast.Module(body=[sv_assign], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace: dict[str, object] = {'SV': _FakeSV}
    exec(compile(module, str(SHARED_PATH), 'exec'), namespace)  # noqa: S102
    sv = namespace['assign_husband_sv']
    assert isinstance(sv, _FakeSV)
    return sv


class AssignHusbandTests(unittest.TestCase):
    def test_husband_assign_service_defaults_to_pm1(self) -> None:
        sv = _load_assign_husband_sv()
        self.assertEqual(sv.name, '今日老婆-分配老公')
        self.assertEqual(sv.pm, 1)
        self.assertEqual(sv.priority, 2)

    def test_handler_delegates_to_target_scoped_assignment(self) -> None:
        # 老公按游戏分池后，取候选/落桶统一交给 _send_assign_wife(target)：
        # 再写一份「只读鸣潮池」的实现会让 分配异环老公 永远找不到角色。
        source = _function_source(DAILY_PATH, '_send_assign_husband')
        self.assertIn('_husband_available', source)
        self.assertIn('_send_assign_wife(bot, ev, target)', source)

    def test_assignment_handler_uses_target_bucket_and_pool(self) -> None:
        source = _function_source(DAILY_PATH, '_send_assign_wife')
        self.assertIn('_load_candidates(target)', source)
        self.assertIn('_filter_by_mode(candidates, target)', source)
        self.assertIn('_daily_bucket_name(target)', source)

    def test_assignment_parser_strips_every_assign_word(self) -> None:
        # 逐个剥词会让「分配异环老公」里的「异环老公」残留成角色名的一部分；
        # 统一遍历 _ALL_ASSIGN_WORDS 才能把各游戏写法一起清掉。
        source = _function_source(DAILY_PATH, '_assignment_role_name')
        self.assertIn('_ALL_ASSIGN_WORDS', source)

    def test_assign_word_sets_cover_wife_and_husband_separately(self) -> None:
        source = _function_source(DAILY_PATH, '_assign_words_for')
        self.assertIn('target.head_suffix == suffix', source)
        text = _source(DAILY_PATH)
        self.assertIn("_ASSIGN_WORDS: tuple[str, ...] = _assign_words_for('老婆')", text)
        self.assertIn("_HUSBAND_ASSIGN_WORDS: tuple[str, ...] = _assign_words_for('老公')", text)

    def test_husband_assign_commands_have_prefix_and_usage_handlers(self) -> None:
        source = _source(DAILY_PATH)
        # 老公命令挂在独立的 SV 上，靠 husband_target_for_event 反查具体游戏
        self.assertRegex(source, r'@assign_husband_sv\.on_prefix\(\s*_HUSBAND_ASSIGN_WORDS')
        self.assertRegex(source, r'@assign_husband_sv\.on_fullmatch\(\s*_HUSBAND_ASSIGN_WORDS')
        # 两条入口都要走同一个解析函数：显式游戏名优先、裸词跟随本群默认游戏
        self.assertEqual(source.count('_send_assign_husband(bot, ev, husband_target_for_event(ev'), 2)

    def test_help_lists_assign_husband(self) -> None:
        data = json.loads(_source(HELP_PATH))
        names = [item['name'] for group in data.values() for item in group['data']]
        self.assertIn('分配老公', names)


if __name__ == '__main__':
    unittest.main()
