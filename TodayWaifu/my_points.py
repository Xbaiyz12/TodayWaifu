"""「我的积分」指令：查询自己在当前机器人下的积分余额。

积分按「用户 × 机器人」存储、跨群共用（见 `economy_models.DailyWifePoints`），表里没有
群维度，因此不存在「某个群有多少分」可查——群里看到的就是总余额。命令仍限定在群聊使用，
是因为本插件的记录都挂在群上下文里，私聊里查到的数字没有对应的「本群」可言，容易让人
误以为积分是按群计算的；与其让人猜，不如直接说「请在群里用」。

只查自己、不接受 @ 他人：余额是私人信息，在群里公示他人余额没有产品价值，只会引出
「你为什么查我」的纠纷。
"""

from __future__ import annotations

from .rob import _LOCK_WIFE_COST, _rob_cost, _rob_daily_limit
from .gift import SECONDHAND_GIFT_COST
from .points import _get_balance, daily_points, economy_enabled
from .shared import Bot, Event, _safe_send, points_view_sv, daily_subcommand_sv
from .divorce import _reroll_cost
from .constants import _cfg_int


def _spend_hint() -> str:
    """列出当前真正会扣积分的入口。

    金额与次数一律现读配置而不是写死：指定/换老婆/抢的单价、每日抢夺上限都能在控制台
    改，写死会在改价后立刻变成错误信息，用户按文案攒分却扣不动。

    四条抢夺入口共用同一句命令，没有独立的「再抢」：直接再发一次「抢老婆/老公/萝莉/
    正太」即可，第 2 次起自动扣费。另立一条命令只会让人以为两种写法行为不同，实际
    `_rob_attempt_key` 用的是同一个计次键、同一套校验与退款。
    """
    specify = _cfg_int('DailyWifeSpecifyCost', 100)
    rob = _rob_cost()
    return '\n'.join(
        (
            '消耗方式：',
            f'· 指定老婆 {specify} 分（如「今日老婆 今汐」，主人免费）',
            f'· 换老婆 {_reroll_cost()} 分',
            f'· 抢 {rob} 分/次（每天最多 {_rob_daily_limit()} 次，第 1 次免费，之后每次扣分；老婆/老公/萝莉/正太同价）',
            f'· 锁定老婆 {_LOCK_WIFE_COST} 分（当天不能被抢）',
            f'· 转送抢来的或别人送的老婆 {SECONDHAND_GIFT_COST} 分',
        )
    )


@points_view_sv.on_fullmatch(
    ('我的积分', '查积分', '查询积分', '我的分数'),
    block=True,
    to_ai="""查询自己的积分余额（跨群共用；只在群聊可用，不支持查询他人）。
    当用户询问“我有多少积分”“查一下我的积分”“还剩多少分”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['查询自己的积分余额（群聊内可用，不支持查他人）'],
    aliases=['今日老婆·我的积分', '今日老婆·积分'],
)
async def my_points(bot: Bot, ev: Event) -> None:
    # 群聊限制放在处理器内而不是挂 pm：core 对权限不足是静默跳过，用户只会看到
    # 「机器人没反应」，这里要的是明确的一句话。
    if not ev.group_id:
        return await _safe_send(bot, '「我的积分」只能在群里用：私聊里查不到对应的群记录。')
    if not economy_enabled():
        return await _safe_send(bot, '本插件的积分功能已关闭，暂时无法查询余额。')
    try:
        balance = await _get_balance(ev.user_id, ev.bot_id)
    except RuntimeError as exc:
        # _get_balance 已把数据库异常收敛成用户可读的 RuntimeError；
        # 直接把原因转达，避免「查不了」表现成「没反应」。
        return await _safe_send(bot, str(exc))
    await _safe_send(
        bot,
        f'你当前的积分：{balance}\n'
        f'积分跨群共用；每天首次抽卡 +{daily_points()}（老婆、老公、萝莉、正太各一次）。\n\n'
        f'{_spend_hint()}',
    )


# 「今日老婆 积分」与「我的积分」等价。挂子命令 SV 是因为别的 SV 带 pm=1，
# 普通成员在进入处理器之前就会被 core 跳过；子命令 SV 的 priority 更小，先命中。
daily_subcommand_sv.on_fullmatch(('今日老婆 积分', '今日老婆积分'), block=True)(my_points)
