"""TodayWaifu 的结果图片发送。"""

from __future__ import annotations

import time
import asyncio
from base64 import b64encode
from pathlib import Path
from dataclasses import dataclass

from qgbot import md as qmd

from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Message
from gsuid_core.segment import IS_UPLOAD, MessageSegment
from gsuid_core.ai_core.trigger_bridge import ai_return

from .paths import _gallery_image_cache_root
from .roles import _load_local_candidates
from .domain import RoleCandidate, MemberCandidate
from .gallery import _download_image
from .members import _resolve_member_avatar, _download_member_avatar
from .delivery import _safe_send, _send_loli_text
from .executor import run_blocking
from .constants import (
    LOG_PREFIX,
    IMAGE_ACQUIRE_TIMEOUT_SECONDS,
    _cfg,
    _cfg_int,
    _daily_item_title,
)
from .file_cache import read_file_bytes_cached
from .qq_official import (
    _markdown_escape,
    _is_official_qq_bot,
    _qq_bot_mode_enabled,
    _generate_petpet_meme,
    _build_petpet_notice_text,
    _meme_generator_configured,
    _try_send_official_qq_image,
    _build_petpet_notice_markdown,
)
from .image_shrink import shrink_image_cached

# 单张图片的通道上限。两条链路的硬限制不同，取值必须分开：
# - 野机（协议端 onebot 等）：实测 30MB 仍能稳定发出，低于此值无需压缩；
# - 官机（qq_official）：官方富媒体上传把整张图放进 JSON 的 file_data 字段，base64 再
#   膨胀 4/3，实测原图 ≥10MB 一律 400「上传文件大小超过限制」，≥15MB 直接被网关 413。
WILD_IMAGE_MAX_BYTES = 30 * 1024 * 1024
OFFICIAL_IMAGE_MAX_BYTES = 10 * 1024 * 1024

# 官机的压缩目标比硬上限再低 10%。压到 9.9MB 这种贴线值仍会在 base64 膨胀与网关抖动
# 下偶发失败，而官机失败一次要重试 5 次、白等 60 秒，这条 WS 下行走廊里排在后面的消息
# 会一起被堵住（用户看到的是「发了指令很久没反应」）。留 1MB 余量远比贴着边界划算。
OFFICIAL_IMAGE_TARGET_BYTES = 9 * 1024 * 1024


def _ai_return_draw(kind: str, name: str, text: str | None) -> None:
    """将本次抽取结果注入为 AI 可读摘要。

    该摘要是 AI 工具调用唯一的语义出口：图片段只携带资源标识，无法回答"抽到了谁"，
    因此角色名与文案必须在返回前以文本形式一并回传。用户直接触发时 `ai_return` 为空
    操作，该调用的代价可忽略。

    摘要按可用字段降级拼接，任一字段缺失都不构成错误。异常在此处吞掉而不外抛：观测性
    写入失败属于旁路故障，其后果（AI 答复缺少文字摘要）远轻于因此中断图片生成与投递。
    按 skill §17.3，观测性代码允许 try/except。
    """
    try:
        title = _daily_item_title(kind)
        summary = (text or '').strip()
        if name and summary:
            ai_return(f'【今日{title}】{name}\n{summary}')
        elif name:
            ai_return(f'【今日{title}】{name}')
        elif summary:
            ai_return(f'【今日{title}】{summary}')
        else:
            ai_return(f'【今日{title}】')
    except Exception as exc:
        logger.warning(f'{LOG_PREFIX} ai_return 数据提取失败: {exc}')


_VALID_IMAGE_REF_TTL_SECONDS = 60.0
_VALID_IMAGE_REF_CACHE: dict[str, float] = {}


def _is_valid_image_ref(image: str) -> bool:
    if not image:
        return False
    # 图库模式下列取自远程 URL，本地无从判断其可用性，故一律先判为有效，
    # 由发送阶段的实际下载负责校验并触发回退
    if image.startswith(('http://', 'https://')):
        return True
    # 该判断位于事件循环的同步路径上，且列表类命令会按记录数逐条调用（单次可达全群规模），
    # 因此以短 TTL 缓存规避重复 stat。缓存只记录「存在」这一结论：路径被删除后至多延迟
    # TTL 才被发现，而发送前还会再次校验，故不会据此发出失效路径；反向的否定结论不缓存，
    # 使新增文件立即可见，不必等待 TTL 过期。容量达上限时整体清空而非逐条淘汰，因该缓存
    # 仅用于省去系统调用，未命中只会退化为一次探测，丢失全部条目的代价可忽略。
    now = time.monotonic()
    checked_at = _VALID_IMAGE_REF_CACHE.get(image)
    if checked_at is not None and now - checked_at < _VALID_IMAGE_REF_TTL_SECONDS:
        return True
    try:
        exists = Path(image).is_file()
    except (OSError, ValueError):
        return False
    if exists:
        if len(_VALID_IMAGE_REF_CACHE) >= 4096:
            _VALID_IMAGE_REF_CACHE.clear()
        _VALID_IMAGE_REF_CACHE[image] = now
    else:
        _VALID_IMAGE_REF_CACHE.pop(image, None)
    return exists


async def _find_local_role_image(role: RoleCandidate, kind: str) -> str | None:
    """图库图片不可用时，从本地图片目录为该角色挑选一张替代图。

    匹配以名称相同或角色 ID 相交为准：同一角色在图库与本地目录中的名称写法未必一致
    （别名、异体字等），仅凭名称会漏匹配；ID 相交则能在名称缺失或改写时仍定位到同一
    角色。两级判据取并集，宁可匹配到名称相近的角色，也不返回空而使整条发送失败。
    """
    try:
        candidates, error = await run_blocking(_load_local_candidates, kind)
    except (OSError, ValueError) as exc:
        logger.warning(f'{LOG_PREFIX} 回退本地图片失败: {exc}')
        return None
    if error or not candidates:
        logger.warning(f'{LOG_PREFIX} 回退本地图片失败: {error}')
        return None
    role_ids = set(role.role_ids)
    for candidate in candidates:
        if candidate.name == role.name or (role_ids & set(candidate.role_ids)):
            if candidate.images:
                return candidate.images[0]
    return None


class _ImageAcquireTimeout(RuntimeError):
    """图库图片获取超时；继承 RuntimeError 以复用既有的回退分支。"""


def _encode_base64_ref(data: bytes) -> str:
    """将图片字节编码为 `base64://` 引用；仅供插件线程池调用。

    编码为纯 CPU 操作，耗时随图片体积线性增长，必须与事件循环隔离。调用方有义务通过
    线程池投递本函数，不得在协程内直接调用。
    """
    return f'base64://{b64encode(data).decode()}'


def _is_official_bot(bot: Bot | None) -> bool:
    """本次发送是否走官机；拿不到 Bot（预热等后台路径）一律按野机处理。"""
    return bot is not None and _is_official_qq_bot(bot)


def _shrink_limit_bytes(bot: Bot | None = None) -> int:
    """单张图片的压缩目标，按「谁在发」决定。

    两条通道的硬限制不同，统一取一个值必然有一边不合适：
    - 官机（qq_official）走官方富媒体上传，原图 10MB 就是被拒的边界，故压到 9MB；
    - 野机（协议端 onebot 等）没有这么紧的限制，30MB 以内都能发出去。
    配置项「角色图片最大体积(MB)」设成非 0 时再取更小者，用于临时收紧（设 0 = 自动）。
    """
    cap = OFFICIAL_IMAGE_TARGET_BYTES if _is_official_bot(bot) else WILD_IMAGE_MAX_BYTES
    override = _cfg_int('DailyWifeImageMaxSizeMB', 0)
    if override > 0:
        cap = min(cap, override * 1024 * 1024)
    return cap


def _shrink_image_sync(image: bytes | bytearray, limit: int | None = None) -> bytes:
    """超过上限的图片转压为 WebP（不可用时退化为 JPEG），结果按原图内容落盘缓存。

    `limit` 由调用方按通道给出（见 `_shrink_limit_bytes`）：原图未超限时**原样返回**，
    一个像素都不动——这正是不再固定按 2MB 压缩的意义，9.6MB 的立绘在野机上是原样发出的。

    图片压缩是零点高峰最重的 CPU 开销，单张大图可达秒级；以原图内容为缓存键，可使同一
    张图片在多次发送之间只压缩一次，后续直接读缓存。阈值取 0 表示关闭压缩。
    细节见 `image_shrink` 模块。
    """
    raw = bytes(image)
    cap = _shrink_limit_bytes(None) if limit is None else limit
    if cap <= 0 or len(raw) <= cap:
        return raw
    data = shrink_image_cached(raw, cap, _gallery_image_cache_root())
    if data is not raw:
        logger.debug(
            f'{LOG_PREFIX} 图片 {len(raw) / 1048576:.1f}MB 超过通道上限 '
            f'{cap / 1048576:.0f}MB，已压缩至 {len(data) / 1048576:.2f}MB 后发送'
        )
    return data


async def _image_message(data: bytes) -> Message:
    """构造图片消息段，base64 编码下沉至插件线程池执行。

    框架的 `MessageSegment.image(bytes)` 会在事件循环上同步执行
    `b64encode(...).decode()`：实测 2MB 图约 8.8ms、10MB 图约 47.7ms。该开销不会并行
    摊薄，而是在事件循环上串行累加，25 个命令并发即为数百毫秒的全局停顿，波及 Core 内
    所有插件。预先编码为 `base64://` 后传入，框架（`IS_UPLOAD` 为假时）原样透传，
    事件循环不再承担任何编码开销。

    `EnablePicSrv` 打开时框架需取得原始字节以完成图床上传，预先编码会破坏该链路，
    因此该分支必须保留原始字节传递。
    """
    if IS_UPLOAD:
        return MessageSegment.image(data)
    return MessageSegment.image(await run_blocking(_encode_base64_ref, data))


async def _fit_channel_image(image: bytes, bot: Bot | None) -> bytes | None:
    """按当前通道压缩图片，并给出「这张图还能不能发」的结论。

    返回 None 只可能出现在官机：动图、超 4000 万像素或解码失败的图在
    ``image_shrink`` 里会原样返回（压缩失败不拖累发送），这类图送进官方上传接口必然
    被拒。与其让它触发 5 次重试、白等 60 秒并把同一批排在后面的消息一起堵住，不如放弃
    这一张、让文字照常送达——「只有文字」远好于「什么都没有」。
    """
    data = await run_blocking(_shrink_image_sync, image, _shrink_limit_bytes(bot))
    if _is_official_bot(bot) and len(data) > OFFICIAL_IMAGE_MAX_BYTES:
        logger.warning(
            f'{LOG_PREFIX} 图片 {len(data) / 1048576:.1f}MB 超过官机上限 '
            f'{OFFICIAL_IMAGE_MAX_BYTES / 1048576:.0f}MB 且无法再压缩，本次只发文字'
        )
        return None
    return data


async def _image_message_from_path(path: Path, limit: int | None = None) -> Message:
    """由本地文件构造图片消息段；读盘、压缩与编码均在插件线程池内完成。

    列图类命令会连续构造大量此类消息段，任一环节留在事件循环上，都会按图片数量累积成
    可感知的卡顿，故此处不接受任何在循环内完成的简化实现。

    这里必须过一遍 `_shrink_image_sync`：入库的可能是几十 MB 的原图（上传不再压缩），
    而两条通道各有上限（野机 30MB / 官机 9MB），超了会被协议端或官方上传接口拒收。审核
    通知尤其依赖这一点——整批图发不出去时待审条目会被丢弃，等于「上传成功却永远进不了
    审核」。`limit` 由调用方按当前通道给出；省略时按野机上限处理。
    """
    data = await run_blocking(read_file_bytes_cached, path)
    return await _image_message(await run_blocking(_shrink_image_sync, data, limit))


async def _fit_image_message_from_path(path: Path, bot: Bot | None) -> Message | None:
    """按当前通道构造图片消息段；官机下压不进上限时返回 None。

    与 `_image_message_from_path` 的区别是「能不能发」也要判：后者只压不判，官机上
    ``>10MB`` 的图仍会被塞进上传接口，换来 5 次重试、60 秒阻塞和一整批排队的消息。
    调用方拿到 None 时应把这张图计为发送失败（审核通知会据此提示「有 N 张未能发出」），
    而不是静默丢掉或继续发一张注定被拒的图。
    """
    data = await run_blocking(read_file_bytes_cached, path)
    fitted = await _fit_channel_image(data, bot)
    if fitted is None:
        return None
    return await _image_message(fitted)


async def _acquire_gallery_image(image_url: str) -> bytes:
    """获取图库图片字节，超时仅放弃等待。

    超时不得取消底层下载任务：`asyncio.shield` 使 `_download_image` 的内部任务脱离
    等待方独立运行，继续在插件线程池中完成下载并写入磁盘缓存，后续请求可直接命中。
    若改用 `wait_for` 直接包裹，取消会沿 `await task` 向下传播并中断下载，既令已付出的
    网络开销失效，也使缓存始终无法预热。

    该上限约束的是命令协程占用 Core 命令并发额度的时间：命令协程返回前额度不予归还，
    而重试链的最坏耗时可达数十秒；一旦额度被占满，bot 的 `_process` 将停止消费队列，
    Core 内所有插件的命令会一并停滞。
    """
    try:
        return await asyncio.wait_for(
            asyncio.shield(_download_image(image_url)),
            timeout=IMAGE_ACQUIRE_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise _ImageAcquireTimeout(
            f'图库响应超时（超过 {IMAGE_ACQUIRE_TIMEOUT_SECONDS:.0f} 秒），请稍后再试。'
        ) from exc


async def _deliver_role_image(
    bot: Bot,
    role: RoleCandidate,
    image_url: str,
    text: str | None = None,
    user_id: str | int | None = None,
    is_group: bool = True,
    kind: str = 'wife',
) -> None:
    is_gallery_image = image_url.startswith(('http://', 'https://'))
    if is_gallery_image:
        try:
            image: bytes = await _acquire_gallery_image(image_url)
        except RuntimeError as exc:
            logger.warning(f'{LOG_PREFIX} 下载图库图片失败: {exc}')
            local_image = await _find_local_role_image(role, kind)
            if local_image is not None:
                logger.warning(f'{LOG_PREFIX} 已回退本地图片: {local_image}')
                image = await run_blocking(read_file_bytes_cached, Path(local_image))
            else:
                await _safe_send(bot, str(exc))
                return
    else:
        if not Path(image_url).is_file():
            logger.warning(f'{LOG_PREFIX} 本地图片不存在: {image_url}')
            await _safe_send(bot, '本地图片文件不存在，请检查 custom_role_pile 目录。')
            return
        # 本地图片以 (路径, mtime_ns, 大小) 为键缓存字节：零点高峰同一路径会被反复读取，
        # 逐次读盘与编码开销显著，缓存命中即可省去
        image = await run_blocking(read_file_bytes_cached, Path(image_url))

    data = await _fit_channel_image(image, bot)
    # 官方机器人模式下改走「上传图床 + Markdown」，失败时静默降级为下方普通发送
    if data is not None and await _try_send_official_qq_image(bot, data, text, user_id, is_group):
        return
    messages: list[Message | str] = []
    if is_group and user_id is not None and bool(_cfg('DailyWifeAtUser')):
        messages.append(MessageSegment.at(user_id))
        messages.append('\n')
    if text:
        messages.append(text)
    if data is not None:
        messages.append(await _image_message(data))
    if not messages:
        # 只有「官机 + 图压不进上限 + 本次没有文案」会走到这里，此时必须给一句话，
        # 否则用户发完指令什么也收不到
        await _safe_send(bot, '这张图超过了官方机器人能发的体积上限，本次没有发出来~')
        return
    await _safe_send(bot, messages if len(messages) > 1 else messages[0])


async def _deliver_daily_result_image(
    bot: Bot,
    role: RoleCandidate,
    image: str,
    text: str,
    user_id: str,
    is_group: bool,
    kind: str,
) -> None:
    if kind == 'shota':
        await _deliver_shota_result_image(bot, image, text, user_id, is_group, kind)
        return
    if kind != 'loli':
        await _deliver_role_image(bot, role, image, text, user_id, is_group, kind)
        return

    await _deliver_loli_result_image(bot, image, text, user_id, is_group, kind)


async def _deliver_loli_result_image(
    bot: Bot,
    image: str | bytes,
    text: str,
    user_id: str | int | None,
    is_group: bool,
    kind: str = 'loli',
) -> None:
    messages: list[Message | str] = []
    if is_group and user_id is not None and bool(_cfg('DailyWifeAtUser')):
        messages.append(MessageSegment.at(user_id))
        messages.append('\n')
    messages.append(text)
    if isinstance(image, str):
        if image.startswith(('http://', 'https://')):
            try:
                image_ref = await _acquire_gallery_image(image)
            except RuntimeError as exc:
                logger.warning(f'{LOG_PREFIX} 下载萝莉图片失败: {exc}')
                await _send_loli_text(bot, str(exc))
                return
        else:
            # 本地图片同样经字节缓存读取，避免同一文件在高峰期内重复读盘
            image_ref = await run_blocking(read_file_bytes_cached, Path(image))
    else:
        image_ref = image
    data: bytes | None = None
    if isinstance(image_ref, (bytes, bytearray)):
        data = await _fit_channel_image(bytes(image_ref), bot)
    # 官方机器人模式下改走「上传图床 + Markdown」；萝莉/正太与角色图共用同一投递分支
    if data is not None and await _try_send_official_qq_image(bot, data, text, user_id, is_group):
        return
    if data is not None:
        messages.append(await _image_message(data))
    await _safe_send(bot, messages)


_deliver_shota_result_image = _deliver_loli_result_image


# ── 图片投递队列 ──────────────────────────────────────────────────────────────
# 框架 `bot.py` 的 `_process` 先取得命令并发额度、再执行协程，额度要到协程返回时才归还。
# 命令协程只要仍在等待图库下载，就始终占用 Core 的 `CommandSemaphore` 名额；名额耗尽后
# `_process` 停止消费队列，该 bot 上所有插件的命令一并停滞。
#
# 因此将「下载 + 编码 + 发送」整段迁入插件自有的有界队列，命令协程仅完成入队即返回
# （微秒级），Core 的命令额度随即归还。代价是图片到达时刻略有延后，收益是单个插件的
# 网络等待不再波及整个 Core 的命令处理能力。
#
# 队列有界且写入非阻塞：积压代表下游投递能力已达上限，此时须立即降级而非排队等待，
# 否则等待会重新占用命令额度，本次改造即失去意义。
IMAGE_DELIVERY_QUEUE_MAX = 512


IMAGE_DELIVERY_WORKERS = 8

# 投递状态挂在事件循环上的属性名。插件热重载会重新执行本模块，模块级的队列与任务表
# 随之重建，而旧 worker 仍活在旧队列上等任务：每重载一次就多出一批空转协程（实测
# 8 → 16），并且新模块的队列没有任何消费者，图片会静默积压到有人再触发一次入队。
# 以 loop 为容器后，重载后的新模块拿到的仍是同一份队列与任务表。
_DELIVERY_STATE_ATTR = '_todaywaifu_image_delivery_state'


@dataclass(frozen=True)
class _ImageJob:
    bot: Bot
    role: RoleCandidate
    image: str | bytes
    text: str | None
    user_id: str | int | None
    is_group: bool
    kind: str
    loli_style: bool


def _delivery_state() -> dict[str, object]:
    """返回当前事件循环的投递状态（队列 + worker 任务表），不存在时创建。

    用内建 dict 而非模块内的数据类承载：热重载后旧实例的类身份已变，`isinstance`
    会把同一份状态判成「不认识」并重建，防重载的初衷正好落空。
    """
    loop = asyncio.get_running_loop()
    state = getattr(loop, _DELIVERY_STATE_ATTR, None)
    if not isinstance(state, dict) or 'queue' not in state or 'tasks' not in state:
        state = {
            'queue': asyncio.Queue(maxsize=IMAGE_DELIVERY_QUEUE_MAX),
            'tasks': [],
        }
        setattr(loop, _DELIVERY_STATE_ATTR, state)
    return state


def _delivery_queue() -> 'asyncio.Queue[_ImageJob]':
    """当前事件循环的投递队列。"""
    queue = _delivery_state()['queue']
    assert isinstance(queue, asyncio.Queue)
    return queue


def _delivery_tasks() -> list['asyncio.Task[None]']:
    """当前事件循环的 worker 任务表。"""
    tasks = _delivery_state()['tasks']
    assert isinstance(tasks, list)
    return tasks


async def _image_delivery_worker() -> None:
    while True:
        job = await _delivery_queue().get()
        try:
            if job.loli_style:
                await _deliver_loli_result_image(
                    job.bot, job.image, job.text or '', job.user_id, job.is_group, job.kind
                )
            else:
                await _deliver_role_image(
                    job.bot, job.role, str(job.image), job.text, job.user_id, job.is_group, job.kind
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 不枚举异常类型：图片投递会穿过下载、Pillow、适配器与平台 SDK，任何一层抛出的
            # AttributeError / KeyError / JSONDecodeError 都不该终止长驻 worker。此前用
            # 白名单时，一个未列出的异常就会让 worker 静默退出，投递能力随每次意外单调下降。
            logger.warning(f'{LOG_PREFIX} 图片投递失败({job.kind}): {exc!r}')
        finally:
            _delivery_queue().task_done()


def start_image_delivery_workers() -> None:
    """将投递 worker 补齐至目标数量；可重复调用。

    维护循环与入队路径都会调用本函数，因此必须幂等：仅在数量不足时创建新任务，已存在
    或正在退出的任务不受影响。
    """
    tasks = _delivery_tasks()
    while len(tasks) < IMAGE_DELIVERY_WORKERS:
        tasks.append(asyncio.create_task(_image_delivery_worker()))


async def stop_image_delivery_workers() -> None:
    tasks = list(_delivery_tasks())
    _delivery_tasks().clear()
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _prune_image_delivery_workers() -> None:
    """移除已结束的 worker 任务并补足数量。

    worker 因意外退出时，其任务句柄仍留在表中，若只按数量判断便会误认为投递能力充足，
    能力将随每次意外单调下降。先剔除已完成任务再补齐，可使该状态自愈。
    """
    tasks = _delivery_tasks()
    tasks[:] = [task for task in tasks if not task.done()]
    start_image_delivery_workers()


def image_delivery_backlog() -> int:
    """返回当前队列积压量，供可观测性使用；读取不产生副作用。

    没有运行中的事件循环时（如控制台在启动前调用）返回 0：此处只做观测，不应因为
    「还没开始跑」而抛异常打断调用方。
    """
    try:
        return _delivery_queue().qsize()
    except RuntimeError:
        return 0


async def _enqueue_image_job(job: _ImageJob) -> bool:
    """入队后立即返回；队列满时降级为仅发送文字。

    入队必须采用非阻塞写入：一旦在此等待空位，命令协程就会重新占用 Core 的命令并发
    额度，本次改造的意义随之丧失。队列满意味着下游投递能力已达上限，此时牺牲图片、
    保证文字可达，是可接受的降级路径。
    """
    # 插件重载不会执行 on_core_start_before，队列可能没有消费者而持续积压，
    # 故在每次入队前自愈式补齐 worker
    _prune_image_delivery_workers()
    try:
        _delivery_queue().put_nowait(job)
        return True
    except asyncio.QueueFull:
        logger.warning(f'{LOG_PREFIX} 图片投递队列已满({IMAGE_DELIVERY_QUEUE_MAX})，本次只发送文字')
        if job.loli_style:
            await _send_loli_text(job.bot, job.text or '')
        else:
            await _safe_send(job.bot, job.text or '当前请求过多，请稍后再试。')
        return False


async def _send_role_image(
    bot: Bot,
    role: RoleCandidate,
    image_url: str,
    text: str | None = None,
    user_id: str | int | None = None,
    is_group: bool = True,
    kind: str = 'wife',
) -> None:
    """投递一次角色图发送：仅完成摘要注入与入队。

    AI 摘要必须在此刻生成：入队后请求上下文即被释放，后台 worker 执行时已无法取得本次
    抽取的角色与文案。
    """
    _ai_return_draw(kind, role.name, text)
    await _enqueue_image_job(
        _ImageJob(
            bot=bot,
            role=role,
            image=image_url,
            text=text,
            user_id=user_id,
            is_group=is_group,
            kind=kind,
            loli_style=False,
        )
    )


async def _send_daily_result_image(
    bot: Bot,
    role: RoleCandidate,
    image: str,
    text: str,
    user_id: str,
    is_group: bool,
    kind: str,
) -> None:
    if kind in ('loli', 'shota'):
        await _send_loli_result_image(bot, image, text, user_id, is_group, kind)
        return
    await _send_role_image(bot, role, image, text, user_id, is_group, kind)


async def _send_loli_result_image(
    bot: Bot,
    image: str | bytes,
    text: str,
    user_id: str | int | None,
    is_group: bool,
    kind: str = 'loli',
) -> None:
    """投递一次萝莉／正太图发送；两类角色共用同一实现。

    此处以空 `RoleCandidate` 占位：该路径走 `loli_style` 投递分支，不读取角色信息。
    """
    _ai_return_draw(kind, '', text)
    await _enqueue_image_job(
        _ImageJob(
            bot=bot,
            role=RoleCandidate(name='', role_ids=(), images=()),
            image=image,
            text=text,
            user_id=user_id,
            is_group=is_group,
            kind=kind,
            loli_style=True,
        )
    )


# 正太与萝莉共用同一套投递逻辑：两者仅取图来源不同，投递路径完全一致
_send_shota_result_image = _send_loli_result_image


async def _send_local_image(
    bot: Bot,
    image_url: str,
    missing_hint: str,
    text: str | None = None,
    user_id: str | int | None = None,
    is_group: bool = True,
    kind: str = 'wife',
) -> None:
    messages: list[Message | str] = []
    if is_group and user_id is not None and bool(_cfg('DailyWifeAtUser')):
        messages.append(MessageSegment.at(user_id))
        messages.append('\n')
    if text:
        messages.append(text)
    if image_url:
        if not Path(image_url).is_file():
            logger.warning(f'{LOG_PREFIX} 本地图片不存在: {image_url}')
            if not text:
                await _safe_send(bot, missing_hint)
                return
        else:
            image_bytes = await run_blocking(read_file_bytes_cached, Path(image_url))
            data = await _fit_channel_image(image_bytes, bot)
            # 官方机器人模式下改走「上传图床 + Markdown」；成功则本次不再追加普通图片段
            if data is not None and await _try_send_official_qq_image(bot, data, text, user_id, is_group):
                return
            if data is not None:
                messages.append(await _image_message(data))

    if not messages:
        await _safe_send(bot, missing_hint)
        return
    await _safe_send(bot, messages if len(messages) > 1 else messages[0])


# ── 群友头像投递 ──────────────────────────────────────────────────────────────


async def _send_marry_member_result_image(
    bot: Bot,
    member: MemberCandidate,
    text: str | None,
    user_id: str | int | None,
    is_group: bool,
) -> None:
    """投递娶群友文案和单张群友头像，头像在发送前现取。"""
    avatar = await _fetch_member_avatar_bytes(member)
    if avatar is None:
        await _safe_send(bot, '本地群友头像文件不存在，请稍后重试。')
        return
    await _send_plain_member_avatar(bot, avatar, text, user_id, is_group)


async def _send_member_daily_image(
    bot: Bot,
    member: MemberCandidate,
    text: str | None,
    user_id: str | int | None,
    is_group: bool,
) -> None:
    """发送「抽到群友」的单图结果（今日老婆/老公命中群友时）。

    官方机器人模式下先尝试上传图床转 Markdown。头像在发送前现取，保证是最新版本。
    """
    avatar = await _fetch_member_avatar_bytes(member)
    if avatar is None:
        # 带上文案而非仅发失败提示：文案已生成，丢掉会让用户端失去上下文
        await _safe_send(bot, text or '本地群友头像文件不存在，请稍后重试。')
        return
    if await _try_send_official_qq_image(bot, avatar, text, user_id, is_group):
        return
    await _send_plain_member_avatar(bot, avatar, text, user_id, is_group)


async def _fetch_member_avatar_bytes(member: MemberCandidate) -> bytes | None:
    """现取最新头像，并兼容升级前记录中的本地头像路径。"""
    if not member.avatar:
        return None
    avatar_url = _resolve_member_avatar(member.user_id, member.avatar)
    if avatar_url:
        return await run_blocking(_download_member_avatar, avatar_url)
    return await run_blocking(_read_legacy_member_avatar, Path(member.avatar))


def _read_legacy_member_avatar(path: Path) -> bytes | None:
    """限量读取旧 OpenID 记录的头像文件，不新增缓存或文件。"""
    limit = 2 * 1024 * 1024
    try:
        with path.open('rb') as file:
            data = file.read(limit + 1)
    except (OSError, ValueError):
        return None
    return data if data and len(data) <= limit else None


async def _send_plain_member_avatar(
    bot: Bot,
    avatar: bytes,
    text: str | None,
    user_id: str | int | None,
    is_group: bool,
) -> None:
    """发送单张群友头像；官方模式开启时使用 Markdown 提及。"""
    messages: list[Message | str] = []
    mention_user = is_group and user_id is not None and bool(_cfg('DailyWifeAtUser'))
    if mention_user and _qq_bot_mode_enabled() and _is_official_qq_bot(bot):
        # 旧协议写 `<@id>`，平台已标记弃用；官方当前语法是 `<qqbot-at-user id="" />`。
        markdown = qmd.mention(str(user_id))
        if text:
            markdown += f'\n\n{_markdown_escape(text)}'
        messages.extend(MessageSegment.markdown(markdown))
    else:
        if mention_user:
            messages.append(MessageSegment.at(user_id))
            messages.append('\n')
        if text:
            messages.append(text)
    data = await _fit_channel_image(avatar, bot)
    if data is not None:
        messages.append(await _image_message(data))
    if not messages:
        await _safe_send(bot, '这张头像图超过了官方机器人能发的体积上限，本次没有发出来~')
        return
    await _safe_send(bot, messages if len(messages) > 1 else messages[0])


async def _send_member_petpet(bot: Bot, member: MemberCandidate) -> None:
    """生成并投递摸头表情包；提示文案按平台选择 Markdown 或纯文本。"""
    if not _meme_generator_configured():
        await _safe_send(bot, '摸头功能还没配置表情包后端地址，请在控制台填写「表情包后端地址」。')
        return
    avatar = await _fetch_member_avatar_bytes(member)
    if avatar is None:
        await _safe_send(bot, '没有找到可用的群友头像，重新发送“娶群友”试试。')
        return
    try:
        image = await _generate_petpet_meme(avatar)
    except RuntimeError as exc:
        logger.warning(f'{LOG_PREFIX} 摸头表情包生成失败: {exc}')
        await _safe_send(bot, f'摸头生成失败：{exc}')
        return

    await _send_petpet_notice(bot, member)
    data = await _fit_channel_image(image, bot)
    if data is None:
        await _safe_send(bot, '表情包图片超过了官方机器人能发的体积上限，这次没有发出来~')
        return
    await _safe_send(bot, await _image_message(data))


async def _send_petpet_notice(bot: Bot, member: MemberCandidate) -> None:
    """发送摸头提示：官方机器人走 Markdown，其余平台走纯文本。

    Markdown 发送失败必须降级为纯文本，而不是连带放弃后续的表情包图片——
    合规提醒缺失比提示样式不同严重得多。
    """
    if _is_official_qq_bot(bot):
        markdown = _build_petpet_notice_markdown(member.name)
        try:
            await _safe_send(bot, MessageSegment.markdown(markdown))
            return
        except Exception as exc:
            logger.warning(f'{LOG_PREFIX} QQ 机器人摸头提示 Markdown 发送失败，降级为纯文本: {exc}')
    await _safe_send(bot, _build_petpet_notice_text(member.name))
