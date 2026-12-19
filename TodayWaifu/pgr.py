"""战双帕弥什老婆的每日抽取：本地角色目录与远程图库共用同一套候选与投递路径。

战双的角色图片按「角色文件夹」组织，故存在两套候选来源：`_load_pgr_wife_candidates` 按
`_image_source('pgr')` 在本地目录与远程图库之间取舍。无论来源如何，记录都写入独立的
pgr 分桶（与鸣潮、异环相互独立），并在同一用户当天已有持有记录时拒绝重复抽取。
"""

from __future__ import annotations

import time
import random

from .daily import _build_text
from .points import _add_points, _get_balance, _spend_points
from .review import _submit_to_review, move_staged_images
from .shared import (
    LOG_PREFIX,
    Bot,
    Path,
    Event,
    WifeRecord,
    RoleCandidate,
    logger,
    _cfg_bool,
    _user_key,
    _daily_rng,
    _is_master,
    _safe_send,
    _wife_state,
    pgr_wife_sv,
    _pgr_wife_root,
    custom_role_sv,
    _record_to_dict,
    image_upload_sv,
    specify_wife_sv,
    _is_specify_free,
    _send_role_image,
    _pick_role_record,
    _record_from_dict,
    _send_local_image,
    _daily_bucket_name,
    _daily_context_lock,
    _load_daily_context,
    _save_daily_records,
    _normalize_role_name,
    upload_image_max_bytes,
    _get_other_daily_wife_name,
    _invalidate_candidate_cache,
    _load_pgr_wife_candidates_detail,
)
from .executor import run_blocking
from .constants import _cfg_int
from .image_input import image_hash_id, collect_image_refs, prepare_upload_image
from .folder_gallery import find_named_role_directory


def _unique_pgr_image_path(role_dir: Path, suffix: str, index: int) -> Path:
    # 毫秒时间戳在同一批次内可能重复，用自增尾号消解冲突，避免后写覆盖先写的图片
    stamp = int(time.time() * 1000)
    counter = 0
    while True:
        tail = f'_{counter}' if counter else ''
        path = role_dir / f'pgr_{stamp}_{index}{tail}{suffix}'
        if not path.exists():
            return path
        counter += 1


def _save_pgr_image(role_dir: Path, source: str, index: int) -> Path | None:
    # 上传保存原图，不做压缩；来源不是图片或超过上传体积上限时返回 None，
    # 由调用方计入失败，不影响同批其余图片的落盘
    image_data = prepare_upload_image(source, upload_image_max_bytes())
    if image_data is None:
        return None
    data, suffix = image_data
    path = _unique_pgr_image_path(role_dir, suffix, index)
    try:
        path.write_bytes(data)
    except OSError as exc:
        # 单张写盘失败只算这张失败：抛出去会让整批中断，且调用方的缓存失效语句被执行不到
        logger.warning(f'{LOG_PREFIX} 战双图片写入失败 {path}: {exc}')
        return None
    return path


async def _send_upload_pgr_wife_images(bot: Bot, ev: Event, role_name: str | None = None) -> None:
    # 剥掉常见引号：用户习惯把角色名连同引号一起复制，未剥离会导致精确匹配失败
    raw_name = ev.text if role_name is None else role_name
    role_name = str(raw_name or '').strip().strip('"“”‘’')
    if not role_name:
        return await _safe_send(
            bot,
            '请输入已有角色文件夹名称，例如：上传战双老婆图片 露西亚，并附带图片。',
        )

    # 只接受已存在的角色目录，不自动新建：目录名即角色名，凭空创建会把拼写错误固化成新角色，
    # 而图库目录由主人统一维护。
    # 先按原样查找，找不到再用归一化名（别名、间隔号/大小写差异）兜一次，
    # 否则角色别名在「上传」这条按名匹配入口上不生效。
    role_dir = find_named_role_directory(_pgr_wife_root(), role_name)
    if role_dir is None:
        canonical_name = _normalize_role_name(role_name)
        if canonical_name != role_name:
            role_dir = find_named_role_directory(_pgr_wife_root(), canonical_name)
    if role_dir is None:
        return await _safe_send(
            bot,
            f'战双图库中不存在角色文件夹【{role_name}】，请先由主人创建对应文件夹。',
        )

    image_refs = collect_image_refs(ev)
    if not image_refs:
        return await _safe_send(
            bot,
            f'请同时发送图片和命令，例如：上传战双老婆图片 {role_dir.name}',
        )

    # 审核开启时由审核队列接管：图片进暂存区，通过后才写入角色文件夹
    if await _submit_to_review(
        bot,
        ev,
        kind='pgr',
        target='pgr',
        role_name=role_dir.name,
        title='战双老婆',
        image_refs=image_refs,
    ):
        return

    saved: list[Path] = []
    failed = 0
    # 单张失败不中断整批：附件中可能混有非图片内容或超出体积上限的图片，已成功的部分仍应
    # 落盘并回报，失败数量单独统计后附在结果里
    for index, image_ref in enumerate(image_refs, 1):
        path = await run_blocking(_save_pgr_image, role_dir, image_ref, index)
        if path is None:
            failed += 1
        else:
            saved.append(path)

    if not saved:
        return await _safe_send(
            bot,
            f'【{role_dir.name}】上传图片失败：图片读取不到或超过上传体积上限，请直接把图片发出来再试一次。',
        )

    # 候选缓存必须失效：否则新上传的图片要等 TTL 到期才会进入抽取池
    _invalidate_candidate_cache()
    image_ids = [image_hash_id(path) for path in saved]
    lines = [
        f'【{role_dir.name}】上传战双老婆图片成功',
        f'成功：{len(saved)} 张',
        f'图片ID：{", ".join(image_ids)}',
    ]
    if failed:
        lines.append(f'失败：{failed} 张（图片过大超过上传上限，或链接已过期）')
    await _safe_send(bot, '\n'.join(lines))


async def _finalize_reviewed_pgr_upload(item: dict) -> tuple[bool, str]:
    """审核通过后把暂存图片写入战双角色文件夹。"""
    role_name = str(item.get('role_name') or '')
    # 目录可能在等待审核期间被删除或改名，按通过时的实际目录重新定位
    role_dir = await run_blocking(find_named_role_directory, _pgr_wife_root(), role_name)
    if role_dir is None:
        return False, f'战双图库中已不存在角色文件夹【{role_name}】，请让管理员先创建后再上传。'

    moved, failed = await run_blocking(move_staged_images, item, role_dir, _unique_pgr_image_path)
    if not moved:
        return False, f'【{role_name}】入库失败：暂存图片已丢失，请重新上传。'

    # 候选缓存必须失效：否则新上传的图片要等 TTL 到期才会进入抽取池
    _invalidate_candidate_cache()
    lines = [
        f'上传成功：战双老婆【{role_name}】{len(moved)} 张',
        f'图片ID：{", ".join(image_hash_id(path) for path in moved)}',
    ]
    if failed:
        lines.append(f'失败：{failed} 张')
    return True, '\n'.join(lines)


# 角色目录名长度上限：目录名会出现在抽取结果与提示里，过长在手机气泡中折行难看；
# 限制长度同时压缩了误粘贴（整段聊天记录）造成的破坏面。
_PGR_ROLE_NAME_MAX_LEN = 32


def _create_pgr_role_directory(role_name: str) -> tuple[str, bool, str | None]:
    """在战双图库根目录下建一个角色文件夹，返回 (目录名, 是否新建, 错误文案)。

    上传命令只认已存在的目录（目录名即角色名，凭空创建会把拼写错误固化成新角色），
    所以「建文件夹」必须是独立的一步。这里把可写范围严格限制在根目录的一级子目录：
    带路径分隔符、`..` 或以 `.` 开头的名字一律拒绝，从而不会出现 `../../config` 这类落点。
    """
    name = str(role_name or '').strip().strip('"“”‘’')
    if not name:
        return '', False, '请输入角色名，例如：创建战双老婆 露西亚'
    if len(name) > _PGR_ROLE_NAME_MAX_LEN:
        return '', False, f'角色名太长了，最多 {_PGR_ROLE_NAME_MAX_LEN} 个字符。'
    if any(sep in name for sep in ('/', '\\')) or name in ('.', '..') or name.startswith('.'):
        return '', False, '角色名不能包含路径分隔符，也不能以 . 开头。'

    root = _pgr_wife_root()
    # 已存在时复用原目录名（大小写可能不同）：重复创建不应产生第二个同义目录
    existing = find_named_role_directory(root, name)
    if existing is not None:
        return existing.name, False, None
    try:
        root.mkdir(parents=True, exist_ok=True)
        (root / name).mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        logger.warning(f'{LOG_PREFIX} 创建战双角色目录失败: {root / name} -> {exc}')
        return '', False, '创建角色文件夹失败，请检查图库目录的写入权限。'
    return name, True, None


async def _send_create_pgr_role(bot: Bot, ev: Event) -> None:
    role_name, created, error = await run_blocking(_create_pgr_role_directory, ev.text)
    if error:
        return await _safe_send(bot, error)
    if created:
        # 空目录不产生候选，无需失效缓存；真正影响抽取池的是随后的上传动作
        await _safe_send(
            bot,
            f'战双角色文件夹创建成功【{role_name}】\n接下来发送「上传战双老婆图片 {role_name}」并附带图片即可。',
        )
    else:
        await _safe_send(
            bot,
            f'战双角色文件夹已存在【{role_name}】\n可直接发送「上传战双老婆图片 {role_name}」补充图片。',
        )


def _pgr_candidates_by_name(
    candidates: tuple[RoleCandidate, ...],
    specified_name: str,
) -> tuple[RoleCandidate, ...]:
    # 归一化后整体比较：不同来源对间隔号的写法不一致，逐字比较会把同一角色判成两个
    target = _normalize_role_name(specified_name).casefold()
    return tuple(candidate for candidate in candidates if _normalize_role_name(candidate.name).casefold() == target)


def _stored_pgr_record(raw: object) -> WifeRecord | None:
    # 仅接受 state 为 owned 的记录：已离婚/被抢/送出的记录继续当作持有会让用户重复抽取
    if not isinstance(raw, dict) or _wife_state(raw) != 'owned':
        return None
    record = _record_from_dict(raw)
    if record is None:
        return None
    # 远程图片 URL 无需本地校验；本地图片必须确认文件仍存在，否则会在发送阶段才失败
    if record.image.startswith(('http://', 'https://')):
        return record
    if not Path(record.image).is_file():
        return None
    return record


async def _ensure_daily_pgr_wife_record(
    ev: Event, specified_role: 'RoleCandidate | None' = None
) -> tuple[WifeRecord | None, str | None, bool]:
    """返回 (记录, 失败原因, 是否本次新建)，原因供调用方原样展示。

    图库侧的原因（令牌缺失、IP 封禁、限流）必须透传：若吞掉原因只返回 None，
    用户看到的永远是「图库里还没有可用图片」并去传图，排查方向完全跑偏。

    `created` 供「指定老婆」退费使用：并发连点两次时，第二次会复用第一次写下的记录，
    调用方若仅凭「拿到了指定角色」就认为指定生效，会把两次扣费都留下。
    """
    key = _user_key(ev)
    bucket = _daily_bucket_name('pgr')
    context = await _load_daily_context(ev)
    current_raw = context[bucket].get(key)
    # 已离手的记录不参与复用：镜像下方锁内写入时的判定，避免对外表现不一致
    if isinstance(current_raw, dict) and _wife_state(current_raw) != 'owned':
        return None, None, False
    current = _stored_pgr_record(current_raw)
    if current is not None:
        return current, None, False

    if specified_role is not None:
        # 主人指定：跳过随机池，直接锁定指定角色
        chosen = _pick_role_record((specified_role,), random)
    else:
        candidates, error = await _load_pgr_wife_candidates_detail()
        if error:
            return None, error, False
        if not candidates:
            return None, None, False
        # 以「日期 + 用户」为种子确定性随机：当天重复调用必然取到同一角色
        chosen = _pick_role_record(
            candidates,
            _daily_rng(ev, key, 'pgr_wife'),
        )
    if chosen is None:
        return None, None, False

    # 读取候选到写入之间存在 await，期间可能已有其它协程写入本用户的记录。因此持锁重新读取
    # 并二次校验：已有记录则复用之，已离手则拒绝覆盖，二者都保证「同一用户当天只有一个」。
    async with _daily_context_lock(ev):
        context = await _load_daily_context(ev)
        existing_raw = context[bucket].get(key)
        if isinstance(existing_raw, dict) and _wife_state(existing_raw) != 'owned':
            logger.debug(f'{LOG_PREFIX} 写入前发现已离手的战双老婆记录，拒绝覆盖')
            return None, None, False
        existing = _stored_pgr_record(existing_raw)
        if existing is not None:
            return existing, None, False
        value = _record_to_dict(chosen, ev, key)
        await _save_daily_records(ev, [(bucket, key, value)])
    logger.info(f'{LOG_PREFIX} 为用户 {key} 生成新的战双老婆: {chosen.name}')
    return chosen, None, True


def _pgr_result_text(record: WifeRecord, user_id: str = '') -> str | None:
    if not _cfg_bool('DailyWifeSendText', True):
        return None
    # 必须复用鸣潮/异环的公共文本构造：自建模板会漏掉角色台词与 ID 行，且台词开关、显示 ID
    # 等配置项将只对部分作品生效
    return _build_text(record.to_role(), 'pgr', user_id)


async def _send_daily_pgr_wife(
    bot: Bot,
    ev: Event,
    specified_name: str = '',
) -> None:
    if not _cfg_bool('DailyWifePgrEnabled', True):
        return

    is_master = _is_master(ev)
    is_debug_active = _cfg_bool('DailyWifeDebugMode', False) and is_master
    # 入口由 SV 权限托管；进入之后只有核心配置 masters 名单内的用户免费扣费豁免。
    specify_free = _is_specify_free(ev)
    specified_name = _normalize_role_name(specified_name)
    # 仅 Debug 模式保持临时预览不落库；指定角色同样写入每日记录，0 点随记录重置。若把指定
    # 也当作临时预览，指定结果不进记录，抢/送/离婚将全部读不到目标
    is_transient_draw = is_debug_active

    specified_role: RoleCandidate | None = None
    try:
        specify_cost = _cfg_int('DailyWifeSpecifyCost', 100)
    except (TypeError, ValueError):
        specify_cost = 100
    specify_charged = False

    if specified_name and not is_transient_draw:
        candidates, error = await _load_pgr_wife_candidates_detail()
        if error:
            # 图库侧原因（令牌失效、限流、封禁）优先上报，否则用户会去传图而真正问题没修
            return await _safe_send(bot, error)
        matched = _pgr_candidates_by_name(candidates, specified_name)
        if not matched:
            return await _safe_send(
                bot,
                f'战双老婆图库中没有角色【{specified_name}】。',
            )
        specified_role = matched[0]

    if not is_transient_draw:
        context = await _load_daily_context(ev)
        current_raw = context[_daily_bucket_name('pgr')].get(_user_key(ev))
        if specified_role is not None:
            owned = _stored_pgr_record(current_raw)
            # 已持有记录时指定同样被拒：指定不是绕过每日唯一性约束的通道
            if owned is not None:
                return await _safe_send(
                    bot,
                    f'你今天已经有{owned.name}了，不要贪心！',
                )
        state = _wife_state(current_raw)
        if state == 'divorced':
            return await _safe_send(
                bot,
                '你今天已经和战双老婆离婚了，明天再来吧~',
            )
        if state == 'lost_stolen':
            return await _safe_send(bot, '你的战双老婆已经被抢走了。')
        if state == 'lost_gifted':
            return await _safe_send(bot, '你的战双老婆已经送出去了。')

        # 战双与鸣潮/异环共享同一份「今日老婆」名额：分桶独立只用于存放数据，唯一性跨作品
        other_wife_name = await _get_other_daily_wife_name(ev, 'pgr')
        if other_wife_name:
            return await _safe_send(
                bot,
                f'你今天已经有{other_wife_name}了，不要贪心！',
            )

    record: WifeRecord | None = None
    error: str | None = None
    if is_transient_draw:
        # 临时预览分支按真随机抽取且不落库，便于主人反复观察结果
        candidates, error = await _load_pgr_wife_candidates_detail()
        if error:
            return await _safe_send(bot, error)
        if specified_name:
            candidates = _pgr_candidates_by_name(candidates, specified_name)
            if not candidates:
                return await _safe_send(
                    bot,
                    f'战双老婆图库中没有角色【{specified_name}】。',
                )
        record = _pick_role_record(candidates, random)
    else:
        # 指定费用在全部校验之后、抽取之前扣除；抽不到图时退回。
        if specified_role is not None and not specify_free:
            try:
                balance = await _get_balance(ev.user_id, ev.bot_id)
            except RuntimeError as exc:
                return await _safe_send(bot, str(exc))
            if balance < specify_cost:
                logger.info(
                    f'{LOG_PREFIX} 用户 {ev.user_id} 指定战双老婆积分不足: '
                    f'需要 {specify_cost}，余额 {balance}（未写入每日记录）'
                )
                return await _safe_send(
                    bot,
                    f'指定战双老婆需要 {specify_cost} 积分（主人免费），你还有 {balance} 分。',
                )
            if not await _spend_points(ev.user_id, ev.bot_id, specify_cost):
                return await _safe_send(bot, '兑换失败，积分可能刚刚被用掉了，稍后再试试。')
            specify_charged = True
        record, error, created = await _ensure_daily_pgr_wife_record(ev, specified_role=specified_role)
    if record is None:
        # 抽取失败（图库报错或空池）时指定费用原路退回，不能让用户白扣
        if specify_charged:
            await _add_points(ev.user_id, ev.bot_id, specify_cost)
        if error:
            # 图库拒绝请求时给出真实原因，不再让用户去本地补图
            return await _safe_send(bot, error)
        root = _pgr_wife_root()
        return await _safe_send(
            bot,
            f'战双老婆图库里还没有可用图片。\n把图片放成“{root}\\角色名\\图片文件”即可。',
        )
    if specify_charged and not created:
        # 锁内命中了已有记录（并发连点或另一次抽取抢先落库）：指定这次并没有产生新结果，
        # 费用必须退回，否则连点两次就白扣两份指定积分。
        # 必须就此返回：继续往下会再发一次图，用户看到「已经抽过了」紧跟一张老婆图。
        await _add_points(ev.user_id, ev.bot_id, specify_cost)
        specify_charged = False
        return await _safe_send(
            bot,
            f'你今天已经抽过战双老婆了，本次指定的 {specify_cost} 积分已退回。',
        )

    # 每日首次有效指令的积分与好感度：战双此前整条链路都没调这里，导致只抽战双的用户
    # 积分永远是 0，而「指定老婆」要 100 分——再准时的每日用户也永远用不起指定。
    # `_FAVOR_KINDS` 里本来就登记了 'pgr'，说明设计上就该发，属漏调。发放按
    # 「kind + 用户 + 天」幂等，重复调用不会再发第二份，故放在发送前无条件调用。
    result_text = _pgr_result_text(record, str(ev.user_id or ''))
    if result_text is not None and not is_transient_draw:
        from .daily_reward import _daily_reward_text

        reward_line = await _daily_reward_text(ev, 'pgr', record.name)
        if reward_line:
            result_text = f'{result_text}\n{reward_line}'

    # 按图片来源选择发送通道：远程 URL 交给共享发送器下载与压缩，本地路径交由 _send_local_image
    # 处理「文件已不存在」的提示，二者不可互换
    if record.image.startswith(('http://', 'https://')):
        await _send_role_image(
            bot,
            RoleCandidate(record.name, record.role_ids, (record.image,)),
            record.image,
            result_text or '',
            ev.user_id,
            ev.group_id is not None,
            'pgr',
        )
        return

    await _send_local_image(
        bot,
        record.image,
        '这张战双老婆图片已经不存在，请重新发送命令。',
        result_text,
        ev.user_id,
        ev.group_id is not None,
        'pgr',
    )


# ── 触发器注册 ────────────────────────────────────────────────────────────────
# block=True：命令命中后不再交给后续处理器，避免同一条消息被多个功能重复消费。
# to_ai 文本是 AI 工具的对外描述（调用时机与参数语义），与命令文案同属兼容性契约。
# 前缀与全匹配分别注册：前者允许附带角色名，后者覆盖不带参数的直接抽取


@specify_wife_sv.on_prefix(
    ('今日战双老婆', 'jrzslp'),
    block=True,
    to_ai="""为当前用户指定今天的战双老婆角色。
    仅当用户明确指定了战双角色名时调用；随机抽取请调用 daily_pgr_wife。
    Args:
        text: 战双角色名，例如“露西亚”；需具备「今日老婆-指定老婆」服务权限（默认主人）。
    """,
    covers=['按角色名指定当前用户的今日战双老婆（需指定老婆服务权限）'],
    aliases=['今日老婆·指定战双老婆'],
)
async def daily_pgr_wife_prefix(bot: Bot, ev: Event) -> None:
    # 子命令与其它作品保持一致：不转发的话「今日战双老婆 列表」会被当成角色名查库
    text = str(ev.text or '').strip()
    if text == '列表':
        from .daily import _send_wife_list

        return await _send_wife_list(bot, ev, mode='pgr')
    if text == '离婚':
        from .divorce import divorce_pgr

        return await divorce_pgr(bot, ev)
    await _send_daily_pgr_wife(bot, ev, text)


@pgr_wife_sv.on_fullmatch(
    ('今日战双老婆', 'jrzslp'),
    block=True,
    to_ai="""随机抽取当前用户今天的战双老婆。
    当用户说“今日战双老婆”“jrzslp”“我今天的战双老婆是谁”时调用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['战双帕弥什角色每日随机抽取，返回角色名与立绘'],
    aliases=['今日老婆·抽战双老婆', '今日老婆·今日战双老婆'],
)
async def daily_pgr_wife(bot: Bot, ev: Event) -> None:
    await _send_daily_pgr_wife(bot, ev, '')


@custom_role_sv.on_prefix(
    ('创建战双老婆', '战双老婆创建'),
    block=True,
    to_ai="""为战双老婆图库新建一个角色文件夹（后续上传图片必须落在已存在的文件夹里）。
    仅当用户明确要创建某个战双角色文件夹时调用。
    Args:
        text: 战双角色名，例如“露西亚”。
    """,
    covers=['在战双老婆图库中新建角色文件夹，供「上传战双老婆图片」使用'],
    aliases=['今日老婆·创建战双老婆'],
)
async def create_pgr_wife_role(bot: Bot, ev: Event) -> None:
    # 挂在自定义角色服务上（pm=1）而不是抽取服务：本命令会写磁盘，
    # 与「今日战双老婆」的开放抽取权限不同级
    await _send_create_pgr_role(bot, ev)


# 裸命令兜底：prefix 不匹配「只有命令本身」的消息（trigger._check_prefix 要求更长），
# 只发「创建战双老婆」会毫无反应，这里用 fullmatch 让处理器给出用法提示。
custom_role_sv.on_fullmatch(('创建战双老婆', '战双老婆创建'), block=True)(create_pgr_wife_role)


@image_upload_sv.on_command(
    ('上传战双老婆图片', '战双老婆上传图片'),
    block=True,
)
async def upload_pgr_wife(bot: Bot, ev: Event) -> None:
    await _send_upload_pgr_wife_images(bot, ev)
