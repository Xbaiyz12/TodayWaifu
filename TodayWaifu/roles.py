"""TodayWaifu 的角色对照表加载与候选角色归并。"""

from __future__ import annotations

import time
import random
from pathlib import Path

from gsuid_core.logger import logger

from .paths import (
    _role_mode,
    _pgr_wife_root,
    _role_map_title,
    _resolve_role_map_path,
    _resolve_role_pile_root,
    _migrate_custom_role_map,
    _nte_static_resource_roots,
    _custom_upload_role_map_path,
    _custom_upload_role_pile_root,
    _resolve_nte_custom_panel_root,
    _resolve_default_role_pile_root,
    _resolve_nte_default_panel_root,
)
from .state import CANDIDATE_CACHE
from .domain import WifeRecord, RoleCandidate
from .payloads import RoleAccumulator, NamedRoleAccumulator
from .constants import (
    LOG_PREFIX,
    IMAGE_EXTENSIONS,
    CACHE_TTL_SECONDS,
    EXCLUDED_ROLE_NAMES,
    NTE_DETAIL_CDN_BASE,
    EXCLUDED_ROLE_KEYWORDS,
    NTE_EXCLUDED_ROLE_NAMES,
    NTE_EXCLUDED_ROLE_KEYWORDS,
    _cfg_bool,
)
from .file_cache import prefer_cached_urls, read_file_bytes_cached
from .role_alias import resolve_role_alias
from .custom_targets import CUSTOM_ROLE_TARGET_KEYS, custom_role_target
from .folder_gallery import scan_named_role_directories
from .role_map_store import loads_role_map

# (路径, 分节) -> (源字节对象, 解析结果)；对照表只有几个，无需设容量上限
_ROLE_MAP_PARSE_CACHE: dict[tuple[str, str | None], tuple[bytes, dict[str, str]]] = {}


def _pick_role_record(
    candidates: tuple['RoleCandidate', ...],
    rng: random.Random,
) -> 'WifeRecord | None':
    """随机挑一个角色，并在该角色的图片里优先挑**已在磁盘缓存中**的那张。

    零点前预热只覆盖每个角色的前几张图，而此前的实现是 `rng.choice(role.images)`：
    角色有 10 张图、只暖 2 张时命中率仅 20%，其余 80% 仍会在零点走网络。改从已缓存的
    图里挑，预热命中率即提升到 100%——随机性依旧保留，只是随机范围收敛到已缓存的那批；
    一张都没缓存时 `prefer_cached_urls` 返回全量列表，行为与原来完全一致。
    """
    if not candidates:
        return None

    role = rng.choice(candidates)
    return WifeRecord.from_role(role, rng.choice(prefer_cached_urls(role.images)))


def _load_role_map(path: Path, section: str | None = None) -> dict[str, str]:
    """读取角色对照表（JSON 或旧 TXT），按 mtime 缓存文件内容避免每次抽签读盘。"""
    try:
        raw = read_file_bytes_cached(path)
    except OSError:
        return {}
    # 字节缓存命中时返回的是同一个 bytes 对象，借此跳过重复的 JSON 解析；
    # 返回副本，因为调用方会就地 update
    cache_key = (str(path), section)
    parsed = _ROLE_MAP_PARSE_CACHE.get(cache_key)
    if parsed is None or parsed[0] is not raw:
        parsed = (raw, loads_role_map(raw.decode('utf-8'), section))
        _ROLE_MAP_PARSE_CACHE[cache_key] = parsed
        logger.debug(f'{LOG_PREFIX} 加载了 {len(parsed[1])} 个角色 ID 映射关系')
    return dict(parsed[1])


def _is_custom_role_target(target: str) -> bool:
    """该游戏是否有独立的「自定义上传」图堆。

    战双不在其中：它有自己早已存在的图库目录与上传命令，素材不经过自定义图堆。
    不走这个判断的话，`custom_role_target` 的「未知 key 回落鸣潮」会把战双的查询
    引到鸣潮的自定义表上，导致战双抽卡混入鸣潮用户上传的角色。
    """
    return str(target) in CUSTOM_ROLE_TARGET_KEYS


def _load_custom_upload_role_map(target: str = 'wife') -> dict[str, str]:
    """读取用户上传的自定义角色对照表；首次读取时把旧 TXT 迁移为 JSON。

    target 区分游戏：每个游戏一份对照表，避免同名角色（如「露西亚」）在多个游戏间混用。
    """
    if not _is_custom_role_target(target):
        # 未登记的游戏没有任何自定义素材，返回空表而不是落入鸣潮的回退分支
        return {}
    if custom_role_target(target).key == 'wife':
        # 旧 TXT 只有鸣潮老婆时代存在，其余目标无历史包袱
        _migrate_custom_role_map()
    map_path = _custom_upload_role_map_path(target)
    return _load_role_map(map_path) if map_path.is_file() else {}


def _role_images(role_dir: Path) -> tuple[str, ...]:
    # 递归扫描以覆盖角色目录下的多级子目录；排序保证同一角色图片顺序稳定，
    # 使抽签结果在相同种子下可复现
    images = [path for path in role_dir.rglob('*') if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS]
    return tuple(str(path) for path in sorted(images, key=lambda path: str(path).lower()))


def _collect_role_candidates(
    role_map: dict[str, str],
    pile_root: Path,
    default_pile_root: Path | None,
    upload_pile_root: Path | None = None,
    default_name_patterns: tuple[str, ...] = ('role_pile_{role_id}{ext}',),
) -> tuple[RoleCandidate, ...]:
    grouped: dict[str, RoleAccumulator] = {}
    for role_id in sorted(role_map.keys(), key=_role_id_sort_key):
        role_name = role_map[role_id]
        if _is_excluded_role(role_name):
            continue

        images: list[str] = []

        # 1、2 两处的图片并入同一个候选池，权重相同：抽取时从合并结果里随机挑一张，
        # 不存在「本插件覆盖 XWUID」的关系。用户在两处都为同一角色传过图时，
        # 两边都是合法素材，先读本插件目录只是历史顺序，不影响权重。
        if upload_pile_root and upload_pile_root.is_dir():
            upload_role_dir = upload_pile_root / role_id
            if upload_role_dir.is_dir():
                images.extend(_role_images(upload_role_dir))

        # 2. XWUID 自定义目录：与上方本插件图堆同权重合并
        role_dir = pile_root / role_id
        if role_dir.is_dir():
            images.extend(_role_images(role_dir))

        # 3. 默认立绘是兜底而不是候选：只有前两处都没有图时才用它。因此用户在任一处
        #    传过图之后，官方默认立绘就不再参与抽取（也抽不到），这与「同权重合并」是两回事。
        if not images and default_pile_root and default_pile_root.is_dir():
            for pattern in default_name_patterns:
                for ext in IMAGE_EXTENSIONS:
                    fallback_img = default_pile_root / pattern.format(role_id=role_id, ext=ext)
                    if fallback_img.is_file():
                        images.append(str(fallback_img))
                        break
                if images:
                    break

        if not images:
            continue

        # 同一角色名可能对应多个 ID（跨作品同名或改过 ID），按名归并后图片合并去重
        bucket = grouped.setdefault(role_name, {'role_ids': [], 'images': []})
        bucket['role_ids'].append(role_id)
        bucket['images'].extend(images)

    candidates: list[RoleCandidate] = []
    for role_name, bucket in grouped.items():
        candidates.append(
            RoleCandidate(
                name=role_name,
                role_ids=tuple(str(item) for item in bucket['role_ids']),
                images=tuple(bucket['images']),
            )
        )
    logger.debug(f'{LOG_PREFIX} 成功归并候选角色 {len(candidates)} 名')
    return tuple(sorted(candidates, key=lambda item: item.name))


def _load_custom_upload_candidates(target: str = 'wife') -> tuple[RoleCandidate, ...]:
    # 只扫描上传目录，故传入不存在的占位路径，使 XWUID 自定义目录分支必然短路
    if not _is_custom_role_target(target):
        return ()
    role_map = _load_custom_upload_role_map(target)
    if not role_map:
        return ()

    upload_pile_root = _custom_upload_role_pile_root(target)
    if not upload_pile_root.is_dir():
        return ()

    return _collect_role_candidates(
        role_map,
        Path('dummy_non_existent_path'),
        None,
        upload_pile_root,
    )


def _load_custom_only_candidates(mode: str) -> tuple[tuple[RoleCandidate, ...] | None, str | None]:
    """仅由用户上传素材构成的候选池。

    终末地 / 白银之城既没有内置对照表也没有官方图库，素材完全来自「创建老婆 + 上传图片」。
    池子为空时返回面向用户的引导语，而不是笼统的「没有可用角色」——用户不知道去哪补图
    就会一直抽不到。
    """
    target = custom_role_target(mode)
    candidates = _load_custom_upload_candidates(target.key)
    if not candidates:
        return None, (
            f'还没有可用的{target.title}素材。请先发送「上传{target.title}图片 角色名」并附带图片，上传成功后即可抽取。'
        )
    return candidates, None


def _merge_role_candidates(
    base: tuple[RoleCandidate, ...],
    extra: tuple[RoleCandidate, ...],
) -> tuple[RoleCandidate, ...]:
    # 按去符号化后的角色名归并：同一角色在不同数据源里的写法可能有细微差异，
    # ID 与图片列表在此合并去重，避免同一角色以多条候选重复出现
    if not extra:
        return base
    if not base:
        return tuple(sorted(extra, key=lambda item: item.name))

    grouped: dict[str, NamedRoleAccumulator] = {}
    for candidate in (*base, *extra):
        key = _normalize_role_name(candidate.name)
        bucket = grouped.setdefault(
            key,
            {'name': candidate.name, 'role_ids': [], 'images': []},
        )
        for role_id in candidate.role_ids:
            if role_id not in bucket['role_ids']:
                bucket['role_ids'].append(role_id)
        for image in candidate.images:
            if image not in bucket['images']:
                bucket['images'].append(image)

    return tuple(
        sorted(
            (
                RoleCandidate(
                    name=str(bucket['name']),
                    role_ids=tuple(str(item) for item in bucket['role_ids']),
                    images=tuple(str(item) for item in bucket['images']),
                )
                for bucket in grouped.values()
                if bucket['role_ids'] and bucket['images']
            ),
            key=lambda item: item.name,
        )
    )


def _load_mode_role_map(mode: str = 'wife') -> dict[str, str]:
    role_map_path = _resolve_role_map_path(mode)
    if role_map_path is None:
        return {}
    return _load_role_map(role_map_path, _role_mode(mode))


def _role_id_sort_key(item: str) -> tuple[int, int, str]:
    """角色 ID 的排序键：纯数字按数值、其余按字符串，两段分开以免 int 与 str 互比。

    对照表（role_id_map.json）可被用户或外部插件手改，混入非数字键并不罕见；
    若排序键直接返回 int 或 str，`sorted` 会在比较时抛 TypeError，使整次抽卡失败。
    """
    return (0, int(item), '') if item.isdigit() else (1, 0, item)


def _wife_role_ids_by_name(role_name: str) -> tuple[str, ...]:
    """在鸣潮角色对照表里按名字查 ID，比较前统一归一（大小写、间隔号、首尾空白）。"""
    target = _normalize_role_name(role_name)
    if not target:
        return ()
    role_map = _load_mode_role_map('wife')
    return tuple(
        sorted(
            (role_id for role_id, name in role_map.items() if _normalize_role_name(name) == target),
            key=_role_id_sort_key,
        )
    )


def _wife_role_source_images(role_name: str) -> tuple[str, ...]:
    """鸣潮角色在 XutheringWavesUID 插件 data 目录里已有的图片。

    鸣潮的立绘素材由另一个插件（XutheringWavesUID）随其 data 目录分发：默认立绘在
    `resource/role_pile/role_pile_<id>.<ext>`，用户改过的在 `custom_role_pile/<id>/`。
    本插件的自定义角色只用来补这些来源都没有图的角色，因此创建前需要一次只读探测——
    判据必须是「确实有图片文件」而不是「对照表里有 ID」：新角色往往先收录进对照表、
    立绘却还没跟上，此时用户上传补图正是唯一可行的路径，若按 ID 拦截会把人堵死。

    探测范围与 `_collect_role_candidates` 一致（两处自定义目录 + 默认立绘兜底），
    但此处只关心「有没有」，不区分权重，命中即可让调用方给出提示。
    """
    role_ids = _wife_role_ids_by_name(role_name)
    if not role_ids:
        return ()

    custom_root = _resolve_role_pile_root()
    default_root = _resolve_default_role_pile_root()
    images: list[str] = []
    for role_id in role_ids:
        if custom_root is not None:
            role_dir = custom_root / role_id
            if role_dir.is_dir():
                images.extend(_role_images(role_dir))
        if default_root is not None:
            for ext in IMAGE_EXTENSIONS:
                path = default_root / f'role_pile_{role_id}{ext}'
                if path.is_file():
                    images.append(str(path))
                    break
    return tuple(images)


def _load_local_candidates(mode: str = 'wife') -> tuple[tuple[RoleCandidate, ...] | None, str | None]:
    """加载本地图片候选，带 TTL 缓存。

    该路径执行 `rglob` 全量目录扫描，代价高昂。图库不可用时每次发送失败都会经
    `_find_local_role_image` 回退至此，若不加缓存，图库一挂即会耗尽插件线程池做目录扫描。
    TTL 到期才会重新扫描，上传图片时由 `_invalidate_candidate_cache` 主动失效，
    因此用户新增图片的可见延迟受 TTL 约束而非立即生效。
    """
    role_mode = _role_mode(mode)
    cache_key = f'local:{role_mode}'
    now = time.time()
    cached = CANDIDATE_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    result = _scan_local_candidates(role_mode)
    # 只缓存成功结果：失败往往是「目录暂时不可用」，不该被缓存住
    if result[0]:
        CANDIDATE_CACHE[cache_key] = (now, result)
    return result


def _scan_local_candidates(
    role_mode: str,
) -> tuple[tuple[RoleCandidate, ...] | None, str | None]:
    # 执行一次本地目录全量扫描，返回候选列表或面向用户的失败原因。
    # 失败一律返回可读文案而非抛出异常，因为调用方需要把原因直接回给用户；
    # 且 (None, 原因) 表示扫描失败、((), None) 表示确实无角色，故失败时
    # 不得返回空元组，否则上层只能给出笼统的「没有可用角色」。
    title = _role_map_title(role_mode)
    logger.debug(f'{LOG_PREFIX} 开始从本地加载{title}角色候选列表...')
    role_map_path = _resolve_role_map_path(role_mode)
    if role_map_path is None:
        return None, f'没有找到鸣潮{title}角色 ID 对照表。'

    pile_root = _resolve_role_pile_root()
    default_pile_root = _resolve_default_role_pile_root()
    # 只有登记过的目标才有独立图堆：未登记的模式若沿用默认值，会读到鸣潮的
    # 自定义图堆，进而用偶然相同的角色 ID 取到别人的图
    upload_pile_root = _custom_upload_role_pile_root(role_mode) if _is_custom_role_target(role_mode) else None
    if pile_root is None and default_pile_root is None and (upload_pile_root is None or not upload_pile_root.is_dir()):
        return None, '没有找到 custom_role_pile 或默认 role_pile 图片目录。'

    if pile_root is None:
        pile_root = Path('dummy_non_existent_path')

    try:
        role_map = _load_role_map(role_map_path, role_mode)
        # 自定义上传的角色并入候选池：用户为异环等目标建的角色同样要能抽到。
        # 战双无自定义图堆，_load_custom_upload_role_map 对其返回空表。
        role_map.update(_load_custom_upload_role_map(role_mode))
        candidates = _collect_role_candidates(role_map, pile_root, default_pile_root, upload_pile_root)
    except (OSError, ValueError) as exc:
        logger.exception(f'{LOG_PREFIX} 读取本地图片目录失败: {exc}')
        return None, '读取本地图片目录失败。'

    if not candidates:
        logger.warning(f'{LOG_PREFIX} 扫描图片目录完成，但未找到可用角色图片')
        return None, '图片目录里没有找到可用角色图片。'
    return candidates, None


def _load_nte_local_candidates(
    allow_remote_fallback: bool = True,
) -> tuple[tuple[RoleCandidate, ...] | None, str | None]:
    role_map_path = _resolve_role_map_path('nte')
    if role_map_path is None:
        return None, '没有找到异环角色 ID 对照表。'

    try:
        role_map = _load_role_map(role_map_path, 'nte')
    except OSError as exc:
        logger.exception(f'{LOG_PREFIX} 读取异环角色对照表失败: {exc}')
        return None, '读取异环角色 ID 对照表失败。'
    role_map = {role_id: role_name for role_id, role_name in role_map.items() if not _is_excluded_nte_role(role_name)}
    if not role_map:
        return None, '异环角色 ID 对照表为空。'

    custom_root = _resolve_nte_custom_panel_root()
    default_root = _resolve_nte_default_panel_root()
    static_roots = _nte_static_resource_roots()
    custom_candidates = _collect_role_candidates(
        role_map,
        custom_root or Path('dummy_non_existent_nte_custom_path'),
        None,
    )
    custom_by_id = {role_id: candidate for candidate in custom_candidates for role_id in candidate.role_ids}

    candidates: list[RoleCandidate] = []
    for role_id in sorted(role_map, key=_role_id_sort_key):
        role_name = role_map[role_id]
        custom = custom_by_id.get(role_id)
        if custom is not None:
            candidates.append(custom)
            continue

        images: tuple[str, ...] = ()
        for resource_root in static_roots:
            for subdir in (Path('char') / 'fashion', Path('char') / 'lihui'):
                role_dir = resource_root / subdir / role_id
                if role_dir.is_dir():
                    images = _role_images(role_dir)
                if images:
                    break
            if images:
                break

        if not images and default_root is not None:
            for ext in IMAGE_EXTENSIONS:
                default_image = default_root / f'{role_id}{ext}'
                if default_image.is_file():
                    images = (str(default_image),)
                    break

        # 允许远端兜底时用 CDN 占位，实际可用性交给发送阶段的下载失败处理
        if not images and allow_remote_fallback:
            images = (f'{NTE_DETAIL_CDN_BASE}/{role_id}.png',)
        if not images:
            # local 模式跳过本地无图的角色，避免纯本地模式仍去请求官方资源
            continue
        candidates.append(RoleCandidate(role_name, (role_id,), images))

    if not candidates:
        # local 模式下本地一张图都没有：必须给出原因，不能返回空候选让上层只报“没有可用角色”
        return None, '本地没有找到可用的异环角色图片，请准备本地图片或改用 gallery 数据源。'
    logger.debug(f'{LOG_PREFIX} 成功加载异环老婆候选 {len(candidates)} 名')
    return tuple(candidates), None


def _load_pgr_local_candidates() -> tuple[RoleCandidate, ...]:
    # 战双图库 rglob 全量扫描是昂贵操作，接入候选缓存（TTL 见 CACHE_TTL_SECONDS），
    # 上传图片时 _invalidate_candidate_cache 会主动失效
    cache_key = f'pgr_local:{_pgr_wife_root()}'
    now = time.time()
    cached = CANDIDATE_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]
    rows = scan_named_role_directories(_pgr_wife_root(), IMAGE_EXTENSIONS)
    candidates = tuple(RoleCandidate(name=name, role_ids=(name,), images=images) for name, images in rows)
    CANDIDATE_CACHE[cache_key] = (now, candidates)
    return candidates


def _normalize_role_name(name: str) -> str:
    # 不同来源对间隔号的写法不一致，统一为「·」后再比较，避免同一角色被判为不同名字。
    # 随后把玩家设置的别名解析为正式角色名：所有按名匹配的入口都经这里归一，
    # 别名因此对指定老婆、分配老婆、自定义角色等指令一并生效。
    normalized = name.replace('・', '·').replace('•', '·').strip()
    return resolve_role_alias(normalized)


_MALE_ROLE_NAMES_NORM = {_normalize_role_name(n) for n in EXCLUDED_ROLE_NAMES}


def _is_male_role(name: str) -> bool:
    # 老公对照表可被用户覆盖，优先采用；缺失时退回内置名单，避免用户未配置时误选男性角色
    husband_names = {_normalize_role_name(role_name) for role_name in _load_mode_role_map('husband').values()}
    return _normalize_role_name(name) in (husband_names or _MALE_ROLE_NAMES_NORM)


def _is_excluded_role(name: str) -> bool:
    return any(keyword in name for keyword in EXCLUDED_ROLE_KEYWORDS)


def _is_excluded_nte_role(name: str) -> bool:
    normalized = _normalize_role_name(name)
    if normalized in NTE_EXCLUDED_ROLE_NAMES:
        return True
    return any(keyword in normalized for keyword in NTE_EXCLUDED_ROLE_KEYWORDS)


def _husband_enabled() -> bool:
    return _cfg_bool('DailyWifeHusbandEnabled', False)


def _loli_enabled() -> bool:
    return _cfg_bool('DailyLoliEnabled', True)


def _shota_enabled() -> bool:
    return _cfg_bool('DailyShotaEnabled', True)


def _husband_available() -> bool:
    return _husband_enabled()


def _filter_by_mode(
    candidates: tuple['RoleCandidate', ...],
    mode: str,
) -> tuple['RoleCandidate', ...]:
    role_mode = _role_mode(mode)
    # 战双的候选由专属加载器直接从战双图库取，本身已经限定在该作品内；它没有
    # ID 对照表，再按对照表过滤只会得到空集——「分配战双老婆」因此长期提示
    # 「未找到角色」，故直接放行。
    if role_mode == 'pgr':
        return candidates
    # 兼容整体开关：同时按 ID 与规范化角色名匹配，以便本地图片目录名与对照表键不一致时仍能筛选
    role_map = _load_mode_role_map(mode)
    role_map.update(_load_custom_upload_role_map(role_mode))
    allowed_ids = set(role_map)
    allowed_names = {_normalize_role_name(name) for name in role_map.values()}
    return tuple(
        role
        for role in candidates
        if any(role_id in allowed_ids for role_id in role.role_ids) or _normalize_role_name(role.name) in allowed_names
    )


# 「上传老婆/老公图片 角色名」自动定位游戏池的固定顺序。调用方会把本群默认游戏
# 排到最前，其余按下表补齐，保证同名角色出现在多个池时结果稳定而非依赖字典顺序。
_WIFE_UPLOAD_MODE_ORDER: tuple[str, ...] = ('wife', 'nte', 'pgr', 'endfield', 'silver')
_HUSBAND_UPLOAD_MODE_ORDER: tuple[str, ...] = (
    'husband',
    'nte_husband',
    'pgr_husband',
    'endfield_husband',
    'silver_husband',
)
# 只有这些模式拥有内置/官方角色对照表；终末地、白银之城与各老公池的角色名来自
# 自定义对照表，战双则按图库目录名识别。
_OFFICIAL_UPLOAD_MODE_KEYS = frozenset(('wife', 'husband', 'nte'))


def _upload_mode_order(family: str) -> tuple[str, ...]:
    return _HUSBAND_UPLOAD_MODE_ORDER if family == 'husband' else _WIFE_UPLOAD_MODE_ORDER


def _pgr_upload_role_match(needle: str) -> str:
    """在战双图库一级目录中按归一化名称找角色目录，返回真实目录名（找不到为空串）。"""
    root = _pgr_wife_root()
    if not root.is_dir():
        return ''
    for path in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
        if not path.is_dir() or path.name.startswith('.'):
            continue
        if _normalize_role_name(path.name).casefold() == needle:
            return path.name
    return ''


def _has_custom_upload_role(mode: str, needle: str) -> bool:
    if mode == 'pgr':
        return bool(_pgr_upload_role_match(needle))
    return any(_normalize_role_name(name).casefold() == needle for name in _load_custom_upload_role_map(mode).values())


def _has_official_upload_role(mode: str, needle: str) -> bool:
    if mode not in _OFFICIAL_UPLOAD_MODE_KEYS:
        return False
    return any(_normalize_role_name(name).casefold() == needle for name in _load_mode_role_map(mode).values())


def resolve_upload_role_mode(role_name: str, family: str = 'wife', default_mode: str = '') -> str:
    """只为角色名上传确定目标游戏池，调用方无需在命令里写游戏名。

    ``family`` 为 ``'wife'`` 或 ``'husband'``。先查自定义对照表与战双图库目录
    （用户已显式建在某个游戏的角色），再查官方对照表；同一层内本群默认游戏优先，
    其余按固定顺序补齐。任何来源都查不到时落到默认游戏池，由后续上传流程按原规则
    自动建角色（战双仍需先手动建目录）。
    """
    order = list(_upload_mode_order(family))
    if default_mode in order:
        order.remove(default_mode)
        order.insert(0, default_mode)
    needle = _normalize_role_name(role_name).casefold()
    if not needle:
        return order[0]
    for mode in order:
        if _has_custom_upload_role(mode, needle):
            return mode
    for mode in order:
        if _has_official_upload_role(mode, needle):
            return mode
    return order[0]
