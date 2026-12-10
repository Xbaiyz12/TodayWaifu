"""抢夺他人今日老婆/老公/萝莉/正太：按功能元数据配置概率，并原子地完成归属转移。

四种条目共用一条实现：功能差异全部来自 `_daily_kind_metadata(kind)`，因此新增条目只需补齐
元数据，无需复制判定与转移逻辑。校验、记次、转移归属、落库在同一把每日上下文锁内串行执行，
使「失败也消耗当日次数」与「成功才发生归属转移」两个约束在并发下都成立。
"""

from __future__ import annotations

import random

from .favor import (
    FAVOR_BASELINE,
    ROB_FAVOR_LOSS,
    ROB_FAVOR_LOSS_FAILED,
    FavorDefense,
    penalize_rob,
    favor_defense,
    get_role_favor,
)
from .points import _add_points, _get_balance, _spend_points
from .shared import (
    LOG_PREFIX,
    DAILY_HUSBAND_KINDS,
    Bot,
    Event,
    WifeRecord,
    RoleCandidate,
    _cfg,
    logger,
    rob_sv,
    _cfg_bool,
    _has_card,
    _user_key,
    _is_master,
    _safe_send,
    _wife_state,
    _get_card_state,
    _record_to_dict,
    name_from_event,
    _cfg_probability,
    _group_held_kind,
    _has_active_wife,
    _daily_item_title,
    _record_from_dict,
    _daily_bucket_name,
    _husband_available,
    _daily_context_lock,
    _load_daily_context,
    _save_daily_context,
    _save_daily_records,
    _daily_kind_metadata,
    _is_untouchable_wife,
    _send_daily_result_image,
    _get_event_target_user_id,
    _get_existing_daily_record,
)
from .payloads import RoleRecordValue
from .constants import DAILY_FAVOR_KINDS, _cfg_int, _daily_pool_label


def _rob_enabled(kind: str) -> bool:
    # 开关键由元数据提供：各条目可独立关闭，缺省为开启
    return _cfg_bool(_daily_kind_metadata(kind).rob_enabled_key, True)


def _rob_available(kind: str) -> bool:
    """抢夺是否可用：老公组还要额外看「今日老公」总开关。

    五个游戏池共用同一个开关——玩家开的是「抢老公」这件事，不是某个作品的男角色。
    """
    if kind in DAILY_HUSBAND_KINDS and not _husband_available():
        return False
    return _rob_enabled(kind)


# 配置缺失或非法时的兜底成功率，与 config_default 的缺省值保持一致（50%）。
_ROB_DEFAULT_RATE = 0.5


def _rob_success_rate(kind: str) -> float:
    # 概率经 _cfg_probability 夹取到 [0, 1]，非法配置回落缺省值而不抛错
    metadata = _daily_kind_metadata(kind)
    return _cfg_probability(metadata.rob_success_rate_key, _ROB_DEFAULT_RATE)


def _rob_success_template(kind: str) -> str:
    # 配置为空时退回元数据自带文案：空模板会让成功提示缺失关键信息（角色名与目标）
    metadata = _daily_kind_metadata(kind)
    return str(_cfg(metadata.rob_success_key) or metadata.rob_success_default)


def _is_rob_protected(user_id: str) -> bool:
    # 名单来自全局配置，可能是列表，也可能是控制台保存的逗号/空格分隔文本；
    # 两种形态都归一成去空白后的精确值集合，避免 "123 " 与 "123" 被当成两人。
    configured = _cfg('DailyWifeRobProtectedUsers')
    if isinstance(configured, (list, tuple, set)):
        values = configured
    else:
        values = str(configured or '').replace(',', ' ').split()
    return str(user_id).strip() in {str(value).strip() for value in values if str(value).strip()}


def _build_rob_success_text(role: RoleCandidate, target_user_id: str, kind: str) -> str:
    # 模板变量由元数据约定：{name} 角色名、{role_id} 标识、{target} 被抢用户 ID、
    # {title} 展示名（老公组会带游戏名，例如「异环老公」）。
    template = _rob_success_template(kind)
    return template.format(
        name=role.name,
        role_id='/'.join(role.role_ids),
        target=target_user_id,
        title=_daily_item_title(kind),
    )


def _rob_attempt_key(kind: str, user_id: str) -> str:
    # wife 沿用裸用户 ID：历史记录里已存在该键，改名会让升级当天的次数限制失效。
    # 老公组按组计数：每天 3 次「抢老公」的额度属于这件事本身，不按游戏各给一份，
    # 否则换着池子抢就能绕过上限。
    group = 'husband' if kind in DAILY_HUSBAND_KINDS else kind
    return user_id if group == 'wife' else f'{group}:{user_id}'


async def _send_rob_result_image(
    bot: Bot,
    role: RoleCandidate,
    image: str,
    text: str,
    user_id: str,
    is_group: bool,
    kind: str,
) -> None:
    # 必须经由共享发送器：由它统一完成图片下载、压缩与 AI 摘要注入，绕过则各条目表现不一致
    await _send_daily_result_image(bot, role, image, text, user_id, is_group, kind)


# 实际成功率的上下限：避免好感极端时算出负数（永远抢不到）或必中。
_ROB_MIN_RATE = 0.05
_ROB_MAX_RATE = 0.95


def _rob_effective_rate(kind: str, defense: FavorDefense | None = None) -> float:
    """实际成功率 = 基础成功率 + 好感度档位带来的修正，夹在 [5%, 95%]。

    修正方向由 `FavorDefense.rate_delta` 给出：负数是角色舍不得走（更难抢），
    正数是角色对当前持有者好感偏低（更好抢），两端都只到 ±20%。`defense=None` 用于萝莉/正太
    这类没有具体角色、也就不存在好感度的条目——不能因为「默认 80」误加任何修正。
    """
    rate = _rob_success_rate(kind)
    if defense is not None:
        rate += defense.rate_delta
    return max(_ROB_MIN_RATE, min(_ROB_MAX_RATE, rate))


def _build_rob_failed_text(
    title: str,
    kind: str,
    role_name: str,
    defense: FavorDefense | None,
    rate: float,
) -> str:
    """抢夺失败的提示：先给结论，再用「基础 → 实际」两个数说清防御做了什么。

    旧文案写成「好感加成 −20%（ta更难抢了）」，一个负号同时表达了方向与倒霉，
    玩家看不出这是被削弱还是被加强。现在只呈现三样东西：对方处于哪个防御档、
    这次的成功率从多少变成多少、以及差额本身。
    """
    lines = [f'这次没抢到{title}，下次再试试吧~']
    if not role_name or defense is None:
        return '\n'.join(lines)

    base = _rob_success_rate(kind)
    lines.append(f'「{role_name}」{defense.summary}')
    if defense.rate_delta < 0:
        effect = f'角色舍不得走，挡掉了 {abs(defense.rate_delta):.0%}'
    elif defense.rate_delta > 0:
        effect = f'角色对ta没什么留恋，多给了你 {defense.rate_delta:.0%}'
    else:
        # 基准档（80）单独成句：不写「50% → 50%」，避免玩家以为是换算出了错
        lines.append(f'这次的成功率：{base:.0%}（好感度正好是基准 80，不加不减）')
        return '\n'.join(lines)
    lines.append(f'这次的成功率：{base:.0%} → {rate:.0%}（{effect}）')
    return '\n'.join(lines)


async def _send_rob_daily(
    bot: Bot,
    ev: Event,
    kind: str = 'wife',
    force: bool = False,
    prepaid: int = 0,
) -> None:
    """抢夺入口；`prepaid` 是「再抢」在调用前已经扣掉的积分。

    真正的流程在 `_rob_daily_attempt`，它返回「是否真的发起了一次抢夺」。之所以拆开：
    「再抢」是先扣费再进来，若中途在任一前置校验上被拦下（目标已离婚、自己被保护、
    丈夫功能关闭……）就必须把这笔分退回去，否则用户每次点「再抢」都可能白掉 100 分。
    """
    attempted = await _rob_daily_attempt(bot, ev, kind, force)
    if not attempted and prepaid > 0:
        await _add_points(ev.user_id, ev.bot_id, prepaid)


async def _rob_daily_attempt(bot: Bot, ev: Event, kind: str = 'wife', force: bool = False) -> bool:
    # 老公按游戏分池，但玩家只有「抢老公」一句命令：解析出对方实际持有的池之前，
    # 一律称「老公」，避免先报一个错误的游戏名。
    title = _daily_pool_label(kind)
    # 老公的夺取能力跟随「今日老公」功能开关：该功能未启用时不存在可抢的目标
    if not _rob_available(kind):
        return False
    logger.info(f'{LOG_PREFIX} 用户 {ev.user_id} 在群 {ev.group_id or "direct"} 发起抢{title}')

    target_user_id = _get_event_target_user_id(ev)
    # 解析失败时提示用户显式指定目标，而不是回退到发送者本人：否则会变成自己抢自己，
    # 或把目标错判为发起者
    if not target_user_id:
        await _safe_send(
            bot,
            f'要抢谁的{title}？请艾特对方，或在命令后面写对方 QQ。\n'
            'QQ 官方机器人等没有 QQ 号的平台，可直接粘贴对方的用户 ID。',
        )
        return False

    # 保护名单在读取目标记录之前短路：被保护用户既不会被抢，也不暴露其当天记录
    if _is_rob_protected(target_user_id):
        await _safe_send(bot, f'该用户受到保护，不能抢夺{title}~')
        return False

    robber_id = _user_key(ev)
    if target_user_id == robber_id:
        await _safe_send(bot, f'自己抢自己的{title}也太奇怪了吧！')
        return False

    # 老公组：真正要抢的是「对方今天持有的那一个」池。组内互斥保证最多一个，
    # 所以扫描不会抢错；不扫描的话，固定按鸣潮池查会在对方抽到异环老公时误报「没有」。
    # 这里只是锁外预读，锁内会基于最新快照重做。
    if kind in DAILY_HUSBAND_KINDS:
        held_kind = _group_held_kind(await _load_daily_context(ev), _user_key(ev, target_user_id), kind)
        if held_kind:
            kind = held_kind
            title = _daily_item_title(kind)

    # 预先读取目标记录仅为快速失败：真正的归属校验在锁内重做，此处的结果不作为判定依据
    target_record = await _get_existing_daily_record(ev, target_user_id, kind)
    if target_record is None:
        await _safe_send(bot, f'对方今天还没有{title}呢~')
        return False

    # 好感度也在锁外预读：它只是概率修正因子，若为它把一次数据库往返塞进临界区，
    # 同群的抽卡/赠送/离婚都会跟着排在这一步后面。锁内若发现目标已换角色，
    # 就按无修正处理，不为了补齐这个数字再进一次数据库。
    pre_role_name = str(getattr(target_record, 'name', '') or '')
    pre_favor = 0
    if kind in DAILY_FAVOR_KINDS and pre_role_name:
        pre_favor = await get_role_favor(target_user_id, ev.bot_id, pre_role_name)

    # 第 2、3 次抢同一类目标要扣积分；校验与扣费都在锁外，避免持锁做数据库往返。
    is_master = _is_master(ev)
    charged = 0
    if not is_master and not force:
        pre_context = await _load_daily_context(ev)
        pre_attempts = pre_context.get('rob_attempts') or {}
        pre_used = int(pre_attempts.get(_rob_attempt_key(kind, robber_id)) or 0)
        if pre_used == 0 and kind == 'wife' and pre_attempts.get(robber_id) is True:
            pre_used = 1
        if pre_used > 0:
            # 次数已满时先拒绝，避免扣了再退的无谓往返。
            if pre_used >= _rob_daily_limit():
                await _safe_send(
                    bot,
                    f'今天已经抢过 {pre_used} 次{title}啦，每天最多 {_rob_daily_limit()} 次，明天再来吧~',
                )
                return False
            try:
                balance = await _get_balance(ev.user_id, ev.bot_id)
            except RuntimeError as exc:
                await _safe_send(bot, str(exc))
                return False
            if balance < _rob_cost():
                await _safe_send(
                    bot,
                    f'今天第 {pre_used + 1} 次抢{title}需要 {_rob_cost()} 积分，你只有 {balance} 分~',
                )
                return False
            if not await _spend_points(ev.user_id, ev.bot_id, _rob_cost()):
                await _safe_send(bot, '积分可能刚刚被用掉了，稍后再试试~')
                return False
            charged = _rob_cost()

    # 读-改-写全程持锁：校验、记次数、转移归属、落库串行执行。若拆成多段临界区，并发的两次
    # 抢夺可能都通过校验，导致同一记录被转移给两个人，或次数被重复消耗。
    refusal: str | None = None
    rob_failed = False
    stolen_record: WifeRecord | None = None
    # 失败时展示「角色对被抢者」的好感度档位与最终成功率；None 表示该条目没有好感度。
    failed_defense: FavorDefense | None = None
    failed_role_name = ''
    effective_rate = 0.0
    # 好感度惩罚要在锁外写入，这里先记下本次该罚谁、罚多少。
    penalty_role_name = ''
    penalty_loss = 0
    updates: list[tuple[str, str, RoleRecordValue | bool | None]] = []
    # 「本次是否真的掷了骰子」：早退路径（次数用尽/余额不足/目标不合格……）都没动手，
    # 调用方据此把预扣的积分退回；一旦进锁并把次数记上，就是一次已消耗的尝试，成败都不退。
    # 必须显式返回它而不能靠 None——None 在调用方同样是假值，会把成功也判成「没发起」。
    rolled = False
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        target_key = _user_key(ev, target_user_id)
        # 锁内按最新快照重新解析目标持有的池：等待期间对方可能已经离婚重抽到另一个游戏。
        # 解析不出具体池时保留原 kind，让下面的校验给出「今天还没有」而不是抛错。
        if kind in DAILY_HUSBAND_KINDS:
            held_kind = _group_held_kind(context, target_key, kind)
            if held_kind:
                kind = held_kind
                title = _daily_item_title(kind)
        bucket = _daily_bucket_name(kind)
        target_data = context[bucket].get(target_key)
        # 锁内重建记录：锁外预读的 target_record 只是快速失败用，期间目标可能已换人。
        locked_source = _record_from_dict(target_data) if isinstance(target_data, dict) else None

        # 拒绝原因按优先级互斥判定：条件互不重叠，一旦命中即短路，避免同时消耗次数
        if _wife_state(target_data) != 'owned':
            refusal = f'对方的{title}已经不在身边了，抢不到了哦~'
        elif locked_source is None:
            refusal = f'对方的{title}已经不在身边了，抢不到了哦~'
        elif _is_untouchable_wife(target_data):
            # 只有别人送的与补偿记录不参与抢夺：抢来的记录可以继续被抢，
            # 否则群里第一个抢到的人能长期占坑，一条记录再也不流动
            refusal = f'对方这个{title}是别人送的，抢不动哦~'
        elif _has_card(context, target_key, 'locked'):
            # 锁定老婆：目标消耗 50 积分激活后，今日内无法被抢夺，优先级高于抢劫本身。
            # 不消耗抢方当日次数——这是目标方付费购买的保护，不应让抢方付出代价。
            refusal = f'对方的{title}已经锁定了，今天抢不动哦~'
        elif not _has_active_wife(target_data):
            refusal = f'对方今天还没有{title}呢~'

        # 抢方必须处于无有效条目的状态：抢与被抢互斥，防止用抢夺替换自己已有的名额。
        # 分组类型要在整组内查——只看当前池的话，持有异环老公的人能再抢一个鸣潮老公，
        # 一人一天两个老公的漏洞就是这么来的。
        if refusal is None:
            held_own_kind = _group_held_kind(context, robber_id, kind)
            if held_own_kind:
                refusal = f'你今天已经有{_daily_item_title(held_own_kind)}了，先离婚再抢吧~'
            elif _has_active_wife(context[bucket].get(robber_id)):
                refusal = f'你今天已经有{title}了，先离婚再抢吧~'

        if refusal is None:
            attempts = context.setdefault('rob_attempts', {})
            is_master = _is_master(ev)
            attempt_key = _rob_attempt_key(kind, robber_id)
            # 每日免费 1 次 + 付费 2 次，共 3 次；付费次数在锁外扣积分后再进入本函数。
            # 兼容读取 wife 的旧键：升级前写入的裸用户 ID 记录仍需生效，否则当天限制被重置。
            used = int(attempts.get(attempt_key) or 0)
            if used == 0 and kind == 'wife' and attempts.get(robber_id) is True:
                used = 1
            if not is_master and not force and used >= _rob_daily_limit():
                logger.info(f'{LOG_PREFIX} 用户 {robber_id} 今天抢{title}次数已用尽')
                refusal = f'今天已经抢过 {used} 次{title}啦，每天最多 {_rob_daily_limit()} 次，明天再来吧~'

        if refusal is None:
            rolled = True
            # 次数在判定成败之前记入：失败同样消耗当日次数，否则可以反复尝试直到成功
            if not is_master:
                updates.append(('rob_attempts', attempt_key, used + 1))
            # 萝莉/正太没有具体角色，也就没有好感度：defense 保持 None，不加任何修正。
            defense: FavorDefense | None = None
            if kind in DAILY_FAVOR_KINDS:
                # 锁外预读的好感度只对同一个角色有效：等待期间换了人就按基线处理，
                # 传 0 会落到最低档、把成功率反而抬高 20%，与「无信息」的本意相反。
                favor = pre_favor if locked_source.name == pre_role_name else FAVOR_BASELINE
                defense = favor_defense(favor)
                failed_defense = defense
                failed_role_name = locked_source.name
                # 被抢的角色对抢夺者降好感，成败都掉：动手来抢本身就让角色不快。
                # 罚多重取决于成败，故先记角色、结果出来后再定额度，写入放到锁外。
                penalty_role_name = locked_source.name
            effective_rate = _rob_effective_rate(kind, defense)
            if random.random() >= effective_rate:
                logger.info(f'{LOG_PREFIX} 用户 {robber_id} 抢 {target_user_id} 的{title}失败')
                rob_failed = True
            else:
                logger.info(f'{LOG_PREFIX} 用户 {robber_id} 成功抢走 {target_user_id} 的{title}')
                robbed_record = _record_to_dict(locked_source, ev, robber_id)
                # 标记来源：抢来的记录据此被判定为二手（送人要加钱），但仍可被再次抢走；
                # 这里覆盖掉上一手的 stolen_from，留痕只指向「本次从谁手里抢来」
                robbed_record['stolen_from'] = target_user_id
                # 展示/回执都用锁内这份记录，避免与锁外预读不一致
                stolen_record = locked_source
                updates.append((bucket, robber_id, robbed_record))
                target_update = context[bucket].get(target_key)
                if isinstance(target_update, dict):
                    # 仅为原持有者补写失主标记：记录本体保留，使对方仍能看到当天的历史留痕
                    target_update = dict(target_update)
                    target_update['stolen_by'] = robber_id
                    target_update['stolen_by_name'] = name_from_event(ev, robber_id)
                    updates.append((bucket, target_key, target_update))

            # 成功时罚更重（角色已被强行带走），失败时轻一些
            if defense is not None:
                penalty_loss = ROB_FAVOR_LOSS_FAILED if rob_failed else ROB_FAVOR_LOSS

            # 成败与记次在同一批次落库：分两次提交时中途失败会留下「次数已扣但归属未变」的
            # 不一致状态
            await _save_daily_records(ev, updates)

    # 好感度惩罚在锁外写入：它与归属转移不要求原子（漏记一次只会让该角色以后更好抢），
    # 但留在临界区里会把这笔数据库写入摊到同群所有命令的等待时间上。
    # penalty_note 要拼进出图文案：抢夺只扣好感、不发每日奖励（那项只属于今日老婆）。
    penalty_note = ''
    if penalty_role_name and penalty_loss:
        favor_after = await penalize_rob(robber_id, ev.bot_id, penalty_role_name, penalty_loss)
        penalty_note = f'「{penalty_role_name}」对你的好感度 -{penalty_loss}（当前 {favor_after}）'

    if refusal is not None:
        # 锁内校验失败（目标已被抢走/已锁定等）时退回预扣的积分，避免白扣。
        if charged:
            await _add_points(ev.user_id, ev.bot_id, charged)
        await _safe_send(bot, refusal)
        return rolled
    if rob_failed:
        text = _build_rob_failed_text(title, kind, failed_role_name, failed_defense, effective_rate)
        if penalty_note:
            text = f'{text}\n{penalty_note}'
        await _safe_send(bot, text)
        return rolled

    # 展示被抢走的原始图片：记录已在锁内完成转移，此处只读取，不再改动状态
    if stolen_record is None:
        await _safe_send(bot, f'这次没抢到{title}，下次再试试吧~')
        return rolled
    role = stolen_record.to_role()
    success_text = _build_rob_success_text(role, target_user_id, kind)
    if penalty_note:
        success_text = f'{success_text}\n{penalty_note}'
    await _send_rob_result_image(
        bot,
        role,
        stolen_record.image,
        success_text,
        robber_id,
        ev.group_id is not None,
        kind,
    )
    return rolled


# ── 触发器注册 ────────────────────────────────────────────────────────────────
# 前缀与全匹配成对注册：on_prefix 处理带目标参数的抢夺，on_fullmatch 只在用户只输入命令时
# 命中并给出用法提示。二者都交由同一实现处理，因为缺少目标时它会返回同样的提示文案。
# block=True：命令命中后不再交给后续处理器，避免同一条消息被多个功能重复消费。


@rob_sv.on_prefix(
    ('抢老婆', '抢今日老婆', '抢婆娘'),
    block=True,
    to_ai="""抢夺指定用户今天的老婆。
    当用户说“抢某人的老婆”“抢老婆 @某人”时调用。
    Args:
        text: 目标用户，通常是 @用户 或用户 ID。
    """,
    covers=['抢夺他人今日老婆，按概率判定成败'],
    aliases=['今日老婆·抢老婆', '今日老婆·抢婆娘'],
)
async def rob_wife(bot: Bot, ev: Event) -> None:
    await _send_rob_daily(bot, ev, 'wife')


@rob_sv.on_fullmatch(
    ('抢老婆', '抢今日老婆', '抢婆娘'),
    block=True,
    to_ai="""显示抢老婆的用法。
    当用户只说“抢老婆”但没有指定目标用户时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['抢夺他人今日老婆，按概率判定成败'],
    aliases=['今日老婆·抢老婆', '今日老婆·抢婆娘'],
)
async def rob_wife_at(bot: Bot, ev: Event) -> None:
    await _send_rob_daily(bot, ev, 'wife')


@rob_sv.on_prefix(
    ('抢老公', '抢今日老公'),
    block=True,
    to_ai="""抢夺指定用户今天的老公。
    当用户说“抢某人的老公”“抢老公 @某人”时调用。
    Args:
        text: 目标用户，通常是 @用户 或用户 ID。
    """,
    covers=['抢夺他人今日老公，按概率判定成败'],
    aliases=['今日老婆·抢老公'],
)
async def rob_husband(bot: Bot, ev: Event) -> None:
    await _send_rob_daily(bot, ev, 'husband')


@rob_sv.on_fullmatch(
    ('抢老公', '抢今日老公'),
    block=True,
    to_ai="""显示抢老公的用法。
    当用户只说“抢老公”但没有指定目标用户时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['抢夺他人今日老公，按概率判定成败'],
    aliases=['今日老婆·抢老公'],
)
async def rob_husband_at(bot: Bot, ev: Event) -> None:
    await _send_rob_daily(bot, ev, 'husband')


@rob_sv.on_prefix(
    ('抢萝莉', '抢今日萝莉'),
    block=True,
    to_ai="""抢夺指定用户今天的萝莉。
    当用户说“抢某人的萝莉”“抢萝莉 @某人”时调用。
    Args:
        text: 目标用户，通常是 @用户 或用户 ID。
    """,
    covers=['抢夺他人今日萝莉，按概率判定成败'],
    aliases=['今日老婆·抢萝莉'],
)
async def rob_loli(bot: Bot, ev: Event) -> None:
    await _send_rob_daily(bot, ev, 'loli')


@rob_sv.on_fullmatch(
    ('抢萝莉', '抢今日萝莉'),
    block=True,
    to_ai="""显示抢萝莉的用法。
    当用户只说“抢萝莉”但没有指定目标用户时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['抢夺他人今日萝莉，按概率判定成败'],
    aliases=['今日老婆·抢萝莉'],
)
async def rob_loli_at(bot: Bot, ev: Event) -> None:
    await _send_rob_daily(bot, ev, 'loli')


@rob_sv.on_prefix(
    ('抢正太', '抢今日正太'),
    block=True,
    to_ai="""抢夺指定用户今天的正太。
    当用户说“抢某人的正太”“抢正太 @某人”时调用。
    Args:
        text: 目标用户，通常是 @用户 或用户 ID。
    """,
    covers=['抢夺他人今日正太，按概率判定成败'],
    aliases=['今日老婆·抢正太'],
)
async def rob_shota(bot: Bot, ev: Event) -> None:
    await _send_rob_daily(bot, ev, 'shota')


@rob_sv.on_fullmatch(
    ('抢正太', '抢今日正太'),
    block=True,
    to_ai="""显示抢正太的用法。
    当用户只说“抢正太”但没有指定目标用户时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['抢夺他人今日正太，按概率判定成败'],
    aliases=['今日老婆·抢正太'],
)
async def rob_shota_at(bot: Bot, ev: Event) -> None:
    await _send_rob_daily(bot, ev, 'shota')


# ── 积分抢夺（第 2 次起消耗积分，不突破每日次数上限） ────────────────────────

# 缺省单次消耗；实际取值由配置 DailyWifeRobCost 决定。
_ROB_RETRY_COST = 10


def _rob_daily_limit() -> int:
    """每天最多抢几次；非法配置回落到 3。"""
    try:
        return _cfg_int('DailyWifeRobDailyLimit', 3, minimum=1)
    except (TypeError, ValueError):
        return 3


def _rob_cost() -> int:
    """第 2 次起的单次消耗；非法配置回落到 _ROB_RETRY_COST。"""
    try:
        return _cfg_int('DailyWifeRobCost', _ROB_RETRY_COST)
    except (TypeError, ValueError):
        return _ROB_RETRY_COST


# 各条目命令前缀与别名；每种条目都有独立的"再抢"词表，避免前缀冲突。
# 老婆没有「再抢」词表：直接发「抢老婆」本身就会在第 2、3 次自动扣积分
# （见 _send_rob_daily 的 charged 分支），另立一套词只是同一入口的重复写法。
ROB_RETRY_COMMANDS = {
    'husband': (
        '再抢老公',
        '再抢一次老公',
        '重新抢老公',
    ),
    'loli': (
        '再抢萝莉',
        '再抢一次萝莉',
        '重新抢萝莉',
    ),
    'shota': (
        '再抢正太',
        '再抢一次正太',
        '重新抢正太',
    ),
}


async def _send_rob_retry_kind(bot: Bot, ev: Event, kind: str) -> None:
    """积分重试抢夺：先做全部前置校验再扣积分，避免目标无效时积分白扣。

    _send_rob_daily 内部有 5 条 early return 路径（目标未解析 / 目标不存在 /
    目标状态无效 / 目标是二手 / 抢方已有老婆），扣费必须排在这些校验之后。

    同时强制检查「次数确实用尽」：免费次数没用完的用户直接走普通抢老婆即可。
    """
    # 老婆没有「再抢」词表：普通「抢老婆」在第 2、3 次自带扣费。这里兜一层，
    # 避免将来误把这个 kind 传进来时在下面的词表下标上抛 KeyError。
    retry_words = ROB_RETRY_COMMANDS.get(kind)
    if not retry_words:
        return
    title = _daily_pool_label(kind)

    # 老公的抢夺能力跟随「今日老公」功能开关
    if not _rob_available(kind):
        return

    target_user_id = _get_event_target_user_id(ev)
    if not target_user_id:
        return await _safe_send(
            bot,
            f'要抢谁的{title}？请艾特对方，或在命令后面写对方 QQ。\n'
            'QQ 官方机器人等没有 QQ 号的平台，可直接粘贴对方的用户 ID。',
        )

    robber_id = _user_key(ev)
    if target_user_id == robber_id:
        return await _safe_send(bot, f'自己抢自己的{title}也太奇怪了吧！')

    # 与普通抢夺同源：老公组先按对方实际持有的池解析，池名确定后提示才说得准。
    if kind in DAILY_HUSBAND_KINDS:
        held_kind = _group_held_kind(await _load_daily_context(ev), _user_key(ev, target_user_id), kind)
        if held_kind:
            kind = held_kind
            title = _daily_item_title(kind)

    # 目标记录预存在性校验，避免目标不存在时白扣积分。
    target_record = await _get_existing_daily_record(ev, target_user_id, kind)
    if target_record is None:
        return await _safe_send(bot, f'对方今天还没有{title}呢~')

    # 锁内二次确认状态：owned + 未被赠送锁死 + 抢方无老婆 + 次数确实用尽。
    # 只把结论写成 `refusal`，发送留给锁外：_safe_send 要经过适配器与平台 SDK，耗时
    # 不可控，持锁发送会把这几个网络往返摊到同群所有命令的等待时间上。
    refusal: str | None = None
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        target_key = _user_key(ev, target_user_id)
        if kind in DAILY_HUSBAND_KINDS:
            held_kind = _group_held_kind(context, target_key, kind)
            if held_kind:
                kind = held_kind
                title = _daily_item_title(kind)
        bucket = _daily_bucket_name(kind)
        target_data = context[bucket].get(target_key)
        # 只读校验，不写回：这里用 get 而非 setdefault，避免仅查询就在内存上下文里建出空桶
        attempts = context.get('rob_attempts') or {}
        attempt_key = _rob_attempt_key(kind, robber_id)

        if _wife_state(target_data) != 'owned':
            refusal = f'对方的{title}已经不在身边了，抢不到了哦~'
        elif _is_untouchable_wife(target_data):
            refusal = f'对方这个{title}是别人送的，抢不动哦~'
        # 与免费路径同源的锁定校验：漏掉它会在扣 10 分后才发现目标受保护。
        elif _has_card(context, target_key, 'locked'):
            refusal = f'对方的{title}已经锁定了，今天抢不动哦~'
        else:
            # 同上：分组类型按整组查，否则持有另一个游戏的老公也能再抢一个。
            held_own_kind = _group_held_kind(context, robber_id, kind)
            if held_own_kind:
                refusal = f'你今天已经有{_daily_item_title(held_own_kind)}了，先离婚再抢吧~'
            elif _has_active_wife(context[bucket].get(robber_id)):
                refusal = f'你今天已经有{title}了，先离婚再抢吧~'

        if refusal is None:
            # 只有还没抢过时才提示走免费路径；抢过 1~2 次的才允许付费再抢。
            # 兼容 wife 的 legacy 裸键（旧代码写入的是 user_id 而非 kind:user_id）。
            used = int(attempts.get(attempt_key) or 0)
            if used == 0 and kind == 'wife' and attempts.get(robber_id) is True:
                used = 1
            # 主人抢老婆不记次数，attempts 恒为空；放行主人走积分流程，否则「再抢」永远提示没抢过。
            if used == 0 and not _is_master(ev):
                normal_cmd = retry_words[0].replace('再抢', '抢')
                refusal = f'你今天还没抢过{title}呢，直接发【{normal_cmd} @对方】就行~'
            elif not _is_master(ev) and used >= _rob_daily_limit():
                refusal = f'今天已经抢过 {used} 次{title}啦，每天最多 {_rob_daily_limit()} 次~'

    if refusal is not None:
        return await _safe_send(bot, refusal)

    try:
        balance = await _get_balance(ev.user_id, ev.bot_id)
    except RuntimeError as exc:
        return await _safe_send(bot, str(exc))

    if balance < _rob_cost():
        return await _safe_send(bot, f'积分不够哦，再抢{title}需要 {_rob_cost()} 分，你还有 {balance} 分。')

    spent = await _spend_points(ev.user_id, ev.bot_id, _rob_cost())
    if not spent:
        return await _safe_send(bot, '兑换失败，积分可能刚刚被用掉了，稍后再试试。')

    await _safe_send(bot, f'已消耗 {_rob_cost()} 积分，正在为你再抢一次{title}…')
    # 把已扣的分数交给入口：force 路径在函数内部不再扣费，若中途被拦下（对方已离婚、
    # 自己被保护、次数用尽……）入口要按这个数退回去，否则用户白掉一次再抢的钱。
    await _send_rob_daily(bot, ev, kind, force=True, prepaid=_rob_cost())


async def rob_retry_husband(bot: Bot, ev: Event) -> None:
    await _send_rob_retry_kind(bot, ev, 'husband')


async def rob_retry_loli(bot: Bot, ev: Event) -> None:
    await _send_rob_retry_kind(bot, ev, 'loli')


async def rob_retry_shota(bot: Bot, ev: Event) -> None:
    await _send_rob_retry_kind(bot, ev, 'shota')


# 前缀触发（带参数）：与普通抢命令一致，前缀命中后由目标解析在内部做错误提示
@rob_sv.on_prefix(
    ROB_RETRY_COMMANDS['husband'],
    block=True,
    to_ai="""消耗积分再抢一次老公（消耗积分再抢，仍受当日抢夺次数上限约束）。
    当用户说“再抢老公”“重新抢老公”时调用。
    Args:
        text: 目标用户，通常是 @用户 或用户 ID。
    """,
    covers=['消耗积分重试抢夺今日老公'],
    aliases=['今日老婆·再抢老公'],
)
async def rob_retry_husband_prefix(bot: Bot, ev: Event) -> None:
    await rob_retry_husband(bot, ev)


@rob_sv.on_prefix(
    ROB_RETRY_COMMANDS['loli'],
    block=True,
    to_ai="""消耗积分再抢一次萝莉（消耗积分再抢，仍受当日抢夺次数上限约束）。
    当用户说“再抢萝莉”“重新抢萝莉”时调用。
    Args:
        text: 目标用户，通常是 @用户 或用户 ID。
    """,
    covers=['消耗积分重试抢夺今日萝莉'],
    aliases=['今日老婆·再抢萝莉'],
)
async def rob_retry_loli_prefix(bot: Bot, ev: Event) -> None:
    await rob_retry_loli(bot, ev)


@rob_sv.on_prefix(
    ROB_RETRY_COMMANDS['shota'],
    block=True,
    to_ai="""消耗积分再抢一次正太（消耗积分再抢，仍受当日抢夺次数上限约束）。
    当用户说“再抢正太”“重新抢正太”时调用。
    Args:
        text: 目标用户，通常是 @用户 或用户 ID。
    """,
    covers=['消耗积分重试抢夺今日正太'],
    aliases=['今日老婆·再抢正太'],
)
async def rob_retry_shota_prefix(bot: Bot, ev: Event) -> None:
    await rob_retry_shota(bot, ev)


# 裸命令同样必须注册：on_prefix 要求消息长于命令本身，只发「再抢老公」不会有任何响应。
@rob_sv.on_fullmatch(
    ROB_RETRY_COMMANDS['husband'],
    block=True,
    to_ai="""消耗积分再抢一次老公，需在命令后 @ 目标。
    当用户只发“再抢老公”但没说目标时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['消耗积分重试抢夺今日老公'],
    aliases=['今日老婆·再抢老公'],
)
async def rob_retry_husband_bare(bot: Bot, ev: Event) -> None:
    await rob_retry_husband(bot, ev)


@rob_sv.on_fullmatch(
    ROB_RETRY_COMMANDS['loli'],
    block=True,
    to_ai="""消耗积分再抢一次萝莉，需在命令后 @ 目标。
    当用户只发“再抢萝莉”但没说目标时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['消耗积分重试抢夺今日萝莉'],
    aliases=['今日老婆·再抢萝莉'],
)
async def rob_retry_loli_bare(bot: Bot, ev: Event) -> None:
    await rob_retry_loli(bot, ev)


@rob_sv.on_fullmatch(
    ROB_RETRY_COMMANDS['shota'],
    block=True,
    to_ai="""消耗积分再抢一次正太，需在命令后 @ 目标。
    当用户只发“再抢正太”但没说目标时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['消耗积分重试抢夺今日正太'],
    aliases=['今日老婆·再抢正太'],
)
async def rob_retry_shota_bare(bot: Bot, ev: Event) -> None:
    await rob_retry_shota(bot, ev)


# ── 锁定老婆（消耗 50 积分，今日内无法被抢夺） ──────────────────────────────

_LOCK_WIFE_COST = 50
LOCK_WIFE_COMMANDS = ('锁定老婆', '锁老婆', '保护老婆')


async def _send_lock_wife(bot: Bot, ev: Event) -> None:
    """锁定老婆：扣 50 积分后设置 locked 状态，今日内无法被他人抢夺。

    状态读取与写入都在每日上下文锁内完成，扣费在锁外进行：持锁做数据库往返会阻塞同群。
    扣费后若状态已被并发改写（老婆被抢/离婚/重复锁定），立即退回积分。
    """
    user_key = _user_key(ev)
    # 锁内只判定、不发送：一次 _safe_send 要走适配器与平台 SDK，持锁发送会把这段
    # 网络耗时摊到同群所有命令上。
    refusal: str | None = None
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        current = context[_daily_bucket_name('wife')].get(user_key)

        if _wife_state(current) != 'owned':
            refusal = '你今天还没有老婆，先抽一个再锁定吧～'
        elif _has_card(context, user_key, 'locked'):
            refusal = '你今天已经锁定老婆了，无需重复锁定。'

    if refusal is not None:
        return await _safe_send(bot, refusal)

    try:
        balance = await _get_balance(ev.user_id, ev.bot_id)
    except RuntimeError as exc:
        return await _safe_send(bot, str(exc))

    if balance < _LOCK_WIFE_COST:
        return await _safe_send(bot, f'积分不够哦，锁定老婆需要 {_LOCK_WIFE_COST} 分，你还有 {balance} 分。')

    spent = await _spend_points(ev.user_id, ev.bot_id, _LOCK_WIFE_COST)
    if not spent:
        return await _safe_send(bot, '兑换失败，积分可能刚刚被用掉了，稍后再试试。')

    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        current = context[_daily_bucket_name('wife')].get(user_key)
        stable = _wife_state(current) == 'owned' and not _has_card(context, user_key, 'locked')
        if stable:
            _get_card_state(context, user_key)['locked'] = True
            await _save_daily_context(ev, context)

    if not stable:
        await _add_points(ev.user_id, ev.bot_id, _LOCK_WIFE_COST)
        return await _safe_send(bot, '老婆状态刚刚发生变化，锁定未生效，积分已退回。')

    await _safe_send(bot, f'✅ 已消耗 {_LOCK_WIFE_COST} 积分锁定老婆，今天没人能抢走你的老婆啦！')


@rob_sv.on_fullmatch(
    LOCK_WIFE_COMMANDS,
    block=True,
    to_ai="""消耗积分锁定今日老婆，使其无法被他人抢夺。
    当用户说“锁定老婆”“保护老婆”时调用。

    Args:
        text: 无需参数，留空即可
    """,
    covers=['消耗积分锁定今日老婆防止被抢'],
    aliases=['今日老婆·锁定老婆', '今日老婆·保护老婆'],
)
async def lock_wife(bot: Bot, ev: Event) -> None:
    await _send_lock_wife(bot, ev)
