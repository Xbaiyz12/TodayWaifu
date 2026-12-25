"""TodayWaifu divorce commands.

离婚采用「标记记录」而非删除记录：把 ``divorced`` 置位并保留原始抽取结果，
使当天的重复离婚、被抢、被送等判断仍能读到记录本身。若直接删除记录，后续命令将
无法区分「今天没抽过」与「抽过但已离婚」，只能给出错误提示。
"""

from __future__ import annotations

import time

from .favor import penalize_divorce
from .points import _add_points, _get_balance, _spend_points
from .shared import (
    LOG_PREFIX,
    DAILY_HUSBAND_KINDS,
    Bot,
    Event,
    logger,
    _set_card,
    _user_key,
    _safe_send,
    divorce_sv,
    _wife_state,
    _has_active_wife,
    _active_safe_wife,
    _daily_item_title,
    _daily_bucket_name,
    _daily_context_lock,
    _load_daily_context,
    _save_daily_records,
    _find_held_daily_kind,
)
from .constants import DAILY_FAVOR_KINDS, DAILY_MUTEX_WIFE_KINDS, _cfg_int
from .custom_targets import custom_role_target

# 同一语义提供多组命令写法：各平台用户习惯不同（「离婚」「和老婆离婚」「今日老婆离婚」
# 都在实际使用中出现），全部列入匹配集合，避免用户因措辞差异而收不到响应。
DIVORCE_COMMANDS = (
    '离婚',
    '老婆离婚',
    '离婚老婆',
    '今日老婆离婚',
    '和老婆离婚',
    '离婚群友',
    '群友离婚',
    '今日群友离婚',
    '和群友离婚',
)


# 老公/萝莉/正太各自独立成组：其存储桶与展示名不同，不能与老婆命令合并处理。
# 老公按游戏分池后，每个游戏一组词：`异环老公离婚` 只能离异环老公，不能碰鸣潮的记录。
def _husband_divorce_words(kind: str) -> tuple[str, ...]:
    title = _daily_item_title(kind)
    # 游戏名简称（如「白银老公」）同样要能离婚，与「今日白银老公」的写法保持一致
    target = custom_role_target(kind)
    titles = (title, *getattr(target, 'title_aliases', ()))
    return tuple(
        dict.fromkeys(
            word
            for item in titles
            for word in (f'{item}离婚', f'离婚{item}', f'今日{item}离婚', f'和{item}离婚')
        )
    )


HUSBAND_DIVORCE_COMMANDS = tuple(
    dict.fromkeys(('老公离婚', '离婚老公', '今日老公离婚', '和老公离婚', *_husband_divorce_words('husband')))
)
LOLI_DIVORCE_COMMANDS = (
    '萝莉离婚',
    '离婚萝莉',
    '今日萝莉离婚',
    '和萝莉离婚',
)
SHOTA_DIVORCE_COMMANDS = (
    '正太离婚',
    '离婚正太',
    '今日正太离婚',
    '和正太离婚',
)
# 异环与战双只有固定入口，不提供「今日」前缀变体：其标题本身已足够具体。
NTE_DIVORCE_COMMANDS = ('异环老婆离婚', '离婚异环老婆')
PGR_DIVORCE_COMMANDS = ('战双老婆离婚', '离婚战双老婆')
# 终末地与白银之城没有官方图库，但同样需要「不满意就换一个」的出口，
# 否则抽到不想要的角色只能等到次日。白银之城也接受简称「白银」。
ENDFIELD_DIVORCE_COMMANDS = ('终末地老婆离婚', '离婚终末地老婆')
SILVER_DIVORCE_COMMANDS = (
    '白银之城老婆离婚',
    '离婚白银之城老婆',
    '白银老婆离婚',
    '离婚白银老婆',
)


def _divorce_result_name(kind: str, name: str) -> str:
    """把内部记录名称转换为适合用户阅读的离婚结果。

    萝莉与正太的记录名来自角色库，直接回显会得到「已经和今天的萝莉离婚：xxx」，
    与用户实际操作的直觉不符；因此这两类固定展示为类型名，其余类型保留角色名。
    """
    if kind == 'loli':
        return '今日萝莉'
    if kind == 'shota':
        return '今日正太'
    return name


def _sibling_divorce_kinds(kind: str) -> tuple[str, ...]:
    """返回同一性别组内的其它池。

    老婆组与老公组刻意互不影响（可以同时各持一个），因此跨组提示只会让人困惑：
    敲「老公离婚」却被告知「你今天抽的是老婆」，与用户当下的意图无关。
    萝莉/正太不参与分组，返回空交由调用方省略提示。
    """
    if kind in DAILY_HUSBAND_KINDS:
        return DAILY_HUSBAND_KINDS
    # 用互斥集而非 DAILY_WIFE_KINDS 判定显式池范围，保证「一天只能有一个老婆」
    # 的互斥组在任何入口都一致。
    if kind in DAILY_MUTEX_WIFE_KINDS:
        return DAILY_MUTEX_WIFE_KINDS
    return ()


def _divorce_hint(context: dict, user_key: str, kind: str) -> str:
    """本池没有记录时，若同组别的池还持有记录，给出可直接照抄的命令。

    记录本身每日本地零点随分片翻页清空，所以这个提示只在「同一天内管理员改了本群
    默认游戏」的窗口里有意义：早上抽的是原池，下午按新池查自然查不到。这里只做提示，
    不跨池自动离婚——未经用户确认就离掉另一个池里的角色，代价比多敲一句大得多。
    """
    titles: list[str] = []
    for other in _sibling_divorce_kinds(kind):
        if other == kind:
            continue
        record = context.get(_daily_bucket_name(other), {}).get(user_key)
        if not isinstance(record, dict) or not str(record.get('name') or '').strip():
            continue
        # 被抢走/已送出的记录不能再作为离婚对象，与主流程的校验口径保持一致。
        if _wife_state(record) != 'owned':
            continue
        titles.append(_daily_item_title(other))
    if not titles:
        return ''
    # 组内互斥保证正常只有一个，但历史数据或并发写入可能留下多个，全部列出避免误导。
    commands = '、'.join(f'「{title}离婚」' for title in titles)
    return f'\n你今天抽的是{"、".join(titles)}，要离它请发{commands}。'


def _find_owned_daily_kind(context: dict, user_key: str, kind: str) -> str:
    """在同一性别组内找出用户当天真正持有的那个池；找不到时原样返回。

    裸词「离婚」必须能离掉当天任意一个老婆：老婆组内互斥、一天最多一个，所以按组
    查找不会离错人。不这样做的话，管理员同一天改过本群默认游戏，用户就离不掉自己
    上午抽到的那个老婆，只能去猜该敲哪个游戏名的写法。

    判定逻辑放在 `daily_store`，与「抢/送老公」共用同一份口径：三处命令都需要
    「按用户实际持有的池解析」，各自实现一份迟早会在互斥规则上分叉。
    """
    return _find_held_daily_kind(context, user_key, kind)


async def _send_divorce(bot: Bot, ev: Event, kind: str, scan_group: bool = False) -> None:
    user_key = _user_key(ev)
    # 展示名统一走类型元数据：老公按游戏分池后，这里若继续用写死的字典，
    # 新增的「异环老公」等键会直接 KeyError，整条离婚命令无响应。
    title = _daily_item_title(kind)
    logger.info(f'{LOG_PREFIX} 用户 {ev.user_id} 在群 {ev.group_id or "direct"} 发起{title}离婚')

    response: str | None = None
    result_name = ''
    divorced_role_name = ''
    # 读取、校验与写回必须在同一把上下文锁内完成。若在锁外读取、锁内仅写回，
    # 两个并发离婚请求会各自读到「未离婚」并先后写盘，用户收到两次成功提示，
    # 且第二次写入基于已过期的快照，可能覆盖期间发生的抢/送结果。
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        cmd_text = str(getattr(ev, 'command', '') or getattr(ev, 'text', '') or getattr(ev, 'raw_text', '')).strip()
        is_member_cmd = kind == 'wife' and '群友' in cmd_text
        # 裸词离婚（「离婚」「老婆离婚」）按组查找当天真正持有的老婆：用户同一天可能
        # 先抽了鸣潮、之后管理员把本群默认改成终末地，此时按默认池查会误报「没有」。
        # 群友命令不参与：它的目标在 marry_members，与老婆池无关。
        if scan_group and not is_member_cmd:
            held_kind = _find_owned_daily_kind(context, user_key, kind)
            if held_kind != kind:
                kind = held_kind
                title = _daily_item_title(kind)
        bucket_name = _daily_bucket_name(kind)
        bucket = context[bucket_name]
        record = bucket.get(user_key)
        # 补偿老婆另存于 safe_wives；旧记录仅用于保留被抢历史，不能作为离婚对象。
        if kind == 'wife' and isinstance(record, dict) and record.get('stolen_by'):
            safe_record = context['safe_wives'].get(user_key)
            if isinstance(safe_record, dict) and str(safe_record.get('name') or '').strip():
                bucket_name = 'safe_wives'
                record = safe_record
        if is_member_cmd:
            marry_record = context.get('marry_members', {}).get(user_key)
            if isinstance(marry_record, dict) and str(marry_record.get('name') or '').strip():
                bucket_name = 'marry_members'
                record = marry_record
                item_title = '群友'
            elif isinstance(record, dict) and record.get('record_type') == 'member':
                item_title = '群友'
            else:
                item_title = '群友'
                record = None
        else:
            if kind == 'wife' and (
                not isinstance(record, dict)
                or not str(record.get('name') or '').strip()
                or bool(record.get('divorced'))
            ):
                marry_record = context.get('marry_members', {}).get(user_key)
                if (
                    isinstance(marry_record, dict)
                    and str(marry_record.get('name') or '').strip()
                    and not marry_record.get('divorced')
                ):
                    bucket_name = 'marry_members'
                    record = marry_record
            # 群友记录的展示名固定为「群友」：其 name 是具体群昵称，回显会暴露他人昵称。
            item_title = (
                '群友'
                if bucket_name == 'marry_members'
                or (isinstance(record, dict) and record.get('record_type') == 'member')
                else title
            )
        # 状态校验与写入同处锁内，因此这里读到的 record 就是写回时依据的最新状态。
        if not isinstance(record, dict) or not str(record.get('name') or '').strip():
            response = f'你今天没有可以离婚的{item_title}。' + _divorce_hint(context, user_key, kind)
        elif record.get('divorced'):
            # 已离婚时不再写盘：避免无意义的磁盘写入与 mtime 抖动。
            response = f'你今天已经和{item_title}离婚了。'
        elif _wife_state(record) != 'owned':
            response = f'你今天没有可以离婚的{item_title}。'
        else:
            # 复制后再改：原 record 可能仍被上下文缓存中的其它引用持有，
            # 就地修改会让未持锁的读取方看到半成品状态。
            updated_record = dict(record)
            updated_record['divorced'] = True
            # 记录离婚时刻，供后续按时间判断记录是否属于今天。
            updated_record['divorced_at'] = int(time.time())
            await _save_daily_records(ev, [(bucket_name, user_key, updated_record)])
            result_name = _divorce_result_name(kind, str(record['name']))
            # 好感度用原始角色名作键，不能用展示名（萝莉/正太会被改写成类型名）。
            divorced_role_name = str(record['name'])

    # 消息发送放在锁外：网络往返耗时不可控，持锁发送会阻塞同上下文的所有命令
    # （包括抽卡与赠送），把这些请求一起拖慢。
    if result_name:
        # 锁定保护绑定在「当前这段婚姻」上，离婚后应随之失效，不能延续到新抽到的老婆。
        await _set_card(ev, user_key, 'locked', False)
        # 离婚让该角色对提出者降好感；只有带角色名的条目才计入，萝莉/正太/群友不参与。
        if kind in DAILY_FAVOR_KINDS and divorced_role_name:
            await penalize_divorce(user_key, ev.bot_id, divorced_role_name)
    if response is not None:
        return await _safe_send(bot, response)
    await _safe_send(bot, f'已经和今天的{item_title}离婚：{result_name}。')


@divorce_sv.on_fullmatch(
    DIVORCE_COMMANDS,
    block=True,
    to_ai="""结束当前用户今天的老婆婚姻关系。
    “离婚”默认表示离婚老婆，也可以使用老婆离婚等同义命令。
    Args:
        text: 无需参数，留空。
    """,
    covers=['结束今日老婆婚姻关系'],
    aliases=['今日老婆·离婚', '今日老婆·和老婆离婚'],
)
async def divorce_wife(bot: Bot, ev: Event) -> None:
    # 裸词「离婚」离掉当天持有的那一个老婆，无论它来自哪个游戏池：组内互斥保证
    # 一天最多一个，因此不存在「离错人」的可能，也不需要用户先猜群默认是哪个游戏。
    await _send_divorce(bot, ev, 'wife', scan_group=True)


@divorce_sv.on_fullmatch(
    HUSBAND_DIVORCE_COMMANDS,
    block=True,
    to_ai="""结束当前用户今天的老公婚姻关系。
    当用户说“跟老公离婚”“老公离婚”“离婚老公”时调用。
    不带游戏名的写法会离掉当天实际持有的那个老公（不分游戏）；要指定游戏用“异环老公离婚”这类写法。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日老公婚姻关系（裸词离掉当天实际持有的老公）'],
    aliases=['今日老婆·和老公离婚', '今日老婆·老公离婚'],
)
async def divorce_husband(bot: Bot, ev: Event) -> None:
    # 裸词「老公离婚」与「抢老公」「送老公」同一口径：离掉当天实际持有的那一个老公。
    # 组内互斥（一人一天最多一个老公）保证不会离错；只按本群默认游戏查的话，
    # 管理员当天改过默认游戏，用户就离不掉上午抽到的那个，还得猜该敲哪个游戏名。
    # 显式写法（「异环老公离婚」）仍只认自己那个池。
    from .daily import husband_target_for_event

    await _send_divorce(bot, ev, husband_target_for_event(ev, str(getattr(ev, 'command', '') or '')), scan_group=True)


@divorce_sv.on_fullmatch(
    _husband_divorce_words('nte_husband'),
    block=True,
    to_ai="""结束当前用户今天的异环老公关系。
    当用户说“异环老公离婚”“离婚异环老公”时调用。
    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日异环老公关系'],
    aliases=['今日老婆·异环老公离婚'],
)
async def divorce_nte_husband(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'nte_husband')


@divorce_sv.on_fullmatch(
    _husband_divorce_words('pgr_husband'),
    block=True,
    to_ai="""结束当前用户今天的战双老公关系。
    当用户说“战双老公离婚”“离婚战双老公”时调用。
    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日战双老公关系'],
    aliases=['今日老婆·战双老公离婚'],
)
async def divorce_pgr_husband(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'pgr_husband')


@divorce_sv.on_fullmatch(
    _husband_divorce_words('endfield_husband'),
    block=True,
    to_ai="""结束当前用户今天的终末地老公关系。
    当用户说“终末地老公离婚”“离婚终末地老公”时调用。
    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日终末地老公关系'],
    aliases=['今日老婆·终末地老公离婚'],
)
async def divorce_endfield_husband(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'endfield_husband')


@divorce_sv.on_fullmatch(
    _husband_divorce_words('silver_husband'),
    block=True,
    to_ai="""结束当前用户今天的白银之城老公关系。
    当用户说“白银之城老公离婚”“离婚白银之城老公”时调用。
    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日白银之城老公关系'],
    aliases=['今日老婆·白银之城老公离婚'],
)
async def divorce_silver_husband(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'silver_husband')


@divorce_sv.on_fullmatch(
    LOLI_DIVORCE_COMMANDS,
    block=True,
    to_ai="""结束当前用户今天的萝莉关系。
    当用户说“跟萝莉离婚”“萝莉离婚”“离婚萝莉”时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日萝莉关系'],
    aliases=['今日老婆·和萝莉离婚', '今日老婆·萝莉离婚'],
)
async def divorce_loli(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'loli')


@divorce_sv.on_fullmatch(
    SHOTA_DIVORCE_COMMANDS,
    block=True,
    to_ai="""结束当前用户今天的正太关系。
    当用户说“跟正太离婚”“正太离婚”“离婚正太”时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日正太关系'],
    aliases=['今日老婆·和正太离婚', '今日老婆·正太离婚'],
)
async def divorce_shota(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'shota')


@divorce_sv.on_fullmatch(
    NTE_DIVORCE_COMMANDS,
    block=True,
    to_ai="""结束当前用户今天的异环老婆婚姻关系。
    当用户说“异环老婆离婚”“离婚异环老婆”时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日异环老婆婚姻关系'],
    aliases=['今日老婆·异环老婆离婚'],
)
async def divorce_nte(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'nte')


@divorce_sv.on_fullmatch(
    PGR_DIVORCE_COMMANDS,
    block=True,
    to_ai="""结束当前用户今天的战双老婆婚姻关系。
    当用户说“战双老婆离婚”“离婚战双老婆”时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日战双老婆婚姻关系'],
    aliases=['今日老婆·战双老婆离婚'],
)
async def divorce_pgr(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'pgr')


@divorce_sv.on_fullmatch(
    ENDFIELD_DIVORCE_COMMANDS,
    block=True,
    to_ai="""结束当前用户今天的终末地老婆婚姻关系。
    当用户说“终末地老婆离婚”“离婚终末地老婆”时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日终末地老婆婚姻关系'],
    aliases=['今日老婆·终末地老婆离婚'],
)
async def divorce_endfield(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'endfield')


@divorce_sv.on_fullmatch(
    SILVER_DIVORCE_COMMANDS,
    block=True,
    to_ai="""结束当前用户今天的白银之城老婆婚姻关系。
    当用户说“白银之城老婆离婚”“离婚白银之城老婆”时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['结束今日白银之城老婆婚姻关系'],
    aliases=['今日老婆·白银之城老婆离婚'],
)
async def divorce_silver(bot: Bot, ev: Event) -> None:
    await _send_divorce(bot, ev, 'silver')


# ── 换老婆（扣除积分，直接替换当前老婆并重新抽取） ──────────────────────────

# 缺省消耗；实际取值由配置 DailyWifeRerollCost 决定。
_REROLL_COST = 10


def _reroll_cost() -> int:
    """换老婆消耗；非法配置回落到 _REROLL_COST。"""
    try:
        return _cfg_int('DailyWifeRerollCost', _REROLL_COST)
    except (TypeError, ValueError):
        return _REROLL_COST


REROLL_COMMANDS = ('换老婆', '换今日老婆', '重新抽老婆', '换个老婆')


async def _send_reroll_wife(bot: Bot, ev: Event) -> None:
    """换老婆：删当前记录 + 扣积分 + 重抽。

    「当前记录」可能是任意一个老婆池（鸣潮/异环/战双/终末地/白银之城）里的那条，
    也可能是被抢后补偿到 ``safe_wives`` 的那条。两个坑都不能踩：只查
    ``_daily_bucket_name('wife')`` 会把其它游戏的老婆判成「今天还没有老婆」；
    只按默认池重抽则会把用户从别的游戏换回鸣潮，换出来的不是他正在持有的那一池。
    跨池互斥保证老婆组内最多一个池命中，因此按持有池删除、再按同一池重抽即可。

    校验分两段：锁外先做「有没有老婆 / 候选池是否可用 / 余额是否足够」的快速判定与扣费，
    锁内再复核一次状态才真正删除。复核不可省略——扣费与删除之间的窗口足够让老婆被抢走
    或被送出，此时删除会抹掉留痕并绕过补偿重抽的限制。
    """
    from .pgr import _send_daily_pgr_wife
    from .daily import _send_daily_wife
    from .shared import _filter_by_mode, _load_candidates

    user_key = _user_key(ev)
    context = await _load_daily_context(ev)
    # 补偿老婆由 _find_held_daily_kind 归回鸣潮池；没持有时回落 'wife'，由下面按「没有老婆」拦截。
    target_kind = _find_held_daily_kind(context, user_key, 'wife')
    bucket = _daily_bucket_name(target_kind)
    current = context[bucket].get(user_key)
    safe_current = _active_safe_wife(context, user_key)

    held = _has_active_wife(current)
    if not held and safe_current is None:
        return await _safe_send(bot, '你今天还没有老婆，先抽一个再换吧～')

    # 候选池为空时重抽必然失败，必须先拦在扣费之前，否则用户既扣分又丢老婆。
    candidates, error = await _load_candidates(target_kind)
    if error or not candidates or not _filter_by_mode(candidates, target_kind):
        return await _safe_send(bot, error or '现在没有可用的老婆角色，稍后再试试吧～')

    try:
        balance = await _get_balance(ev.user_id, ev.bot_id)
    except RuntimeError as exc:
        return await _safe_send(bot, str(exc))

    if balance < _reroll_cost():
        return await _safe_send(bot, f'积分不够哦，换老婆需要 {_reroll_cost()} 分，你还有 {balance} 分。')

    spent = await _spend_points(ev.user_id, ev.bot_id, _reroll_cost())
    if not spent:
        return await _safe_send(bot, '兑换失败，积分可能刚刚被用掉了，稍后再试试。')

    # 删记录必须在锁内复核：从扣费到这里之间，老婆可能已被抢走、送出或离婚。直接删除会
    # 连带抹掉 stolen_by 之类的留痕，等于让被抢的人花积分洗掉「被抢」状态再抽一个全新的，
    # 绕过补偿重抽的限制。复核不通过时把积分退回，用户不会为一次没生效的操作付费。
    removed = False
    redraw_kind = target_kind
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        # 锁内重新解析持有池：扣费到这里的窗口里状态可能已被抢/送/离婚改写，
        # 按最新状态定位要删的那条，不能用锁外读到的旧池子。
        held_kind = _find_held_daily_kind(context, user_key, 'wife')
        lock_bucket = _daily_bucket_name(held_kind)
        current = context[lock_bucket].get(user_key)
        safe_current = _active_safe_wife(context, user_key)
        held = isinstance(current, dict) and bool(current.get('name')) and _wife_state(current) == 'owned'
        if held or safe_current is not None:
            # 删除记录而非标记离婚，使 _send_daily_wife 走新建分支。
            deletes: list[tuple[str, str]] = [(lock_bucket, user_key)]
            if safe_current is not None:
                # 补偿老婆要连同「被抢」的旧记录一起清掉：只删 safe_wives 的话，重抽仍会
                # 命中补偿分支，用户花了积分换来的又是一个「(补)」，白花钱。
                deletes.append(('safe_wives', user_key))
            await _save_daily_records(ev, [], deletes=deletes)
            removed = True
            redraw_kind = held_kind

    if not removed:
        await _add_points(ev.user_id, ev.bot_id, _reroll_cost())
        return await _safe_send(bot, '老婆状态刚刚发生变化，换老婆未生效，积分已退回～')

    # 锁定状态跟随旧老婆失效：否则新抽到的老婆会在同一天免费继承保护。
    await _set_card(ev, user_key, 'locked', False)

    await _safe_send(bot, f'已消耗 {_reroll_cost()} 积分，正在为你重新抽取老婆…')
    if redraw_kind == 'pgr':
        # 战双有独立的抽取、图片发送与文案链路，不能走 _send_daily_wife
        await _send_daily_pgr_wife(bot, ev, '')
    else:
        await _send_daily_wife(bot, ev, redraw_kind)


@divorce_sv.on_fullmatch(
    REROLL_COMMANDS,
    block=True,
    to_ai="""消耗积分删除当前老婆并重新抽取（消耗量见配置「换老婆消耗积分」）。
    当用户说“换老婆”“重新抽老婆”时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['消耗积分重新抽取今日老婆'],
    aliases=['今日老婆·换老婆', '今日老婆·重新抽老婆'],
)
async def reroll_wife(bot: Bot, ev: Event) -> None:
    await _send_reroll_wife(bot, ev)
