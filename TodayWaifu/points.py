"""今日老婆积分操作：余额查询与扣减。

积分由插件自身维护（DailyWifePoints 表），跨天累积、不随每日记录重置。
之所以不再只依赖外部插件：积分是抢老婆、指定老婆、换老婆的核心消耗，若外部插件
缺失则整条链路不可用；自建存储后单装本插件即可完整体验，无需附加依赖。
"""

from __future__ import annotations

from .constants import _cfg
from .economy_models import DailyWifePoints

# 每日首次有效指令发放的积分（配置项，缺省 20）。
DAILY_WIFE_POINTS = 20


def economy_enabled() -> bool:
    """好感度与积分总开关；关闭后不发放、不扣费、好感度不参与判定。"""
    return bool(_cfg('DailyWifeEconomyEnabled') is not False)


def daily_points() -> int:
    """每日发放积分值；非法配置回落缺省值。"""
    try:
        return max(0, int(_cfg('DailyWifeDailyPoints') or DAILY_WIFE_POINTS))
    except (TypeError, ValueError):
        return DAILY_WIFE_POINTS


async def _get_balance(user_id: str, bot_id: str) -> int:
    """查询用户积分余额，无记录时返回 0。"""
    return await DailyWifePoints.get_points(user_id, bot_id)


async def _spend_points(user_id: str, bot_id: str, cost: int) -> bool:
    """扣减积分，余额不足时返回 False。"""
    if cost <= 0:
        return True
    return await DailyWifePoints.spend_points(user_id, bot_id, cost)


async def _add_points(user_id: str, bot_id: str, amount: int) -> bool:
    """增加或退回积分；amount 为负即扣减。返回是否写入成功。

    返回布尔值而不是静默吞掉失败：领取每日奖励这类「先记账、后发币」的流程必须
    知道发币有没有成功，否则标记留下、积分没到，用户当天再也领不到。
    """
    from gsuid_core.logger import logger

    try:
        await DailyWifePoints.add_points(user_id, bot_id, amount)
    except Exception as exc:
        logger.warning(f'[TodayWaifu] 积分变更失败 user={user_id} amount={amount}: {exc!r}')
        return False
    return True
