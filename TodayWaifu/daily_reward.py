"""每日首次有效指令的产出：积分与好感度各发放一次。

marker 按「性别组 + 用户 + 机器人 + 日期」记录，并且**不落在群上下文里**：每日记录以
(日期, bot, 群) 为分片存储，把 marker 放进群分片会让「每人每天一份」变成「每个群一份」——
同一个人在三个群各抽一次就能领三次积分，与文档承诺的「每天首次」不符。因此 marker 单独
写入固定的 ``__reward__`` 分区，跨群共享。代价是每天多一次主键查询（SQLite 上约 1ms）。
"""

from __future__ import annotations

import asyncio

from .favor import daily_favor_gain, reward_daily_favor
from .paths import _today_key
from .models import DailyWifeRecord
from .points import _add_points, daily_points, economy_enabled
from .shared import (
    LOG_PREFIX,
    Event,
    logger,
    _user_key,
)
from .constants import DAILY_FAVOR_KINDS, DAILY_HUSBAND_KINDS, DAILY_MUTEX_WIFE_KINDS

# 每日发放标记所在桶：沿用 marker 语义，值为 True。
_DAILY_REWARD_BUCKET = 'daily_rewards'

# 发放标记的固定分区。不用真实群号做分区，是因为它需要在所有群之间共享；
# 也不用空串，避免与「私聊上下文（group_id='direct'）」混淆。
_REWARD_SCOPE = '__reward__'

# 跨群判定的进程内串行锁：读-判-写之间需要独占，否则同一用户在两个群同时抽卡时，
# 两条命令可能都读到「未发放」并各发一份。跨进程仍有窗口，但原实现连进程内都不原子。
_REWARD_MARKER_LOCK = asyncio.Lock()

# 带角色名的条目才发放好感度；萝莉/正太无角色名，不参与。清单统一放在 constants，
# 与离婚惩罚共用同一份，避免两处各写一份后漂移成「抽到加、离婚不扣」。
_FAVOR_KINDS = DAILY_FAVOR_KINDS


def _reward_group(kind: str) -> str:
    """把池子归并成发奖组：老婆组与老公组各自每天一次，萝莉/正太仍是各自一次。

    老婆组用互斥集而非列表用的 `DAILY_WIFE_KINDS`：普通（动漫）老婆同样参与「一天一个
    老婆」的互斥，奖励也应一并归入同一组，否则抽了普通老婆还能再领一份老婆组奖励。
    """
    if kind in DAILY_HUSBAND_KINDS:
        return 'husband_group'
    if kind in DAILY_MUTEX_WIFE_KINDS:
        return 'wife_group'
    return kind


def _reward_key(ev: Event, kind: str) -> str:
    # 按「发奖组 + 用户」去重。若按 kind 去重，用户换一个游戏再抽就能再领一次：
    # 老婆组五个池 + 老公组五个池，一天最多能领 10 次，与「每人每天一份」矛盾。
    return f'{_reward_group(kind)}:{_user_key(ev)}'


def _reward_scope_key(ev: Event) -> tuple[str, str]:
    """返回发放标记所在的分区键：(日期, bot)。"""
    return _today_key(), str(ev.bot_id)


async def _load_reward_markers(ev: Event) -> dict[str, object]:
    """读取该用户所在 bot 当天的全部发放标记。"""
    day, bot_id = _reward_scope_key(ev)
    context = await DailyWifeRecord.get_context(day, bot_id, _REWARD_SCOPE)
    bucket = context.get(_DAILY_REWARD_BUCKET)
    return bucket if isinstance(bucket, dict) else {}


async def _write_reward_marker(ev: Event, key: str, *, granted: bool = True) -> None:
    """写入或撤销一条发放标记。

    单独按行写入而不是整段上下文覆写：marker 属于全局分区，覆写会连带重写别的用户的
    标记，且零点高峰时每个用户一次写入就变成一次全表扫。
    """
    day, bot_id = _reward_scope_key(ev)
    if granted:
        await DailyWifeRecord.apply_rows(
            [(day, bot_id, _REWARD_SCOPE, _DAILY_REWARD_BUCKET, key, True)],
            [],
        )
    else:
        await DailyWifeRecord.apply_rows(
            [],
            [(day, bot_id, _REWARD_SCOPE, _DAILY_REWARD_BUCKET, key)],
        )


async def _grant_daily_reward(ev: Event, kind: str, role_name: str) -> tuple[int, int]:
    """发放当日首次积分与好感度；已发过则返回 (0, 0)。

    判定与写入在同一把进程内锁的保护下完成：先读全部标记、确认本组未领，再写标记，
    最后才发积分。写标记先于发积分，失败时由 `_clear_reward_marker` 回滚，
    避免「积分发了但标记没写」导致同一天反复领取。
    """
    if not economy_enabled():
        return 0, 0
    key = _reward_key(ev, kind)
    async with _REWARD_MARKER_LOCK:
        markers = await _load_reward_markers(ev)
        if markers.get(key):
            return 0, 0
        await _write_reward_marker(ev, key)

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
    try:
        await _write_reward_marker(ev, key, granted=False)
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
