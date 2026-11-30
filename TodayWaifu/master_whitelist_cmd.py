"""主人权限白名单的管理指令。

白名单的效果在 `master_whitelist` 里维护的同一个配置键上：控制台改那个键，
群里用这里的指令改，读写的都是 `DailyWifeMasterWhitelist`。

指令本身必须受控：白名单用户已享有主人权限，若允许他们再把自己认识的人加进来，
白名单就会自我扩散。因此增删只认 GsCore 全局主人（`_is_gs_master`），
不看白名单；查看则与其它查询指令一致，对所有人开放。
"""

from __future__ import annotations

import re

from .shared import (
    Bot,
    Event,
    _safe_send,
    _is_gs_master,
    master_whitelist_sv,
    master_whitelist_view_sv,
)
from .master_whitelist import (
    load_whitelist,
    add_to_whitelist,
    remove_from_whitelist,
)

ADD_COMMANDS = ('添加主人白名单', '增加主人白名单', '白名单添加')
REMOVE_COMMANDS = ('移除主人白名单', '删除主人白名单', '白名单移除')
LIST_COMMANDS = ('查看主人白名单', '主人白名单', '白名单列表')

# 账号形态只有两种：数字 QQ 号（5~12 位），或 QQ 官方机器人的 openid（≥16 位十六进制）。
# 不放开字母混排：否则「hello」「user_name」这类词会被当账号写进名单，虽然匹配不到人，
# 但会污染清单并让「查看主人白名单」出现垃圾条目。
_ACCOUNT_RE = re.compile(r'(?:\d{5,12}|[0-9A-Fa-f]{16,})')
_SEPARATOR = re.compile(r'[,，;；:\s]+')

_USAGE = (
    '用法：\n'
    '添加主人白名单 @对方\n'
    '添加主人白名单 123456789\n'
    '移除主人白名单 @对方 / 123456789\n'
    '查看主人白名单\n'
    '也可以贴上多个号码，用空格、逗号分隔。'
)


def _collect_user_ids(ev: Event) -> list[str]:
    """从一条消息里取出目标账号：全部 @ 目标，加上文本中形似账号的 token。

    `_get_event_target_user_id` 只返回首个 @，这里要收全部，故直接遍历 at_list/at。
    @ 与纯文本可能同时出现，两者都收集并去重。文本侧必须按账号形态过滤：
    命令后面常跟备注，若把整段分词结果都当账号，备注里的字词会被写进白名单。
    """
    found: list[str] = []
    for target in _iter_at_targets(ev):
        # @ 侧同样过一遍形态校验：文本兜底会从正文里抓数字，正文含版本号
        # （如 v1.2.34567）时可能把无关数字带进来。
        if target not in found and _ACCOUNT_RE.fullmatch(target):
            found.append(target)

    text = str(ev.text or '').strip()
    if text:
        for token in _SEPARATOR.split(text):
            cleaned = token.strip()
            if not cleaned or cleaned in found:
                continue
            if _ACCOUNT_RE.fullmatch(cleaned):
                found.append(cleaned)
    return found


def _iter_at_targets(ev: Event) -> list[str]:
    """取出消息里所有可用的 @ 目标（at_list 与 at 去重合并）。

    at_list 是集合形态、at 可能是单个值；两者来源可能重复，统一归一化后返回。
    """
    targets: list[str] = []
    at_list = ev.at_list
    if isinstance(at_list, (list, tuple, set)):
        for item in at_list:
            normalized = _normalise_target(item)
            if normalized:
                targets.append(normalized)
    normalized_at = _normalise_target(ev.at)
    if normalized_at:
        targets.append(normalized_at)
    return targets


def _normalise_target(value: object) -> str:
    """把 @ 上报值归一成账号字符串；无法判定时返回空串。"""
    if value is None or isinstance(value, bool):
        return ''
    if isinstance(value, dict):
        for field in ('user_id', 'qq', 'openid', 'open_id', 'id'):
            nested = value.get(field)
            if nested is not None:
                return _normalise_target(nested)
        return ''
    return str(value).strip()


# 裸命令兜底：core 的 prefix 匹配要求消息严格长于命令词，只发「添加主人白名单」
# 不跟目标时不会命中任何触发器，用户看到的是机器人没反应。写成装饰器形式，
# 以便被兼容性清单采集到。
@master_whitelist_sv.on_fullmatch(ADD_COMMANDS, block=True)
@master_whitelist_sv.on_prefix(ADD_COMMANDS, block=True)
async def add_master_whitelist(bot: Bot, ev: Event) -> None:
    if not _is_gs_master(ev):
        return await _safe_send(bot, '只有主人可以修改主人权限白名单。')
    user_ids = _collect_user_ids(ev)
    if not user_ids:
        return await _safe_send(bot, _USAGE)

    added = add_to_whitelist(user_ids)
    if not added:
        current = set(load_whitelist())
        if all(item in current for item in user_ids):
            return await _safe_send(bot, f'这些账号已经在白名单里了：{", ".join(user_ids)}')
        return await _safe_send(bot, '白名单保存失败：配置写入被拒绝，请检查 data/TodayWaifu/config.json 是否可写。')
    await _safe_send(
        bot,
        f'已加入主人权限白名单：{", ".join(added)}\n'
        '白名单用户在本插件内与主人同权限：指定角色免费、抢老婆不受每日次数限制、可用 Debug 预览。',
    )


# 裸命令兜底：core 的 prefix 匹配要求消息严格长于命令词，只发「添加主人白名单」
# 不跟目标时不会命中任何触发器，用户看到的是机器人没反应。
master_whitelist_sv.on_fullmatch(ADD_COMMANDS, block=True)(add_master_whitelist)


@master_whitelist_sv.on_fullmatch(REMOVE_COMMANDS, block=True)
@master_whitelist_sv.on_prefix(REMOVE_COMMANDS, block=True)
async def remove_master_whitelist(bot: Bot, ev: Event) -> None:
    if not _is_gs_master(ev):
        return await _safe_send(bot, '只有主人可以修改主人权限白名单。')
    user_ids = _collect_user_ids(ev)
    if not user_ids:
        return await _safe_send(bot, _USAGE)

    removed = remove_from_whitelist(user_ids)
    if not removed:
        current = set(load_whitelist())
        if all(item not in current for item in user_ids):
            return await _safe_send(bot, f'这些账号不在白名单里：{", ".join(user_ids)}')
        return await _safe_send(bot, '白名单保存失败：配置写入被拒绝，请检查 data/TodayWaifu/config.json 是否可写。')
    await _safe_send(bot, f'已移出主人权限白名单：{", ".join(removed)}')


master_whitelist_sv.on_fullmatch(REMOVE_COMMANDS, block=True)(remove_master_whitelist)


@master_whitelist_view_sv.on_fullmatch(LIST_COMMANDS, block=True)
async def list_master_whitelist(bot: Bot, ev: Event) -> None:
    items = load_whitelist()
    if not items:
        return await _safe_send(
            bot,
            '主人权限白名单为空。\n用「添加主人白名单 @对方」或「添加主人白名单 QQ号」添加。',
        )
    # 明细只给主人：名单是 QQ/openid 清单，公开列给所有群成员等于泄露特权用户身份。
    if not _is_gs_master(ev):
        return await _safe_send(
            bot,
            f'主人权限白名单共 {len(items)} 人（明细仅主人可见）。',
        )
    await _safe_send(
        bot,
        f'主人权限白名单（{len(items)} 人）：\n' + '\n'.join(f'{index}. {item}' for index, item in enumerate(items, 1)),
    )
