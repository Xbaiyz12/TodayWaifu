"""TodayWaifu 的好感度与积分存储。

两者都以「用户 × 机器人」为键跨天累积，与每日记录表（按天分桶）的语义不同，
因此单独建表：好感度是长期关系值，积分是长期余额，都不应随日期重置。

好感度记录「谁对谁」的偏向：抢别人老婆时，被抢的角色会对抢的人降低好感度，
被抢的人本人不掉好感；离婚同理。好感度以 80 为基准（所有角色对所有人默认 80），
每日抽卡往上加、抢夺与离婚往下扣，最终折算成抢夺成功率的 ±20% 修正。
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlmodel import Field, col, select
from sqlalchemy import UniqueConstraint, func
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.utils.database.base_models import (
    BaseModel,
    with_session,
    with_read_session,
)

LOG_PREFIX = '[鸣潮今日老婆]'

# 好感度基准值：所有角色对所有人默认 80 点。
# 表里存的是绝对值，但「没建行」本身就代表默认值，因此读取时回落到 80 而不是 0，
# 也不必为了这个默认值给每个「用户 × 角色」组合预先写一行。
DEFAULT_FAVOR = 80

# 批量取余额时单条 SQL 的 IN 参数上限取决于 SQLite 的编译选项（旧版本只有 999），
# 而群成员可能上千，故分批查询；400 既留够余量，也不会把正常的群拆成太多轮。
_POINTS_QUERY_BATCH = 400


class DailyWifePoints(BaseModel, table=True):
    """用户积分余额；跨天累积，不随每日记录重置。"""

    __table_args__ = (
        UniqueConstraint('bot_id', 'user_id'),
        {'extend_existing': True},
    )

    points: int = Field(default=0, title='积分余额')
    updated_at: int = Field(default=0, title='更新时间')

    @classmethod
    @with_read_session
    async def get_points(cls, session: AsyncSession, user_id: str, bot_id: str) -> int:
        """读取余额；无记录时返回 0，调用方无需区分「未初始化」与「余额为零」。"""
        stmt = select(col(cls.points)).where(col(cls.user_id) == str(user_id), col(cls.bot_id) == bot_id)
        result = await session.execute(stmt)
        return int(result.scalar_one_or_none() or 0)

    @classmethod
    @with_session
    async def add_points(cls, session: AsyncSession, user_id: str, bot_id: str, amount: int) -> int:
        """增减积分并返回新余额。

        累加在 Python 侧完成（读出行 → 加值 → flush），并非一条 `UPDATE ... SET x = x + ?`：
        GsCore 默认的 SQLite 由进程级写者闸门串行化，不会丢更新；若换到支持并发的后端，
        同一用户的两次并发加分需另行改成原子更新。
        """
        stmt = select(cls).where(col(cls.user_id) == str(user_id), col(cls.bot_id) == bot_id)
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        if row is None:
            row = cls(user_id=str(user_id), bot_id=bot_id, points=max(0, amount))
            session.add(row)
        else:
            row.points = max(0, row.points + amount)
            session.add(row)
        await session.flush()
        balance = int(row.points)
        return balance

    @classmethod
    @with_session
    async def spend_points(cls, session: AsyncSession, user_id: str, bot_id: str, cost: int) -> bool:
        """扣减积分；余额不足返回 False，且不改动任何数据。"""
        if cost <= 0:
            return True
        stmt = select(cls).where(col(cls.user_id) == str(user_id), col(cls.bot_id) == bot_id)
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        if row is None or row.points < cost:
            return False
        row.points -= cost
        session.add(row)
        return True

    @classmethod
    @with_read_session
    async def get_points_map(
        cls, session: AsyncSession, user_ids: Iterable[str], bot_id: str
    ) -> dict[str, int]:
        """批量读取若干用户在同一个机器人下的余额；无记录的 ID 不出现，等价于 0 分。

        分片查询而非一次 ``IN (...)``：SQLite 的绑定参数上限由编译选项决定，旧版本只有
        999，群成员上千时单次查询会直接抛错。分片后每批最多 ``_POINTS_QUERY_BATCH`` 个参数。
        """
        ids = list(dict.fromkeys(str(user_id) for user_id in user_ids if str(user_id).strip()))
        balances: dict[str, int] = {}
        for start in range(0, len(ids), _POINTS_QUERY_BATCH):
            chunk = ids[start : start + _POINTS_QUERY_BATCH]
            stmt = select(col(cls.user_id), col(cls.points)).where(
                col(cls.bot_id) == bot_id,
                col(cls.user_id).in_(chunk),
            )
            result = await session.execute(stmt)
            for user_id, value in result.all():
                balances[str(user_id)] = int(value or 0)
        return balances

    @classmethod
    @with_read_session
    async def get_top_points(
        cls, session: AsyncSession, bot_id: str, limit: int
    ) -> list[tuple[str, int]]:
        """取该机器人下余额最高的若干行，供「全服总榜」使用。

        只在库内排序取前 N，而不是把整表读进内存再排：积分行数等于「活跃用户 × 机器人」，
        全服榜在人多之后可能上万行，全量加载会白白占内存与传输。

        同分时按 user_id 升序：不加二级排序的话，同分行的先后取决于存储引擎的返回顺序，
        同一份数据两次查询可能给出不同的人，用户会以为榜单在乱跳。
        """
        stmt = (
            select(col(cls.user_id), col(cls.points))
            .where(col(cls.bot_id) == bot_id, col(cls.points) > 0)
            .order_by(col(cls.points).desc(), col(cls.user_id).asc())
            .limit(max(1, int(limit)))
        )
        result = await session.execute(stmt)
        return [(str(user_id), int(value or 0)) for user_id, value in result.all()]

    @classmethod
    @with_read_session
    async def count_users_above(cls, session: AsyncSession, bot_id: str, points: int) -> int:
        """数出余额严格高于给定值的行数，用来算「全服榜落榜者」的名次。

        与 `_rank_rows` 的口径一致：名次回答「有多少人排在我前面」，同分并列同名次，
        因此这里数的是「严格大于」而不是「大于等于」。
        """
        stmt = (
            select(func.count())
            .select_from(cls)
            .where(col(cls.bot_id) == bot_id, col(cls.points) > int(points))
        )
        result = await session.execute(stmt)
        return int(result.scalar_one() or 0)


class DailyWifeFavor(BaseModel, table=True):
    """用户对某角色的好感度；键为「用户 × 机器人 × 角色名」。

    存的是绝对值，基准为 `DEFAULT_FAVOR`（80）：没有行等价于基准值，因此
    `get_favor` 在无记录时返回 80，`add_favor` 建行时也从 80 起算。
    """

    __table_args__ = (
        UniqueConstraint('bot_id', 'user_id', 'role_name'),
        {'extend_existing': True},
    )

    role_name: str = Field(default='', title='角色名', index=True)
    favor: int = Field(default=DEFAULT_FAVOR, title='好感度')
    updated_at: int = Field(default=0, title='更新时间')

    @classmethod
    @with_read_session
    async def get_favor(cls, session: AsyncSession, user_id: str, bot_id: str, role_name: str) -> int:
        """读取该角色对用户的好感度；无记录时返回基准值 80。"""
        stmt = select(col(cls.favor)).where(
            col(cls.user_id) == str(user_id),
            col(cls.bot_id) == bot_id,
            col(cls.role_name) == role_name,
        )
        result = await session.execute(stmt)
        value = result.scalar_one_or_none()
        return DEFAULT_FAVOR if value is None else int(value)

    @classmethod
    @with_session
    async def add_favor(cls, session: AsyncSession, user_id: str, bot_id: str, role_name: str, delta: int) -> int:
        """增减好感度并返回新值；下限锁在 0，避免负值无限累积。"""
        stmt = select(cls).where(
            col(cls.user_id) == str(user_id),
            col(cls.bot_id) == bot_id,
            col(cls.role_name) == role_name,
        )
        result = await session.execute(stmt)
        row = result.scalar_one_or_none()
        if row is None:
            # 首次建立记录时从基准值起算：否则每天 +10 的第一笔会把「默认 80」写成 10
            row = cls(user_id=str(user_id), bot_id=bot_id, role_name=role_name, favor=max(0, DEFAULT_FAVOR + delta))
            session.add(row)
        else:
            row.favor = max(0, row.favor + delta)
            session.add(row)
        await session.flush()
        return int(row.favor)
