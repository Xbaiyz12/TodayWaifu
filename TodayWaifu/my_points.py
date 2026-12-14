"""「我的积分」指令：查询自己在当前机器人下的积分余额。

积分按「用户 × 机器人」存储、跨群共用（见 `economy_models.DailyWifePoints`），表里没有
群维度，因此不存在「某个群有多少分」可查——群里看到的就是总余额。命令仍限定在群聊使用，
是因为本插件的记录都挂在群上下文里，私聊里查到的数字没有对应的「本群」可言，容易让人
误以为积分是按群计算的；与其让人猜，不如直接说「请在群里用」。

只查自己、不接受 @ 他人：余额是私人信息，在群里公示他人余额没有产品价值，只会引出
「你为什么查我」的纠纷。

回复渲染成卡片图（见 `points_card`）：余额、每日产出与消耗单价一起看才有意义，而一条
文字消息在群里会被后面的话刷走，用户想核对单价时还得重新发一次。
"""

from __future__ import annotations

from functools import partial

from .rob import _LOCK_WIFE_COST, _rob_cost, _rob_daily_limit
from .gift import SECONDHAND_GIFT_COST
from .daily import _marry_member_cost
from .points import _get_balance, daily_points, economy_enabled
from .shared import (
    Bot,
    Event,
    _safe_send,
    run_blocking,
    _image_message,
    points_view_sv,
    _fit_channel_image,
    daily_subcommand_sv,
)
from .divorce import _reroll_cost
from .constants import _cfg_int
from .points_card import render_balance_card

_BALANCE_FOOTER = 'TODAY WAIFU · 积分跨群共用'


def _spend_rows() -> list[tuple[str, str]]:
    """列出当前真正会扣积分的入口与单价。

    金额一律现读配置而不是写死：指定/换老婆/抢的单价都能在控制台改，写死会在改价后
    立刻变成错误信息，用户按文案攒分却扣不动。
    """
    return [
        ('指定老婆', f'{_cfg_int("DailyWifeSpecifyCost", 100)} 分'),
        ('强娶', f'{_marry_member_cost()} 分'),
        ('换老婆', f'{_reroll_cost()} 分'),
        ('抢老婆/老公/萝莉/正太', f'{_rob_cost()} 分/次'),
        ('锁定老婆', f'{_LOCK_WIFE_COST} 分'),
        ('转送老婆', f'{SECONDHAND_GIFT_COST} 分'),
    ]


def _spend_rules() -> str:
    """表格装不下的规则：抢夺的免费次数与上限、主人免费、以及「没有独立的再抢命令」。

    四条抢夺入口共用同一句命令，第 2 次起自动扣费，因此文案里不能再出现「再抢」——
    写一条不存在的命令等于教用户发无效消息。
    """
    return (
        f'抢：第 1 次免费，每天最多 {_rob_daily_limit()} 次，之后每次扣分；'
        '直接再发一次「抢老婆/老公/萝莉/正太」即可。指定老婆与强娶对主人免费。'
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

    # 排版是纯 CPU 工作（渐变、模糊、降采样），必须离开事件循环：520×~500 的图在
    # 2 倍尺寸下绘制约百毫秒级，留在循环上会连带拖慢同一时刻的其它命令。
    data = await run_blocking(
        partial(
            render_balance_card,
            balance=balance,
            daily_reward=daily_points(),
            spend_rows=_spend_rows(),
            footer=_BALANCE_FOOTER,
            note=_spend_rules(),
        )
    )
    # 与帮助图同一套判定：官机上压不进上限的图送进上传接口会触发 5 次重试、白等 60 秒。
    fitted = await _fit_channel_image(data, ev.bot)
    if fitted is None:
        return await _safe_send(bot, '积分卡片超过了官方机器人能发的体积上限，本次没有发出来~')
    await _safe_send(bot, await _image_message(fitted))


# 「今日老婆 积分」与「我的积分」等价。挂子命令 SV 是因为别的 SV 带 pm=1，
# 普通成员在进入处理器之前就会被 core 跳过；子命令 SV 的 priority 更小，先命中。
daily_subcommand_sv.on_fullmatch(('今日老婆 积分', '今日老婆积分'), block=True)(my_points)
