"""「积分排行」指令：本群名次与全服总榜。

积分按「用户 × 机器人」存储、表里没有群维度（见 `economy_models.DailyWifePoints`），
所以两个榜单的取数方式不同：

- **本群榜**：「当前机器人的积分行 ∩ 本群成员名单」的交集。只统计本群成员，否则会把
  别群的陌生 ID 与余额摊到本群——既没意义，也等于把他人积分公示给不相干的人。
- **全服榜**：直接按余额降序取前 N 行，全部群一起排。它不依赖任何群名单，也不需要
  本群有人发过言，因此不受「成员名单为空」的限制。

两个榜都只列前 `_RANK_LIMIT` 名，并额外给出「我第几」——大群里把几百人全列出来没人
看，而自己的名次才是每个人真正关心的事。

输出统一渲染成卡片图（见 `points_card`）：文字榜单在群里会被刷走，20 行挤在一条消息里
更难扫读。
"""

from __future__ import annotations

import random
import asyncio
from pathlib import Path
from functools import partial
from dataclasses import dataclass
from collections.abc import Mapping, Sequence

from sqlalchemy.exc import SQLAlchemyError

from gsuid_core.logger import logger
from gsuid_core.utils.database.models import CoreUser

from .paths import _user_key
from .points import (
    _get_balance,
    daily_points,
    _get_points_map,
    _get_top_points,
    economy_enabled,
    _count_users_above,
)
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
from .members import _resolve_member_avatar, _download_member_avatar, _load_group_member_candidates
from .constants import LOG_PREFIX
from .points_card import RankEntry, render_rank_card
from .display_name import usable_name, name_from_event, placeholder_name

# 榜单展示的名额。20 名约一屏半，再多就开始出现「下面没人看」的长尾。
_RANK_LIMIT = 20

# 头像并发与总预算：20 张头像串行下载最多 2 分多钟，用户等到的是「机器人很久没反应」。
# 并发 5 路把时间压到 4 轮，总预算 8 秒——超时的那几张退回首字圆，不拖累整张卡片。
_AVATAR_CONCURRENCY = 5
_AVATAR_BUDGET_SECONDS = 8.0

_RANK_FOOTER = 'TODAY WAIFU · 积分跨群共用'

# 卡片背景图的总预算、缓存抽查张数与未命中缓存时的下载尝试次数：背景只是装饰，
# 取图不能让「积分排行」变慢或失败。
_BACKGROUND_BUDGET_SECONDS = 2.5
_BACKGROUND_CACHE_SCAN = 80
_BACKGROUND_DOWNLOAD_TRIES = 2


@dataclass(frozen=True)
class RankRow:
    """榜单的一行：用户、展示名、余额与名次。

    `avatar` 是头像**来源**（平台上报的 http 地址或空），不是字节：抓取推迟到确定上榜
    之后，落榜的用户不该产生任何网络请求。
    """

    user_id: str
    name: str
    points: int
    rank: int
    avatar: str = ''


def _rank_rows(
    points: Mapping[str, int],
    names: Mapping[str, str],
    avatars: Mapping[str, str] | None = None,
) -> list[RankRow]:
    """把「用户 → 余额」整理成按余额降序、名次连续的榜单；0 分不上榜。

    同分同名次，其后的名次按「前面有多少人」续编（1、1、3）：名次回答的是「有多少人
    在我前面」，而不是「我在列表里的第几行」——并列时硬排出 2、3 名，等于给用户一个
    并不存在的胜负。
    """
    sources = avatars or {}
    entries = [(user_id, names.get(user_id) or user_id, value) for user_id, value in points.items() if value > 0]
    # 同分时按昵称、再按 ID 排：不排序的话，同分行的先后取决于数据库返回顺序，
    # 同一份数据两次查询可能给出不同的名次，用户会以为自己的分数变了。
    entries.sort(key=lambda item: (-item[2], item[1], item[0]))
    rows: list[RankRow] = []
    previous_points: int | None = None
    previous_rank = 0
    for position, (user_id, name, value) in enumerate(entries, start=1):
        rank = previous_rank if value == previous_points else position
        rows.append(RankRow(user_id=user_id, name=name, points=value, rank=rank, avatar=sources.get(user_id, '')))
        previous_points = value
        previous_rank = rank
    return rows


def _empty_hint(daily_reward: int, scope: str = '本群') -> str:
    """空榜的说明：指向「怎么得到第一分」，而不是给一张空图。"""
    return f'{scope}还没有人拿到积分～\n每天第一次抽卡会发放 {daily_reward} 分（老婆、老公、萝莉、正太各一次）。'


def _board_note(rows: Sequence[RankRow], me_id: str, daily_reward: int) -> str:
    """本群榜底部那句「我第几」；自己已在前 N 名时为空的（行内已有高亮）。"""
    position = next((index for index, row in enumerate(rows, start=1) if row.user_id == me_id), None)
    if position is None:
        return f'你还没有积分，先去抽一个吧～（每天首次抽卡 +{daily_reward}）'
    if position > _RANK_LIMIT:
        mine = rows[position - 1]
        return f'你的名次：第 {mine.rank} 名（{mine.points:,} 分）'
    return ''


def _global_note(me_id: str, top_ids: Sequence[str], balance: int, rank: int, daily_reward: int) -> str:
    """全服榜底部的「我第几」。

    名次由 `count_users_above` 现算而不是从 top 里找：全服榜外的用户不在前 N 行里，
    数「有多少人严格高于我」+1 与榜单口径完全一致（同分并列）。
    """
    if me_id in top_ids:
        return ''
    if balance <= 0:
        return f'你还没有积分，先去抽一个吧～（每天首次抽卡 +{daily_reward}）'
    return f'你的名次：第 {rank} 名（{balance:,} 分）'


async def _fetch_avatars(rows: Sequence[RankRow]) -> dict[str, bytes]:
    """并发抓取上榜者的头像字节；取不到或超时的行留空，渲染层退回首字圆。

    必须并发且带总预算：串行 20 张、每张最多两轮重试，用户要等两分多钟才看到图。
    超出预算的任务只取消等待，不强杀线程——底层下载已经付了网络开销，硬中断反而
    拿不到结果；这里只要「这张头像这次不用」。
    """
    if not rows:
        return {}
    semaphore = asyncio.Semaphore(_AVATAR_CONCURRENCY)

    async def fetch(row: RankRow) -> tuple[str, bytes | None]:
        url = _resolve_member_avatar(row.user_id, row.avatar)
        if not url:
            return row.user_id, None
        async with semaphore:
            return row.user_id, await run_blocking(_download_member_avatar, url)

    tasks = {asyncio.create_task(fetch(row)): row.user_id for row in rows}
    done, pending = await asyncio.wait(tasks, timeout=_AVATAR_BUDGET_SECONDS)
    for task in pending:
        task.cancel()

    avatars: dict[str, bytes] = {}
    for task in done:
        try:
            user_id, data = task.result()
        except asyncio.CancelledError:
            continue
        except Exception as exc:  # noqa: BLE001 - 头像只是装饰，任何异常都不该毁掉整张榜
            logger.debug(f'{LOG_PREFIX} 获取榜单头像失败: {exc!r}')
            continue
        if data:
            avatars[user_id] = data
    return avatars


async def _fetch_wife_background() -> bytes | None:
    """随机取一张老婆立绘当排行卡背景；取不到、超时或出错都返回 None，渲染层回退默认渐变。

    背景只是装饰，绝不能拖慢甚至拖垮榜单：整段限时 `_BACKGROUND_BUDGET_SECONDS`，且
    优先在已落盘的图库缓存里随机挑（命中即时返回，零网络请求），缓存全空才尝试下载。
    """
    try:
        return await asyncio.wait_for(_resolve_wife_background(), timeout=_BACKGROUND_BUDGET_SECONDS)
    except Exception as exc:  # noqa: BLE001 - 背景是装饰，任何异常都不该影响榜单出图
        logger.debug(f'{LOG_PREFIX} 获取排行背景图失败: {exc!r}')
        return None


async def _resolve_wife_background() -> bytes | None:
    """按「缓存优先、下载兜底」取一张老婆图；候选池与「今日老婆」共用同一套。"""
    # 延迟导入：gallery 依赖链较重，且避免与积分模块在导入期互相牵连。
    from .paths import _gallery_image_cache_root
    from .gallery import _download_image, _load_candidates
    from .file_cache import read_url_cache, read_file_bytes_cached

    # shield：外层总预算超时只会放弃等待，不会取消候选加载/下载的共享任务——它们可能
    # 正被「今日老婆」等其它协程共用，取消会把别人一起拖下水。
    candidates, _ = await asyncio.shield(_load_candidates('wife'))
    if not candidates:
        return None
    refs = [ref for role in candidates for ref in role.images if ref]
    if not refs:
        return None
    random.shuffle(refs)
    cache_root = _gallery_image_cache_root()

    for ref in refs[:_BACKGROUND_CACHE_SCAN]:
        if ref.startswith(('http://', 'https://')):
            data = await run_blocking(read_url_cache, cache_root, ref)
            if data:
                return data
            continue
        path = Path(ref)
        if not await run_blocking(path.is_file):
            continue
        try:
            return await run_blocking(read_file_bytes_cached, path)
        except OSError:
            continue

    # 抽查范围内全未命中缓存：只试下载前两张 http 候选，耗时由外层总预算截断。
    http_refs = [ref for ref in refs if ref.startswith(('http://', 'https://'))]
    for ref in http_refs[:_BACKGROUND_DOWNLOAD_TRIES]:
        try:
            data = await asyncio.shield(_download_image(ref))
        except Exception as exc:  # noqa: BLE001 - 单张下载失败只换下一张，不影响出图
            logger.debug(f'{LOG_PREFIX} 下载排行背景候选失败: {exc!r}')
            continue
        if data:
            return data
    return None


async def _send_rank_image(
    bot: Bot,
    *,
    title: str,
    subtitle: str,
    rows: Sequence[RankRow],
    me_id: str,
    note: str = '',
    me_name: str = '',
    me_points: int | None = None,
    me_rank: int | None = None,
    me_avatar_source: str = '',
) -> None:
    """把前 N 行渲染成卡片并发送：抓头像 → 排版 → 按通道压缩 → 发送。

    `me_name/me_points/me_rank` 是当前用户自己的成绩，供卡片顶部的个人成绩玻璃卡
    展示——自己不在前 N 名时榜单里没有那一行，只能由调用方传进来；此时再补抓一张
    自己的头像（`me_avatar_source` 是平台上报的头像地址）喂给个人卡，抓不到就由
    渲染层画首字占位圆。
    """
    top = list(rows[:_RANK_LIMIT])
    fetch_rows = list(top)
    if me_id and not any(row.user_id == me_id for row in top):
        # 自己不在榜内：个人成绩卡仍要显示头像，并进同一批并发抓取，不额外拖慢出图。
        fetch_rows.append(RankRow(user_id=me_id, name=me_name, points=0, rank=0, avatar=me_avatar_source))
    # 头像与背景图并排抓：背景只等自己的预算，不会把头像的总耗时再加一遍。
    avatars, background = await asyncio.gather(_fetch_avatars(fetch_rows), _fetch_wife_background())
    entries = [
        RankEntry(
            rank=row.rank,
            name=row.name,
            points=row.points,
            is_me=row.user_id == me_id,
            avatar=avatars.get(row.user_id),
        )
        for row in top
    ]
    data = await run_blocking(
        partial(
            render_rank_card,
            title=title,
            subtitle=subtitle,
            rows=entries,
            footer=_RANK_FOOTER,
            me_note=note,
            me_name=me_name,
            me_points=me_points,
            me_rank=me_rank,
            me_avatar=avatars.get(me_id),
            background=background,
        )
    )
    # 与帮助图同一套判定：官机上压不进上限的图送进上传接口会触发 5 次重试、白等 60 秒，
    # 不如明说这一张没发出来。卡片通常只有几百 KB，这条分支实际不会走到。
    fitted = await _fit_channel_image(data, bot)
    if fitted is None:
        return await _safe_send(bot, '排行图超过了官方机器人能发的体积上限，本次没有发出来~')
    await _safe_send(bot, await _image_message(fitted))


async def _send_points_rank(bot: Bot, ev: Event) -> None:
    """本群榜：群聊校验 → 取成员名单 → 批量取分 → 排序渲染。"""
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
    avatars = {member.user_id: member.avatar for member in members}
    # 自己一定参与统计：成员名单有 60 秒缓存，刚进群发第一条消息时自己可能还不在名单里，
    # 而「我的名次」正是用户第一眼看的那一行。
    names.setdefault(me_id, name_from_event(ev))

    try:
        points = await _get_points_map(names, ev.bot_id)
    except RuntimeError as exc:
        # _get_points_map 已把数据库异常收敛成用户可读的 RuntimeError，直接转达即可。
        return await _safe_send(bot, str(exc))

    rows = _rank_rows(points, names, avatars)
    if not rows:
        return await _safe_send(bot, _empty_hint(daily_points()))

    total = len(rows)
    subtitle = f'本群共 {total} 人上榜' + (f' · 显示前 {_RANK_LIMIT} 名' if total > _RANK_LIMIT else '')
    me_row = next((row for row in rows if row.user_id == me_id), None)
    await _send_rank_image(
        bot,
        title='本群积分排行',
        subtitle=subtitle,
        rows=rows,
        me_id=me_id,
        note=_board_note(rows, me_id, daily_points()),
        me_name=names.get(me_id) or name_from_event(ev),
        me_points=me_row.points if me_row is not None else 0,
        me_rank=me_row.rank if me_row is not None else None,
        me_avatar_source=avatars.get(me_id, ''),
    )


async def _resolve_global_names(user_ids: Sequence[str], me_id: str, ev: Event) -> dict[str, str]:
    """全服榜的展示名：CoreUser 昵称 → 事件（仅自己）→ ID 占位。

    这里不能像本群榜那样读成员名单——上榜的人可能散在别的群，本群名单里根本没有他。
    昵称查询失败时降级为 ID 占位，榜单本身照常出图。
    """
    names: dict[str, str] = {}
    try:
        fetched = await CoreUser.get_names_by_ids(list(user_ids))
    except SQLAlchemyError as exc:
        logger.warning(f'{LOG_PREFIX} 查询全服榜昵称失败: {exc}')
        fetched = {}
    for user_id in user_ids:
        name = usable_name(fetched.get(user_id), user_id)
        if not name and user_id == me_id:
            name = usable_name(name_from_event(ev), user_id)
        names[user_id] = name or placeholder_name(user_id)
    return names


async def _send_global_rank(bot: Bot, ev: Event) -> None:
    """全服总榜：所有群一起排，不依赖本群成员名单。"""
    if not economy_enabled():
        return await _safe_send(bot, '本插件的积分功能已关闭，暂时无法查看排行。')

    try:
        top = await _get_top_points(ev.bot_id, _RANK_LIMIT)
    except RuntimeError as exc:
        return await _safe_send(bot, str(exc))
    if not top:
        return await _safe_send(bot, _empty_hint(daily_points(), scope='全服'))

    me_id = _user_key(ev)
    top_ids = [user_id for user_id, _ in top]
    names = await _resolve_global_names(top_ids, me_id, ev)
    points = dict(top)
    rows = _rank_rows(points, names)

    note = ''
    me_row = next((row for row in rows if row.user_id == me_id), None)
    me_points: int | None = me_row.points if me_row is not None else None
    me_rank: int | None = me_row.rank if me_row is not None else None
    if me_id not in top_ids:
        try:
            balance = await _get_balance(me_id, ev.bot_id)
            me_points = balance
            if balance > 0:
                me_rank = await _count_users_above(ev.bot_id, balance) + 1
                note = _global_note(me_id, top_ids, balance, me_rank, daily_points())
            else:
                note = _global_note(me_id, top_ids, 0, 0, daily_points())
        except RuntimeError as exc:
            # 名次算不出来不该拖累榜单本身：先出榜，底部明说这次取不到名次——
            # 不能让「查询失败」伪装成「你还没有积分」，那会把用户引向错误结论。
            logger.warning(f'{LOG_PREFIX} 计算全服名次失败: {exc}')
            me_points = None
            me_rank = None
            note = '暂时算不出你的名次（查询失败），榜单本身不受影响，稍后再试。'
    me_name = names.get(me_id) or usable_name(name_from_event(ev), me_id) or placeholder_name(me_id)

    await _send_rank_image(
        bot,
        title='全服积分总榜',
        subtitle=f'所有群一起排 · 显示前 {_RANK_LIMIT} 名',
        rows=rows,
        me_id=me_id,
        note=note,
        me_name=me_name,
        me_points=me_points,
        me_rank=me_rank,
    )


@points_view_sv.on_fullmatch(
    ('积分排行', '积分排名', '积分排行榜', '积分榜'),
    block=True,
    to_ai="""查询本群积分排行与自己在本群的名次（只统计当前群成员，图片展示前 20 名）。
    当用户问“积分排行”“积分榜”“谁积分最高”“我排第几”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['查询本群积分排行与自己在本群的名次'],
    aliases=['今日老婆·积分排行', '今日老婆·积分榜'],
)
async def points_rank(bot: Bot, ev: Event) -> None:
    await _send_points_rank(bot, ev)


@points_view_sv.on_fullmatch(
    ('积分总榜', '全服积分排行', '全服总榜', '积分全服榜'),
    block=True,
    to_ai="""查询全服积分总榜：所有群一起排名（图片展示前 20 名）。
    当用户问“全服积分榜”“总榜”“所有群一起排第几”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['查询全服积分总榜（所有群一起排名）'],
    aliases=['今日老婆·积分总榜', '今日老婆·全服总榜'],
)
async def points_global_rank(bot: Bot, ev: Event) -> None:
    await _send_global_rank(bot, ev)


# 「今日老婆 积分排行」与裸命令等价。必须挂子命令 SV 而不是 points_view_sv：带「今日老婆」
# 前缀的写法会先被 priority 更小的子命令 SV 匹配，顺序反了就会被当成参数吞掉。
daily_subcommand_sv.on_fullmatch(
    ('今日老婆 积分排行', '今日老婆 积分排名', '今日老婆 积分榜'),
    block=True,
)(points_rank)

daily_subcommand_sv.on_fullmatch(
    ('今日老婆 积分总榜', '今日老婆 全服总榜', '今日老婆 积分全服榜'),
    block=True,
)(points_global_rank)
