"""角色 ID 排序与积分写入结果的回归测试。

两个问题都不抛异常，只表现为「整块功能失灵」：

1. 角色对照表（`role_id_map.json` / `custom_role_map*.json`）可被用户或外部插件手改，
   一旦混入非数字 ID，`sorted(key=lambda x: int(x) if x.isdigit() else x)` 会在比较
   int 与 str 时抛 TypeError，让候选收集整体失败——所有抽取指令都会没有反应；
2. `_add_points` 原先只吞异常不回报结果，领取每日奖励的流程因此把「发币失败」当成
   成功：奖励标记留下、积分没到账，用户当天再也领不到。

故这里分别锁定「混合键可排序」与「加积分有布尔返回」两条契约。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROLES_PATH = ROOT / 'TodayWaifu' / 'roles.py'
CUSTOM_ROLE_PATH = ROOT / 'TodayWaifu' / 'custom_role.py'
POINTS_PATH = ROOT / 'TodayWaifu' / 'points.py'


def _extract_function(path: Path, name: str, namespace: dict[str, object]) -> object:
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    node = next(
        item
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)
    return namespace[name]


def _normalize(name: object) -> str:
    return str(name or '').replace('\u00b7', '').strip().casefold()


class RoleIdSortTests(unittest.TestCase):
    def _roles_key(self) -> object:
        return _extract_function(ROLES_PATH, '_role_id_sort_key', {})

    def test_numeric_ids_sort_by_value(self) -> None:
        key = self._roles_key()
        self.assertEqual(sorted(['10', '9', '100'], key=key), ['9', '10', '100'])

    def test_mixed_keys_do_not_raise(self) -> None:
        # 手改对照表混入非数字 ID 时不能抛 TypeError，否则整次抽取失败
        key = self._roles_key()
        self.assertEqual(sorted(['10', 'abc', '9'], key=key), ['9', '10', 'abc'])

    def test_custom_role_lookup_tolerates_mixed_ids(self) -> None:
        namespace: dict[str, object] = {'_normalize_role_name': _normalize}
        lookup = _extract_function(CUSTOM_ROLE_PATH, '_role_ids_by_name', namespace)
        role_map = {'2': '散华', 'zz': '散华', '1': '散华'}
        self.assertEqual(lookup(role_map, '散华'), ('1', '2', 'zz'))


# 模块级常量：注入命名空间与测试抛出的必须是同一个类对象，否则 except 匹配不上
_SQLALCHEMY_ERROR = type('SQLAlchemyError', (Exception,), {})
_DB_WRITE_TIMEOUT = type('DatabaseWriteTimeout', (Exception,), {})
_WRITE_GATE_TIMEOUT = type('WriteGateTimeout', (Exception,), {})


class AddPointsResultTests(unittest.TestCase):
    def _load(self, model) -> object:
        return _extract_function(
            POINTS_PATH,
            '_add_points',
            {
                'DailyWifePoints': model,
                'logger': type('L', (), {'warning': staticmethod(lambda _m: None)})(),
                'LOG_PREFIX': '[test]',
                # 生产实现把「数据库异常」收成一个元组（_POINTS_ERRORS），这里注入等价集合：
                # SQLAlchemyError 直接继承 Exception，窄元组接不住，必须显式列入。
                '_POINTS_ERRORS': (
                    _SQLALCHEMY_ERROR,
                    _DB_WRITE_TIMEOUT,
                    _WRITE_GATE_TIMEOUT,
                    OSError,
                    ValueError,
                ),
            },
        )

    def test_returns_true_when_write_succeeds(self) -> None:
        class _Model:
            @staticmethod
            async def add_points(*_args: object) -> int:
                return 100

        self.assertTrue(self._run(self._load(_Model), 100))

    def test_returns_false_instead_of_swallowing_failure(self) -> None:
        # 每日奖励的回滚依赖这个返回值：异常被吞掉却返回 True 会让标记留下、积分丢失
        class _Model:
            @staticmethod
            async def add_points(*_args: object) -> int:
                raise RuntimeError('db down')

        self.assertFalse(self._run(self._load(_Model), 20))

    def test_returns_false_on_database_error(self) -> None:
        # SQLAlchemyError 直接继承 Exception，窄三元组接不住，必须显式列入
        class _Model:
            @staticmethod
            async def add_points(*_args: object) -> int:
                raise _SQLALCHEMY_ERROR('db down')

        self.assertFalse(self._run(self._load(_Model), 20))

    def test_returns_false_on_write_timeout(self) -> None:
        class _Model:
            @staticmethod
            async def add_points(*_args: object) -> int:
                raise _DB_WRITE_TIMEOUT('gate timeout')

        self.assertFalse(self._run(self._load(_Model), 20))

    @staticmethod
    def _run(func, amount: int) -> bool:
        import asyncio

        return asyncio.run(func('10001', 'bot', amount))


class PointsReadWriteErrorTests(unittest.TestCase):
    """余额查询与扣费的异常必须在此归一，不能冒到 SV 层变成「命令无响应」。

    这两个函数原先不捕任何异常，而调用点统一只写 `except RuntimeError`；数据库写超时
    却是直接继承 Exception 的，于是「查不了/扣不了」表现成机器人不说话，扣费还可能
    已经在后台提交成功。
    """

    def _load(self, name: str, model: object) -> object:
        return _extract_function(
            POINTS_PATH,
            name,
            {
                'DailyWifePoints': model,
                'logger': type('L', (), {'warning': staticmethod(lambda _m: None)})(),
                'LOG_PREFIX': '[test]',
                '_POINTS_ERRORS': (
                    _SQLALCHEMY_ERROR,
                    _DB_WRITE_TIMEOUT,
                    _WRITE_GATE_TIMEOUT,
                    OSError,
                    ValueError,
                ),
            },
        )

    def test_get_balance_converts_database_error_to_runtime_error(self) -> None:
        import asyncio

        class _Model:
            @staticmethod
            async def get_points(*_args: object) -> int:
                raise _DB_WRITE_TIMEOUT('gate timeout')

        fn = self._load('_get_balance', _Model)
        # 调用点写的是 except RuntimeError，转成别的类型等于没修
        with self.assertRaises(RuntimeError):
            asyncio.run(fn('10001', 'bot'))

    def test_spend_points_returns_false_on_write_timeout(self) -> None:
        import asyncio

        class _Model:
            @staticmethod
            async def spend_points(*_args: object) -> bool:
                raise _WRITE_GATE_TIMEOUT('gate timeout')

        fn = self._load('_spend_points', _Model)
        self.assertFalse(asyncio.run(fn('10001', 'bot', 10)))

    def test_spend_points_passes_through_success(self) -> None:
        import asyncio

        class _Model:
            @staticmethod
            async def spend_points(*_args: object) -> bool:
                return True

        fn = self._load('_spend_points', _Model)
        self.assertTrue(asyncio.run(fn('10001', 'bot', 10)))


if __name__ == '__main__':
    unittest.main()
