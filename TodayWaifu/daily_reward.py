"""每日首次有效指令的产出：积分与好感度各发放一次。

用一个按天的 marker 记录「今天是否已发过」，与每日记录同源落库，因此跨进程、
跨重启都只发一次。marker 键按用户 + 机器人维度，不区分条目类型：用户今天先抽
老婆还是先抽老公，都只在第一次拿到这份产出。
"""

from __future__ import annotations

from .favor import daily_favor_gain, reward_daily_favor
from .points import _add_points, daily_points, economy_enabled
from .shared import (
    LOG_PREFIX,
    Event,
    logger,
    _user_key,
    _daily_context_lock,
    _load_daily_context,
    _save_daily_records,
)

# 每日发放标记所在桶：沿用 marker 语义，值为 True。
_DAILY_REWARD_BUCKET = 'daily_rewards'
# 带角色名的条目才发放好感度；萝莉/正太无角色名，不参与。
# 老公按游戏分池后，每个池子都是独立条目，各自按角色名计好感度。
_FAVOR_KINDS = (
    'wife',
    'husband',
    'nte_husband',
    'pgr_husband',
    'endfield_husband',
    'silver_husband',
    'pgr',
    'nte',
)


def _reward_key(ev: Event, kind: str) -> str:
    # 按「条目类型 + 用户」去重：四类带角色名的抽取各自发一次，互不挤占。
    # 与 _rob_attempt_key 同风格，避免不同类型共用一个键。
    return f'{kind}:{_user_key(ev)}'


async def _grant_daily_reward(ev: Event, kind: str, role_name: str) -> tuple[int, int]:
    """发放当日首次积分与好感度；已发过则返回 (0, 0)。

    发行标记与记录写入同批次提交：先判定再写入都在锁内完成，避免并发两条指令
    各自看到「未发过」而重复发放。
    """
    if not economy_enabled():
        return 0, 0
    key = _reward_key(ev, kind)
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        bucket = context.setdefault(_DAILY_REWARD_BUCKET, {})
        if bucket.get(key):
            return 0, 0
        await _save_daily_records(ev, [(_DAILY_REWARD_BUCKET, key, True)])

    points = daily_points()
    # 发放失败必须回滚标记，否则用户当天再也领不到这份奖励。
    # 判据是返回值而不是异常：_add_points 内部已把异常收成 False。
    if not await _add_points(ev.user_id, ev.bot_id, points):
        await _clear_reward_marker(ev, key)
        return 0, 0

    favor = 0
    if kind in _FAVOR_KINDS and role_name:
        try:
            favor = await reward_daily_favor(ev.user_id, ev.bot_id, role_name)
        except (RuntimeError, OSError, ValueError) as exc:
            # 好感度写失败不能连累出图：只记日志，积分已到账就不再回滚整份奖励
            logger.warning(f'{LOG_PREFIX} 好感度发放失败 user={ev.user_id} role={role_name}: {exc!r}')

    logger.info(
        f'{LOG_PREFIX} 用户 {ev.user_id} 今日首次 {kind} 发放积分 {points}，'
        f'好感度 +{daily_favor_gain() if favor else 0}（当前 {favor}）'
    )
    return points, favor


async def _clear_reward_marker(ev: Event, key: str) -> None:
    """撤销当日发放标记，让下一次抽卡可以重试发放。"""
    from .shared import _delete_daily_record

    try:
        await _delete_daily_record(ev, _DAILY_REWARD_BUCKET, key)
    except (RuntimeError, OSError, ValueError) as exc:
        logger.warning(f'{LOG_PREFIX} 撤销每日发放标记失败 user={ev.user_id}: {exc!r}')


async def _daily_reward_text(ev: Event, kind: str, role_name: str) -> str:
    """发放并返回可追加到结果文案的提示行；未发放时返回空串。

    好感度要点明是「当前值」：`reward_daily_favor` 返回的是调整后的当前好感度，
    不是本次增量。旧文案写成「好感度 +90」，读起来像一次加 90，与配置的每日
    10 点不符，因此改为「好感度 +增量（当前 N）」。
    """
    points, favor = await _grant_daily_reward(ev, kind, role_name)
    if not points and not favor:
        return ''
    parts = [f'积分 +{points}']
    if favor:
        gain = daily_favor_gain()
        parts.append(f'好感度 +{gain}（当前 {favor}）')
    return '今日首次领取：' + '、'.join(parts)
