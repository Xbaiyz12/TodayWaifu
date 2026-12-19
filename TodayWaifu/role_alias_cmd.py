"""「角色别名」管理指令。

别名把玩家常用称呼映射回正式角色名（例如 灰姑娘 的别名 恶势力、厄什栗）。解析接在
``roles._normalize_role_name`` 上，指定老婆、分配老婆、自定义角色等按名字匹配的指令
都会自动生效，这里只负责维护别名表本身。

添加/删除只认主人（GsCore 主人 ∪ 本插件主人权限白名单），且 SV 不挂 pm：core 对权限
不足是静默跳过，挂上后非主人只会觉得机器人没反应。查看对所有人开放，别名不是敏感数据。
"""

from __future__ import annotations

import re

from .shared import (
    Bot,
    Event,
    _is_master,
    _safe_send,
    role_alias_sv,
    _normalize_role_name,
)
from .role_alias import (
    add_role_aliases,
    load_role_aliases,
    remove_role_aliases,
    normalize_alias_name,
    role_aliases_by_role,
)

ADD_COMMANDS = ('添加角色别名', '增加角色别名', '添加老婆别名')
REMOVE_COMMANDS = ('删除角色别名', '移除角色别名', '删除老婆别名')
LIST_COMMANDS = ('查看角色别名', '角色别名列表', '角色别名')

# 别名可以空格、中英文逗号/分号、顿号、斜杠或竖线分隔：用户常写成「恶势力/厄什栗」
_SEPARATOR = re.compile(r'[,，、;；/|\\\s]+')

_SAVE_FAILED = '保存失败：数据目录不可写，请检查 data/TodayWaifu 的权限。'
_USAGE = (
    '用法：\n'
    '添加灰姑娘别名 恶势力 厄什栗\n'
    '删除灰姑娘别名 恶势力\n'
    '删除灰姑娘别名（不带别名则删除该角色全部别名）\n'
    '查看灰姑娘别名\n'
    '旧写法「添加角色别名 灰姑娘 恶势力」也仍可用。\n'
    '别名不区分大小写，空格、逗号、顿号、斜杠都能分隔多个别名。\n'
    '设置后在指定老婆、分配老婆、自定义角色等按角色名匹配的指令里输入别名即可。'
)

# 角色名夹在动词与「别名」之间：添加灰姑娘别名 恶势力、删除灰姑娘别名 恶势力、查看灰姑娘别名。
# 须锚定整句，避免聊天气泡里出现「查看…别名」就被误触发；角色名不允许空白，
# 防止把一整句话吞成角色名。旧写法由同 SV 的 prefix/fullmatch 先命中，不受影响。
_ROLE_ALIAS_REGEXES: tuple[tuple[str, str], ...] = (
    ('add', r'^添加(?P<role>[^\s]+?)别名\s*(?P<aliases>.*)$'),
    ('remove', r'^删除(?P<role>[^\s]+?)别名\s*(?P<aliases>.*)$'),
    ('list', r'^查看(?P<role>[^\s]+?)别名$'),
)


def _split_arguments(text: object) -> list[str]:
    """把命令参数切成 token；去除引号与空白项。"""
    raw = str(text or '').strip().strip('"“”‘’')
    if not raw:
        return []
    tokens: list[str] = []
    for item in _SEPARATOR.split(raw):
        cleaned = normalize_alias_name(item)
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _dynamic_arguments(ev: Event) -> tuple[str, list[str]] | None:
    """从「添加/删除/查看<角色>别名」正则命中的分组里取角色名与别名列表。

    非动态写法（旧命令）没有 regex_dict，返回 None 走原来的文本切分路径。
    """
    regex_dict = getattr(ev, 'regex_dict', None)
    if not isinstance(regex_dict, dict):
        return None
    role = normalize_alias_name(regex_dict.get('role'))
    if not role:
        return None
    return role, _split_arguments(regex_dict.get('aliases') or '')


@role_alias_sv.on_fullmatch(
    ADD_COMMANDS,
    block=True,
    to_ai="""为角色添加别名，让玩家可以用别名代替正式角色名触发指定/分配等指令。
    当用户要求给某个角色设置别名时调用，仅主人可用。
    Args:
        text: 角色名与别名列表，命令写作“添加<角色名>别名 <别名…>”，例如“添加灰姑娘别名 恶势力 厄什栗”（别名可用空格/逗号/斜杠分隔）。
    """,
    covers=['给角色设置别名（主人可用；如 灰姑娘 的别名 恶势力/厄什栗），之后按角色名匹配的指令都认别名'],
    aliases=['今日老婆·添加角色别名'],
)
@role_alias_sv.on_prefix(
    ADD_COMMANDS,
    block=True,
    to_ai="""为角色添加别名，让玩家可以用别名代替正式角色名触发指定/分配等指令。
    当用户要求给某个角色设置别名时调用，仅主人可用。
    Args:
        text: 角色名与别名列表，命令写作“添加<角色名>别名 <别名…>”，例如“添加灰姑娘别名 恶势力 厄什栗”（别名可用空格/逗号/斜杠分隔）。
    """,
    covers=['给角色设置别名（主人可用；如 灰姑娘 的别名 恶势力/厄什栗），之后按角色名匹配的指令都认别名'],
    aliases=['今日老婆·添加角色别名'],
)
async def add_role_alias(bot: Bot, ev: Event) -> None:
    if not _is_master(ev):
        return await _safe_send(bot, '只有主人可以添加角色别名。')
    dynamic = _dynamic_arguments(ev)
    tokens = [dynamic[0], *dynamic[1]] if dynamic is not None else _split_arguments(ev.text)
    if len(tokens) < 2:
        return await _safe_send(bot, _USAGE)

    canonical = _normalize_role_name(tokens[0])
    result = add_role_aliases(canonical, tokens[1:])
    if not result.saved:
        return await _safe_send(bot, _SAVE_FAILED)
    lines: list[str] = []
    if result.added:
        lines.append(f'已为【{canonical}】添加别名：{"、".join(result.added)}')
    if result.existing:
        lines.append(f'这些别名本来就属于【{canonical}】：{"、".join(result.existing)}')
    if result.conflicts:
        lines.append(
            '以下别名已被其它角色占用，未改动：'
            + '、'.join(f'{alias}（属于 {owner}）' for alias, owner in result.conflicts)
        )
    if result.invalid:
        lines.append(f'别名不能与角色名相同：{"、".join(result.invalid)}')
    if not lines:
        return await _safe_send(bot, _USAGE)
    if result.added:
        lines.append('现在在指定老婆、分配老婆等按角色名匹配的指令里输入这个别名即可。')
    await _safe_send(bot, '\n'.join(lines))


@role_alias_sv.on_fullmatch(
    REMOVE_COMMANDS,
    block=True,
    to_ai="""删除角色别名，使该别名不再指向该角色。仅主人可用。
    Args:
        text: 角色名与要删除的别名，命令写作“删除<角色名>别名 <别名…>”，例如“删除灰姑娘别名 恶势力”；只写“删除灰姑娘别名”则删除该角色全部别名。
    """,
    covers=['删除角色已设置的别名（主人可用；不写别名则清空该角色的全部别名）'],
    aliases=['今日老婆·删除角色别名'],
)
@role_alias_sv.on_prefix(
    REMOVE_COMMANDS,
    block=True,
    to_ai="""删除角色别名，使该别名不再指向该角色。仅主人可用。
    Args:
        text: 角色名与要删除的别名，命令写作“删除<角色名>别名 <别名…>”，例如“删除灰姑娘别名 恶势力”；只写“删除灰姑娘别名”则删除该角色全部别名。
    """,
    covers=['删除角色已设置的别名（主人可用；不写别名则清空该角色的全部别名）'],
    aliases=['今日老婆·删除角色别名'],
)
async def remove_role_alias(bot: Bot, ev: Event) -> None:
    if not _is_master(ev):
        return await _safe_send(bot, '只有主人可以删除角色别名。')
    mapping = load_role_aliases()
    canonical_by_folded = {owner.casefold(): owner for owner in mapping.values()}
    alias_owner_by_folded = {alias.casefold(): owner for alias, owner in mapping.items()}
    dynamic = _dynamic_arguments(ev)
    canonical: str | None
    aliases: list[str] | None
    if dynamic is None:
        tokens = _split_arguments(ev.text)
        if not tokens:
            return await _safe_send(bot, _USAGE)
        first = tokens[0]
        folded = first.casefold()
        if len(tokens) == 1:
            if folded in canonical_by_folded:
                # 只写角色名：清空该角色的全部别名
                canonical = canonical_by_folded[folded]
                aliases = None
            else:
                # 只写一个词：按别名直接删除它，不限定归属；不存在时由下方给出未找到提示
                canonical = None
                aliases = tokens
        else:
            # 多个词时第一个必须是角色名（写已有别名也会折算到它所属的角色），
            # 其余才是待删别名。不能把整串当别名全局删除：否则角色名写错时，
            # 后面恰好是别的角色的别名也会被误删。
            if folded in canonical_by_folded:
                canonical = canonical_by_folded[folded]
            elif folded in alias_owner_by_folded:
                canonical = alias_owner_by_folded[folded]
            else:
                canonical = first
            aliases = tokens[1:]
    else:
        # 「删除灰姑娘别名 [别名…]」：角色名位置明确，不写别名即清空该角色的全部别名。
        role_name, alias_tokens = dynamic
        folded = role_name.casefold()
        if folded in canonical_by_folded:
            canonical = canonical_by_folded[folded]
            aliases = alias_tokens or None
        elif alias_tokens:
            # 角色位置写了别名：折算到所属角色，只删后面列出的别名。
            canonical = alias_owner_by_folded.get(folded, role_name)
            aliases = alias_tokens
        elif folded in alias_owner_by_folded:
            # 只写「删除<某别名>别名」：只删这个别名，不顺手清空它所属角色的全部别名。
            canonical = None
            aliases = [role_name]
        else:
            canonical = role_name
            aliases = None
        tokens = alias_tokens

    removed, saved = remove_role_aliases(canonical, aliases)
    if not saved:
        return await _safe_send(bot, _SAVE_FAILED)
    if not removed:
        if canonical is not None and aliases is None:
            return await _safe_send(bot, f'【{canonical}】没有设置任何别名。')
        return await _safe_send(bot, f'没有找到要删除的别名：{"、".join(aliases or (tokens or []))}')
    if canonical is not None:
        return await _safe_send(bot, f'已删除【{canonical}】的别名：{"、".join(removed)}')
    return await _safe_send(bot, f'已删除别名：{"、".join(removed)}')


@role_alias_sv.on_fullmatch(
    LIST_COMMANDS,
    block=True,
    to_ai="""查看已设置的角色别名；可传角色名或别名只看单个角色。
    Args:
        text: 可选，角色名或别名；留空列出全部。也可写作“查看灰姑娘别名”。
    """,
    covers=['查看已设置的角色别名（所有人可用；可指定一个角色）'],
    aliases=['今日老婆·查看角色别名'],
)
async def list_role_aliases(bot: Bot, ev: Event) -> None:
    grouped = role_aliases_by_role()
    mapping = load_role_aliases()
    dynamic = _dynamic_arguments(ev)
    tokens = [dynamic[0]] if dynamic is not None else _split_arguments(ev.text)

    if tokens:
        query = tokens[0]
        folded = query.casefold()
        canonical = next((name for name in grouped if name.casefold() == folded), None)
        if canonical is None:
            # 输入的是别名时也能查到它所属的角色
            canonical = next((owner for alias, owner in mapping.items() if alias.casefold() == folded), None)
        if canonical is None:
            return await _safe_send(bot, f'【{query}】还没有设置别名。')
        aliases = grouped.get(canonical, [])
        if not aliases:
            return await _safe_send(bot, f'【{canonical}】还没有设置别名。')
        return await _safe_send(bot, f'【{canonical}】的别名：{"、".join(aliases)}')

    if not grouped:
        return await _safe_send(
            bot,
            '还没有为任何角色设置别名。\n'
            '用「添加<角色名>别名 <别名…>」添加，例如：添加灰姑娘别名 恶势力 厄什栗',
        )
    lines = [f'角色别名（共 {len(grouped)} 个角色）：']
    for index, (canonical, aliases) in enumerate(grouped.items(), 1):
        lines.append(f'{index}. {canonical}：{"、".join(aliases)}')
    await _safe_send(bot, '\n'.join(lines))


# 动态命令「添加/删除/查看<角色>别名」注册在同一个 SV 下：旧写法是 prefix/fullmatch，
# 分发排序里先于 regex，因此「添加角色别名 灰姑娘 恶势力」仍走旧处理器，
# 动态写法才落到这里的正则触发器。
role_alias_sv.on_regex(_ROLE_ALIAS_REGEXES[0][1], block=True)(add_role_alias)
role_alias_sv.on_regex(_ROLE_ALIAS_REGEXES[1][1], block=True)(remove_role_alias)
role_alias_sv.on_regex(_ROLE_ALIAS_REGEXES[2][1], block=True)(list_role_aliases)
