"""自定义老婆（角色）的目标表：游戏 → 数据文件、指令词、抽取模式的唯一真值源。

插件支持多款游戏的「今日老婆」，每款的自定义角色素材必须彼此隔离：同一个角色名在鸣潮
和异环里是两个不同的角色，图片也不该混在一起。因此每个目标独占一份对照表与一个图堆目录：

- 鸣潮沿用历史文件名（`custom_role_map.json` / `custom_role_pile`），保证老用户升级后
  已有素材照常生效；
- 其余目标按 `custom_role_map_<key>.json` / `custom_role_pile_<key>` 命名。

**老公也按游戏分目标**：每个游戏的男角色独占一份表与图堆，`上传异环老公图片` 只会写进
异环老公的池子，不会与鸣潮老公混在一起。「今日老公」这个不带游戏名的老写法仍指向鸣潮，
老用户升级后习惯不变。鸣潮老公沿用历史文件名（`custom_role_map_husband.json` /
`custom_role_pile_husband`），其余按 `custom_role_map_<key>.json` /
`custom_role_pile_<key>` 命名。

**战双不在本表的「老婆」目标内**：它早已有自己的图库目录（`data/TodayWaifu/pgr_wife/<角色名>`）与上传
命令「上传战双老婆图片」。若再从本表生成一套同名上传命令，两条链路会争抢同一个指令词，
且素材落到两套互不相认的目录里。战双的「建文件夹」由 `pgr.py` 在自己的目录下实现。
战双**老公**则相反：它没有既有目录，男角色素材走本表（`custom_role_pile_pgr_husband`），
与战双老婆的图库完全分开。

指令词也在此集中生成，避免几套命令手写后出现「创建异环老婆」与「创建老婆」互相遮蔽
（前缀匹配是 startsWith，短词必须不能是长词的前缀，这里的两个词序互相错开正是为此）。
"""

from __future__ import annotations

import re
from dataclasses import field, dataclass


@dataclass(frozen=True, slots=True)
class CustomRoleTarget:
    # key 同时是抽取模式名（_send_daily_wife 的 mode）与数据文件名后缀
    key: str
    # 游戏名，仅用于提示文案
    game: str
    # 展示名：鸣潮老婆 / 异环老婆 / 终末地老婆 …（老公目标为「老公」）
    title: str
    # 指令关键词：每个游戏都带前缀，鸣潮为「鸣潮」；老公目标没有游戏前缀
    keyword: str
    map_name: str
    pile_name: str
    # 指令词里的称呼后缀：游戏目标是「老婆」，老公目标是「老公」。
    # 单独成字段而不是在 _build_commands 里拼死「老婆」，否则「上传老公图片」只能靠
    # 另写一套指令词，两套词很容易互相遮蔽。
    head_suffix: str = '老婆'
    # 游戏名简称：全称太长时用户会写简称（如「白银」），同义词只扩展命令与识别，
    # 展示标题、数据文件与抽取模式仍按全称与 key 走。
    game_aliases: tuple[str, ...] = ()
    # 旧版命令词（无游戏前缀）：只给鸣潮登记，升级后老用户的习惯不能突然失效。
    # 这些词与新词语义完全等价，注册时一并绑定，帮助文档只展示新词。
    legacy_commands: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # 指令词集合，见 _build_commands
    commands: dict[str, tuple[str, ...]] = field(init=False)

    @property
    def keywords(self) -> tuple[str, ...]:
        """游戏名的全部可写形式：规范全称在前，简称在后。"""
        if not self.keyword:
            return ()
        return tuple(dict.fromkeys((self.keyword, *self.game_aliases)))

    @property
    def title_aliases(self) -> tuple[str, ...]:
        """带称呼的简称标题，例如「白银老婆」「白银老公」。"""
        return tuple(f'{alias}{self.head_suffix}' for alias in self.game_aliases)

    def __post_init__(self) -> None:
        # frozen dataclass 需用 object.__setattr__ 赋值
        base = _build_commands(self.keyword, self.head_suffix, self.game_aliases)
        # 新词在前、旧词在后：注册顺序决定不了匹配结果（前缀匹配是精确前缀判断），
        # 但提示与排查时看第一个词就是推荐写法
        merged = {
            group: tuple(words) + tuple(self.legacy_commands.get(group, ()))
            for group, words in base.items()
        }
        object.__setattr__(self, 'commands', merged)

    @property
    def create_words(self) -> tuple[str, ...]:
        return self.commands['create']

    @property
    def upload_words(self) -> tuple[str, ...]:
        return self.commands['upload']

    @property
    def list_words(self) -> tuple[str, ...]:
        return self.commands['list']

    @property
    def delete_image_words(self) -> tuple[str, ...]:
        return self.commands['delete_image']

    @property
    def confirm_words(self) -> tuple[str, ...]:
        return self.commands['confirm']

    @property
    def cancel_words(self) -> tuple[str, ...]:
        return self.commands['cancel']

    @property
    def delete_role_patterns(self) -> tuple[str, ...]:
        # 变为元组：鸣潮同时保留旧版无前缀正则，注册时需要逐条绑定
        return self.commands['delete_role_pattern']


def _build_commands(
    keyword: str, head_suffix: str = '老婆', game_aliases: tuple[str, ...] = ()
) -> dict[str, tuple[str, ...]]:
    """按关键词生成七组指令词。

    `keyword` 是游戏名（鸣潮/异环/终末地/白银之城），命令在「创建/上传/查看/删除」与称呼
    之间插入该名字，例如「创建终末地老婆」「上传终末地老婆图片」。老公目标没有游戏前缀，
    keyword 为空、head_suffix 为「老公」，得到「创建老公」「上传老公图片」。
    鸣潮最初不带前缀，改名为带前缀后由 `legacy_commands` 续上旧词。
    `game_aliases` 里的简称（如「白银」）会再生成一套同结构的命令，规范全称仍排在最前。
    """
    keywords = tuple(dict.fromkeys((keyword, *game_aliases))) if keyword else ('',)
    commands: dict[str, list[str]] = {
        group: []
        for group in ('create', 'upload', 'list', 'delete_image', 'confirm', 'cancel', 'delete_role_pattern')
    }
    for item in keywords:
        head = f'{item}{head_suffix}'
        commands['create'].extend((f'创建{head}', f'{head}创建'))
        commands['upload'].extend((f'上传{head}图片', f'{head}上传图片'))
        commands['list'].extend((f'查看{head}图片', f'{head}图片'))
        commands['delete_image'].extend((f'删除{head}图片', f'{head}删除图片', f'{head}删图片'))
        commands['confirm'].extend((f'确认删除{head}', f'{head}删除确认'))
        commands['cancel'].extend((f'取消删除{head}', f'{head}删除取消'))
        # 删除整角色：负向先行断言排除「图片/确认/取消」，它们各有更具体的命令处理
        commands['delete_role_pattern'].append(
            rf'^(?:删除{head}|{head}删除)(?!图片|确认|取消)(?P<role>.+)$'
        )
    return {group: tuple(words) for group, words in commands.items()}


CUSTOM_ROLE_TARGETS: dict[str, CustomRoleTarget] = {
    'wife': CustomRoleTarget(
        key='wife',
        game='鸣潮',
        title='鸣潮老婆',
        keyword='鸣潮',
        map_name='custom_role_map.json',
        pile_name='custom_role_pile',
        # 旧词逐组登记而非整体回退：只保留用户真正敲过的几个写法，多余的变体不再占用指令空间。
        # 删除整角色的旧正则会与「删除老婆图片」等具体命令互相干扰，故连负向断言一起抄下来。
        legacy_commands={
            'create': ('创建老婆', '老婆创建'),
            'upload': ('上传老婆图片', '老婆上传图片'),
            'list': ('查看老婆图片', '老婆图片'),
            'delete_image': ('删除老婆图片', '老婆删除图片', '老婆删图片'),
            'confirm': ('确认删除老婆', '老婆删除确认'),
            'cancel': ('取消删除老婆', '老婆删除取消'),
            'delete_role_pattern': (r'^(?:删除老婆|老婆删除)(?!图片|确认|取消)(?P<role>.+)$',),
        },
    ),
    'nte': CustomRoleTarget(
        key='nte',
        game='异环',
        title='异环老婆',
        keyword='异环',
        map_name='custom_role_map_nte.json',
        pile_name='custom_role_pile_nte',
    ),
    'endfield': CustomRoleTarget(
        key='endfield',
        game='终末地',
        title='终末地老婆',
        keyword='终末地',
        map_name='custom_role_map_endfield.json',
        pile_name='custom_role_pile_endfield',
    ),
    'silver': CustomRoleTarget(
        key='silver',
        game='白银之城',
        title='白银之城老婆',
        keyword='白银之城',
        game_aliases=('白银',),
        map_name='custom_role_map_silver.json',
        pile_name='custom_role_pile_silver',
    ),
    # 老公：需求是「像上传老婆图一样上传男角色，再抽今日老公」，且每个游戏各自独立。
    # 鸣潮老公沿用历史文件名与无前缀老指令（`上传老公图片`），升级后老素材与习惯都不失效。
    'husband': CustomRoleTarget(
        key='husband',
        game='鸣潮',
        title='鸣潮老公',
        keyword='鸣潮',
        head_suffix='老公',
        map_name='custom_role_map_husband.json',
        pile_name='custom_role_pile_husband',
        legacy_commands={
            'create': ('创建老公', '老公创建'),
            'upload': ('上传老公图片', '老公上传图片'),
            'list': ('查看老公图片', '老公图片'),
            'delete_image': ('删除老公图片', '老公删除图片', '老公删图片'),
            'confirm': ('确认删除老公', '老公删除确认'),
            'cancel': ('取消删除老公', '老公删除取消'),
            'delete_role_pattern': (r'^(?:删除老公|老公删除)(?!图片|确认|取消)(?P<role>.+)$',),
        },
    ),
    'nte_husband': CustomRoleTarget(
        key='nte_husband',
        game='异环',
        title='异环老公',
        keyword='异环',
        head_suffix='老公',
        map_name='custom_role_map_nte_husband.json',
        pile_name='custom_role_pile_nte_husband',
    ),
    'pgr_husband': CustomRoleTarget(
        key='pgr_husband',
        game='战双',
        title='战双老公',
        keyword='战双',
        head_suffix='老公',
        map_name='custom_role_map_pgr_husband.json',
        pile_name='custom_role_pile_pgr_husband',
    ),
    'endfield_husband': CustomRoleTarget(
        key='endfield_husband',
        game='终末地',
        title='终末地老公',
        keyword='终末地',
        head_suffix='老公',
        map_name='custom_role_map_endfield_husband.json',
        pile_name='custom_role_pile_endfield_husband',
    ),
    'silver_husband': CustomRoleTarget(
        key='silver_husband',
        game='白银之城',
        title='白银之城老公',
        keyword='白银之城',
        game_aliases=('白银',),
        head_suffix='老公',
        map_name='custom_role_map_silver_husband.json',
        pile_name='custom_role_pile_silver_husband',
    ),
}

CUSTOM_ROLE_TARGET_KEYS: tuple[str, ...] = tuple(CUSTOM_ROLE_TARGETS)


def custom_role_target(key: str = 'wife') -> CustomRoleTarget:
    """取目标配置；未知 key 回落鸣潮而不是抛错，避免命令写错直接报异常给用户。"""
    return CUSTOM_ROLE_TARGETS.get(str(key), CUSTOM_ROLE_TARGETS['wife'])


def command_conflicts() -> dict[str, list[str]]:
    """自检：任一词若是另一词的严格前缀，短词会把长词吃掉。

    返回 {被遮蔽的长词: [遮蔽它的短词…]}，空字典表示无冲突。供测试与排查使用。
    """
    words = sorted(
        {word for target in CUSTOM_ROLE_TARGETS.values() for group in target.commands.values() for word in group}
    )
    conflicts: dict[str, list[str]] = {}
    for word in words:
        shadowed = [
            other
            for other in words
            if other != word and word.startswith(other) and not re.fullmatch(re.escape(other), word)
        ]
        if shadowed:
            conflicts[word] = shadowed
    return conflicts
