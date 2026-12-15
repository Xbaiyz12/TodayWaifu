"""拉黑群名单的读写。

拉黑只作用于今日老婆插件：名单内的群收不到本插件的任何响应（不抽卡、不扣积分、
不回复），其它插件照常工作。两处入口共享同一份存储：控制台通过
`DailyWifeBlockedGroups` 配置项维护，群聊通过「拉黑群」等指令增删，两者读写的是
同一个键。

为什么名单要过滤「像群号」的条目：控制台手填可能混进备注、空行或中文，若原样
当成群号去比对，既会污染清单，也会让人误以为某个名字被拉黑了。无效条目在读取时
直接忽略，保存时一并剔除。

群标识不只有纯数字群号：QQ 官方机器人没有群号，事件里的 group_id 是 32 位
十六进制 group_openid。两种形态都要接受，否则官机群里发「拉黑群」会被误判成
非法群号而报「保存失败」。
"""

from __future__ import annotations

import re

from ..daily_wife_config import DailyWifeConfig

CONFIG_KEY = 'DailyWifeBlockedGroups'

# 控制台手填时可能用中文逗号、英文逗号、分号或空白分隔，统一按分隔符切开
_SEPARATOR = re.compile(r'[,，;；\s]+')
# QQ 群号是纯数字；放宽到 5~15 位，兼容不同平台的数字群标识
# QQ 官方机器人的 group_openid 是 32 位十六进制，按原样保存（core 按精确字符串匹配）
_NUMERIC_GROUP_RE = re.compile(r'\d{5,15}')
_OPENID_GROUP_RE = re.compile(r'[0-9A-Fa-f]{32}')


def _split_items(raw: object) -> list[str]:
    """把配置值归一成条目列表：列表与手填字符串都要认，空白项剔除。"""
    if isinstance(raw, str):
        candidates: list[object] = _SEPARATOR.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        candidates = list(raw)
    else:
        return []
    return [str(item).strip() for item in candidates if str(item).strip()]


def normalize_group_id(value: object) -> str:
    """把群号归一成纯数字字符串；不是合法群号时返回空串。

    bool 会通过 str() 变成 'True' 自然不匹配数字，无需单独判断；float 的
    '12345.0' 同样不匹配，避免控制台把群号存成数字后再被误判。
    """
    if value is None or isinstance(value, bool):
        return ''
    text = str(value).strip()
    if _NUMERIC_GROUP_RE.fullmatch(text) or _OPENID_GROUP_RE.fullmatch(text):
        return text
    return ''


def load_blocked_groups() -> list[str]:
    """读取拉黑群名单，保持插入顺序并去重（控制台展示顺序与配置一致）。"""
    raw = DailyWifeConfig.get_config(CONFIG_KEY).data
    seen: set[str] = set()
    ordered: list[str] = []
    for item in _split_items(raw):
        group_id = normalize_group_id(item)
        if group_id and group_id not in seen:
            seen.add(group_id)
            ordered.append(group_id)
    return ordered


def blocked_group_ids() -> set[str]:
    """拉黑群集合形式，供静默拦截与指令判定使用。"""
    return set(load_blocked_groups())


def is_group_blocked(group_id: str | int | None) -> bool:
    """当前群是否在拉黑名单里。"""
    key = normalize_group_id(group_id)
    if not key:
        return False
    return key in blocked_group_ids()


def save_blocked_groups(items: list[str]) -> bool:
    """写入拉黑群名单并立即落盘；返回是否真的写入成功。

    `set_config` 在类型不匹配时会返回 False 且什么都不写：忽略返回值会让指令回
    「已拉黑」而磁盘上没有任何变化，调用方必须检查。
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        group_id = normalize_group_id(item)
        if group_id and group_id not in seen:
            seen.add(group_id)
            ordered.append(group_id)
    return DailyWifeConfig.set_config(CONFIG_KEY, ordered)


def add_blocked_group(group_id: str | int | None) -> list[str]:
    """追加一个群号，返回真正新增的部分（已存在或非法时为空）。

    落盘失败时返回空列表：让调用方按「没有新增」处理，避免报喜不报忧。
    """
    key = normalize_group_id(group_id)
    if not key:
        return []
    current = load_blocked_groups()
    if key in current:
        return []
    if not save_blocked_groups([*current, key]):
        return []
    return [key]


def remove_blocked_group(group_id: str | int | None) -> list[str]:
    """移出一个群号，返回真正被移除的部分；落盘失败时同样返回空列表。"""
    key = normalize_group_id(group_id)
    if not key:
        return []
    current = load_blocked_groups()
    if key not in current:
        return []
    kept = [item for item in current if item != key]
    if not save_blocked_groups(kept):
        return []
    return [key]
