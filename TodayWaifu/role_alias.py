"""角色别名存储与解析：把玩家常用称呼映射回正式角色名。

别名表存放在 ``data/TodayWaifu/role_aliases.json``，结构为「别名 -> 正式角色名」。
存在这里而不是配置项里，是因为别名会持续增删、由群内指令直接维护；塞进 config.json
后控制台只会出现一个越用越长的 JSON 字符串，也不方便手工核对。

匹配语义是单向的：输入别名时解析为正式名，正式名本身保持不变。所有按角色名匹配的
入口（指定老婆、分配老婆、自定义角色等）都经 ``roles._normalize_role_name`` 归一，
该函数在归一后调用 :func:`resolve_role_alias`，因此新增指令无需各自再接一次。
"""

from __future__ import annotations

import os
import re
import json
import time
import tempfile
from typing import NamedTuple
from pathlib import Path

ROLE_ALIAS_FILE_NAME = 'role_aliases.json'

# 连续空白折叠为单空格，与自定义角色名的清理口径保持一致
_SPACE_RE = re.compile(r'\s+')
# 解析缓存最多每秒核对一次文件 stat：抽卡匹配会按候选逐个调用归一函数，
# 不能每次都读写磁盘；写入方走 save_role_aliases 会立即刷新缓存。
_CACHE_CHECK_INTERVAL_SECONDS = 1.0
_MAX_RESOLVE_DEPTH = 5

_ALIAS_CACHE: dict[str, object] = {}
_DEFAULT_STORE_PATH: Path | None = None


class AliasUpdateResult(NamedTuple):
    """添加别名的分类结果，便于指令逐类给出可执行的反馈。"""

    added: list[str]
    existing: list[str]
    conflicts: list[tuple[str, str]]
    invalid: list[str]
    saved: bool


def _store_path() -> Path:
    # 延迟导入 paths：paths 依赖 constants 等模块，而 roles 会在模块导入期引入本模块，
    # 顶层导入会把依赖方向绕成环。解析一次后缓存：该路径在进程生命周期内不变，
    # 而 _normalize_role_name 会对每个候选角色调用一次，不能反复拼路径。
    global _DEFAULT_STORE_PATH
    if _DEFAULT_STORE_PATH is None:
        from .paths import _custom_upload_data_root

        _DEFAULT_STORE_PATH = _custom_upload_data_root() / ROLE_ALIAS_FILE_NAME
    return _DEFAULT_STORE_PATH


def normalize_alias_name(name: object) -> str:
    """只做结构归一（去引号、间隔号统一、折叠空白），不解析别名。

    写入与查询都需要先做这一步；若这里就解析别名，「把某角色自身已有别名再加一次」
    会被折叠成正式名而误判为「别名与角色名相同」。
    """
    text = str(name or '').strip().strip('"“”‘’')
    if not text:
        return ''
    text = text.replace('・', '·').replace('•', '·')
    return _SPACE_RE.sub(' ', text).strip()


def _build_index(mapping: dict[str, str]) -> dict[str, str]:
    return {alias.casefold(): canonical for alias, canonical in mapping.items()}


def _clean_mapping(raw: object) -> dict[str, str]:
    """把磁盘/外部传入的数据清洗成 别名 -> 正式名 的合法映射。"""
    if not isinstance(raw, dict):
        return {}
    mapping: dict[str, str] = {}
    for alias_raw, canonical_raw in raw.items():
        alias = normalize_alias_name(alias_raw)
        canonical = normalize_alias_name(canonical_raw)
        if not alias or not canonical or alias.casefold() == canonical.casefold():
            continue
        # 后出现的同别名条目覆盖先出现的，避免大小写不同导致同一别名指向两个角色
        for existing in [key for key in mapping if key.casefold() == alias.casefold()]:
            mapping.pop(existing, None)
        mapping[alias] = canonical
    return mapping


def _read_file(path: Path) -> dict[str, str]:
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return _clean_mapping(payload)


def _signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _snapshot(path: Path | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """返回 (映射, casefold 索引)；默认路径走带节流的缓存。"""
    if path is not None:
        mapping = _read_file(path)
        return mapping, _build_index(mapping)

    target = _store_path()
    now = time.monotonic()
    cached = _ALIAS_CACHE
    if (
        cached.get('path') == target
        and now - float(cached.get('checked_at', 0.0) or 0.0) < _CACHE_CHECK_INTERVAL_SECONDS
    ):
        return cached['mapping'], cached['index']  # type: ignore[return-value]

    current_signature = _signature(target)
    if cached.get('path') == target and cached.get('signature') == current_signature:
        cached['checked_at'] = now
        return cached['mapping'], cached['index']  # type: ignore[return-value]

    mapping = _read_file(target)
    index = _build_index(mapping)
    _ALIAS_CACHE.update(
        path=target,
        signature=current_signature,
        mapping=mapping,
        index=index,
        checked_at=now,
    )
    return mapping, index


def load_role_aliases(path: Path | None = None) -> dict[str, str]:
    """读取别名表（别名 -> 正式名），文件缺失或损坏时返回空表。

    手改文件写坏时不能让全部按名匹配的指令失效，故解析失败一律按「没有别名」处理。
    """
    mapping, _ = _snapshot(path)
    return dict(mapping)


def _save_to(path: Path, mapping: dict[str, str]) -> bool:
    payload = json.dumps(mapping, ensure_ascii=False, sort_keys=True, indent=2) + '\n'
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 同目录唯一临时文件：多个管理员并发保存时固定名会互相覆盖
        descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
            file.write(payload)
        os.replace(temporary, path)
    except OSError:
        return False
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return True


def save_role_aliases(mapping: dict[str, str], path: Path | None = None) -> bool:
    """原子写入别名表；写入后立即刷新默认路径的缓存。"""
    cleaned = _clean_mapping(mapping)
    target = path or _store_path()
    if not _save_to(target, cleaned):
        return False
    signature = _signature(target)
    if path is None:
        _ALIAS_CACHE.update(
            path=target,
            signature=signature,
            mapping=cleaned,
            index=_build_index(cleaned),
            checked_at=time.monotonic(),
        )
    return True


def _resolve_in(mapping: dict[str, str], index: dict[str, str], name: str) -> str:
    cleaned = normalize_alias_name(name)
    if not cleaned:
        return ''
    for _ in range(_MAX_RESOLVE_DEPTH):
        canonical = index.get(cleaned.casefold())
        if not canonical or canonical.casefold() == cleaned.casefold():
            break
        cleaned = canonical
    return cleaned


def resolve_role_alias(name: str, path: Path | None = None) -> str:
    """把别名解析成正式角色名；不是别名时返回结构归一后的原样名称。"""
    cleaned = normalize_alias_name(name)
    if not cleaned:
        return ''
    mapping, index = _snapshot(path)
    return _resolve_in(mapping, index, cleaned)


def _owner_of(mapping: dict[str, str], alias: str) -> str | None:
    key = alias.casefold()
    for existing_alias, canonical in mapping.items():
        if existing_alias.casefold() == key:
            return canonical
    return None


def _canonical_for_save(canonical: str, mapping: dict[str, str]) -> str:
    """写入前把「正式名」本身也可能填成已有别名的输入折叠回真正的正式名。"""
    cleaned = normalize_alias_name(canonical)
    for _ in range(_MAX_RESOLVE_DEPTH):
        owner = _owner_of(mapping, cleaned)
        if not owner or owner.casefold() == cleaned.casefold():
            break
        cleaned = owner
    return cleaned


def add_role_aliases(
    canonical: str,
    aliases: list[str],
    path: Path | None = None,
) -> AliasUpdateResult:
    """为角色追加别名，返回新增/已存在/冲突/无效四类结果与是否成功落盘。

    冲突别名（已被其它角色占用）会被跳过而不覆盖，避免一次手滑把别的角色改名；
    没有新增时不写盘，``saved`` 为 True。
    """
    mapping = load_role_aliases(path)
    canonical_clean = _canonical_for_save(canonical, mapping)
    if not canonical_clean:
        return AliasUpdateResult([], [], [], [], True)

    added: list[str] = []
    existing: list[str] = []
    conflicts: list[tuple[str, str]] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for raw in aliases:
        alias = normalize_alias_name(raw)
        if not alias:
            continue
        folded = alias.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        if folded == canonical_clean.casefold():
            invalid.append(alias)
            continue
        owner = _owner_of(mapping, alias)
        if owner is None:
            mapping[alias] = canonical_clean
            added.append(alias)
        elif owner.casefold() == canonical_clean.casefold():
            existing.append(alias)
        else:
            conflicts.append((alias, owner))

    if not added:
        return AliasUpdateResult([], existing, conflicts, invalid, True)
    if not save_role_aliases(mapping, path):
        return AliasUpdateResult([], existing, conflicts, invalid, False)
    return AliasUpdateResult(added, existing, conflicts, invalid, True)


def remove_role_aliases(
    canonical: str | None,
    aliases: list[str] | None = None,
    path: Path | None = None,
) -> tuple[list[str], bool]:
    """删除别名，返回 (实际删除的别名, 是否成功)。

    - ``canonical`` 为空：在整张表里按别名删除（不关心归属）；
    - ``canonical`` 非空且 ``aliases`` 为空：删除该角色的全部别名；
    - 两者都提供：只删除确实属于该角色的那些别名。
    没有任何可删项时不写盘且返回 ``([], True)``。
    """
    if canonical is None and aliases is None:
        return [], True
    mapping = load_role_aliases(path)
    canonical_clean = normalize_alias_name(canonical) if canonical is not None else ''
    canonical_folded = canonical_clean.casefold() if canonical_clean else None
    alias_folded = (
        {normalize_alias_name(item).casefold() for item in aliases if normalize_alias_name(item)}
        if aliases is not None
        else None
    )

    remaining: dict[str, str] = {}
    removed: list[str] = []
    for alias, owner in mapping.items():
        belongs = canonical_folded is None or owner.casefold() == canonical_folded
        matches = alias_folded is None or alias.casefold() in alias_folded
        if belongs and matches:
            removed.append(alias)
        else:
            remaining[alias] = owner
    if not removed:
        return [], True
    if not save_role_aliases(remaining, path):
        return [], False
    return removed, True


def role_aliases_by_role(path: Path | None = None) -> dict[str, list[str]]:
    """按正式角色名分组，返回 正式名 -> 别名列表（按别名排序）。"""
    mapping = load_role_aliases(path)
    grouped: dict[str, list[str]] = {}
    for alias, canonical in mapping.items():
        grouped.setdefault(canonical, []).append(alias)
    return {
        canonical: sorted(items, key=str.casefold)
        for canonical, items in sorted(grouped.items(), key=lambda item: item[0].casefold())
    }


__all__ = [
    'ROLE_ALIAS_FILE_NAME',
    'AliasUpdateResult',
    'normalize_alias_name',
    'add_role_aliases',
    'load_role_aliases',
    'remove_role_aliases',
    'resolve_role_alias',
    'role_aliases_by_role',
    'save_role_aliases',
]
