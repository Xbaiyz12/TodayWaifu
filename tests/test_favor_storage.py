"""好感度的累积与下限行为。

重点：抽卡加的好感会被后续的抢/离婚/送人扣掉。若 add_favor 只做 max(0, x) 而不真的
累加，用户会看到「好感一直不降」，正是这条测试要防的回归。
"""

import asyncio
import tempfile
import unittest
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'TodayWaifu'

try:
    from sqlmodel import SQLModel
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from gsuid_core.utils.database import base_models

    _DEPS_OK = True
except ImportError:  # pragma: no cover
    _DEPS_OK = False


def _load_economy():
    spec = importlib.util.spec_from_file_location('todaywaifu_economy_models', PKG / 'economy_models.py')
    if spec is None or spec.loader is None:
        raise RuntimeError('cannot load economy_models')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(_DEPS_OK, '缺少 gsuid_core/sqlmodel 环境，跳过数据库测试')
class FavorAccumulationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.economy = _load_economy()
        cls._tmp = tempfile.TemporaryDirectory()
        db_file = Path(cls._tmp.name) / 'favor.db'
        engine = create_async_engine(f'sqlite+aiosqlite:///{db_file}')
        cls._engine = engine

        async def _init() -> None:
            async with engine.begin() as conn:
                await conn.run_sync(SQLModel.metadata.create_all)

        asyncio.run(_init())
        cls._old_maker = base_models.async_maker
        base_models.async_maker = async_sessionmaker(engine)

    @classmethod
    def tearDownClass(cls) -> None:
        base_models.async_maker = cls._old_maker
        asyncio.run(cls._engine.dispose())
        cls._tmp.cleanup()

    def test_daily_gain_then_penalties_accumulate(self) -> None:
        favor = self.economy.DailyWifeFavor
        uid, bot, role = 'u-favor-1', 'onebot', '今汐'

        async def run() -> None:
            # 没有行 = 默认值 80，不是 0
            self.assertEqual(await favor.get_favor(uid, bot, role), 80)
            self.assertEqual(await favor.add_favor(uid, bot, role, 10), 90)
            # 抢失败扣 10：必须真的降回去，而不是被 max(0, ...) 吃掉
            self.assertEqual(await favor.add_favor(uid, bot, role, -10), 80)
            # 再攒一点后扣成功抢走的 20：结果按实际值减少
            await favor.add_favor(uid, bot, role, 10)
            self.assertEqual(await favor.add_favor(uid, bot, role, -20), 70)

        asyncio.run(run())

    def test_favor_is_per_role(self) -> None:
        favor = self.economy.DailyWifeFavor
        uid, bot = 'u-favor-2', 'onebot'

        async def run() -> None:
            await favor.add_favor(uid, bot, '今汐', 30)
            await favor.add_favor(uid, bot, '长离', -20)
            # 角色之间互不影响：改一个不动另一个
            self.assertEqual(await favor.get_favor(uid, bot, '今汐'), 110)
            self.assertEqual(await favor.get_favor(uid, bot, '长离'), 60)
            # 扣到负数时夹在 0：下限生效，且未串到其它角色
            await favor.add_favor(uid, bot, '长离', -500)
            self.assertEqual(await favor.get_favor(uid, bot, '长离'), 0)
            self.assertEqual(await favor.get_favor(uid, bot, '今汐'), 110)

        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
