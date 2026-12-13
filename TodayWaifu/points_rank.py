"""「积分排行」指令：本群成员的积分名次。

积分按「用户 × 机器人」存储、表里没有群维度（见 `economy_models.DailyWifePoints`），
所以「本群排行」只能由「当前机器人的积分行 ∩ 本群成员名单」得来。只统计本群成员：
把跨群的全局榜摊到群里，既会让本群看到一串陌生 ID 和陌生余额，也等于把别群用户
的积分公示给了不相干的人。

榜单只列前 `_RANK_LIMIT` 名，并单独给出自己的名次——大群里把几百人全列出来没人看，
而「我第几」才是每个人真正关心的事。
"""

from __future__ import annotations

from dataclasses import dataclass

from .paths import _user_key
from .points import daily_points, _get_points_map, economy_enabled
from .shared import Bot, Event, _safe_send, points_view_sv, daily_subcommand_sv
from .members import _load_group_member_candidates
from .display_name import name_from_event

# 榜单展示的名额。10 名约一屏，再多没人往下看。
_RANK_LIMIT = 10
# 昵称展示上限：群名片最长可达数十字，原样打印会把每条记录撑成两行。
_RANK_NAME_LIMIT = 12


@dataclass(frozen=True)
class RankRow:
    """榜单的一行：用户、展示名、余额与名次。"""

    user_id: str
    name: str
    points: int
    rank: int


def _rank_rows(points: dict[str, int], names: dict[str, str]) -> list[RankRow]:
    """把「用户 → 余额」整理成按余额降序、名次连续的榜单；0 分不上榜。

    同分同名次，其后的名次按「前面有多少人」续编（1、1、3）：名次回答的是「有多少人
    在我前面」，而不是「我在列表里的第几行」——并列时硬排出 2、3 名，等于给用户一个
    并不存在的胜负。
    """
    entries = [
        (user_id, names.get(user_id) or user_id, value)
        for user_id, value in points.items()
        if value > 0
    ]
    # 同分时按昵称、再按 ID 排：不排序的话，同分行的先后取决于数据库返回顺序，
    # 同一份数据两次查询可能给出不同的名次，用户会以为自己的分数变了。
    entries.sort(key=lambda item: (-item[2], item[1], item[0]))
    rows: list[RankRow] = []
    previous_points: int | None = None
    previous_rank = 0
    for position, (user_id, name, value) in enumerate(entries, start=1):
        rank = previous_rank if value == previous_points else position
        rows.append(RankRow(user_id=user_id, name=name, points=value, rank=rank))
        previous_points = value
        previous_rank = rank
    return rows


def _clip_name(name: str) -> str:
    """截断过长昵称；截到上限后补省略号，至少保证人还认得出是谁。"""
    text = str(name or '').strip()
    if len(text) <= _RANK_NAME_LIMIT:
        return text
    return f'{text[: _RANK_NAME_LIMIT - 1]}…'


def _format_rank(rows: list[RankRow], me_id: str, daily_reward: int) -> str:
    """把榜单渲染成一条消息；自己不在前 N 名时单列一行说明名次。"""
    if not rows:
        return (
            '本群还没有人拿到积分～\n'
            f'每天第一次抽卡会发放 {daily_reward} 分（老婆、老公、萝莉、正太各一次）。'
        )
    header = f'本群积分排行（共 {len(rows)} 人上榜'
    header += f'，显示前 {_RANK_LIMIT} 名）' if len(rows) > _RANK_LIMIT else '）'
    lines = [header]
    for row in rows[:_RANK_LIMIT]:
        mark = ' ← 你' if row.user_id == me_id else ''
        lines.append(f'{row.rank}. {_clip_name(row.name)} {row.points} 分{mark}')
    position = next((index for index, row in enumerate(rows, start=1) if row.user_id == me_id), None)
    if position is None:
        lines.append(f'你还没有积分，先去抽一个吧～（每天首次抽卡 +{daily_reward}）')
    elif position > _RANK_LIMIT:
        mine = rows[position - 1]
        lines.append(f'你的名次：第 {mine.rank} 名（{mine.points} 分）')
    return '\n'.join(lines)


async def _send_points_rank(bot: Bot, ev: Event) -> None:
    """排行榜主流程：群聊校验 → 取成员名单 → 批量取分 → 排序渲染。"""
    # 与「我的积分」同样的理由：私聊里没有「本群」可言，而排行本身就是按群算的。
    if not ev.group_id:
        return await _safe_send(bot, '「积分排行」只能在群里用：排行是按群统计的。')
    if not economy_enabled():
        return await _safe_send(bot, '本插件的积分功能已关闭，暂时无法查看排行。')

    members = await _load_group_member_candidates(ev)
    if not members:
        return await _safe_send(
            bot,
            '还没读到本群成员名单（群里还没人发过言，或插件刚启用），稍后再试～',
        )

    me_id = _user_key(ev)
    names = {member.user_id: member.name for member in members}
    # 自己一定参与统计：成员名单有 60 秒缓存，刚进群发第一条消息时自己可能还不在名单里，
    # 而「我的名次」正是用户第一眼看的那一行。
    names.setdefault(me_id, name_from_event(ev))

    try:
        points = await _get_points_map(names, ev.bot_id)
    except RuntimeError as exc:
        # _get_points_map 已把数据库异常收敛成用户可读的 RuntimeError，直接转达即可。
        return await _safe_send(bot, str(exc))

    await _safe_send(bot, _format_rank(_rank_rows(points, names), me_id, daily_points()))


@points_view_sv.on_fullmatch(
    ('积分排行', '积分排名', '积分排行榜', '积分榜'),
    block=True,
    to_ai="""查询本群积分排行与自己在本群的名次（只统计当前群成员，最多显示前 10 名）。
    当用户问“积分排行”“积分榜”“谁积分最高”“我排第几”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['查询本群积分排行与自己在本群的名次'],
    aliases=['今日老婆·积分排行', '今日老婆·积分榜'],
)
async def points_rank(bot: Bot, ev: Event) -> None:
    await _send_points_rank(bot, ev)


# 「今日老婆 积分排行」与裸命令等价。必须挂子命令 SV 而不是 points_view_sv：带「今日老婆」
# 前缀的写法会先被 priority 更小的子命令 SV 匹配，顺序反了就会被当成参数吞掉。
daily_subcommand_sv.on_fullmatch(
    ('今日老婆 积分排行', '今日老婆 积分排名', '今日老婆 积分榜'),
    block=True,
)(points_rank)
