"""「拉黑群」指令：群主/群管理员把本群加入今日老婆插件的免打扰名单。

被拉黑的群在本插件内完全静默：core 按 SV 的黑名单在匹配阶段就丢弃事件，既不抽卡、
不扣分，也不回复「为什么没反应」。名单存于控制台可见的 `DailyWifeBlockedGroups`
（读写走 `group_blocklist`），主人也能在控制台直接维护。

权限只认本群：群主/管理员的权限来自当前群，只能拉黑当前这个群，不能填别人的群号
把别的群拉黑。被拉黑后唯一还能回话的就是本 SV，群主/管理员可用「解除拉黑群」恢复；
否则一旦拉黑就只能改配置文件才能解开。
"""

from __future__ import annotations

from gsuid_core.sv import SL

from .shared import (
    Bot,
    Event,
    _safe_send,
    group_block_sv,
    _is_group_manager,
    _is_official_qq_event,
)
from .group_blocklist import (
    is_group_blocked,
    add_blocked_group,
    blocked_group_ids,
    remove_blocked_group,
)

ADD_COMMANDS = ('拉黑群', '拉黑本群')
REMOVE_COMMANDS = ('解除拉黑群', '取消拉黑群', '解封本群')
# 「拉黑群 本群」这类写法也放行；除了当前群号本身，其它群号一律拒绝。
_OWN_GROUP_WORDS = ('本群', '当前群', '本群号')
_PLUGIN_NAME = 'TodayWaifu'
_SAVE_FAILED = (
    '保存失败：群标识格式无法识别，或未找到配置项/配置文件不可写，'
    '请检查 data/TodayWaifu/config.json 的权限。'
)
# QQ 官方机器人的事件没有群主/管理员字段（平台也不提供查询接口），所有人都是 pm=6；
# 不说明原因的话，真正的群管理只会一直收到「只有群主或群管理员」却无从解决。
_OFFICIAL_ROLE_HINT = (
    '\nQQ 官方机器人不提供群身份，无法自动识别群主/管理员；'
    '请让机器人主人发送「添加主人白名单 @你」把你加入本插件白名单后再试。'
)


def _permission_denied(ev: Event, action: str) -> str:
    """权限不足提示；官机额外说明为何识别不了、以及主人在哪里授权。"""
    message = f'只有群主或群管理员可以{action}。'
    if _is_official_qq_event(ev):
        message += _OFFICIAL_ROLE_HINT
    return message

# 记录「本插件给这个 SV 追加了哪些群号」的对象属性名。
# 记在 SV 实例上而不是模块全局：插件模块被重载时 SV 是单例、对象还在，跟着模块
# 消失的全局记录会让上一轮追加的群号变成无主条目，解除拉黑时清不掉。
_APPLIED_ATTR = '_todaywaifu_blocked_groups'


def _plugin_svs() -> list[object]:
    """本插件当前注册的全部 SV；插件尚未就绪时返回空列表。"""
    plugins = SL.plugins.get(_PLUGIN_NAME)
    if plugins is None:
        return []
    return list(SL.detail_lst.get(plugins, []))


def apply_blocked_groups() -> None:
    """把拉黑名单同步到本插件各 SV 的 black_list（core 依此静默丢弃事件）。

    - 管理 SV（`group_block_sv`）永远不拉黑：被拉黑的群里只有「解除拉黑群」还能回话。
    - 用整体赋值而非就地 extend：core 的 plugin_config 与 sv.black_list 共用同一个
      list 对象，就地改会把插件内部名单写进持久化配置。
    - 只移除上一次由本插件追加的群号：主人手工配置在 SV 黑名单里的群，解除拉黑也
      不该替主人删掉。
    """
    blocked = blocked_group_ids()
    manage_name = str(getattr(group_block_sv, 'name', ''))
    for sv in _plugin_svs():
        name = str(getattr(sv, 'name', ''))
        if not name or name == manage_name:
            continue
        applied = set(getattr(sv, _APPLIED_ATTR, ()) or ())
        current = [item for item in (getattr(sv, 'black_list', None) or []) if item not in applied]
        additions = [group_id for group_id in sorted(blocked) if group_id not in current]
        if not additions and not applied:
            continue
        sv.black_list = current + additions
        setattr(sv, _APPLIED_ATTR, set(additions))


def _command_argument(ev: Event) -> str:
    """取命令后面的参数（去掉引号与空白）。"""
    return str(getattr(ev, 'text', '') or '').strip().strip('"“”‘’').strip()


def _group_target(ev: Event) -> tuple[str, str | None]:
    """校验「只能在群里、只能操作本群」，返回 (群号, 拒绝原因)。

    先判群聊再判参数：私聊里说「只能拉黑本群」会让人困惑，直接说明私聊不可用。
    参数为空、「本群」等词或与当前群号相同都算本群；填了别的群号一律拒绝——
    群主/管理员的权限只覆盖当前群。
    """
    group_id = str(getattr(ev, 'group_id', '') or '').strip()
    if str(getattr(ev, 'user_type', '')) != 'group' or not group_id:
        return '', '这条命令只能在群里使用：它拉黑的就是当前这个群。'
    argument = _command_argument(ev)
    if argument and argument not in _OWN_GROUP_WORDS and argument != group_id:
        return '', '群主/管理员只能拉黑当前这个群，不能拉黑别的群。\n直接发送命令、不带群号即可。'
    return group_id, None


@group_block_sv.on_fullmatch(
    ADD_COMMANDS,
    block=True,
    to_ai="""把当前群加入今日老婆插件的免打扰名单（群主/群管理员可用）。
    当用户说“拉黑群”“拉黑本群”时调用；只能在群里使用。
    Args:
        text: 无需参数，留空；也可写“本群”。
    """,
    covers=['群主/群管理员把当前群拉黑：本插件在本群不再响应任何命令，也不扣积分'],
    aliases=['今日老婆·拉黑群', '今日老婆·拉黑本群'],
)
@group_block_sv.on_prefix(
    ADD_COMMANDS,
    block=True,
    to_ai="""把当前群加入今日老婆插件的免打扰名单（群主/群管理员可用）。
    当用户说“拉黑群”“拉黑本群”时调用；只能在群里使用。
    Args:
        text: 无需参数，留空；也可写“本群”。
    """,
    covers=['群主/群管理员把当前群拉黑：本插件在本群不再响应任何命令，也不扣积分'],
    aliases=['今日老婆·拉黑群', '今日老婆·拉黑本群'],
)
async def block_current_group(bot: Bot, ev: Event) -> None:
    group_id, refusal = _group_target(ev)
    if refusal is not None:
        return await _safe_send(bot, refusal)
    if not _is_group_manager(ev):
        return await _safe_send(bot, _permission_denied(ev, '拉黑本群'))

    added = add_blocked_group(group_id)
    if not added:
        if is_group_blocked(group_id):
            return await _safe_send(bot, '本群已经在拉黑名单里了，无需重复拉黑。')
        return await _safe_send(bot, _SAVE_FAILED)

    apply_blocked_groups()
    await _safe_send(
        bot,
        '已将本群加入今日老婆插件黑名单：之后本插件在本群不再响应任何命令，也不会扣积分。\n'
        '群主/群管理员发送「解除拉黑群」可恢复。',
    )


@group_block_sv.on_fullmatch(
    REMOVE_COMMANDS,
    block=True,
    to_ai="""把当前群移出今日老婆插件的免打扰名单（群主/群管理员可用）。
    当用户说“解除拉黑群”“取消拉黑群”“解封本群”时调用；只能在群里使用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['群主/群管理员解除本群拉黑，恢复正常响应'],
    aliases=['今日老婆·解除拉黑群', '今日老婆·取消拉黑群'],
)
@group_block_sv.on_prefix(
    REMOVE_COMMANDS,
    block=True,
    to_ai="""把当前群移出今日老婆插件的免打扰名单（群主/群管理员可用）。
    当用户说“解除拉黑群”“取消拉黑群”“解封本群”时调用；只能在群里使用。
    Args:
        text: 无需参数，留空。
    """,
    covers=['群主/群管理员解除本群拉黑，恢复正常响应'],
    aliases=['今日老婆·解除拉黑群', '今日老婆·取消拉黑群'],
)
async def unblock_current_group(bot: Bot, ev: Event) -> None:
    group_id, refusal = _group_target(ev)
    if refusal is not None:
        return await _safe_send(bot, refusal)
    if not _is_group_manager(ev):
        return await _safe_send(bot, _permission_denied(ev, '解除本群拉黑'))

    removed = remove_blocked_group(group_id)
    if not removed:
        if is_group_blocked(group_id):
            return await _safe_send(bot, _SAVE_FAILED)
        return await _safe_send(bot, '本群不在拉黑名单里，无需解除。')

    apply_blocked_groups()
    await _safe_send(bot, '已将本群移出今日老婆插件黑名单，本插件在本群恢复正常响应。')


# 导入即同步一次：上次会话拉黑的群要在第一条消息进来前就被 core 拦住
apply_blocked_groups()
