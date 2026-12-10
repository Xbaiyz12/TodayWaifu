# AI生成
"""上传图片的审核队列。

上传权限对所有人放开之后，图片不能由上传者自己决定是否入库：先把图片暂存到临时
目录排队，再把待审内容发给管理员设定的审核人/审核群，由审核人**引用那条审核通知**
回复「同意上传」或「拒绝上传」。通过后才写入图库，拒绝则整批丢弃。

队列与图片同放在 ``data/TodayWaifu/review``：``queue.json`` 记录条目，
``pending/<id>/`` 存放尚未审核的图片。这样条目与文件可以一并清理，进程重启也不会
丢待审图片；换成数据库反而要额外保证两处一致。

审核权限不交给 SV 的 pm：私聊的 ``user_pm`` 由适配器上报，并不等于「群主」，
用它判定会把私聊里的审核人挡掉。这里按审核目标的类型分别判定——发到群里的要求
群主及以上，指定到人的只认该用户本人。

反方向的放行则只看 ``user_pm``：主人(0)/超管(1) 自己上传不需要审核，直接入库。
这个值由 core 按 masters/superusers 配置算出，群聊私聊一致，不存在自报身份的问题。
"""

from __future__ import annotations

import os
import re
import json
import time
import shutil
import asyncio
import importlib
from pathlib import Path

from gsuid_core.models import Message
from gsuid_core.segment import MessageSegment
from gsuid_core.data_store import get_res_path

from .shared import (
    LOG_PREFIX,
    Bot,
    Event,
    DailyWifeConfig,
    _cfg,
    logger,
    _cfg_bool,
    review_sv,
    _is_master,
    _safe_send,
    review_view_sv,
    review_admin_sv,
    upload_image_max_bytes,
    _fit_image_message_from_path,
)
from .executor import run_blocking
from .image_input import prepare_upload_image

# 待审条目保留时长：超过后连同临时图片一并清理，避免无人处理的队列无限增长。
# 三天足够覆盖「管理员周末没上线」这类空档，又不会长期占用磁盘。
REVIEW_TTL_SECONDS = 3 * 24 * 3600

# 上传配额：审核链路必须先把原图落盘，若只限制单张体积，任何人都能靠「多发几条」
# 把磁盘写满（9 张 × 64MB ≈ 576MB，重复数十次即耗尽剩余空间）。三层限制分别约束
# 单批张数、单用户待审批次与待审图片总字节，任一触发即拒收。数值按「正常用户一次
# 传一批、管理员三天内处理」的口径设定；调大前先确认磁盘容量与审核响应速度。
UPLOAD_MAX_IMAGES_PER_BATCH = 9
MAX_PENDING_ITEMS_PER_USER = 3
MAX_PENDING_TOTAL_BYTES = 2 * 1024 * 1024 * 1024

# 上传通道 → (模块名, 入库函数名)。入库函数由各模块实现：它们掌握自己那份图堆的
# 命名规则与缓存失效方式，本模块只负责调度，不越界去拼路径。
_FINALIZERS: dict[str, tuple[str, str]] = {
    'custom': ('custom_role', '_finalize_reviewed_custom_upload'),
    'pgr': ('pgr', '_finalize_reviewed_pgr_upload'),
    'loli': ('loli', '_finalize_reviewed_loli_upload'),
}

_TARGET_RE = re.compile(r'^(群|group|人|user)\s*[:：]?\s*(\d+)$', re.IGNORECASE)

_QUEUE_LOCK = asyncio.Lock()


def review_root() -> Path:
    return Path(get_res_path(['TodayWaifu', 'review']))


def _pending_root() -> Path:
    return review_root() / 'pending'


def _queue_path() -> Path:
    return review_root() / 'queue.json'


def parse_review_target(raw: object) -> tuple[str, str] | None:
    """把配置/指令里的目标解析成 `('group'|'direct', id)`。

    接受「群:123」「群 123」「group:123」「人:456」「user:456」，纯数字按群号处理：
    群号与 QQ 号的取值范围重叠，无法从数字本身判断，默认发群更符合「审核群」的用法。
    无法识别时返回 None，由调用方给出格式提示，而不是猜一个目标把图发错地方。
    """
    text = str(raw or '').strip()
    if not text:
        return None
    match = _TARGET_RE.fullmatch(text)
    if match is None:
        return ('group', text) if text.isdigit() else None
    kind = 'group' if match.group(1).lower() in ('群', 'group') else 'direct'
    return kind, match.group(2)


def format_review_target(target: tuple[str, str] | None) -> str:
    if target is None:
        return '未设置'
    kind, target_id = target
    return f'{"审核群" if kind == "group" else "审核人"} {target_id}'


def review_bot_key(bot_id: object, bot_self_id: object) -> str:
    """把「适配器 + 机器人自身账号」拼成审核配置的身份键。

    同一个适配器上可以挂多个号，只按适配器名区分会把它们混成一套配置；而官机与
    onebot 的平台并不互通——官机发不进 onebot 的群号，onebot 也发不进官机的会话
    标识，审核目标必须能按机器人分别设置，否则其中一方必然发不出通知。
    """
    platform = str(bot_id or '').strip()
    self_id = str(bot_self_id or '').strip()
    if not platform:
        return ''
    return f'{platform}:{self_id}' if self_id else platform


def _review_targets() -> dict[str, str]:
    raw = str(_cfg('DailyWifeReviewTargets') or '').strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        # 手改进控制台时打错 JSON 不能让上传功能整个挂掉，退化成「没有按机器人配置」
        logger.warning(f'{LOG_PREFIX} 分机器人审核目标不是合法 JSON，已按未配置处理')
        return {}
    if not isinstance(data, dict):
        return {}
    targets: dict[str, str] = {}
    for key, value in data.items():
        name = str(key or '').strip()
        text = str(value or '').strip()
        if name and text:
            targets[name] = text
    return targets


def _write_review_targets(targets: dict[str, str]) -> None:
    DailyWifeConfig.set_config(
        'DailyWifeReviewTargets',
        json.dumps(targets, ensure_ascii=False, sort_keys=True) if targets else '',
    )


def raw_review_target(bot_key: str = '') -> str:
    """该机器人实际生效的审核目标配置串：按机器人覆盖优先，全局默认兜底。"""
    key = str(bot_key or '').strip()
    if key:
        override = _review_targets().get(key)
        if override:
            return override
    return str(_cfg('DailyWifeReviewTarget') or '')


def review_gate(bot_key: str = '') -> tuple[str, tuple[str, str] | None]:
    """返回 (放行方式, 审核目标)。

    - ``('pass', None)``：审核已关闭，上传直接入库（回到旧行为）
    - ``('queue', target)``：需要审核，图片进队列
    - ``('error', None)``：审核开着但没设目标，此时不能入库也不该静默放行

    ``bot_key`` 为空时只看全局目标（兼容旧调用与旧配置）。
    """
    if not _cfg_bool('DailyWifeReviewEnabled', True):
        return 'pass', None
    target = parse_review_target(raw_review_target(bot_key))
    if target is None:
        return 'error', None
    return 'queue', target


def _unset_target_text() -> str:
    return (
        '上传需要审核，但管理员还没有设置审核人/审核群，暂时无法接收图片。\n'
        '管理员可发送：设置老婆审核 群 群号（也可以设成 人:QQ号）'
    )


def _pm(ev: Event) -> int:
    try:
        return int(getattr(ev, 'user_pm', 6))
    except (TypeError, ValueError):
        return 6


def _uploader_exempt(ev: Event) -> bool:
    """主人/超管/主人白名单用户自己上传时免审核。

    ``user_pm`` 由 core 按配置里的 masters/superusers 判定（0=主人、1=超管），
    群聊与私聊都会先过一遍这个判定，不是适配器自报，可以放心作为放行依据。
    但 core 不认识本插件的主人白名单，只查 user_pm 会把这些用户漏进审核队列，
    与「白名单与主人同权限」的承诺不符，故再并上 `_is_master`。
    审核的目的是拦住陌生用户的图，让管理员审自己传的图没有收益，只会逼他每次
    都走一遍「发通知 → 引用回复」；免审也顺带让「尚未设置审核目标」不再挡住
    管理员补图。
    """
    return _pm(ev) <= 1 or _is_master(ev)


def _read_queue() -> dict:
    path = _queue_path()
    if not path.is_file():
        return {'next_id': 1, 'items': []}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        # 损坏时不静默重置：先改名留档，否则队列条目对应的图片会变成无人认领的孤儿文件
        backup = path.with_suffix(f'.broken-{int(time.time())}.json')
        try:
            path.replace(backup)
        except OSError:
            pass
        logger.warning(f'{LOG_PREFIX} 审核队列损坏，已备份到 {backup}: {exc}')
        return {'next_id': 1, 'items': []}
    if not isinstance(data, dict):
        return {'next_id': 1, 'items': []}
    items = data.get('items')
    if not isinstance(items, list):
        items = []
    try:
        next_id = int(data.get('next_id') or 1)
    except (TypeError, ValueError):
        next_id = 1
    alive = [item for item in items if isinstance(item, dict) and item.get('id')]
    # next_id 被手改或写坏时可能与既有条目重号：新条目会复用同一个 pending/<id> 目录，
    # 把别人正在等审的图片覆盖掉。故把下界抬到「现有最大 id + 1」，让重号不可能发生。
    used: list[int] = []
    for item in alive:
        try:
            used.append(int(item.get('id')))
        except (TypeError, ValueError):
            continue
    floor = max(used) + 1 if used else 1
    return {'next_id': max(next_id, floor), 'items': alive}


def _write_queue(data: dict) -> None:
    path = _queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先写临时文件再替换：写一半时崩溃不会留下半截 JSON，队列整体仍可读。
    # 临时名带 pid：若同一份数据目录被两个进程同时打开（重启未退净时短暂可能出现），
    # 固定名会让两边写同一个文件、互相截断，而各自 rename 的都是半截内容。
    tmp = path.with_suffix(f'.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def _remove_pending_dir(item_id: object) -> None:
    try:
        shutil.rmtree(_pending_root() / str(item_id), ignore_errors=True)
    except OSError:
        pass


def _prune(data: dict) -> bool:
    now = time.time()
    keep: list[dict] = []
    dropped: list[dict] = []
    for item in data['items']:
        try:
            created = float(item.get('created_at') or 0)
        except (TypeError, ValueError):
            created = 0
        (dropped if now - created > REVIEW_TTL_SECONDS else keep).append(item)
    if not dropped:
        return False
    data['items'] = keep
    for item in dropped:
        _remove_pending_dir(item.get('id'))
    logger.info(f'{LOG_PREFIX} 清理过期待审核上传 {len(dropped)} 条')
    return True


def _load_queue() -> dict:
    """读取队列顺带清理过期条目；返回值已是最新状态。"""
    data = _read_queue()
    if _prune(data):
        _write_queue(data)
    return data


def _stage_images(image_refs: tuple[str, ...], dest: Path) -> tuple[list[str], int]:
    # 与上传入口同一口径：按原图暂存，不压缩，审核人看到的就是上传者发的那张。
    saved: list[str] = []
    failed = 0
    # 上限在循环外取一次：同一批图共用一个上限，避免每张都去读一遍配置
    max_bytes = upload_image_max_bytes()
    for index, ref in enumerate(image_refs, 1):
        result = prepare_upload_image(ref, max_bytes)
        if result is None:
            failed += 1
            continue
        data, suffix = result
        path = dest / f'{index}{suffix}'
        try:
            path.write_bytes(data)
        except OSError as exc:
            # 单张写盘失败只丢这一张：抛出会让整批暂存失败，连已经写好的图也一并回滚，
            # 上传者看到的是「全部失败」，与实际情况不符。
            logger.warning(f'{LOG_PREFIX} 待审图片写入失败 {path}: {exc}')
            failed += 1
            continue
        saved.append(str(path))
    return saved, failed


async def _reserve_id() -> int:
    async with _QUEUE_LOCK:
        data = await run_blocking(_load_queue)
        item_id = int(data.get('next_id') or 1)
        data['next_id'] = item_id + 1
        await run_blocking(_write_queue, data)
        return item_id


async def _append_item(item: dict) -> None:
    async with _QUEUE_LOCK:
        data = await run_blocking(_load_queue)
        data['items'].append(item)
        await run_blocking(_write_queue, data)


async def _update_item(item: dict) -> None:
    async with _QUEUE_LOCK:
        data = await run_blocking(_load_queue)
        replaced = False
        for index, current in enumerate(data['items']):
            if str(current.get('id')) == str(item.get('id')):
                data['items'][index] = item
                replaced = True
                break
        if not replaced:
            # 条目在「发通知」与「回填消息 id」之间被清理（TTL 到点或管理员已处理）。
            # 不写回会把它重新插进队列，所以保持原样，但要留痕：这类条目在审核人
            # 引用通知时只会被告知「已被处理或不是通知」，日志是唯一能解释的线索。
            logger.warning(f'{LOG_PREFIX} 待审条目 #{item.get("id")} 已不在队列，跳过消息 id 回填')
            return
        await run_blocking(_write_queue, data)


async def _stage_safely(
    item_id: int,
    image_refs: tuple[str, ...],
    pending_dir: Path,
) -> tuple[list[str], int, str | None]:
    """暂存图片，返回 (已存路径, 失败张数, 写盘错误)。

    `prepare_upload_image` 已把取数与解码的常见错误收成 None，能冒到这里的只剩写盘失败
    （磁盘满、目录被并发删掉、权限），以及极端情况下单个文件的意外异常。不接住的话异常
    会一路冒到 SV 层被记成「命令执行异常」，上传者看到的是机器人没反应，同时 pending
    目录还留在盘上。
    """
    try:
        saved, failed = await run_blocking(_stage_images, image_refs, pending_dir)
        return saved, failed, None
    except Exception as exc:
        logger.warning(f'{LOG_PREFIX} 待审图片暂存失败 {pending_dir}: {exc}')
        await run_blocking(_remove_pending_dir, item_id)
        return [], len(image_refs), '上传暂存失败：请检查插件数据目录的写入权限与磁盘剩余空间。'


def _pending_bytes_sync() -> int:
    """待审图片占用的总字节数。目录读取失败按 0 处理：配额统计本身不能反噬上传。"""
    total = 0
    try:
        entries = list(_pending_root().iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.is_dir():
            continue
        for path in entry.rglob('*'):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


async def _upload_quota_error(ev: Event) -> str | None:
    """上传前的配额检查；返回错误文案表示拒收。

    按「上传者 + 机器人」统计待审批次：同一用户换机器人上传不应互相挤占名额。
    统计前调用 `_load_queue`，顺带清理过期条目，避免三天前的残留长期占着配额。
    检查与入队之间没有锁住整段流程，并发上传可能短暂超出上限 1 批——配额是磁盘
    保护而非精确计费，这一窗口远小于单批落盘量，可以接受。
    """
    user_id = str(getattr(ev, 'user_id', '') or '')
    # 与入队时写入 item['bot_id'] 的取值口径保持一致，否则同一批上传在统计时对不上号
    bot_id = str(getattr(ev, 'WS_BOT_ID', '') or getattr(ev, 'bot_id', '') or '')
    async with _QUEUE_LOCK:
        data = await run_blocking(_load_queue)
        pending = [
            item
            for item in data['items']
            if str(item.get('user_id') or '') == user_id and str(item.get('bot_id') or '') == bot_id
        ]
    if user_id and len(pending) >= MAX_PENDING_ITEMS_PER_USER:
        return (
            f'你还有 {len(pending)} 批图片在等待审核，最多同时提交 '
            f'{MAX_PENDING_ITEMS_PER_USER} 批，请等管理员处理后再上传。'
        )
    used = await run_blocking(_pending_bytes_sync)
    if used >= MAX_PENDING_TOTAL_BYTES:
        return '待审核图片总量已达上限，暂时无法接收新上传，请等管理员处理后再试。'
    return None


async def enqueue_upload(
    ev: Event,
    *,
    kind: str,
    target: str,
    role_name: str,
    title: str,
    image_refs: tuple[str, ...],
    review_target: tuple[str, str],
) -> tuple[dict | None, str | None, int]:
    """落盘到临时目录并排队，返回 (条目, 错误文案, 失败张数)。"""
    # 单批张数在落盘前拦掉：一条消息带 20 张图时逐张下载会占满审核链路的磁盘与带宽，
    # 而且审核人一屏也看不完。分批发送对用户是可解释的，比默默截断后不入库更清楚。
    if len(image_refs) > UPLOAD_MAX_IMAGES_PER_BATCH:
        return None, f'一次最多上传 {UPLOAD_MAX_IMAGES_PER_BATCH} 张图片，请分批发送。', 0
    quota_error = await _upload_quota_error(ev)
    if quota_error is not None:
        return None, quota_error, 0
    item_id = await _reserve_id()
    pending_dir = _pending_root() / str(item_id)
    try:
        pending_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning(f'{LOG_PREFIX} 创建待审目录失败 {pending_dir}: {exc}')
        return None, '上传暂存失败：请检查插件数据目录的写入权限。', 0
    saved, failed, write_error = await _stage_safely(item_id, image_refs, pending_dir)
    if not saved:
        # 一张都没存下就清掉刚建的暂存目录：异常路径已在 _stage_safely 里清过，
        # 重复删除是无害的空操作，留下空目录则会随失败次数无限累积。
        await run_blocking(_remove_pending_dir, item_id)
        return None, write_error or '图片读取不到或超过上传体积上限，请直接把图片发出来再试一次。', failed

    item = {
        'id': item_id,
        'kind': kind,
        'target': target,
        'role_name': role_name,
        'title': title,
        'images': saved,
        'user_id': str(getattr(ev, 'user_id', '') or ''),
        'user_type': str(getattr(ev, 'user_type', '') or 'group'),
        'group_id': str(getattr(ev, 'group_id', '') or ''),
        # 审核动作可能发生在另一个群/另一个连接，回执要用上传时那个 bot 才发得回去
        'bot_id': str(getattr(ev, 'WS_BOT_ID', '') or getattr(ev, 'bot_id', '') or ''),
        'bot_self_id': str(getattr(ev, 'bot_self_id', '') or ''),
        'created_at': time.time(),
        'review_msg_id': '',
        'review_type': review_target[0],
        'review_id': review_target[1],
    }
    try:
        await _append_item(item)
    except OSError as exc:
        # 队列写不进去时必须清掉刚暂存的图片：_prune 只遍历 items，孤儿目录永远扫不到
        logger.warning(f'{LOG_PREFIX} 待审队列写入失败，回滚暂存目录 {pending_dir}: {exc}')
        await run_blocking(_remove_pending_dir, item_id)
        return None, '上传排队失败：请检查插件数据目录的写入权限与磁盘剩余空间。', failed
    return item, None, failed


async def _submit_to_review(
    bot: Bot,
    ev: Event,
    *,
    kind: str,
    target: str,
    role_name: str,
    title: str,
    image_refs: tuple[str, ...],
) -> bool:
    """需要审核时接管本次上传并返回 True；返回 False 表示调用方应走原直接入库逻辑。"""
    # 豁免放在读配置之前：「审核开着但没设目标」只该挡住普通成员，不能连管理员补图一起堵
    if _uploader_exempt(ev):
        return False
    gate, review_target = review_gate(review_bot_key(getattr(ev, 'bot_id', ''), getattr(ev, 'bot_self_id', '')))
    if gate == 'pass':
        return False
    if gate == 'error' or review_target is None:
        await _safe_send(bot, _unset_target_text())
        return True

    item, error, failed = await enqueue_upload(
        ev,
        kind=kind,
        target=target,
        role_name=role_name,
        title=title,
        image_refs=image_refs,
        review_target=review_target,
    )
    if error or item is None:
        await _safe_send(bot, error or '上传排队失败，请稍后重试。')
        return True

    notice_error = await send_review_notice(bot, item)
    if notice_error:
        await discard_item(item['id'])
        await _safe_send(bot, notice_error)
        return True

    lines = [f'【{role_name}】已提交审核，共 {len(item["images"])} 张']
    if failed:
        lines.append(f'其中 {failed} 张读取失败，已跳过（图片过大超过上传上限或链接已过期）')
    lines.append('审核通过后会自动加入图库，结果会在这里通知你')
    await _safe_send(bot, '\n'.join(lines))
    return True


def _first_message_id(ids: object) -> str | None:
    if isinstance(ids, (list, tuple)) and ids:
        first = str(ids[0] or '').strip()
        return first or None
    return None


def _raw_bot(bot_id: str) -> object | None:
    if not bot_id:
        return None
    try:
        from gsuid_core.gss import gss
    except Exception:  # pragma: no cover - 导入失败属于部署异常，回退到当前连接即可
        return None
    active = getattr(gss, 'active_bot', None) or {}
    return active.get(bot_id)


def _send_result(ids: object) -> str | None:
    """把 target_send 的返回规范化。

    - 有消息 id：返回 id 字符串
    - 已送达但适配器没回 id：返回 ''（部分适配器/桥接层不回传 id，消息其实发出去了）
    - 未送达（连接不存在、被作用域静默等）：返回 None
    """
    if ids is None:
        return None
    sent_id = _first_message_id(ids)
    return sent_id if sent_id else ''


async def _send_to(
    bot: Bot,
    item: dict,
    message: Message | list[Message] | str,
    target_type: str,
    target_id: str,
    *,
    need_id: bool = True,
) -> str | None:
    # 优先用上传时的那个 bot 发送：审核群/审核人可能属于另一个连接，用审核动作时的
    # bot 不一定在目标会话里。取不到实例时再回退到当前 bot，尽量把通知送出去。
    #
    # 返回值约定（'' 与 None 语义不同，不能混用）：
    #   非空 id   —— 已送达且拿到 message_id，可作为「引用审核」的锚点
    #   ''        —— 已送达但拿不到 id，只能走「编号审核」兜底
    #   None      —— 没发出去，调用方应按失败处理
    # need_id=False 用于「只关心发没发出去」的消息（如逐张发的待审图片）。
    raw = _raw_bot(str(item.get('bot_id') or ''))
    if raw is not None:
        try:
            return _send_result(
                await raw.target_send(
                    message,
                    target_type,
                    target_id,
                    str(item.get('bot_id') or ''),
                    str(item.get('bot_self_id') or ''),
                    '',
                )
            )
        except Exception as exc:
            logger.warning(f'{LOG_PREFIX} 经原 bot 发送失败，回退当前连接: {exc}')
    try:
        return _send_result(await bot.target_send(message, target_type, target_id))
    except Exception as exc:
        logger.warning(f'{LOG_PREFIX} 发送失败 {target_type}/{target_id}: {exc}')
        return None


def _notice_text(item: dict) -> str:
    source = '私聊' if item.get('user_type') == 'direct' else f'群 {item.get("group_id")}'
    return (
        f'【待审核 #{item["id"]}】{item["title"]} · {item["role_name"]}\n'
        f'上传者：{item.get("user_id") or "未知"}\n'
        f'来源：{source}\n'
        f'图片：{len(item.get("images") or [])} 张\n'
        '——————\n'
        '请引用本条消息并回复：同意上传 / 拒绝上传\n'
        f'引用不可用时也可直接发送：同意上传 #{item["id"]} / 拒绝上传 #{item["id"]}'
    )


async def send_review_notice(bot: Bot, item: dict) -> str | None:
    """把待审内容发给审核目标，返回错误文案（None 表示发送成功）。"""
    target_type = str(item.get('review_type') or '')
    target_id = str(item.get('review_id') or '')
    if target_type not in ('group', 'direct') or not target_id:
        return '审核目标无效，请管理员重新设置：设置老婆审核 群 群号'

    # 先发文本再发图片：文本的 message_id 是引用匹配的锚点
    msg_id = await _send_to(bot, item, _notice_text(item), target_type, target_id)
    if msg_id is None:
        # 没发出去：审核人什么都看不到，这批图只能退回
        return (
            '审核通知发送失败：请确认机器人仍在审核群内。\n'
            '若审核目标属于另一个机器人（例如官机配到了 onebot 的群号），需要在当前机器人所在的群'
            '发送「设置老婆审核 当前群」，为它单独设置目标。'
        )
    if msg_id:
        # 拿得到 id 才能按「引用回复」认领；拿不到（''）时通知已发出，
        # 降级为「同意上传 #编号」审核，不再把整批图误判为发送失败而丢弃
        item['review_msg_id'] = msg_id
        await _update_item(item)

    failed = 0
    total = 0
    for path in item.get('images') or []:
        image_path = Path(str(path))
        if not image_path.is_file():
            failed += 1
            total += 1
            continue
        total += 1
        try:
            message = await _fit_image_message_from_path(image_path, bot)
        except Exception as exc:
            logger.warning(f'{LOG_PREFIX} 读取待审图片失败 {image_path}: {exc}')
            failed += 1
            continue
        if message is None:
            # 官机下这张图压不进上传上限：不发出去比发一张注定被拒的图更好——后者会让
            # 适配器重试 5 次、阻塞整条 WS 下行 60 秒，审核通知反而更晚送达。
            logger.warning(f'{LOG_PREFIX} 待审图片 {image_path} 超过通道上限，跳过')
            failed += 1
            continue
        # 图片是否发出必须单独判断：审核人看不到图就只能「盲批」，
        # 而条目里记着 N 张、他实际只看到 N-1 张，事后也无法分辨。
        if await _send_to(bot, item, message, target_type, target_id, need_id=False) is None:
            failed += 1
    if failed:
        logger.warning(f'{LOG_PREFIX} 待审 #{item.get("id")} 有 {failed}/{total} 张图片未能发出')
    if total and failed == total:
        return '待审图片没能发到审核目标：请确认机器人可在审核群/审核人会话中发图后重试。'
    if failed:
        await _send_to(
            bot,
            item,
            f'注意：本次有 {failed} 张图片未能发出（共 {total} 张），请勿据此通过，可先拒绝并让上传者重发。',
            target_type,
            target_id,
            need_id=False,
        )
    return None


def _msg_id_key(raw: object) -> str:
    # 适配器可能给 id 加前缀或负号，取数字段比较；纯文本 id 退化为原文比较
    text = str(raw or '').strip()
    digits = re.sub(r'\D', '', text)
    return digits or text


async def find_by_reply(reply_id: object) -> dict | None:
    key = _msg_id_key(reply_id)
    if not key:
        return None
    async with _QUEUE_LOCK:
        data = await run_blocking(_load_queue)
        for item in data['items']:
            if _msg_id_key(item.get('review_msg_id')) == key:
                return dict(item)
    return None


async def find_by_id(item_id: object) -> dict | None:
    """按条目编号取待审项。

    引用审核依赖 message_id，但部分适配器/桥接层发送后不回传 id，通知明明发出去了
    却绑不上锚点。通知文案里本来就带「#编号」，允许直接按编号认领是零成本的兜底。
    """
    text = str(item_id or '').strip()
    if not text:
        return None
    async with _QUEUE_LOCK:
        data = await run_blocking(_load_queue)
        for item in data['items']:
            if str(item.get('id')) == text:
                return dict(item)
    return None


async def take_item(item_id: object) -> dict | None:
    """取走并移除条目；已被别的审核人处理时返回 None，避免同一批图重复入库。"""
    async with _QUEUE_LOCK:
        data = await run_blocking(_load_queue)
        for index, item in enumerate(data['items']):
            if str(item.get('id')) == str(item_id):
                data['items'].pop(index)
                await run_blocking(_write_queue, data)
                return dict(item)
    return None


async def discard_item(item_id: object) -> None:
    await take_item(item_id)
    await run_blocking(_remove_pending_dir, item_id)


async def pending_items() -> list[dict]:
    async with _QUEUE_LOCK:
        data = await run_blocking(_load_queue)
        return [dict(item) for item in data['items']]


def _reviewer_allowed(ev: Event, item: dict) -> bool:
    if str(item.get('review_type')) == 'direct':
        # 指定到人时只认本人：私聊里的 user_pm 与「群主」无关，按身份判定反而会误伤
        return str(getattr(ev, 'user_id', '') or '') == str(item.get('review_id') or '')
    pm = _pm(ev)
    # 主人/超管可跨群代审：审核群迁移、原群解散时，管理员仍要能处理积压的上传
    if pm <= 1:
        return True
    if pm > 2:
        return False
    # 群主只对自己的群有效。不校验群号时，任意群的群主都能通过/驳回本属其它群的
    # 待审上传，还会在通知里看到上传者 QQ 与角色名。审核作用域必须与投递目标一致。
    return str(getattr(ev, 'group_id', '') or '') == str(item.get('review_id') or '')


def _permission_text(item: dict) -> str:
    if str(item.get('review_type')) == 'direct':
        return '这次上传指定了其他审核人，只有该审核人可以处理。'
    return '只有群主及以上可以审核这次上传。'


_ITEM_NO_RE = re.compile(r'#?\s*(\d{1,6})')


async def _resolve_item(ev: Event) -> tuple[dict | None, str | None]:
    """定位这次审核针对的条目：优先引用回复，其次消息里的「#编号」。

    编号兜底覆盖两种场景：适配器不回 message_id 导致通知没绑上锚点；审核人
    （如官机场景）的客户端不支持引用。两条路都走不通时才提示格式。
    """
    text = str(getattr(ev, 'text', '') or '').strip()
    reply_id = str(getattr(ev, 'reply_id', '') or '').strip()
    if reply_id:
        item = await find_by_reply(reply_id)
        if item is not None:
            if not _reviewer_allowed(ev, item):
                return None, _permission_text(item)
            return item, None
        # 引用匹配不到：可能是没绑上锚点的通知，也可能是引用了无关消息，
        # 继续尝试编号而不是直接报错

    match = _ITEM_NO_RE.fullmatch(text)
    if match:
        item = await find_by_id(match.group(1))
        if item is not None:
            if not _reviewer_allowed(ev, item):
                return None, _permission_text(item)
            return item, None

    if reply_id:
        return None, '这条消息不是待审核的上传通知，或该上传已经被处理过了。'
    return None, '请引用审核通知回复「同意上传 / 拒绝上传」，或发送「同意上传 #编号」（编号见审核通知）。'


async def finalize_item(item: dict) -> tuple[bool, str]:
    spec = _FINALIZERS.get(str(item.get('kind') or ''))
    if spec is None:
        return False, '未知的上传类型，无法入库'
    module_name, func_name = spec
    try:
        module = importlib.import_module(f'.{module_name}', __package__)
        func = getattr(module, func_name)
        return await func(item)
    except Exception as exc:
        logger.exception(f'{LOG_PREFIX} 审核通过后入库失败: {exc}')
        return False, f'入库失败：{exc}'


def move_staged_images(item: dict, dest_dir: Path, namer) -> tuple[list[Path], int]:
    """把暂存图片移入目标目录，返回 (成功路径, 失败张数)。

    命名规则由各通道传入（它们的图堆各自约定文件名），这里只保证「移动而非复制」，
    避免同一张图在图库里存在两份、删除时只删掉其中一份。
    """
    moved: list[Path] = []
    failed = 0
    dest_dir.mkdir(parents=True, exist_ok=True)
    for index, raw in enumerate(item.get('images') or [], 1):
        src = Path(str(raw))
        if not src.is_file():
            failed += 1
            continue
        target = namer(dest_dir, src.suffix, index)
        try:
            shutil.move(str(src), target)
        except OSError as exc:
            logger.warning(f'{LOG_PREFIX} 待审图片入库失败 {src} -> {target}: {exc}')
            failed += 1
            continue
        moved.append(target)
    return moved, failed


async def notify_uploader(bot: Bot, item: dict, text: str) -> bool:
    """把结果回执发给上传者，返回是否送达。

    送达与否要回给审核人：原群解散、机器人被踢、上传者私聊关闭时这里会失败，
    而审核人看到的仍是「已通过/已拒绝」，会误以为对方已经收到结果。
    """
    user_id = str(item.get('user_id') or '')
    if not user_id:
        return False
    if str(item.get('user_type')) == 'group' and item.get('group_id'):
        # 按需求在原群里 @ 上传者：只说「成功/失败」而不点名，群里没人知道是说自己
        message: Message | list[Message] | str = [MessageSegment.at(user_id), f' {text}']
        target_type, target_id = 'group', str(item['group_id'])
    else:
        message = text
        target_type, target_id = 'direct', user_id
    # 只关心发没发出去：部分适配器发 @消息不回 id，按 id 判成败会把成功记成失败
    return await _send_to(bot, item, message, target_type, target_id, need_id=False) is not None


# ── 审核指令 ──────────────────────────────────────────────────────────────────
# 审核词统一带「上传」后缀：单独的「同意/拒绝」是极常见的通用词，会被入群审核等
# 其它插件同时占用。


@review_sv.on_fullmatch(('同意上传', '通过上传', '上传通过'), block=True)
async def review_approve(bot: Bot, ev: Event) -> None:
    item, error = await _resolve_item(ev)
    if error or item is None:
        return await _safe_send(bot, error or '没有找到待审核的上传。')

    taken = await take_item(item['id'])
    if taken is None:
        return await _safe_send(bot, '这次上传已经被处理过了。')

    ok, text = await finalize_item(taken)
    # 无论成败都清掉暂存目录：成功的图片已被移走，失败的多半是文件已损坏或目标不存在，
    # 留着只会变成没人认领的垃圾
    await run_blocking(_remove_pending_dir, taken.get('id'))
    notified = await notify_uploader(bot, taken, f'{text}')
    tail = '' if notified else '（但没能通知到上传者：原群可能已不可用）'
    await _safe_send(
        bot,
        f'已{"通过" if ok else "尝试入库但失败"}：{taken.get("title")}【{taken.get("role_name")}】{tail}',
    )


@review_sv.on_fullmatch(('拒绝上传', '驳回上传', '上传拒绝'), block=True)
async def review_reject(bot: Bot, ev: Event) -> None:
    item, error = await _resolve_item(ev)
    if error or item is None:
        return await _safe_send(bot, error or '没有找到待审核的上传。')

    taken = await take_item(item['id'])
    if taken is None:
        return await _safe_send(bot, '这次上传已经被处理过了。')

    await run_blocking(_remove_pending_dir, taken.get('id'))
    count = len(taken.get('images') or [])
    title = f'{taken.get("title")}【{taken.get("role_name")}】'
    notified = await notify_uploader(bot, taken, f'上传被拒绝：{title}{count} 张，如有疑问请联系管理员。')
    tail = '' if notified else '（但没能通知到上传者：原群可能已不可用）'
    await _safe_send(bot, f'已拒绝：{title}，已通知上传者{tail}')


# 编号审核兜底：引用不可用（平台不回 message_id / 客户端不支持引用）时，
# 「同意上传 #3」这类带编号的消息不会被 fullmatch 命中，再登记一份 prefix。
# 裸命令仍由上面的 fullmatch 覆盖（core 的 prefix 匹配要求消息严格长于命令词）。
review_sv.on_prefix(('同意上传', '通过上传', '上传通过'), block=True)(review_approve)
review_sv.on_prefix(('拒绝上传', '驳回上传', '上传拒绝'), block=True)(review_reject)


def _mask_user_id(raw: object) -> str:
    """列表里把上传者账号打码。

    `查看待审核上传` 对所有人生效（不设 pm 是为了避免普通成员发出来像机器人没反应），
    而待审列表会把上传者的 QQ 号与角色名暴露给整个群。审核人真正需要的是「哪一条」，
    完整账号只在审核通知里给，故这里只留头尾。
    """
    text = str(raw or '').strip()
    if not text:
        return '未知'
    if len(text) <= 5:
        return text
    return f'{text[:3]}***{text[-2:]}'


@review_sv.on_fullmatch(('查看待审核上传', '待审核上传', '上传审核列表'), block=True)
async def review_list(bot: Bot, ev: Event) -> None:
    items = await pending_items()
    if not items:
        return await _safe_send(bot, '当前没有待审核的上传。')
    lines = [f'待审核上传：{len(items)} 条']
    for item in items[:10]:
        source = '私聊' if item.get('user_type') == 'direct' else f'群 {item.get("group_id")}'
        lines.append(
            f'#{item.get("id")} {item.get("title")}【{item.get("role_name")}】'
            f'{len(item.get("images") or [])} 张 · 上传者 {_mask_user_id(item.get("user_id"))} · {source}'
        )
    if len(items) > 10:
        lines.append(f'…… 另有 {len(items) - 10} 条')
    lines.append('引用审核通知回复「同意上传 / 拒绝上传」，或直接发送「同意上传 #编号」')
    await _safe_send(bot, '\n'.join(lines))


def _save_review_config(raw_target: str, bot_key: str = '') -> None:
    # 设置目标同时打开开关：管理员的意图很明确，不想再让他多敲一条「开启老婆审核」
    key = str(bot_key or '').strip()
    if key:
        # 只在当前机器人名下留一份，不去动其它机器人的目标：官机与 onebot 各自能到达的
        # 会话不同，互相覆盖只会让另一方的审核通知发不出去
        targets = _review_targets()
        targets[key] = raw_target
        _write_review_targets(targets)
    else:
        DailyWifeConfig.set_config('DailyWifeReviewTarget', raw_target)
    DailyWifeConfig.set_config('DailyWifeReviewEnabled', True)


@review_admin_sv.on_prefix(('设置老婆审核', '设置上传审核', '老婆审核设置'), block=True)
async def review_set(bot: Bot, ev: Event) -> None:
    text = str(ev.text or '').strip()
    if text in ('当前群', '本群'):
        if str(getattr(ev, 'user_type', '')) != 'group' or not ev.group_id:
            return await _safe_send(bot, '「当前群」只能在群聊里用；私聊请填 群:群号 或 人:QQ号。')
        target = ('group', str(ev.group_id))
    else:
        target = parse_review_target(text)
        if target is None:
            return await _safe_send(
                bot,
                '请指定审核人或审核群，例如：\n设置老婆审核 群 123456\n设置老婆审核 人 123456\n设置老婆审核 当前群',
            )

    _save_review_config(
        f'{target[0]}:{target[1]}',
        review_bot_key(getattr(ev, 'bot_id', ''), getattr(ev, 'bot_self_id', '')),
    )
    await _safe_send(
        bot,
        f'上传审核已开启，目标：{format_review_target(target)}。\n'
        '此后普通成员的上传都会先发到这里审核，回复「同意上传 / 拒绝上传」时需引用审核通知。\n'
        '主人/超管自己上传免审核，直接入库。\n'
        '（该目标只对当前机器人生效：不同机器人能到达的会话不同，需要在各自群里分别设置）',
    )


# 裸命令兜底：core 的 prefix 匹配要求消息严格长于命令词（trigger._check_prefix），
# 只发「设置老婆审核」不跟目标时不会命中任何触发器，看起来像机器人没反应。
# 同一处理器再登记一份 fullmatch，让「没带参数」也能拿到格式提示。
review_admin_sv.on_fullmatch(
    ('设置老婆审核', '设置上传审核', '老婆审核设置'),
    block=True,
)(review_set)


@review_admin_sv.on_fullmatch(('关闭老婆审核', '关闭上传审核'), block=True)
async def review_disable(bot: Bot, ev: Event) -> None:
    DailyWifeConfig.set_config('DailyWifeReviewEnabled', False)
    await _safe_send(bot, '已关闭上传审核：此后上传图片会直接入库，不再经过审核。')


@review_admin_sv.on_fullmatch(('开启老婆审核', '开启上传审核'), block=True)
async def review_enable(bot: Bot, ev: Event) -> None:
    bot_key = review_bot_key(getattr(ev, 'bot_id', ''), getattr(ev, 'bot_self_id', ''))
    target = parse_review_target(raw_review_target(bot_key))
    if target is None:
        DailyWifeConfig.set_config('DailyWifeReviewEnabled', True)
        return await _safe_send(
            bot,
            '已开启上传审核，但还没有设置审核目标，上传仍会被拒绝。\n请发送：设置老婆审核 群 群号',
        )
    DailyWifeConfig.set_config('DailyWifeReviewEnabled', True)
    await _safe_send(bot, f'已开启上传审核，目标：{format_review_target(target)}。')


@review_view_sv.on_fullmatch(('查看老婆审核', '老婆审核', '上传审核设置'), block=True)
async def review_view(bot: Bot, ev: Event) -> None:
    enabled = _cfg_bool('DailyWifeReviewEnabled', True)
    bot_key = review_bot_key(getattr(ev, 'bot_id', ''), getattr(ev, 'bot_self_id', ''))
    target = parse_review_target(raw_review_target(bot_key))
    items = await pending_items()
    lines = [
        f'上传审核：{"开启" if enabled else "关闭"}',
        f'审核目标：{format_review_target(target)}',
        f'待审核：{len(items)} 条',
    ]
    # 同平台多号 / 多平台并存时，各机器人能到达的会话不同，这里把兜底值一并说明，
    # 免得管理员看到「未设置」却以为其它机器人也没配
    fallback = parse_review_target(_cfg('DailyWifeReviewTarget'))
    if bot_key and format_review_target(fallback) != format_review_target(target):
        lines.append(f'（默认目标：{format_review_target(fallback)}，仅对未单独设置的机器人生效）')
    if enabled and target is None:
        lines.append('注意：尚未设置审核目标，上传会被拒绝。')
    lines.append('主人/超管上传的图片不经过审核，直接入库。')
    lines.append('设置：设置老婆审核 群 群号 / 设置老婆审核 人 QQ号 / 设置老婆审核 当前群')
    lines.append('审核：引用审核通知后回复 同意上传 / 拒绝上传；引用不可用时发 同意上传 #编号')
    await _safe_send(bot, '\n'.join(lines))
