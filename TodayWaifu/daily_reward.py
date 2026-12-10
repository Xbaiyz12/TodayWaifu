"""每日首次有效指令的产出：积分与好感度各发放一次。

用一个按天的 marker 记录「今天是否已发过」，与每日记录同源落库，因此跨进程、
跨重启都只发一次。marker 键按「性别组 + 用户 + 机器人」维度：同一天先抽老婆还是
先抽老公各发一次，但同一个组内换游戏不会重复领取——老婆池与老公池各自组内互斥，
一天最多各持有一个，因此这份产出每人在每组内也只有一次。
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
from .constants import DAILY_WIFE_KINDS, DAILY_FAVOR_KINDS, DAILY_HUSBAND_KINDS

# 每日发放标记所在桶：沿用 marker 语义，值为 True。
_DAILY_REWARD_BUCKET = 'daily_rewards'
# 带角色名的条目才发放好感度；萝莉/正太无角色名，不参与。清单统一放在 constants，
# 与离婚惩罚共用同一份，避免两处各写一份后漂移成「抽到加、离婚不扣」。
_FAVOR_KINDS = DAILY_FAVOR_KINDS


def _reward_group(kind: str) -> str:
    """把池子归并成发奖组：老婆组与老公组各自每天一次，萝莉/正太仍是各自一次。"""
    if kind in DAILY_HUSBAND_KINDS:
        return 'husband_group'
    if kind in DAILY_WIFE_KINDS:
        return 'wife_group'
    return kind


def _reward_key(ev: Event, kind: str) -> str:
    # 按「发奖组 + 用户」去重。若按 kind 去重，用户换一个游戏再抽就能再领一次：
    # 老婆组五个池 + 老公组五个池，一天最多能领 10 次，与「每人每天一份」矛盾。
    return f'{_reward_group(kind)}:{_user_key(ev)}'


async def _grant_daily_reward(ev: Event, kind: str, role_name: str) -> tuple[int, int]:
    """发放当日首次积分与好感度；已发过则返回 (0, 0)。

    发行标记与记录写入同批次提交：先判定再写入都在锁内完成，避免并发两条指令
    各自看到「未发过」而重复发放。
    """
    if not economy_enabled():
        return 0, 0
    key = _reward_key(ev, kind)
    # 旧版本的标记是「kind:用户」；升级当天若不兼容读取，已经领过的用户会再领一次。
    legacy_key = f'{kind}:{_user_key(ev)}'
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        bucket = context.setdefault(_DAILY_REWARD_BUCKET, {})
        if bucket.get(key) or bucket.get(legacy_key):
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
