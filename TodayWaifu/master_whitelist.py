"""主人权限白名单的读写。

白名单只作用于今日老婆插件：名单内的用户在本插件内享有与 GsCore 主人相同的权限
（指定角色免费、抢老婆不受每日次数限制、可用 Debug 预览），但不会改动
`core_config` 的 `masters`，避免扩散到其它插件的鉴权。

两处入口共享同一份存储：控制台通过 `DailyWifeMasterWhitelist` 配置项维护，
群聊通过「添加主人白名单」等指令增删，两者读写的是同一个键。
"""

from __future__ import annotations

import re

from ..daily_wife_config import DailyWifeConfig

CONFIG_KEY = 'DailyWifeMasterWhitelist'

# 控制台手填时可能用中文逗号、英文逗号、分号或空白分隔，统一按分隔符切开
_SEPARATOR = re.compile(r'[,，;；\s]+')


def _split_items(raw: object) -> list[str]:
    """把配置值归一成条目列表。

    `GsListStrConfig` 通常存成列表，但控制台直接手填时会退化成字符串，
    两种形态都要认；空白项一律剔除。
    """
    if isinstance(raw, str):
        candidates: list[object] = _SEPARATOR.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        candidates = list(raw)
    else:
        return []
    return [str(item).strip() for item in candidates if str(item).strip()]


def load_whitelist() -> list[str]:
    """读取白名单，保持插入顺序并去重（控制台展示顺序与配置一致）。"""
    raw = DailyWifeConfig.get_config(CONFIG_KEY).data
    seen: set[str] = set()
    ordered: list[str] = []
    for item in _split_items(raw):
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def whitelist_ids() -> set[str]:
    """白名单集合形式，供权限判定使用。"""
    return set(load_whitelist())


def save_whitelist(items: list[str]) -> bool:
    """写入白名单并立即落盘；返回是否真的写入成功。

    `set_config` 在类型不匹配时会返回 False 且什么都不写：若忽略这个返回值，
    指令会回「已加入」而磁盘上没有任何变化，用户以为生效了。调用方必须检查。
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)
    return DailyWifeConfig.set_config(CONFIG_KEY, ordered)


def add_to_whitelist(user_ids: list[str]) -> list[str]:
    """追加条目，返回真正新增的部分（已存在的不重复计入）。

    落盘失败时返回空列表：让调用方按「没有新增」处理，避免报喜不报忧。
    """
    current = load_whitelist()
    existing = set(current)
    added: list[str] = []
    for user_id in user_ids:
        text = str(user_id).strip()
        if text and text not in existing:
            existing.add(text)
            current.append(text)
            added.append(text)
    if added and not save_whitelist(current):
        return []
    return added


def remove_from_whitelist(user_ids: list[str]) -> list[str]:
    """移除条目，返回真正被移除的部分；落盘失败时同样返回空列表。"""
    removed_targets = {str(user_id).strip() for user_id in user_ids if str(user_id).strip()}
    current = load_whitelist()
    kept = [item for item in current if item not in removed_targets]
    removed = [item for item in current if item in removed_targets]
    if removed and not save_whitelist(kept):
        return []
    return removed
