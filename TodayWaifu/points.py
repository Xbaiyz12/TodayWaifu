"""今日老婆积分操作：余额查询与扣减。

积分由插件自身维护（DailyWifePoints 表），跨天累积、不随每日记录重置。
之所以不再只依赖外部插件：积分是抢老婆、指定老婆、换老婆的核心消耗，若外部插件
缺失则整条链路不可用；自建存储后单装本插件即可完整体验，无需附加依赖。
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.exc import SQLAlchemyError

from gsuid_core.logger import logger
from gsuid_core.utils.database.write_gate import WriteGateTimeout
from gsuid_core.utils.database.base_models import DatabaseWriteTimeout

from .constants import _cfg_int, _cfg_bool
from .economy_models import DailyWifePoints

# 每日首次有效指令发放的积分（配置项，缺省 20）。
DAILY_WIFE_POINTS = 20

LOG_PREFIX = '[鸣潮今日老婆]'


def economy_enabled() -> bool:
    """好感度与积分总开关；关闭后不发放、不扣费、好感度不参与判定。

    必须走 _cfg_bool：控制台文本框可能存成字符串 "false"/"0"/"关闭"，
    只比对 `is not False` 会让这些写法失效，开关实际关不掉。
    """
    return _cfg_bool('DailyWifeEconomyEnabled', True)


def daily_points() -> int:
    """每日发放积分值；非法配置回落缺省值。"""
    try:
        return _cfg_int('DailyWifeDailyPoints', DAILY_WIFE_POINTS)
    except (TypeError, ValueError):
        return DAILY_WIFE_POINTS


# 数据库层的写超时异常直接继承 Exception（既不是 OSError 也不是 RuntimeError），
# 各调用点统一按 `except RuntimeError` 处理并把文案回给用户，因此这两路必须在此
# 归一：否则异常冒到 SV 层会被 modify_func 吞成「命令无响应」，用户既没拿到结果
# 也没有任何提示（扣费却可能已在后台提交）。
_POINTS_ERRORS = (SQLAlchemyError, DatabaseWriteTimeout, WriteGateTimeout, OSError, ValueError)


async def _get_balance(user_id: str, bot_id: str) -> int:
    """查询用户积分余额，无记录时返回 0；数据库异常转为 RuntimeError。

    转成 RuntimeError 是有意的：调用点都写 `except RuntimeError` 并把消息发给用户，
    保持这个约定才不会把「查不了」表现成「没反应」。
    """
    try:
        return await DailyWifePoints.get_points(user_id, bot_id)
    except _POINTS_ERRORS as exc:
        logger.warning(f'{LOG_PREFIX} 查询积分失败 user={user_id}: {exc!r}')
        raise RuntimeError('查询积分失败，请稍后再试') from exc


async def _get_points_map(user_ids: Iterable[str], bot_id: str) -> dict[str, int]:
    """批量查询若干用户的积分余额；返回的字典只含有记录的用户，缺省按 0 分处理。

    与 _get_balance 保持同一错误约定：数据库异常收敛成 RuntimeError，由调用方把消息
    转达给用户，避免「查不了」表现成「没反应」。
    """
    try:
        return await DailyWifePoints.get_points_map(list(user_ids), bot_id)
    except _POINTS_ERRORS as exc:
        logger.warning(f'{LOG_PREFIX} 批量查询积分失败 bot={bot_id}: {exc!r}')
        raise RuntimeError('查询积分排行失败，请稍后再试') from exc


async def _get_top_points(bot_id: str, limit: int) -> list[tuple[str, int]]:
    """取该机器人下余额最高的若干行（全服总榜）；库异常同样收敛成 RuntimeError。"""
    try:
        return await DailyWifePoints.get_top_points(bot_id, limit)
    except _POINTS_ERRORS as exc:
        logger.warning(f'{LOG_PREFIX} 查询积分总榜失败 bot={bot_id}: {exc!r}')
        raise RuntimeError('查询积分排行失败，请稍后再试') from exc


async def _count_users_above(bot_id: str, points: int) -> int:
    """数出余额严格高于给定值的人数；库异常收敛成 RuntimeError。"""
    try:
        return await DailyWifePoints.count_users_above(bot_id, points)
    except _POINTS_ERRORS as exc:
        logger.warning(f'{LOG_PREFIX} 统计积分名次失败 bot={bot_id}: {exc!r}')
        raise RuntimeError('查询积分排行失败，请稍后再试') from exc


async def _spend_points(user_id: str, bot_id: str, cost: int) -> bool:
    """扣减积分，余额不足或写库失败时返回 False。

    失败一律返回 False 而不是抛出：调用点会提示「兑换失败，稍后再试」，
    与「余额不足」的用户体验一致，也不会出现「已扣费但命令异常」的半截状态。
    """
    if cost <= 0:
        return True
    try:
        return await DailyWifePoints.spend_points(user_id, bot_id, cost)
    except _POINTS_ERRORS as exc:
        logger.warning(f'{LOG_PREFIX} 扣减积分失败 user={user_id} cost={cost}: {exc!r}')
        return False


async def _add_points(user_id: str, bot_id: str, amount: int) -> bool:
    """增加或退回积分；amount 为负即扣减。返回是否写入成功。

    返回布尔值而不是静默吞掉失败：领取每日奖励这类「先记账、后发币」的流程必须
    知道发币有没有成功，否则标记留下、积分没到，用户当天再也领不到。
    """
    try:
        await DailyWifePoints.add_points(user_id, bot_id, amount)
    except _POINTS_ERRORS + (RuntimeError,) as exc:
        logger.warning(f'{LOG_PREFIX} 积分变更失败 user={user_id} amount={amount}: {exc!r}')
        return False
    return True
