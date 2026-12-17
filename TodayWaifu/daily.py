"""TodayWaifu - daily module.

承载「今日老婆」各模式的抽取主流程：状态判定、补偿重抽、每日唯一性约束与结果渲染。

抽取必须在「持锁复核」与「随机挑选」之间保持既有次序：随机挑选依赖候选列表，
而候选加载可能阻塞于网络或磁盘，若整个过程中持锁，会让同群其它用户的抽取串行等待。
因此本模块统一采用「锁外准备、锁内复核落库」的模式，热点路径上任何网络/磁盘等待
都不得进入临界区。
"""

from __future__ import annotations

import re
import time
import random

from .points import _add_points, _get_balance, _spend_points, economy_enabled
from .shared import (
    LOG_PREFIX,
    DAILY_HUSBAND_KINDS,
    LIST_FORWARD_THRESHOLD,
    DEFAULT_WIFE_GAME_MODES,
    Bot,
    Event,
    WifeRecord,
    RoleCandidate,
    MessageSegment,
    DailyWifeConfig,
    MemberCandidate,
    RoleRecordValue,
    _cfg,
    logger,
    _cfg_bool,
    _user_key,
    _daily_rng,
    _event_rng,
    _is_master,
    _safe_send,
    _wife_state,
    wife_list_sv,
    daily_wife_sv,
    group_game_sv,
    assign_wife_sv,
    get_role_quote,
    _filter_by_mode,
    _record_to_dict,
    default_game_sv,
    husband_list_sv,
    marry_member_sv,
    name_from_event,
    specify_wife_sv,
    _has_active_wife,
    _is_specify_free,
    _load_candidates,
    _send_role_image,
    daily_husband_sv,
    load_group_names,
    _daily_item_title,
    _daily_pool_group,
    _is_group_manager,
    _pick_role_record,
    _record_from_dict,
    assign_husband_sv,
    daily_nte_wife_sv,
    default_wife_mode,
    _daily_bucket_name,
    _husband_available,
    _member_by_user_id,
    _pick_group_member,
    _save_daily_record,
    group_game_view_sv,
    _daily_context_lock,
    _load_daily_context,
    _save_daily_records,
    _send_member_petpet,
    daily_subcommand_sv,
    _blockquote_markdown,
    _daily_kind_metadata,
    _normalize_role_name,
    _qq_bot_mode_enabled,
    daily_normal_wife_sv,
    daily_silver_wife_sv,
    default_game_view_sv,
    resolve_display_name,
    _is_official_qq_event,
    _marry_member_enabled,
    daily_endfield_wife_sv,
    _roll_group_member_wife,
    default_wife_game_label,
    _send_member_daily_image,
    _get_event_target_user_id,
    _send_plain_member_avatar,
    _fetch_member_avatar_bytes,
    _get_other_daily_wife_name,
    husband_kind_for_wife_mode,
    _send_marry_member_result_image,
)
from .constants import DAILY_WIFE_KINDS, _cfg_int
from .group_game import (
    GROUP_GAME_RESET_WORDS,
    group_game_raw,
    save_group_game,
    normalise_game_label,
)
from .daily_reward import _daily_reward_text
from .custom_targets import CUSTOM_ROLE_TARGETS, custom_role_target


def _build_text(role: RoleCandidate, mode: str = 'wife', user_id: str = '') -> str:
    is_normal = mode == 'normal' or (mode == 'wife' and bool(_cfg_bool('DailyWifeNormalEnabled', False)))
    if is_normal:
        metadata = _daily_kind_metadata('normal')
    else:
        metadata = _daily_kind_metadata(mode)
    template = str(_cfg(metadata.text_template_key) or metadata.text_template_default)
    work = role.role_ids[0] if (role.role_ids and role.role_ids[0] != role.name) else ''
    if is_normal and not work:
        template = '你今天的老婆是{name}！'
    lines = [
        template.format(
            name=role.name,
            role_id=work or ('/'.join(role.role_ids) if role.role_ids else ''),
            user_id=user_id,
        )
    ]
    if not is_normal and bool(_cfg_bool('DailyWifeSendRoleQuote', False)):
        quote = get_role_quote(role.name)
        if quote:
            lines.append(quote)
    if bool(_cfg('DailyWifeShowRoleId')) and not is_normal:
        lines.append(f'角色ID：{"/".join(role.role_ids)}')
    # 部分平台不提供可 @ 的数字账号，群友只能复制该串 ID 完成「抢老婆」，
    # 故与角色 ID 分开设置开关，便于按平台单独关闭。
    if user_id and bool(_cfg('DailyWifeShowUserId')) and not is_normal:
        lines.append(f'你的ID：{user_id}')
    return '\n'.join(lines)


def _build_member_text(member: MemberCandidate, mode: str = 'daily') -> str:
    if mode == 'marry':
        template = str(_cfg('DailyWifeMarryGroupMemberTextTemplate') or '你娶到的群友是{name}')
    else:
        template = str(_cfg('DailyWifeGroupMemberTextTemplate') or '你今天的老婆是{name}')
    return template.format(name=member.name, user_id=member.user_id)


def _record_text(record: WifeRecord, mode: str = 'wife', user_id: str = '') -> str:
    if record.record_type == 'member':
        return _build_member_text(record.to_member())
    return _build_text(record.to_role(), mode, user_id)


async def _ensure_daily_wife_record(
    ev: Event,
    user_id: str | int | None = None,
    mode: str = 'wife',
    specified_role: 'RoleCandidate | None' = None,
    conflict: list[str] | None = None,
) -> tuple[WifeRecord | None, bool]:
    """返回 ``(记录, 是否本次新建)``。

    第二个返回值是「指定老婆」退费的依据：并发连点两次时，第二次会命中第一次刚写下的
    记录并原样复用，调用方若只看记录名相等就判断「指定生效了」，会把两次扣费都留下，
    而用户只得到一个老婆。
    """
    bucket = _daily_bucket_name(mode)
    salt = mode if mode != 'wife' else ''
    key = _user_key(ev, user_id)

    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        current = context[bucket].get(key)
        if isinstance(current, dict):
            if _wife_state(current) != 'owned':
                logger.debug(f'{LOG_PREFIX} 命中已离手的 {mode} 记录，拒绝复用')
                return None, False
            record = _record_from_dict(current)
            if record is not None:
                logger.debug(f'{LOG_PREFIX} 命中已有的 {mode} 记录: {record.name}')
                return record, False

    chosen: WifeRecord | None = None
    if specified_role is not None:
        # 主人指定需绕过群友老婆与随机池：指定语义要求结果确定，
        # 与随机抽取互斥。
        chosen = _pick_role_record((specified_role,), random)
    elif mode == 'wife' and not _cfg_bool('DailyWifeNormalEnabled', False):
        chosen = await _roll_group_member_wife(ev, key)
    if chosen is None and specified_role is None:
        rng = _daily_rng(ev, key, salt)
        candidates, error = await _load_candidates(mode)
        if error or not candidates:
            logger.error(f'{LOG_PREFIX} 获取候选列表失败: {error or "候选列表为空"}')
            return None, False
        candidates = _filter_by_mode(candidates, mode)
        if not candidates:
            logger.warning(f'{LOG_PREFIX} 过滤后没有可用的 {mode} 角色')
            return None, False
        chosen = _pick_role_record(candidates, rng)
        if chosen is None:
            logger.warning(f'{LOG_PREFIX} 没有可用的 {mode} 角色图片')
            return None, False
    if chosen is None:
        return None, False

    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        existing = context[bucket].get(key)
        if isinstance(existing, dict):
            if _wife_state(existing) != 'owned':
                logger.debug(f'{LOG_PREFIX} 写入前发现已离手的 {mode} 记录，拒绝覆盖')
                return None, False
            existing_record = _record_from_dict(existing)
            if existing_record is not None:
                logger.debug(f'{LOG_PREFIX} 写入前发现已有 {mode} 记录，直接复用: {existing_record.name}')
                return existing_record, False

        # 互斥的最终复核必须在这里：调用方那次 _get_other_daily_wife_name 与本次写入
        # 之间隔着整轮候选加载（图库网络可达数秒），同组另一个池可能已经被并发写入。
        # 只查不写，命中就把名字交给调用方，由它回「你今天已经有X了」。
        group = _daily_pool_group(mode)
        for sibling in group:
            if sibling == mode:
                continue
            raw = context.get(_daily_bucket_name(sibling), {}).get(key)
            if not isinstance(raw, dict):
                continue
            sibling_name = str(raw.get('name') or '').strip()
            if sibling_name and _wife_state(raw) == 'owned':
                logger.info(f'{LOG_PREFIX} 写入前复核命中同组已有记录 {sibling}:{sibling_name}，拒绝写入 {mode}')
                if conflict is not None:
                    conflict.append(sibling_name)
                return None, False

        # 补偿老婆（safe_wives）与被抢记录同属老婆组：它不占 wives 桶，却是用户当天
        # 实实在在持有的第二个「今日老婆」来源。漏查这一处，被抢后再抽另一个游戏就能
        # 一天持有两个老婆，且第一个还锁在 safe_wives 里离不掉。
        if 'wife' in group:
            safe_raw = context.get('safe_wives', {}).get(key)
            if _has_active_wife(safe_raw):
                safe_name = str(safe_raw.get('name') or '').strip()
                logger.info(f'{LOG_PREFIX} 写入前复核命中补偿老婆 {safe_name}，拒绝写入 {mode}')
                if conflict is not None and safe_name:
                    conflict.append(f'{safe_name}（补偿）')
                return None, False

        value = _record_to_dict(chosen, ev, key)
        await _save_daily_record(ev, bucket, key, value)
        logger.info(f'{LOG_PREFIX} 为用户 {key} 生成新的 {mode}: {chosen.name}')
    return chosen, True


def _stamp_display_name(raw_record: RoleRecordValue, display_name: str) -> RoleRecordValue:
    """把新解析到的名字写回记录，并标记来源与时间供下一轮判断是否过期。"""
    updated_record = dict(raw_record)
    updated_record['display_name'] = display_name
    updated_record['display_name_source'] = 'coreuser'
    updated_record['display_name_updated_at'] = int(time.time())
    return updated_record


async def _wife_list_items(ev: Event, mode: str = 'wife') -> tuple[str, list[tuple[int, str, str]]]:
    # 桶名与展示名一律取自类型元数据：老公按游戏分池后，写死 'husbands' 会让
    # 「异环老公列表」去读鸣潮老公的记录，两类条目互相串台。
    bucket = _daily_bucket_name(mode)
    title = _daily_item_title(mode)
    # 群成员查询可能访问数据库或平台适配器而产生阻塞，必须置于每日记录锁之外：
    # 若在临界区内等待，同群其它用户的抽取会被一并阻塞。
    group_display_names = await load_group_names(ev)
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        wives = context.get(bucket, {})
        if not isinstance(wives, dict):
            wives = {}

        data_changed = False
        changed_records: list[tuple[str, str, RoleRecordValue]] = []
        items: list[tuple[int, str, str]] = []
        seen_users: set[str] = set()
        for user_id, raw_record in wives.items():
            if not isinstance(raw_record, dict):
                continue
            record = _record_from_dict(raw_record)
            if record is None:
                continue
            seen_users.add(user_id)
            display_name, refreshed = resolve_display_name(
                stored=raw_record.get('display_name'),
                group_names=group_display_names,
                user_id=user_id,
                updated_at=raw_record.get('display_name_updated_at'),
            )
            if refreshed:
                raw_record = _stamp_display_name(raw_record, display_name)
                data_changed = True
                changed_records.append((bucket, str(user_id), raw_record))
            updated_at = raw_record.get('updated_at')
            try:
                order = int(updated_at)
            except (TypeError, ValueError):
                order = 0
            state = _wife_state(raw_record)
            # 被抢但存在补偿老婆时，展示交由下方 safe_wives 分支输出补偿角色名，
            # 此处跳过以免同一用户出现两条互相矛盾的记录行。
            if state == 'lost_stolen' and isinstance(context.get('safe_wives', {}).get(user_id), dict):
                continue
            if state == 'lost_stolen':
                wife_name = '被抢走了~'
            elif state == 'lost_gifted':
                wife_name = '送出去了~'
            elif state == 'divorced':
                wife_name = '离婚了~'
            else:
                wife_name = record.name

            items.append((order, display_name, wife_name))

        # 补偿老婆（safe_wives）：被抢后重抽的补偿记录，显示"(补)"后缀
        if mode == 'wife':
            safe_wives = context.get('safe_wives', {})
            if isinstance(safe_wives, dict):
                for user_id, raw_record in safe_wives.items():
                    if not isinstance(raw_record, dict):
                        continue
                    record = _record_from_dict(raw_record)
                    if record is None:
                        continue
                    seen_users.add(user_id)
                    display_name, refreshed = resolve_display_name(
                        stored=raw_record.get('display_name'),
                        group_names=group_display_names,
                        user_id=user_id,
                        updated_at=raw_record.get('display_name_updated_at'),
                    )
                    if refreshed:
                        raw_record = _stamp_display_name(raw_record, display_name)
                        data_changed = True
                        changed_records.append(('safe_wives', str(user_id), raw_record))
                    updated_at = raw_record.get('updated_at')
                    try:
                        order = int(updated_at)
                    except (TypeError, ValueError):
                        order = 0
                    state = _wife_state(raw_record)
                    if state == 'divorced':
                        items.append((order, display_name, '离婚了~'))
                    else:
                        items.append((order, display_name, record.name + '(补)'))

        if not items:
            return f'今天本群还没有可用的{title}记录。', []

        if data_changed:
            await _save_daily_records(ev, changed_records)

    items.sort(key=lambda item: (item[0], item[1]))
    return f'今日{title}列表：', items


async def _wife_group_list_items(
    ev: Event, modes: tuple[str, ...] = DAILY_WIFE_KINDS
) -> tuple[str, list[tuple[int, str, str]]]:
    """把多个老婆池合并成一张表：本群今日老婆，不分游戏。

    老婆组内互斥（一人一天最多一个），所以合并不会让同一个人出现两次；分开查再
    合并而不是直接读所有桶，是为了复用各池对补偿老婆、被抢/送出状态的既有处理。
    """
    merged: list[tuple[int, str, str]] = []
    for kind in modes:
        _title, items = await _wife_list_items(ev, kind)
        merged.extend(items)
    if not merged:
        return '今天本群还没有可用的老婆记录。', []
    merged.sort(key=lambda item: (item[0], item[1]))
    return '今日老婆列表：', merged


def _wife_list_text_from_items(title_text: str, items: list[tuple[int, str, str]]) -> str:
    if not items:
        return title_text
    lines = [title_text]
    lines.extend(
        f'{index}. {display_name} → {wife_name}' for index, (_, display_name, wife_name) in enumerate(items, 1)
    )
    return '\n'.join(lines)


async def _send_record_image(
    bot: Bot,
    record: WifeRecord,
    mode: str = 'wife',
    user_id: str | int | None = None,
    is_group: bool = True,
    extra_line: str = '',
) -> None:
    text = _record_text(record, mode, str(user_id or '')) if bool(_cfg('DailyWifeSendText')) else None
    # 奖励提示与抽卡结果合并成同一条文案：单独发一条会割裂图片与文字，群里显得啰嗦。
    if text is not None and extra_line:
        text = f'{text}\n{extra_line}'
    if record.record_type == 'member':
        # 群友记录存的是头像地址而非本地路径（头像不落盘），故走专门的取图发送路径
        await _send_member_daily_image(
            bot,
            record.to_member(),
            text,
            user_id,
            is_group,
        )
        return
    await _send_role_image(bot, record.to_role(), record.image, text, user_id, is_group, mode)


async def _send_daily_wife(bot: Bot, ev: Event, mode: str = 'wife', specified_name: str = '') -> list[str] | None:
    title = _daily_item_title(mode)
    logger.debug(
        f'{LOG_PREFIX} 用户 {ev.user_id} 在群 {ev.group_id or "direct"} 请求 {title} (指定: {specified_name or "无"})'
    )

    is_master = _is_master(ev)
    is_debug_active = _cfg_bool('DailyWifeDebugMode', False) and is_master
    # 入口权限由 SV 决定（代码默认 pm=1，本机部署配置为 6 即所有人可用）；进入之后只有
    # 核心配置 masters 名单内的用户免费，其余用户（含超管）按 DailyWifeSpecifyCost 扣积分。
    specify_free = _is_specify_free(ev)
    specified_name = _normalize_role_name(specified_name)
    # Debug 模式下仅做临时预览、不落库；指定角色同样写入每日记录，
    # 以便与普通抽取共享同一套每日唯一性与跨日重置语义。
    is_transient_draw = is_debug_active

    specified_role: RoleCandidate | None = None
    # 指定老婆积分消耗：主人名单免费，其余用户消耗 DailyWifeSpecifyCost（缺省 100）。
    # 扣费必须排在校验之后（角色存在、未持有老婆、候选可用），否则输入错误也会白扣。
    try:
        _SPECIFY_COST = _cfg_int('DailyWifeSpecifyCost', 100)
    except (TypeError, ValueError):
        _SPECIFY_COST = 100
    specify_charged = False

    if specified_name and not is_transient_draw:
        candidates, error = await _load_candidates(mode)
        if error or not candidates:
            return await _safe_send(bot, error or '没有找到可用角色。')
        needle = specified_name.casefold()
        target_candidates = [
            c
            for c in candidates
            if _normalize_role_name(c.name).casefold() == needle
            or (
                mode == 'normal'
                and (needle in c.name.casefold() or any(needle in str(r_id).casefold() for r_id in c.role_ids))
            )
        ]
        if not target_candidates:
            return await _safe_send(
                bot,
                f'未找到名为“{specified_name}”的{title}角色。',
            )
        specified_role = target_candidates[0]

    if not is_transient_draw:
        other_wife_name = await _get_other_daily_wife_name(ev, mode)
        if other_wife_name:
            return await _safe_send(
                bot,
                f'你今天已经有{other_wife_name}了，不要贪心！',
            )

    if not is_transient_draw:
        context = await _load_daily_context(ev)
        user_key = _user_key(ev)
        bucket = _daily_bucket_name(mode)
        current_record = context[bucket].get(user_key)

        # 离手即结算：被抢走后允许补偿重抽一次（safe_wife），
        # 而送出与离婚均不可挽回，故仍锁死至次日；老公离手同样锁死。
        state = _wife_state(current_record)
        if state == 'owned' and specified_role is not None and isinstance(current_record, dict):
            existing = _record_from_dict(current_record)
            if existing is not None:
                return await _safe_send(
                    bot,
                    f'你今天已经有{existing.name}了，不要贪心！',
                )
        if state == 'lost_stolen' and mode == 'wife':
            # 已有补偿老婆时直接复用：补偿抽取同样受每日唯一性约束，
            # 重复抽取会产生多条记录并使「今天已抽过」的判定失效。
            safe_record = context['safe_wives'].get(user_key)
            if isinstance(safe_record, dict):
                if safe_record.get('divorced'):
                    return await _safe_send(
                        bot,
                        f'你今天已经和{safe_record.get("name", title)}离婚了，明天再来吧~',
                    )
                safe_wife = _record_from_dict(safe_record)
                if safe_wife is not None:
                    logger.debug(f'{LOG_PREFIX} 用户 {ev.user_id} 展示已有的补偿老婆: {safe_wife.name}')
                    return await _send_record_image(bot, safe_wife, mode, ev.user_id, ev.group_id is not None)

            # 首次补偿抽取；主人指定时直接采用指定角色，不再走随机池。
            wife_name = current_record.get('name', '老婆')
            stolen_by_name = current_record.get('stolen_by_name') or current_record.get('stolen_by')
            if specified_role is not None:
                safe_wife = _pick_role_record((specified_role,), random)
            else:
                candidates, error = await _load_candidates(mode)
                if error or not candidates:
                    return await _safe_send(bot, error or '没有找到可用角色。')
                if not candidates:
                    return await _safe_send(bot, f'没有找到可用的{title}角色。')
                rng = _daily_rng(ev, user_key, f'{mode}_safe')
                candidates = _filter_by_mode(candidates, mode)
                safe_wife = _pick_role_record(candidates, rng)
            if safe_wife is None:
                logger.warning(f'{LOG_PREFIX} 补偿抽取没有可用图片')
                return await _safe_send(bot, f'没有找到可用的{title}角色。')

            # 候选加载在锁外完成，期间可能有其它协程（抢老婆、赠送、离婚）改写记录，
            # 故必须重新取锁、重新加载快照并复核状态后再落库，否则会用过期状态覆盖新状态。
            reused_safe_wife: WifeRecord | None = None
            state_changed = False
            async with _daily_context_lock(ev):
                context = await _load_daily_context(ev)
                current_record = context[bucket].get(user_key)
                if _wife_state(current_record) != 'lost_stolen':
                    state_changed = True
                else:
                    latest_safe = context['safe_wives'].get(user_key)
                    if isinstance(latest_safe, dict) and latest_safe.get('divorced'):
                        state_changed = True
                    elif isinstance(latest_safe, dict):
                        reused_safe_wife = _record_from_dict(latest_safe)
                    if not state_changed and reused_safe_wife is None:
                        new_safe_record = _record_to_dict(safe_wife, ev, user_key)
                        new_safe_record['safe'] = True
                        await _save_daily_records(
                            ev,
                            [('safe_wives', user_key, new_safe_record)],
                        )

            if state_changed:
                # 状态在锁外准备阶段已被改写为离手以外的状态（离婚、赠送等），
                # 补偿路径的前提不再成立，改走标准流程以给出与当前状态相符的提示。
                return await _send_daily_wife(bot, ev, mode, specified_name='')
            if reused_safe_wife is not None:
                logger.debug(f'{LOG_PREFIX} 用户 {ev.user_id} 展示已有的补偿老婆: {reused_safe_wife.name}')
                return await _send_record_image(bot, reused_safe_wife, mode, ev.user_id, ev.group_id is not None)

            logger.info(f'{LOG_PREFIX} 用户 {ev.user_id} 的老婆被抢，补偿抽取: {safe_wife.name}')
            return await _send_role_image(
                bot,
                safe_wife.to_role(),
                safe_wife.image,
                text=(
                    f'你的{wife_name}已经被{stolen_by_name}抢走了…\n'
                    f'但你迎来了新的{title}{safe_wife.name}！\n'
                    f'（补偿来的{title}不会被抢、也不能送出；想换就发「换老婆」）'
                ),
                user_id=ev.user_id,
                is_group=ev.group_id is not None,
            )
        if state == 'lost_stolen':
            item_name = current_record.get('name', title) if isinstance(current_record, dict) else title
            stolen_by_name = current_record.get('stolen_by_name') or current_record.get('stolen_by')
            return await _safe_send(
                bot,
                f'你的{item_name}已经被{stolen_by_name}抢走了，今天就先忍忍吧~',
            )
        if state == 'lost_gifted':
            wife_name = current_record.get('name', title)
            gifted_to_name = current_record.get('gifted_to_name') or current_record.get('gifted_to')
            logger.debug(f'{LOG_PREFIX} 用户 {ev.user_id} 的{title}已送出，拒绝分配新角色')
            return await _safe_send(
                bot,
                f'你的{wife_name}已经送给{gifted_to_name}了，今天就先忍忍吧~',
            )
        if state == 'divorced':
            item_name = current_record.get('name', title) if isinstance(current_record, dict) else title
            return await _safe_send(
                bot,
                f'你今天已经和{item_name}离婚了，明天再来吧~',
            )

    record: WifeRecord | None = None

    if is_transient_draw:
        if is_debug_active:
            logger.debug(f'{LOG_PREFIX} 主人 Debug 模式开启')
        if specified_name:
            logger.debug(f'{LOG_PREFIX} 主人指定抽取 {title}: {specified_name}')
        candidates, error = await _load_candidates(mode)
        if error or not candidates:
            return await _safe_send(
                bot,
                error or '没有找到可用角色。',
            )
        if not candidates:
            return await _safe_send(
                bot,
                f'没有找到可用的{title}角色。',
            )
        if specified_name:
            needle = specified_name.casefold()
            target_candidates = [
                c
                for c in candidates
                if _normalize_role_name(c.name).casefold() == needle
                or (
                    mode == 'normal'
                    and (needle in c.name.casefold() or any(needle in str(r_id).casefold() for r_id in c.role_ids))
                )
            ]
            if not target_candidates:
                return await _safe_send(
                    bot,
                    f'未找到名为“{specified_name}”的{title}角色。',
                )
            candidates = tuple(target_candidates)
            record = _pick_role_record(candidates, random)
        elif record is None:
            candidates = _filter_by_mode(candidates, mode)
            record = _pick_role_record(candidates, random)
        if record is None:
            logger.warning(f'{LOG_PREFIX} Debug 抽取没有可用图片')
            return await _safe_send(bot, f'没有找到可用的{title}角色。')
    else:
        # 走到这里代表角色已确认、当日无冲突，此时才扣指定费用。
        if specified_name and specified_role is not None and not specify_free:
            try:
                balance = await _get_balance(ev.user_id, ev.bot_id)
            except RuntimeError as exc:
                return await _safe_send(bot, str(exc))
            if balance < _SPECIFY_COST:
                # 只在 INFO 留一行：用户报「明明没抽过却说抽过」时，这是唯一能证明
                # 「失败发生在写记录之前」的凭据，缺了它只能靠猜
                logger.info(
                    f'{LOG_PREFIX} 用户 {ev.user_id} 指定{title}积分不足: '
                    f'需要 {_SPECIFY_COST}，余额 {balance}（未写入每日记录）'
                )
                return await _safe_send(
                    bot,
                    f'指定{title}需要 {_SPECIFY_COST} 积分（主人免费），你还有 {balance} 分。',
                )
            if not await _spend_points(ev.user_id, ev.bot_id, _SPECIFY_COST):
                return await _safe_send(bot, '兑换失败，积分可能刚刚被用掉了，稍后再试试。')
            specify_charged = True

        conflict: list[str] = []
        record, created = await _ensure_daily_wife_record(
            ev, mode=mode, specified_role=specified_role, conflict=conflict
        )
        if record is None:
            if specify_charged:
                await _add_points(ev.user_id, ev.bot_id, _SPECIFY_COST)
            # 锁内复核发现同组已有记录：这比笼统的「没有找到角色」准确得多，
            # 也避免用户以为是自己角色名写错了而反复重试。
            if conflict:
                return await _safe_send(bot, f'你今天已经有{conflict[0]}了，不要贪心！')
            if specified_role is not None:
                return await _safe_send(
                    bot,
                    f'未找到“{specified_role.name}”可用的{title}图片。',
                )
            return await _safe_send(bot, f'没有找到可用的{title}角色。')
        if specify_charged and not created:
            # 锁内命中了已有记录（本次没有新建）：并发连点、或另一次抽取抢先落库。
            # 只看名字相等不足以判断「指定生效」——两次都指定同一角色时名字当然相等，
            # 而用户只为其中一次付费。费用必须退回，否则连点两次就白扣 200 分。
            await _add_points(ev.user_id, ev.bot_id, _SPECIFY_COST)
            specify_charged = False
            # 必须就此返回：抢赢那次已经发过图与奖励文案，这里再发一遍会让用户看到
            # 「已经抽过了」紧跟一张老婆图，误以为又抽到了一个新的。
            return await _safe_send(
                bot,
                f'你今天的{title}已经抽过了，本次指定的 {_SPECIFY_COST} 积分已退回。',
            )

    if record.record_type == 'member':
        member = record.to_member()
        logger.debug(
            f'{LOG_PREFIX} mode={mode} user={ev.user_id} group={ev.group_id or "direct"} '
            f'member={member.name} qq={member.user_id} avatar={record.image} debug={is_debug_active}'
        )
    else:
        role = record.to_role()
        logger.debug(
            f'{LOG_PREFIX} mode={mode} user={ev.user_id} group={ev.group_id or "direct"} '
            f'role={role.name} ids={role.role_ids} image={record.image} debug={is_debug_active}'
        )
    # 每日首次有效指令发放积分与好感度；只有带角色名的条目才计入好感度。
    reward_line = ''
    if not is_transient_draw and record.record_type != 'member':
        reward_line = await _daily_reward_text(ev, mode, record.to_role().name)
    await _send_record_image(bot, record, mode, ev.user_id, ev.group_id is not None, reward_line)


def _assignment_role_name(ev: Event, target_user_id: str) -> str:
    text = str(ev.text or '').strip()
    if not text:
        return ''

    text = re.sub(r'\[CQ:at,[^\]]*\]', ' ', text)
    text = re.sub(r'<(?:qqbot-)?at[^>]*>', ' ', text)
    text = re.sub(r'<qqbot-at-user[^>]*/?>', ' ', text)
    text = re.sub(r'@\S+', ' ', text)
    if target_user_id:
        text = text.replace(target_user_id, ' ')
    text = re.sub(r'\b(?:qq|QQ|id|user_id|openid|open_id)\s*[:=]\s*\S+', ' ', text)
    text = re.sub(r'[，,。；;：:\n\r\t]+', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()

    for prefix in ('给', '把', '将', '为'):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
    # 长词先剥：`分配异环老公` 若先被 `分配` 拆掉，剩下的「异环老公」会被当成角色名，
    # 于是无论用户写哪个游戏都查不到角色。
    for word in sorted(_ALL_ASSIGN_WORDS, key=len, reverse=True):
        text = text.replace(word, ' ')
    return re.sub(r'\s+', ' ', text).strip()


def _find_assignable_wife(candidates: tuple[RoleCandidate, ...], role_name: str) -> RoleCandidate | None:
    target = _normalize_role_name(role_name)
    for candidate in candidates:
        if _normalize_role_name(candidate.name) == target:
            return candidate
    for candidate in candidates:
        if role_name in candidate.role_ids:
            return candidate
    return None


def _assign_words(target_key: str) -> tuple[str, ...]:
    """该目标的「分配」指令词。鸣潮保留无前缀的老写法，其余按展示名生成。

    不带游戏名时仍按鸣潮：老用户敲了半年的「分配老婆」「分配老公」不能因为新增
    多游戏支持而失效。老公与老婆各自一套词，避免「分配老公」被解释成鸣潮老婆。
    """
    if target_key == 'wife':
        return ('分配老婆', '分配今日老婆', '分配鸣潮老婆', '分配今日鸣潮老婆')
    if target_key == 'husband':
        return ('分配老公', '分配今日老公', '分配鸣潮老公', '分配今日鸣潮老公')
    if target_key == 'pgr':
        # 战双老婆不在目标表里，custom_role_target 会回落成鸣潮，拿不到正确标题
        return ('分配战双老婆', '分配今日战双老婆')
    title = custom_role_target(target_key).title
    return (f'分配{title}', f'分配今日{title}')


def _split_assign_game(role_name: str, target: str) -> tuple[str, str]:
    """角色名前带游戏名时以它为准。

    两种写法都要能用：`分配终末地老婆 @对方 莱万汀`（命令词已指明游戏）与
    `分配老婆 终末地 莱万汀`（游戏名落在参数里）。后者若当角色名去查，永远查不到。

    只在**同性别**的目标里找：`分配老公 异环 忌炎` 应落到异环老公池，而不是被
    异环老婆的目标截走——两类池子的角色与图堆互不相通。
    """
    suffix = custom_role_target(target).head_suffix
    # 战双老婆没有目标登记项，游戏名写在参数里时同样要剥掉：
    # 「分配战双老婆 露西亚」与「分配老婆 战双 露西亚」两种写法都要落到 pgr。
    if suffix == '老婆':
        for game, key in _EXTRA_ASSIGN_HEADS:
            for prefix in (f'{game}老婆', game):
                if role_name.startswith(prefix):
                    rest = role_name[len(prefix) :].lstrip(' 的')
                    if rest:
                        return key, rest
    for item in CUSTOM_ROLE_TARGETS.values():
        if not item.keyword or item.head_suffix != suffix:
            continue
        if role_name.startswith(item.keyword):
            rest = role_name[len(item.keyword) :].lstrip(' 的')
            if rest:
                return item.key, rest
    return target, role_name


async def _send_assign_wife(bot: Bot, ev: Event, target: str = 'wife') -> None:
    logger.info(f'{LOG_PREFIX} 用户 {ev.user_id} 发起分配命令({target})')

    target_user_id = _get_event_target_user_id(ev)
    if not target_user_id:
        return await _safe_send(bot, f'要分配给谁？用法：{_assign_words(target)[0]} @对方 角色名')

    role_name = _assignment_role_name(ev, str(target_user_id))
    # 游戏名可能写在参数里（「分配老婆 终末地 莱万汀」），也可能由命令词指定
    target, role_name = _split_assign_game(role_name, target)
    kind_title = _daily_kind_metadata(target).title
    if not role_name:
        return await _safe_send(bot, f'要分配哪个{kind_title}？用法：{_assign_words(target)[0]} @对方 角色名')

    candidates, error = await _load_candidates(target)
    if error or not candidates:
        return await _safe_send(bot, error or f'没有找到可用的{kind_title}角色。')

    candidates = _filter_by_mode(candidates, target)
    role = _find_assignable_wife(candidates, role_name)
    if role is None:
        return await _safe_send(bot, f'未找到名为“{role_name}”的{kind_title}角色。')

    record = _pick_role_record((role,), random)
    if record is None:
        logger.warning(f'{LOG_PREFIX} 主人分配{kind_title}未找到可用图片: {role.name}')
        return await _safe_send(bot, f'未找到“{role.name}”可用的{kind_title}图片。')
    image = record.image
    target_key = str(target_user_id)

    assigned_record = _record_to_dict(record, ev, target_key)
    assigned_record['assigned_by'] = _user_key(ev)
    assigned_record['assigned_by_name'] = name_from_event(ev)
    # 主人分配同样受「一天一个」约束：只写本池的话，对方上午抽的异环老婆会原样留着，
    # 一人两个老婆从此既离不掉（裸词离婚只认一个）也抽不了新的。故在同一把锁内把同组
    # 其它池与补偿桶一并清掉，并把替换结果告诉操作者。
    replaced: list[str] = []
    deletes: list[tuple[str, str]] = []
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        group = _daily_pool_group(target)
        for sibling in group:
            if sibling == target:
                continue
            raw = context.get(_daily_bucket_name(sibling), {}).get(target_key)
            if _has_active_wife(raw):
                replaced.append(_daily_item_title(sibling))
                deletes.append((_daily_bucket_name(sibling), target_key))
        # safe_wives 是被抢后重抽的补偿桶，只有老婆组有这套机制；分配任何老婆池都要
        # 一并清掉，否则补偿记录会在互斥判定里一直占着「今天已经有老婆」的名额。
        if 'wife' in group:
            safe_raw = context.get('safe_wives', {}).get(target_key)
            if _has_active_wife(safe_raw):
                safe_name = str(safe_raw.get('name') or '').strip()
                replaced.append(f'{safe_name}（补偿）' if safe_name else '补偿老婆')
                deletes.append(('safe_wives', target_key))
        await _save_daily_records(ev, [(_daily_bucket_name(target), target_key, assigned_record)], deletes)

    logger.info(
        f'{LOG_PREFIX} 主人 {ev.user_id} 将{kind_title} {role.name} 分配给 {target_key}, '
        f'ids={role.role_ids} image={image}, replaced={replaced}'
    )
    text = f'已把今天的{kind_title}{role.name}分配给对方。'
    if replaced:
        text += f'\n（已替换掉对方原来的{"、".join(replaced)}）'
    await _send_role_image(
        bot,
        role,
        image,
        text,
        target_key,
        ev.group_id is not None,
        kind=target,
    )


async def _send_assign_husband(bot: Bot, ev: Event, target: str = 'husband') -> None:
    """分配老公：先按总开关短路，再交给通用的按目标分配流程。

    老公按游戏分池后，各池的取候选、落桶与文案都与老婆一致，唯一差别是「总开关」：
    关掉「启用今日老公」时所有游戏的老公命令都不该生效，故在这里先判一次。
    """
    logger.info(f'{LOG_PREFIX} 用户 {ev.user_id} 发起分配老公命令({target})')
    if not _husband_available():
        return
    await _send_assign_wife(bot, ev, target)


async def _show_marry_member(bot: Bot, ev: Event, record: WifeRecord) -> list[str] | None:
    """把一条「娶到的群友」记录发出去；文案是否附带由 DailyWifeSendText 决定。"""
    text = _build_member_text(record.to_member(), 'marry') if bool(_cfg('DailyWifeSendText')) else None
    return await _send_marry_member_result_image(
        bot,
        record.to_member(),
        text,
        ev.user_id,
        ev.group_id is not None,
    )


async def _send_group_member_wife(bot: Bot, ev: Event) -> list[str] | None:
    if not _marry_member_enabled():
        return
    logger.info(f'{LOG_PREFIX} 用户 {ev.user_id} 触发了娶群友命令')
    if not ev.group_id:
        return await _safe_send(bot, '这个命令只能在群聊里使用。')

    user_key = _user_key(ev)

    # 锁内只读取「今天是否已娶过」的结论，头像下载与发送一律放到锁外：原本在临界区里
    # 直接 await 发送，同群任何一条命令都要等这次头像下载 + 网络往返走完才能继续。
    refusal: str | None = None
    existing_record: WifeRecord | None = None
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        marry_bucket = context.setdefault('marry_members', {})
        current = marry_bucket.get(user_key)
        if isinstance(current, dict):
            if current.get('divorced'):
                refusal = '你今天已经和群友离婚了，明天再来吧~'
            else:
                existing_record = _record_from_dict(current)

    if refusal is not None:
        return await _safe_send(bot, refusal)
    if existing_record is not None:
        return await _show_marry_member(bot, ev, existing_record)

    member = await _pick_group_member(ev, _event_rng(ev))
    if member is None:
        return await _safe_send(bot, '没有获取到本群成员，暂时娶不到群友。')

    logger.info(
        f'{LOG_PREFIX} marry_member user={ev.user_id} group={ev.group_id} '
        f'member={member.name} qq={member.user_id} avatar={member.avatar}'
    )
    record = WifeRecord.from_member(member)
    record_dict = _record_to_dict(record, ev, ev.user_id)
    reused_record: WifeRecord | None = None
    async with _daily_context_lock(ev):
        # 选人在锁外完成，期间同一用户可能已并发落库一条记录：此时以先落库的为准，
        # 否则后到的写入会把记录换掉，用户刚看到的头像与「今日群友」对不上。
        latest_context = await _load_daily_context(ev)
        latest = latest_context.setdefault('marry_members', {}).get(user_key)
        latest_record = _record_from_dict(latest) if isinstance(latest, dict) else None
        if latest_record is not None and not (isinstance(latest, dict) and latest.get('divorced')):
            reused_record = latest_record
        else:
            await _save_daily_records(ev, [('marry_members', user_key, record_dict)])

    if reused_record is not None:
        return await _show_marry_member(bot, ev, reused_record)

    text = _build_member_text(member, 'marry') if bool(_cfg('DailyWifeSendText')) else None
    await _send_marry_member_result_image(
        bot,
        member,
        text,
        ev.user_id,
        ev.group_id is not None,
    )


# 强娶缺省单价；实际取值由配置 DailyWifeMarryMemberCost 决定。
_MARRY_MEMBER_COST_DEFAULT = 30


def _marry_member_cost() -> int:
    """强娶单次消耗；配置为 0 或积分功能关闭时免费。

    积分关闭必须免费：那时没有任何积分来源，收费等于让命令永久不可用。
    """
    if not economy_enabled():
        return 0
    return _cfg_int('DailyWifeMarryMemberCost', _MARRY_MEMBER_COST_DEFAULT, minimum=0)


async def _send_marry_member_by_target(bot: Bot, ev: Event) -> list[str] | None:
    """强娶：把用户指定的群友娶为今日互动对象（艾特、QQ 号、官机 openid 三种形态）。

    与「娶群友」共用同一个 ``marry_members`` 桶，所以两条命令共享「每天一个、离婚当天
    不可再娶」的约束；差别只在目标由用户指定。随机路径取不到头像时能换下一个候选，
    指定路径没有备选，因此「本群查不到这个人」「这个人的头像拿不到」都必须明确回给
    用户，不能静默换一个人充数。

    头像在落库之前取到：指定的只有一个人，先写记录再发现发不出去的话，今天唯一的群友
    名额就被一个看不见的结果占掉了，用户明天才能再试。

    积分在头像取到之后、落库之前扣：任何拒绝分支（查不到人、头像失败、今天已娶、余额
    不足）都不能白扣分；并发下别人先落库或写库失败时原额退回。主人名单内免费（与
    「指定老婆」同一口径），但同样受每天一个的约束。
    """
    if not _marry_member_enabled():
        return
    logger.info(f'{LOG_PREFIX} 用户 {ev.user_id} 触发了强娶命令')
    if not ev.group_id:
        return await _safe_send(bot, '这个命令只能在群聊里使用。')

    # 与「指定老婆」同一套免费口径：核心配置 masters 名单内免费，其余用户照价扣。
    # 免费判定只影响扣费，不影响任何拒绝分支：主人同样受「每天一个」约束。
    price = _marry_member_cost()
    cost = 0 if _is_specify_free(ev) else price
    target_user_id = _get_event_target_user_id(ev)
    if not target_user_id:
        usage = (
            '要强娶谁？请艾特对方，或在命令后面写对方 QQ。\n'
            'QQ 官方机器人等没有 QQ 号的平台，直接艾特对方即可。'
        )
        if price > 0:
            usage += f'\n强娶每次消耗 {price} 积分（主人免费）。'
        return await _safe_send(bot, usage)
    # 解析结果与自身/机器人同 ID 时直接拒绝：强娶自己或娶机器人不是用户想要的结果
    self_ids = {str(ev.user_id)}
    for attr in ('bot_self_id', 'real_bot_id', 'self_id'):
        value = str(getattr(ev, attr, '') or '').strip()
        if value:
            self_ids.add(value)
    if target_user_id in self_ids:
        return await _safe_send(bot, '不能强娶自己哦~')

    user_key = _user_key(ev)
    refusal: str | None = None
    existing_record: WifeRecord | None = None
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        current = context.setdefault('marry_members', {}).get(user_key)
        if isinstance(current, dict):
            if current.get('divorced'):
                refusal = '你今天已经和群友离婚了，明天再来吧~'
            else:
                existing_record = _record_from_dict(current)

    if refusal is not None:
        return await _safe_send(bot, refusal)
    if existing_record is not None:
        # 重复发同一个人按幂等处理：连点两次不该报错，也不该白跑一次网络
        if existing_record.record_type == 'member' and str(existing_record.target_user_id or '') == target_user_id:
            return await _show_marry_member(bot, ev, existing_record)
        return await _safe_send(
            bot,
            f'你今天已经娶了「{existing_record.name}」，每天只能娶一个，明天再来吧~',
        )

    member = await _member_by_user_id(ev, target_user_id)
    if member is None:
        return await _safe_send(bot, '本群里没有找到这位群友，请确认对方在本群，或直接艾特一下对方。')
    if not member.avatar:
        return await _safe_send(bot, '这位群友的头像取不到，暂时娶不了，稍后再试试~')

    # 余额先看再下载头像：付不起的人不必让机器人白跑一趟图床。
    if cost > 0:
        try:
            balance = await _get_balance(ev.user_id, ev.bot_id)
        except RuntimeError as exc:
            return await _safe_send(bot, str(exc))
        if balance < cost:
            return await _safe_send(
                bot,
                f'强娶需要 {cost} 积分（主人免费），你还有 {balance} 分。先攒攒分再来吧~',
            )

    avatar = await _fetch_member_avatar_bytes(member)
    if avatar is None:
        return await _safe_send(bot, '这位群友的头像暂时没取到，稍后再试试~')

    spent = 0
    if cost > 0:
        if not await _spend_points(ev.user_id, ev.bot_id, cost):
            return await _safe_send(bot, '兑换失败，积分可能刚刚被用掉了，稍后再试试。')
        spent = cost

    logger.info(
        f'{LOG_PREFIX} marry_member_by_target user={ev.user_id} group={ev.group_id} '
        f'member={member.name} qq={member.user_id} cost={spent}'
    )
    record = WifeRecord.from_member(member)
    record_dict = _record_to_dict(record, ev, ev.user_id)
    reused_record: WifeRecord | None = None
    write_error: Exception | None = None
    async with _daily_context_lock(ev):
        # 头像下载在锁外完成，期间同一用户可能已并发落库一条记录：以先落库的为准，
        # 否则后到的写入会把记录换掉，用户刚看到的头像与「今日群友」对不上。
        latest_context = await _load_daily_context(ev)
        latest = latest_context.setdefault('marry_members', {}).get(user_key)
        latest_record = _record_from_dict(latest) if isinstance(latest, dict) else None
        if latest_record is not None and not (isinstance(latest, dict) and latest.get('divorced')):
            reused_record = latest_record
        else:
            try:
                await _save_daily_records(ev, [('marry_members', user_key, record_dict)])
            except Exception as exc:  # noqa: BLE001 - 落库失败必须先把积分退回去
                write_error = exc

    # 扣费与落库是两次独立写库：任何一边没成，都不能留下「扣了分没娶到」的账。
    if write_error is not None:
        if spent:
            await _add_points(ev.user_id, ev.bot_id, spent)
        raise write_error

    if reused_record is not None:
        if spent and not await _add_points(ev.user_id, ev.bot_id, spent):
            logger.warning(f'{LOG_PREFIX} 强娶并发复用记录，退回 {spent} 积分失败 user={ev.user_id}')
        return await _show_marry_member(bot, ev, reused_record)

    text = _build_member_text(member, 'marry') if bool(_cfg('DailyWifeSendText')) else None
    if spent:
        # 扣了分必须让用户看见：DailyWifeSendText 只控制角色文案，不控制这笔账。
        fee = f'已消耗 {spent} 积分'
        text = f'{text}\n{fee}' if text else fee
    await _send_plain_member_avatar(bot, avatar, text, ev.user_id, ev.group_id is not None)


async def _send_group_member_petpet(bot: Bot, ev: Event) -> list[str] | None:
    """用最近一次娶到的群友头像生成摸头表情包。

    记录取自「娶群友」写入的 ``marry_members`` 桶；未娶过时给出可操作提示，
    而不是静默失败或误用其它记录。
    """
    logger.info(f'{LOG_PREFIX} 用户 {ev.user_id} 触发了摸头命令')
    if not ev.group_id:
        return await _safe_send(bot, '这个命令只能在群聊里使用。')

    user_key = _user_key(ev)
    context = await _load_daily_context(ev)
    raw_record = context['marry_members'].get(user_key)
    if not _has_active_wife(raw_record):
        return await _safe_send(bot, '你还没有娶到群友，先发送“娶群友”试试。')
    record = _record_from_dict(raw_record)
    if record is None or record.record_type != 'member':
        return await _safe_send(bot, '没有找到可用的群友头像，重新发送“娶群友”试试。')

    await _send_member_petpet(bot, record.to_member())
    return None


_DEFAULT_GAME_ENABLED_KEYS: dict[str, tuple[str, bool]] = {
    'nte': ('DailyWifeNteEnabled', False),
    'pgr': ('DailyWifePgrEnabled', True),
    'endfield': ('DailyWifeEndfieldEnabled', True),
    'silver': ('DailyWifeSilverEnabled', True),
}


def _configured_default_game(group_id: str | int | None = None) -> str:
    """当前生效的「默认老婆」原始取值：本群单独设置优先，未设置时用全局配置。

    群级覆盖是「这个群的偏好」而不是全局策略，故取值顺序固定为「本群 → 全局」；
    群号为空（私聊、后台任务）时只有全局值可用。
    """
    override = group_game_raw(group_id)
    if override:
        return override
    return str(_cfg('DailyWifeDefaultGame') or '')


def _default_wife_mode(group_id: str | int | None = None) -> str:
    """读取「默认老婆」对应的抽取模式（本群设置优先，未设置时用全局）。

    所选游戏被关闭时回落到鸣潮，而不是让命令直接无响应：默认值是全局配置，
    管理员关掉某个作品之后，普通用户不该连「今日老婆」都抽不了。回退只记日志，
    不额外弹提示——每条抽取命令都附带一句「已回落」会把结果刷得很乱。
    """
    mode = default_wife_mode(_configured_default_game(group_id))
    for key, (enabled_key, enabled_default) in _DEFAULT_GAME_ENABLED_KEYS.items():
        if mode == key and not _cfg_bool(enabled_key, enabled_default):
            logger.info(f'{LOG_PREFIX} 默认老婆 {key} 未启用，回落到鸣潮')
            return 'wife'
    return mode


# 「今日老婆 角色名」跨池查找用的固定顺序：默认游戏排最前（常见路径只加载一个池），
# 其余按固定顺序补齐。只列参与「今日老婆」的游戏池；普通老婆有独立指令。
_SPECIFY_WIFE_MODE_ORDER: tuple[str, ...] = ('wife', 'nte', 'pgr', 'endfield', 'silver')
_SPECIFY_WIFE_MODE_FLAGS: dict[str, tuple[str, bool]] = {
    'nte': ('DailyWifeNteEnabled', False),
    'pgr': ('DailyWifePgrEnabled', True),
    'endfield': ('DailyWifeEndfieldEnabled', True),
    'silver': ('DailyWifeSilverEnabled', True),
}


def _specify_mode_enabled(mode: str) -> bool:
    """该老婆池当前能否参与指定：鸣潮没有独立开关，始终可用。"""
    flag = _SPECIFY_WIFE_MODE_FLAGS.get(mode)
    if flag is None:
        return True
    key, default = flag
    return _cfg_bool(key, default)


async def _resolve_specify_wife_mode(specified_name: str, default_mode: str) -> tuple[str, str | None]:
    """为「今日老婆 角色名」确定角色所在的作品池，用户不必再写游戏名。

    返回 ``(mode, error)``。默认游戏池优先：角色在默认池里就只加载这一个池；
    找不到再按固定顺序查其余已开启的作品池。默认池加载失败的原始错误必须保留，
    否则图库鉴权/令牌问题会被「未找到角色」盖住，用户会以为角色名写错了。
    """
    needle = _normalize_role_name(specified_name).casefold()
    order = [default_mode]
    for mode in _SPECIFY_WIFE_MODE_ORDER:
        if mode != default_mode:
            order.append(mode)
    default_error: str | None = None
    for mode in order:
        if not _specify_mode_enabled(mode):
            continue
        candidates, error = await _load_candidates(mode)
        if error or not candidates:
            if mode == default_mode and error:
                default_error = error
            continue
        for candidate in candidates:
            if _normalize_role_name(candidate.name).casefold() == needle:
                return mode, None
    if default_error:
        return default_mode, default_error
    return default_mode, f'未找到名为“{specified_name}”的老婆角色。'


async def _send_default_daily_wife(bot: Bot, ev: Event, specified_name: str = '') -> list[str] | None:
    """不带游戏名的「今日老婆」：按本群（或全局）默认游戏分发到对应作品的抽取实现。

    带角色名指定时不要求写游戏名：自动在已开启的作品池里找这个角色（默认游戏优先），
    找到后切到对应作品的池子，记录、文案与每日互斥都按那个作品走。
    战双有独立的抽取流程（自己的扣费、候选与文案），不能走 `_send_daily_wife`，故单独分叉。
    延迟导入是为了避开 pgr ↔ daily 的循环依赖：pgr 反向引用本模块的 `_build_text`。
    """
    # 传群号而非 None：不同群可以各自设定默认游戏，用全局值会让群设置形同虚设
    mode = _default_wife_mode(ev.group_id)
    if specified_name:
        mode, error = await _resolve_specify_wife_mode(specified_name, mode)
        if error:
            return await _safe_send(bot, error)
    if mode == 'pgr':
        from .pgr import _send_daily_pgr_wife

        await _send_daily_pgr_wife(bot, ev, specified_name)
        return None
    return await _send_daily_wife(bot, ev, mode=mode, specified_name=specified_name)


async def _send_wife_list(
    bot: Bot,
    ev: Event,
    mode: str = 'wife',
    modes: tuple[str, ...] | None = None,
) -> None:
    logger.debug(f'{LOG_PREFIX} 用户 {ev.user_id} 在群 {ev.group_id} 请求了 {mode} 列表')
    if modes:
        title_text, items = await _wife_group_list_items(ev, modes)
    else:
        title_text, items = await _wife_list_items(ev, mode)
    plain_text = _wife_list_text_from_items(title_text, items)
    # 官方机器人模式走 Markdown 引用块：该链路不支持合并转发，且裸文本多行会被折叠
    if _qq_bot_mode_enabled() and _is_official_qq_event(ev):
        await _safe_send(bot, MessageSegment.markdown(_blockquote_markdown(plain_text)))
        return
    if len(items) > LIST_FORWARD_THRESHOLD:
        await _safe_send(
            bot,
            MessageSegment.node([plain_text]),
        )
        return
    await _safe_send(bot, plain_text)


@specify_wife_sv.on_prefix(
    ('今日老婆', '娶婆娘', 'jrlp', 'qlp'),
    block=True,
    to_ai="""为当前用户指定今天的老婆角色。
    无需写游戏名：直接写角色名即可，会自动在已开启的作品池里匹配（默认游戏优先）；
    仅当用户明确指定老婆角色名时调用；随机抽取请调 daily_wife_full，查列表请调 daily_wife_list。
    Args:
        text: 指定的老婆角色名，例如“今汐”“阿芙”；需具备「今日老婆-指定老婆」服务权限（默认主人）。
    """,
    covers=['按角色名指定当前用户的今日老婆（无需写游戏名，自动匹配已开启作品；需指定老婆服务权限）'],
    aliases=['今日老婆·指定老婆'],
)
async def daily_wife_prefix(bot: Bot, ev: Event) -> list[str] | None:
    specified_name = str(ev.text or '').strip()
    # GsCore may select this prefix matcher before the exact help matcher and
    # expose "今日老婆帮助" as command="今日老婆", text="帮助". Route that
    # unambiguous alias to the real help handler instead of looking up a role.
    if str(ev.command or '').strip() in {'今日老婆', '娶婆娘', 'jrlp', 'qlp'} and specified_name == '帮助':
        from .help import daily_wife_help

        return await daily_wife_help(bot, ev)
    if specified_name == '列表':
        # 「今日老婆 列表」与「老婆列表」等价：群维度记录，合并所有游戏的老婆池
        return await _send_wife_list(bot, ev, modes=DAILY_WIFE_KINDS)
    if specified_name == '离婚':
        # 「今日老婆离婚」也是离婚命令词，但本 prefix 的 priority 比 divorce_sv 小，
        # core 先命中这里、block=True 又中断后续，故在此转发，否则「离婚」会被当角色名。
        from .divorce import divorce_wife

        return await divorce_wife(bot, ev)
    await _send_default_daily_wife(bot, ev, specified_name)


@daily_wife_sv.on_fullmatch(
    ('今日老婆', '娶婆娘', 'jrlp', 'qlp'),
    block=True,
    to_ai="""随机抽取当前用户今天的老婆。
    当用户说“今日老婆”“我今天老婆是谁”“帮我娶个老婆”且没有指定角色名时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['鸣潮角色每日随机抽取（每天一次、全天固定），返回角色名与立绘'],
    aliases=['今日老婆·抽老婆', '今日老婆·今日老婆', '今日老婆·娶婆娘'],
)
async def daily_wife_full(bot: Bot, ev: Event) -> None:
    # 抽取哪个作品由「本群设置 → 全服配置 DailyWifeDefaultGame」决定，
    # 可分别用「设置本群老婆」「设置默认老婆」切换
    await _send_default_daily_wife(bot, ev)


@specify_wife_sv.on_prefix(
    '今日鸣潮老婆',
    block=True,
    to_ai="""为当前用户指定今天的鸣潮老婆角色。
    仅当用户明确指定了鸣潮角色名时调用；随机抽取请调用 daily_mingchao_wife_full。
    Args:
        text: 鸣潮角色名，例如“今汐”；需具备「今日老婆-指定老婆」服务权限（默认主人）。
    """,
    covers=['按角色名指定当前用户的今日鸣潮老婆（需指定老婆服务权限）'],
    aliases=['今日老婆·指定鸣潮老婆'],
)
async def daily_mingchao_wife_prefix(bot: Bot, ev: Event) -> None:
    # 与「今日老婆」同一池：显式写出游戏名只是让命令可读，不另开桶。
    text = str(ev.text or '').strip()
    if text == '列表':
        return await _send_wife_list(bot, ev, mode='wife')
    if text == '离婚':
        from .divorce import divorce_wife

        return await divorce_wife(bot, ev)
    await _send_daily_wife(bot, ev, mode='wife', specified_name=text)


@daily_wife_sv.on_fullmatch(
    '今日鸣潮老婆',
    block=True,
    to_ai="""随机抽取当前用户今天的鸣潮老婆。
    当用户说“今日鸣潮老婆”且没有指定角色名时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['鸣潮角色每日随机抽取（与「今日老婆」同一个池）'],
    aliases=['今日老婆·抽鸣潮老婆', '今日老婆·今日鸣潮老婆'],
)
async def daily_mingchao_wife_full(bot: Bot, ev: Event) -> None:
    await _send_daily_wife(bot, ev, mode='wife', specified_name='')


@specify_wife_sv.on_prefix(
    '今日异环老婆',
    block=True,
    to_ai="""为当前用户指定今天的异环老婆角色。
    该功能需要先在控制台开启。仅当用户明确指定了异环角色名时调用；随机抽取请调用 daily_nte_wife_full。
    Args:
        text: 异环角色名；需具备「今日老婆-指定老婆」服务权限（默认主人）。
    """,
    covers=['按角色名指定当前用户的今日异环老婆（需指定老婆服务权限）'],
    aliases=['今日老婆·指定异环老婆'],
)
async def daily_nte_wife_prefix(bot: Bot, ev: Event) -> None:
    if not _cfg_bool('DailyWifeNteEnabled', False):
        return
    # 「今日异环老婆 列表 / 离婚」是同一入口的子命令：不转发的话它们会被当成
    # 角色名去查库，回一句「未找到名为『列表』的异环老婆角色」。
    text = str(ev.text or '').strip()
    if text == '列表':
        return await _send_wife_list(bot, ev, mode='nte')
    if text == '离婚':
        from .divorce import divorce_nte

        return await divorce_nte(bot, ev)
    await _send_daily_wife(bot, ev, mode='nte', specified_name=text)


@daily_nte_wife_sv.on_fullmatch(
    '今日异环老婆',
    block=True,
    to_ai="""随机抽取当前用户今天的异环老婆。
    该功能需要先在控制台开启。
    Args:
        text: 无需参数，留空。
    """,
    covers=['异环(NTE)角色每日随机抽取，返回角色名与立绘'],
    aliases=['今日老婆·抽异环老婆', '今日老婆·今日异环老婆'],
)
async def daily_nte_wife_full(bot: Bot, ev: Event) -> None:
    if not _cfg_bool('DailyWifeNteEnabled', False):
        return
    await _send_daily_wife(bot, ev, mode='nte', specified_name='')


@specify_wife_sv.on_prefix(
    '今日终末地老婆',
    block=True,
    to_ai="""为当前用户指定今天的终末地老婆角色。
    该功能需要先在控制台开启，且角色必须已由管理员上传过图片。
    仅当用户明确指定了终末地角色名时调用；随机抽取请调用 daily_endfield_wife_full。
    Args:
        text: 终末地角色名；需具备「今日老婆-指定老婆」服务权限（默认主人）。
    """,
    covers=['按角色名指定当前用户的今日终末地老婆（需指定老婆服务权限）'],
    aliases=['今日老婆·指定终末地老婆'],
)
async def daily_endfield_wife_prefix(bot: Bot, ev: Event) -> None:
    if not _cfg_bool('DailyWifeEndfieldEnabled', True):
        return
    text = str(ev.text or '').strip()
    if text == '列表':
        return await _send_wife_list(bot, ev, mode='endfield')
    if text == '离婚':
        from .divorce import divorce_endfield

        return await divorce_endfield(bot, ev)
    await _send_daily_wife(bot, ev, mode='endfield', specified_name=text)


@daily_endfield_wife_sv.on_fullmatch(
    '今日终末地老婆',
    block=True,
    to_ai="""随机抽取当前用户今天的终末地老婆。
    该功能需要先在控制台开启；素材来自管理员上传的自定义角色。
    Args:
        text: 无需参数，留空。
    """,
    covers=['终末地角色每日随机抽取（素材来自自定义上传）'],
    aliases=['今日老婆·抽终末地老婆', '今日老婆·今日终末地老婆'],
)
async def daily_endfield_wife_full(bot: Bot, ev: Event) -> None:
    if not _cfg_bool('DailyWifeEndfieldEnabled', True):
        return
    await _send_daily_wife(bot, ev, mode='endfield', specified_name='')


@specify_wife_sv.on_prefix(
    '今日白银之城老婆',
    block=True,
    to_ai="""为当前用户指定今天的白银之城老婆角色。
    该功能需要先在控制台开启，且角色必须已由管理员上传过图片。
    仅当用户明确指定了白银之城角色名时调用；随机抽取请调用 daily_silver_wife_full。
    Args:
        text: 白银之城角色名；需具备「今日老婆-指定老婆」服务权限（默认主人）。
    """,
    covers=['按角色名指定当前用户的今日白银之城老婆（需指定老婆服务权限）'],
    aliases=['今日老婆·指定白银之城老婆'],
)
async def daily_silver_wife_prefix(bot: Bot, ev: Event) -> None:
    if not _cfg_bool('DailyWifeSilverEnabled', True):
        return
    text = str(ev.text or '').strip()
    if text == '列表':
        return await _send_wife_list(bot, ev, mode='silver')
    if text == '离婚':
        from .divorce import divorce_silver

        return await divorce_silver(bot, ev)
    await _send_daily_wife(bot, ev, mode='silver', specified_name=text)


@daily_silver_wife_sv.on_fullmatch(
    '今日白银之城老婆',
    block=True,
    to_ai="""随机抽取当前用户今天的白银之城老婆。
    该功能需要先在控制台开启；素材来自管理员上传的自定义角色。
    Args:
        text: 无需参数，留空。
    """,
    covers=['白银之城角色每日随机抽取（素材来自自定义上传）'],
    aliases=['今日老婆·抽白银之城老婆', '今日老婆·今日白银之城老婆'],
)
async def daily_silver_wife_full(bot: Bot, ev: Event) -> None:
    if not _cfg_bool('DailyWifeSilverEnabled', True):
        return
    await _send_daily_wife(bot, ev, mode='silver', specified_name='')


@specify_wife_sv.on_prefix(
    ('今日普通老婆', '普通老婆', 'ptlp', 'jrptlp'),
    block=True,
    to_ai="""为当前用户指定今天的普通老婆（二次元作品角色）。
    仅当用户明确指定角色名或作品名时调用；随机抽取请调 daily_normal_wife_full，查列表请调 daily_normal_wife_list。
    Args:
        text: 指定的普通老婆角色名或作品名；需具备「今日老婆-指定老婆」服务权限（默认主人）。
    """,
    covers=['按角色名或作品名指定当前用户的今日普通老婆（需指定老婆服务权限）'],
    aliases=['今日老婆·指定普通老婆', '今日老婆·指定动漫老婆'],
)
async def daily_normal_wife_prefix(bot: Bot, ev: Event) -> None:
    specified_name = str(ev.text or '').strip()
    if specified_name == '列表':
        return await _send_wife_list(bot, ev, mode='normal')
    await _send_daily_wife(bot, ev, mode='normal', specified_name=specified_name)


@daily_normal_wife_sv.on_fullmatch(
    ('今日普通老婆', '普通老婆', 'ptlp', 'jrptlp'),
    block=True,
    to_ai="""随机抽取当前用户今天的普通老婆（二次元作品角色）。
    当用户说“今日普通老婆”“普通老婆”且没有指定角色名时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['二次元动漫角色（跨作品）每日随机抽取，返回「来自{作品}的{角色}」'],
    aliases=['今日老婆·抽普通老婆', '今日老婆·今日普通老婆', '今日老婆·动漫老婆'],
)
async def daily_normal_wife_full(bot: Bot, ev: Event) -> None:
    await _send_daily_wife(bot, ev, mode='normal', specified_name='')


@wife_list_sv.on_fullmatch(
    ('普通老婆列表', '查看普通老婆列表'),
    block=True,
    to_ai="""查看今日已抽取的普通老婆记录列表。
    当用户询问“普通老婆列表”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['普通（动漫）老婆的今日抽取记录与可抽角色'],
    aliases=['今日老婆·普通老婆列表', '今日老婆·动漫老婆列表'],
)
async def daily_normal_wife_list(bot: Bot, ev: Event) -> None:
    await _send_wife_list(bot, ev, mode='normal')


@wife_list_sv.on_fullmatch(
    ('老婆列表', '查看老婆列表'),
    block=True,
    to_ai="""查看可抽取的老婆角色列表。
    当用户询问“老婆列表”“有哪些老婆可以抽”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['鸣潮可抽取角色名单与今日已抽取记录'],
    aliases=['今日老婆·老婆列表', '今日老婆·可抽角色'],
)
async def daily_wife_list(bot: Bot, ev: Event) -> None:
    # 列表是「本群每个人今天抽到的老婆」，属于群维度记录、不按作品拆分。但五个游戏
    # 各有独立的桶（nte_wives / endfield_wives …），只读 wives 会让默认非鸣潮的群
    # 永远显示「还没有记录」，所以必须合并所有老婆池再展示。
    await _send_wife_list(bot, ev, modes=DAILY_WIFE_KINDS)


# 「今日老婆 列表」与「老婆列表」等价，但它是查询命令、不该要指定老婆的权限。
# 单独挂在低权限 SV 上，普通成员才能用（挂在 pm=1 的 SV 下会被 core 直接跳过）。
daily_subcommand_sv.on_fullmatch(('今日老婆 列表', '今日老婆列表'), block=True)(daily_wife_list)


@default_game_view_sv.on_fullmatch(
    ('默认老婆', '查看默认老婆', '默认老婆游戏', '默认游戏', '查看默认游戏'),
    block=True,
    to_ai="""查看默认抽取哪个游戏，以及可切换的作品列表（老婆与老公共用这一份设置）。
    当用户询问“默认老婆是哪个游戏”“默认抽哪个游戏”“怎么改默认”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['查询默认老婆/老公对应的游戏（配置项 DailyWifeDefaultGame）'],
    aliases=['今日老婆·默认老婆'],
)
async def default_wife_game_view(bot: Bot, ev: Event) -> None:
    group_id = str(ev.group_id or '')
    effective = _default_wife_mode(group_id)
    configured = default_wife_mode(_configured_default_game(group_id))
    global_label = default_wife_game_label(default_wife_mode(str(_cfg('DailyWifeDefaultGame') or '')))
    lines = [f'当前默认老婆：{default_wife_game_label(effective)}']
    # 有群级覆盖时把「本群 / 全服」两层来源都写清楚：否则群里看到的值与控制台配置不一致，
    # 管理员会以为设置没保存
    if group_game_raw(group_id):
        lines.append(f'（本群单独设置；全服默认：{global_label}）')
    # 配置值与生效值不一致，说明所选作品被关掉了：必须说清，否则用户会以为设置没保存
    if effective != configured:
        lines.append(f'（配置为{default_wife_game_label(configured)}，但该作品未启用，已回落到鸣潮）')
    lines.append(f'可选：{" / ".join(DEFAULT_WIFE_GAME_MODES)}')
    lines.append('老婆和老公都按这个游戏抽（今天抽哪家 = 这个设置 + 命令里写的游戏名）')
    lines.append('修改本群：设置本群老婆 终末地（群主/群管理）')
    lines.append('修改全服默认：设置默认老婆 异环')
    await _safe_send(bot, '\n'.join(lines))


@default_game_sv.on_prefix(
    ('设置默认老婆', '默认老婆设置', '切换默认老婆', '设置默认老公', '设置默认游戏', '切换默认游戏'),
    block=True,
    to_ai="""把默认抽取的游戏改成指定作品，立即生效。这是全服设置，老婆与老公共用。
    仅当用户明确要切换默认游戏时调用；不能用于抽取角色。
    Args:
        text: 游戏名，可选：鸣潮 / 异环 / 战双 / 终末地 / 白银之城。
    """,
    covers=['修改默认老婆/老公对应的游戏（写入 DailyWifeDefaultGame，立即生效）'],
    aliases=['今日老婆·设置默认老婆', '今日老婆·设置默认老公'],
)
async def default_wife_game_set(bot: Bot, ev: Event) -> None:
    raw = str(ev.text or '').strip().strip('"“”‘’')
    options = ' / '.join(DEFAULT_WIFE_GAME_MODES)
    if not raw:
        return await _safe_send(bot, f'请在命令后加上游戏名，例如：设置默认老婆 异环\n可选：{options}')
    if raw not in DEFAULT_WIFE_GAME_MODES:
        return await _safe_send(bot, f'不支持的游戏：{raw}\n可选：{options}')
    # 写入即落盘（StringConfig.set_config 内部会 write_config），无需重启
    if not DailyWifeConfig.set_config('DailyWifeDefaultGame', raw):
        return await _safe_send(
            bot,
            '保存失败：未找到配置项或配置文件不可写，请检查 data/TodayWaifu/config.json 的权限。',
        )
    # 这里只改了全服默认：按全局口径算生效值，不能读本群覆盖，否则本群已单独设置时
    # 提示会拿别人的值当结果
    effective = _default_wife_mode()
    text = f'全服默认游戏已设置为：{raw}（「今日老婆」与「今日老公」都抽它）'
    # 设置了却抽不到是常见的困惑来源：当场说明会回落到哪个作品，比让用户自己试更省事
    if default_wife_game_label(effective) != raw:
        text += f'\n注意：{raw}当前未启用，抽取时会回落到{default_wife_game_label(effective)}；请先在控制台开启它'
    await _safe_send(bot, text)


# 裸命令兜底：core 的 prefix 匹配要求消息严格长于命令词（trigger._check_prefix），
# 只发「设置默认老婆」不跟游戏名时不会命中任何触发器，看起来像机器人没反应。
# 同一处理器再登记一份 fullmatch，让「没带参数」也能拿到可选列表。
default_game_sv.on_fullmatch(
    ('设置默认老婆', '默认老婆设置', '切换默认老婆', '设置默认老公', '设置默认游戏', '切换默认游戏'),
    block=True,
)(default_wife_game_set)


def _can_edit_group_game(ev: Event) -> bool:
    """能否改本群默认游戏：与「拉黑群」共用群管理判定，不另立一套权限口径。

    除 core 的群主/群管理/主人身份外，插件「主人权限白名单」也放行——QQ 官方机器人
    不提供群身份，官机群的管理员只能靠主人名单授权。
    """
    return _is_group_manager(ev)


def _group_game_argument(ev: Event) -> str:
    """取游戏名参数；顺带兼容「设置本群老婆游戏 异环」这种把「游戏」也打进来的写法。"""
    text = str(ev.text or '').strip().strip('"“”‘’')
    for prefix in ('游戏', '的'):
        if text.startswith(prefix):
            return text[len(prefix) :].strip().strip('"“”‘’')
    return text


@group_game_view_sv.on_fullmatch(
    ('本群默认老婆', '本群老婆游戏', '查看本群默认老婆', '本群默认游戏', '查看本群默认游戏'),
    block=True,
    to_ai="""查看本群默认抽取哪个游戏（老婆与老公共用这一份设置，不传参数）。
    当用户问“本群默认老婆是什么”“这个群抽哪个游戏”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['查询本群默认游戏（群级覆盖，未设置时跟随全服）'],
    aliases=['今日老婆·本群默认老婆'],
)
async def group_wife_game_view(bot: Bot, ev: Event) -> None:
    group_id = str(ev.group_id or '')
    global_label = default_wife_game_label(default_wife_mode(str(_cfg('DailyWifeDefaultGame') or '')))
    if str(getattr(ev, 'user_type', '')) != 'group' or not group_id:
        return await _safe_send(
            bot,
            f'「本群默认老婆」只能在群里查：这是群级设置，私聊没有「本群」。\n全服默认：{global_label}',
        )
    override = group_game_raw(group_id)
    effective = _default_wife_mode(group_id)
    lines = [f'本群默认游戏：{default_wife_game_label(effective)}（今日老婆与今日老公都抽它）']
    if override:
        lines.append(f'（本群单独设置；全服默认：{global_label}）')
    else:
        lines.append(f'（未单独设置，跟随全服默认：{global_label}）')
    # 设了却抽不到是常见的困惑来源，当场说明回落结果
    if effective != default_wife_mode(override or str(_cfg('DailyWifeDefaultGame') or '')):
        lines.append(f'注意：所设游戏未启用，实际会回落到{default_wife_game_label(effective)}')
    lines.append(f'可选：{" / ".join(DEFAULT_WIFE_GAME_MODES)}')
    lines.append('修改（群主/群管理）：设置本群老婆 终末地；恢复跟随全服：设置本群老婆 默认')
    await _safe_send(bot, '\n'.join(lines))


@group_game_sv.on_prefix(
    ('设置本群老婆', '设置本群默认老婆', '本群老婆设置', '设置本群老公', '设置本群游戏', '设置本群默认游戏'),
    block=True,
    to_ai="""把本群默认抽取的游戏改成指定作品，只影响当前群。老婆与老公共用这份设置。
    仅当用户明确要切换本群的默认游戏时调用；不能用于抽取角色。
    Args:
        text: 游戏名，可选：鸣潮 / 异环 / 战双 / 终末地 / 白银之城；填「默认」则恢复跟随全服。
    """,
    covers=['修改本群默认游戏（群主/群管理员，只影响当前群；老婆与老公都按它抽）'],
    aliases=['今日老婆·设置本群老婆', '今日老婆·设置本群老公'],
)
async def group_wife_game_set(bot: Bot, ev: Event) -> None:
    options = ' / '.join(DEFAULT_WIFE_GAME_MODES)
    group_id = str(ev.group_id or '')
    # 先判群聊再判权限：私聊里 user_pm 同样是普通成员，先说权限会把人引到错误方向
    if str(getattr(ev, 'user_type', '')) != 'group' or not group_id:
        return await _safe_send(
            bot,
            '这条命令只能在群里用：本群默认老婆是群级设置，私聊里没有「本群」。\n查看全服默认：默认老婆',
        )
    if not _can_edit_group_game(ev):
        current = default_wife_game_label(_default_wife_mode(group_id))
        return await _safe_send(
            bot,
            f'只有群主、群管理员（或机器人主人/超管）能改本群默认老婆。\n本群当前：{current}\n查看设置：本群默认老婆',
        )

    raw = _group_game_argument(ev)
    if not raw:
        return await _safe_send(
            bot,
            f'请在命令后加上游戏名，例如：设置本群老婆 终末地\n可选：{options}\n恢复跟随全服：设置本群老婆 默认',
        )
    label = normalise_game_label(raw)
    # 撤销词与写错参数都会让 label 为空，必须区分：写错时不能把已有设置悄悄删掉
    if not label and raw not in GROUP_GAME_RESET_WORDS:
        return await _safe_send(
            bot,
            f'不支持的游戏：{raw}\n可选：{options}\n恢复跟随全服：设置本群老婆 默认',
        )
    if not save_group_game(group_id, label or raw):
        return await _safe_send(bot, '保存失败：数据目录不可写，请检查 data/TodayWaifu 的权限。')

    if not label:
        global_label = default_wife_game_label(default_wife_mode(str(_cfg('DailyWifeDefaultGame') or '')))
        return await _safe_send(bot, f'已恢复跟随全服默认：本群「今日老婆」与「今日老公」现在都抽{global_label}')

    effective = _default_wife_mode(group_id)
    text = f'本群默认游戏已设置为：{label}（「今日老婆」与「今日老公」都抽它）'
    # 设置了却抽不到是常见的困惑来源：当场说明会回落到哪个作品，比让用户自己试更省事
    if default_wife_game_label(effective) != label:
        text += f'\n注意：{label}当前未启用，抽取时会回落到{default_wife_game_label(effective)}；请先在控制台开启它'
    text += '\n此设置只影响本群，其它群仍按各自设置或全服默认。'
    await _safe_send(bot, text)


# 裸命令兜底：core 的 prefix 匹配要求消息严格长于命令词，只发「设置本群老婆」不会命中
# 任何触发器，看起来像机器人没反应。同一处理器再登记 fullmatch，让「没带参数」也能拿到用法。
group_game_sv.on_fullmatch(
    ('设置本群老婆', '设置本群默认老婆', '本群老婆设置', '设置本群老公', '设置本群游戏', '设置本群默认游戏'),
    block=True,
)(group_wife_game_set)


# 分配指令的全部写法：老婆与老公各自一套，分别挂在两个服务上。
# 全部挂在单一处理器上，靠 `ev.command`（core 记录的实际命中的命令词）反查目标，
# 而不是为每个目标各注册一份闭包——闭包注册无法被兼容清单脚本静态识别，
# 清单会以为「分配老婆」这些指令消失了，兼容性守卫随之失效。
# 战双老婆没有登记在 CUSTOM_ROLE_TARGETS 里（它有独立的 pgr.py 与素材目录），
# 但用户同样需要「分配战双老婆」：单独登记一条只参与指令解析的别名，走 pgr 池。
_EXTRA_ASSIGN_HEADS: tuple[tuple[str, str], ...] = (('战双', 'pgr'),)


def _assign_words_for(suffix: str) -> tuple[str, ...]:
    """按称呼（老婆/老公）汇总各目标的分配指令词，去重并保持目标表顺序。"""
    words = [
        word
        for target in CUSTOM_ROLE_TARGETS.values()
        if target.head_suffix == suffix
        for word in _assign_words(target.key)
    ]
    if suffix == '老婆':
        # 目标表里没有战双老婆，词表得单独补：否则「分配战双老婆」完全没有触发器，
        # 用户发出去得不到任何回应（而同结构的「分配战双老公」是好的）。
        words.extend(('分配战双老婆', '分配今日战双老婆'))
    return tuple(dict.fromkeys(words))


_ASSIGN_WORDS: tuple[str, ...] = _assign_words_for('老婆')
_HUSBAND_ASSIGN_WORDS: tuple[str, ...] = _assign_words_for('老公')
# 解析分配参数时要剥掉全部指令词（含老公的），否则「分配异环老公 @某人 忌炎」里的
# 「分配」与「异环老公」会被当成角色名的一部分，永远查不到。
_ALL_ASSIGN_WORDS: tuple[str, ...] = tuple(dict.fromkeys(_ASSIGN_WORDS + _HUSBAND_ASSIGN_WORDS))


def _assign_target_from_command(command: str, fallback: str = 'wife') -> str:
    """由命中的命令词反查目标：`分配终末地老婆` → endfield。

    按「游戏名 + 称呼」整体匹配并取最长命中：只比游戏名时，`分配异环老公` 会被
    异环老婆的目标截走（两者都含「异环」），结果去老婆池里找一个男角色。
    命令词里不含游戏名时（`分配老婆`/`分配老公`）回落到调用方给的缺省目标。
    """
    text = str(command or '')
    matched: tuple[int, str] | None = None
    for item in CUSTOM_ROLE_TARGETS.values():
        if not item.keyword:
            continue
        head = f'{item.keyword}{item.head_suffix}'
        if head in text and (matched is None or len(head) > matched[0]):
            matched = (len(head), item.key)
    # 战双老婆没有目标登记项，但「分配战双老婆」的命中词同样要能反查到 pgr
    for game, key in _EXTRA_ASSIGN_HEADS:
        head = f'{game}老婆'
        if head in text and (matched is None or len(head) > matched[0]):
            matched = (len(head), key)
    return matched[1] if matched else fallback


def husband_target_for_event(ev: Event, command: str) -> str:
    """老公命令该用哪个池：命令里写明游戏名就以它为准，裸词跟随本群/全服默认游戏。

    「今日老公」「老公列表」「分配老公」「老公离婚」这些不带游戏名的历史写法，与
    「今日老婆」共用同一份设置（`设置本群老婆`）：群设成终末地，两个称呼都落在终末地，
    不再出现「老婆抽终末地、老公抽鸣潮」的割裂。带游戏名的写法（`今日异环老公`）
    仍然只认自己写的那个池，否则用户明确的指定会被群设置改掉。

    取的是 `_default_wife_mode` 的**生效值**而非原始设置：某个作品被 `启用今日X老婆`
    关掉时，设置界面已经提示「会回落到鸣潮」，那么「今日老公」也得回落到鸣潮老公，
    否则群主看到的提示与实际抽取不一致。
    """
    explicit = _assign_target_from_command(command, '')
    if not explicit:
        # AI 工具路由会把 ev.command 覆写成触发器注册时的首个关键词（「今日老公」），
        # 用户原话里的「异环」只剩在 text / raw_text 里。不看这两处就会落到本群默认池，
        # 把记录写进错误的分片——这是唯一会真正串池的路径。
        explicit = _assign_target_from_command(
            f'{getattr(ev, "text", "") or ""} {getattr(ev, "raw_text", "") or ""}', ''
        )
    return explicit or husband_kind_for_wife_mode(_default_wife_mode(ev.group_id))


@assign_wife_sv.on_prefix(
    _ASSIGN_WORDS,
    block=True,
    to_ai="""为指定用户分配今日老婆。
    当管理员或用户说“给某人分配老婆”“分配今日老婆 @某人 角色名”“分配终末地老婆 @某人 角色名”时调用。
    带游戏名的写法（鸣潮/异环/终末地/白银之城）只从该游戏的池子里取角色；不带时按鸣潮。
    Args:
        text: 分配参数，通常包含目标用户和角色名，例如“@用户 今汐”。
    """,
    covers=['机器人主人为指定用户分配今日老婆（含角色名，支持按游戏分配）'],
    aliases=['今日老婆·分配老婆'],
)
async def assign_wife(bot: Bot, ev: Event) -> None:
    await _send_assign_wife(bot, ev, _assign_target_from_command(getattr(ev, 'command', '')))


@assign_wife_sv.on_fullmatch(
    _ASSIGN_WORDS,
    block=True,
    to_ai="""显示分配今日老婆的用法。
    当用户只说“分配老婆”“分配终末地老婆”但没有提供目标或角色名时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['「分配老婆」的用法说明（含按游戏分配）'],
    aliases=['今日老婆·分配老婆用法'],
)
async def assign_wife_usage(bot: Bot, ev: Event) -> None:
    await _send_assign_wife(bot, ev, _assign_target_from_command(getattr(ev, 'command', '')))


@assign_husband_sv.on_prefix(
    _HUSBAND_ASSIGN_WORDS,
    block=True,
    to_ai="""为指定用户分配今日老公。
    当管理员或用户说“给某人分配老公”“分配今日老公 @某人 角色名”“分配异环老公 @某人 角色名”时调用。
    带游戏名的写法只从该游戏的老公池里取角色；不带时跟随本群默认游戏。
    Args:
        text: 分配参数，通常包含目标用户和老公名，例如“@用户 忌炎”。
    """,
    covers=['机器人主人为指定用户分配今日老公（含角色名，支持按游戏分配，裸词跟随本群默认游戏）'],
    aliases=['今日老婆·分配老公'],
)
async def assign_husband(bot: Bot, ev: Event) -> None:
    await _send_assign_husband(bot, ev, husband_target_for_event(ev, getattr(ev, 'command', '')))


@assign_husband_sv.on_fullmatch(
    _HUSBAND_ASSIGN_WORDS,
    block=True,
    to_ai="""显示分配今日老公的用法。
    当用户只说“分配老公”但没有提供目标或角色名时调用。
    不带游戏名的“分配老公”跟随本群默认游戏。
    Args:
        text: 无需参数，留空。
    """,
    covers=['「分配老公」的用法说明（含按游戏分配，裸词跟随本群默认游戏）'],
    aliases=['今日老婆·分配老公用法'],
)
async def assign_husband_usage(bot: Bot, ev: Event) -> None:
    await _send_assign_husband(bot, ev, husband_target_for_event(ev, getattr(ev, 'command', '')))


def _husband_words(template: str, legacy: tuple[str, ...] = ()) -> tuple[str, ...]:
    """按「每个游戏一个老公」生成指令词；鸣潮额外补上历史无前缀写法。

    template 里的 `{title}` 取目标展示名（鸣潮老公/异环老公/…），因此新增一个游戏
    只要在 CUSTOM_ROLE_TARGETS 里登记，命令就自动出现，不必再手抄一遍。
    """
    words = [template.format(title=custom_role_target(kind).title) for kind in DAILY_HUSBAND_KINDS]
    return tuple(dict.fromkeys((*legacy, *words)))


# 「今日老公」的全部写法：鸣潮的「今日老公」是历史命令，必须排在最前面。
_HUSBAND_DAILY_WORDS = _husband_words('今日{title}', ('今日老公',))
# 列表命令：`老公列表` 是鸣潮的历史写法。两种语序都登记，去重后再交给触发器，
# 重复词会被 core 当成两条独立触发器，命中后是否只响应一次取决于平台实现。
_HUSBAND_LIST_WORDS = tuple(
    dict.fromkeys(_husband_words('{title}列表', ('老公列表', '查看老公列表')) + _husband_words('查看{title}列表'))
)


@specify_wife_sv.on_prefix(
    _HUSBAND_DAILY_WORDS,
    block=True,
    to_ai="""为当前用户指定今天的某游戏老公。
    仅当用户明确指定了老公角色名时调用；随机抽取请调用 daily_husband_full，查看列表请调用 daily_husband_list。
    带游戏名的写法（今日异环老公 等）只从该游戏的老公池里取角色。
    Args:
        text: 指定的老公角色名；需具备「今日老婆-指定老婆」服务权限（默认主人）。
    """,
    covers=['按角色名指定当前用户的今日老公（需指定老婆服务权限，支持按游戏指定）'],
    aliases=['今日老婆·指定老公'],
)
async def daily_husband_prefix(bot: Bot, ev: Event) -> None:
    if not _husband_available():
        return
    mode = husband_target_for_event(ev, getattr(ev, 'command', ''))
    specified_name = str(ev.text or '').strip()
    if specified_name == '列表':
        return await _send_wife_list(bot, ev, mode=mode)
    if specified_name == '离婚':
        # 同 daily_wife_prefix：本 prefix 会先于 divorce_sv 命中「今日老公离婚」并中断后续
        from .divorce import _send_divorce

        return await _send_divorce(bot, ev, mode)
    await _send_daily_wife(bot, ev, mode=mode, specified_name=specified_name)


@daily_husband_sv.on_fullmatch(
    _HUSBAND_DAILY_WORDS,
    block=True,
    to_ai="""随机抽取当前用户今天的老公。
    当用户说“今日老公”“今日异环老公”“我今天老公是谁”且没有指定角色名时调用。
    不带游戏名的“今日老公”跟随本群默认游戏（与“今日老婆”同一份设置）。
    Args:
        text: 无需参数，留空。
    """,
    covers=['按游戏抽取男角色（鸣潮/异环/战双/终末地/白银之城各自一个池，裸词跟随本群默认游戏）'],
    aliases=['今日老婆·抽老公', '今日老婆·今日老公'],
)
async def daily_husband_full(bot: Bot, ev: Event) -> None:
    if not _husband_available():
        return
    await _send_daily_wife(bot, ev, mode=husband_target_for_event(ev, getattr(ev, 'command', '')), specified_name='')


@husband_list_sv.on_fullmatch(
    _HUSBAND_LIST_WORDS,
    block=True,
    to_ai="""查看可抽取的老公角色列表。
    当用户询问“老公列表”“异环老公列表”“有哪些老公可以抽”时调用。
    不带游戏名的“老公列表”跟随本群默认游戏。
    Args:
        text: 无需参数，留空。
    """,
    covers=['按游戏查看可抽取的男角色名单与今日已抽取记录（裸词跟随本群默认游戏）'],
    aliases=['今日老婆·老公列表', '今日老婆·可抽老公'],
)
async def daily_husband_list(bot: Bot, ev: Event) -> None:
    if not _husband_available():
        return
    await _send_wife_list(bot, ev, mode=husband_target_for_event(ev, getattr(ev, 'command', '')))


# 同老婆侧：查询命令不该要求「指定老婆」的权限，普通成员也要能用
daily_subcommand_sv.on_fullmatch(('今日老公 列表', '今日老公列表'), block=True)(daily_husband_list)


@marry_member_sv.on_fullmatch(
    ('娶群友', '取群友'),
    block=True,
    to_ai="""随机抽取当前群里的一个群友作为今日互动对象。
    当用户说“娶群友”“随机娶一个群友”“帮我抽个群友”时调用；只能在群聊使用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['从当前群成员中随机抽取一位作为今日互动对象'],
    aliases=['今日老婆·娶群友', '今日老婆·抽群友'],
)
async def group_member_wife(bot: Bot, ev: Event) -> None:
    await _send_group_member_wife(bot, ev)


# 与抢夺一致地成对注册：带目标的消息（艾特后的富文本、或「强娶 123456」）命中 prefix，
# 只发命令词时命中 fullmatch 并由同一实现给出用法提示，两条路径不会各自漂移。
@marry_member_sv.on_prefix(
    ('强娶', '强娶群友'),
    block=True,
    to_ai="""把指定的群友娶为今日互动对象。
    当用户说“强娶 @某人”“强娶 12345678”时调用；只能在群聊使用。
    Args:
        text: 艾特群里的人，或在命令后面写对方 QQ 号；官机直接艾特对方。
    """,
    covers=['指定一位本群成员作为今日互动对象（艾特或 QQ 号，官机可艾特）'],
    aliases=['今日老婆·强娶'],
)
async def group_member_wife_by_target(bot: Bot, ev: Event) -> None:
    await _send_marry_member_by_target(bot, ev)


@marry_member_sv.on_fullmatch(
    ('强娶', '强娶群友'),
    block=True,
    to_ai="""显示强娶的用法与前提条件。
    当用户只发了“强娶”而没有指定对象时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['显示强娶的用法：艾特对方或写对方 QQ'],
    aliases=['今日老婆·强娶'],
)
async def group_member_wife_by_target_usage(bot: Bot, ev: Event) -> None:
    await _send_marry_member_by_target(bot, ev)


@marry_member_sv.on_fullmatch(
    ('摸头', '群友摸头'),
    block=True,
    to_ai="""用最近一次娶到的群友头像生成摸头表情包。
    当用户说“摸头”“群友摸头”时调用；只能在群聊使用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['用娶到的群友头像生成摸头表情包'],
    aliases=['今日老婆·摸头'],
)
async def group_member_petpet(bot: Bot, ev: Event) -> None:
    await _send_group_member_petpet(bot, ev)
