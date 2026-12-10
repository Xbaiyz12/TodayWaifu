"""包级导入完整性：`from .mod import name` 里的 name 必须真的由该模块提供。

b58c77d 把 `ContextKey` 的导入来源写成了 `payloads`（它实际定义在 `daily_repository`），
于是 `import TodayWaifu` 直接 ImportError——全部命令一次性失效。这类错误比任何逻辑 bug
都致命，而本项目其它测试都是「AST 抽出函数 + 注入桩」，模块级 import 根本不执行，
因此没人发现。

测试环境没有 gsuid_core（插件本体依赖它），无法真实 import，故退一步做静态核对：
把插件目录下所有模块建成「点分模块名 → 顶层绑定」的表，再逐条校验相对导入。
能抓的是「名字来源写错 / 删掉函数后忘改」，抓不到「导入期执行出错」——后者仍需真实启动。

注意包结构：外层 `TodayWaifu/`（含 daily_wife_config、todaywaifu_help）是插件根，
内层 `TodayWaifu/TodayWaifu/` 是业务包，因此 `..daily_wife_config` 这类两级相对导入
需要一路回到插件根解析。
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
# 非插件代码：测试与生成工具不参与运行期导入，也不该被本用例要求被引用
_EXCLUDED_DIRS = {'__pycache__', 'tests', 'tools', 'texture2d', '.vscode', '.git'}


def _source_files() -> list[Path]:
    files: list[Path] = []
    for path in PLUGIN_ROOT.rglob('*.py'):
        relative = path.relative_to(PLUGIN_ROOT)
        if any(part in _EXCLUDED_DIRS for part in relative.parts[:-1]):
            continue
        files.append(path)
    return files


def _module_key(path: Path) -> tuple[str, bool]:
    """路径 → (点分模块名, 是否包)；`__init__.py` 的模块名就是它所在目录。"""
    relative = path.relative_to(PLUGIN_ROOT).with_suffix('')
    parts = list(relative.parts)
    is_package = parts[-1] == '__init__'
    if is_package:
        parts = parts[:-1]
    return '.'.join(parts), is_package


def _target_names(node: ast.expr) -> set[str]:
    """赋值目标里出现的名字：支持 `a = ...`、`a = b = ...` 与解包。"""
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for element in node.elts:
            names |= _target_names(element)
        return names
    return set()


def _bindings(tree: ast.Module) -> set[str]:
    """模块顶层可见的名字。

    不仅包含 def/class/赋值，也包含 `from x import y` 带来的绑定——`shared.py` 正是靠
    这种再导出把子模块的名字汇到一处，漏掉后者会把大量合法导入判成错误。
    条件分支（if/try）里的定义也要收：项目里有 `try: import X except ImportError`
    这类兼容写法，真运行时该名字是存在的。
    """
    names: set[str] = set()

    def visit(statements: list[ast.stmt]) -> None:
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    names.update(_target_names(target))
            elif isinstance(node, ast.AnnAssign):
                names.update(_target_names(node.target))
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != '*':
                        names.add(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.asname or alias.name.split('.')[0])
            elif isinstance(node, ast.If):
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Try):
                visit(node.body)
                visit(node.orelse)
                visit(node.finalbody)
                for handler in node.handlers:
                    visit(handler.body)
            elif isinstance(node, ast.With):
                visit(node.body)

    visit(tree.body)
    return names


def _declared_all(tree: ast.Module) -> list[str] | None:
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(target, ast.Name) and target.id == '__all__' for target in node.targets):
            return [str(item) for item in ast.literal_eval(node.value)]
    return None


class PackageImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.keys: dict[str, bool] = {}
        self.trees: dict[str, ast.Module] = {}
        for path in _source_files():
            key, is_package = _module_key(path)
            # 同一模块名出现两次（目录与同名 .py 并存）说明布局本身有问题
            self.assertNotIn(key, self.keys, f'模块名重复：{key}')
            self.keys[key] = is_package
            self.trees[key] = ast.parse(path.read_text(encoding='utf-8-sig'))
        self.bindings = {key: _bindings(tree) for key, tree in self.trees.items()}

    def _resolve(self, owner: str, level: int, module: str | None) -> str | None:
        """按相对导入语义解析：level 1 是当前包，每加一级再上一层。"""
        package = owner if self.keys.get(owner) else owner.rpartition('.')[0]
        parts = package.split('.') if package else []
        up = level - 1
        if up > len(parts):
            return None
        parts = parts[: len(parts) - up]
        if module:
            parts = parts + module.split('.')
        return '.'.join(parts) if parts else None

    def test_every_relative_import_name_is_defined_by_its_module(self) -> None:
        offenders: list[str] = []
        for owner, tree in self.trees.items():
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom) or not node.level:
                    continue
                target = self._resolve(owner, node.level, node.module)
                if target is None or target not in self.keys:
                    offenders.append(f'{owner}: from {"." * node.level}{node.module or ""} import ...（无此模块）')
                    continue
                if node.module is None:
                    # `from . import state`：被导入的是子模块，名字不是本模块的绑定
                    for alias in node.names:
                        if f'{target}.{alias.name}' not in self.keys:
                            offenders.append(f'{owner}: from {"." * node.level} import {alias.name}（无此模块）')
                    continue
                for alias in node.names:
                    if alias.name == '*':
                        continue
                    if alias.name not in self.bindings[target]:
                        offenders.append(f'{owner}: from {"." * node.level}{node.module or ""} import {alias.name}')
        self.assertEqual(offenders, [], '这些名字并不由被导入的模块提供（整包 import 会 ImportError）')

    def test_all_lists_only_name_real_bindings(self) -> None:
        # `shared.py` 靠 __all__ 声明对外接口：删掉某个函数后忘了同步，导入方会在
        # 运行时拿到 AttributeError，而静态检查这里就能发现
        offenders: list[str] = []
        for owner, tree in self.trees.items():
            declared = _declared_all(tree)
            if declared is None:
                continue
            offenders.extend(f'{owner}.__all__: {item}' for item in declared if item not in self.bindings[owner])
        self.assertEqual(offenders, [], '__all__ 里列了模块自己都不存在的名字')

    def test_nested_layout_is_still_as_expected(self) -> None:
        # 静态核对的前提是「插件根 + 内层同名包」这一布局。若哪天改成单层包，
        # 相对导入的层级会整体变化，必须先让本用例失败提醒人工复核
        self.assertTrue((PLUGIN_ROOT / '__nest__.py').exists(), '嵌套加载标记丢失')
        self.assertTrue((PLUGIN_ROOT / 'TodayWaifu' / '__init__.py').exists(), '内层包入口丢失')
