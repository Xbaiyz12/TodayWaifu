from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DailyKindMetadata:
    # 每个「今日对象」类型（老婆/老公/萝莉/正太/异环/战双/普通）在存储桶名、展示名、
    # 抽卡模式与配置键上各不相同，但走的是同一套抽卡、抢、送流程。把差异集中成一张表，
    # 使流程代码只按字段取值，新增类型时补齐一行即可。
    bucket: str
    title: str
    role_mode: str
    text_template_key: str
    text_template_default: str
    rob_enabled_key: str
    rob_success_rate_key: str
    rob_success_key: str
    rob_success_default: str
    gift_enabled_key: str
    gift_success_key: str
    gift_success_default: str


# 类型元数据集中定义的原因：这些配置键与默认文案原本散落在抽卡、抢、送、配置引用
# 守卫测试等多处，任一处漏改都会导致「配置项写了却不生效」或「默认文案与键对不上」。
# 收敛为单一真值源后，新增类型只需在此登记，其余代码与测试自动覆盖。
#
# 字段留空字符串表示该模式不支持对应能力，调用方通过 X_enabled 判断为 False 后直接
# 放行，不会读到空键。
#
# `nte` / `pgr` 的空字符串表示该模式不参与抢/送：`_send_rob_daily` 与
# `_send_gift_daily` 由 `_rob_enabled` / `_gift_enabled` 返回 False 直接放行，
# 永远不会读到这些 key。守卫测试（tests/test_config_references.py）会跳过空值。
DAILY_KIND_METADATA = {
    # wife 是唯一同时具备完整文案模板、抢与送三组配置的类型，其余类型按需剪裁。
    'wife': DailyKindMetadata(
        bucket='wives',
        title='老婆',
        role_mode='wife',
        text_template_key='DailyWifeTextTemplate',
        text_template_default='你今天的老婆是{name}',
        rob_enabled_key='DailyWifeRobEnabled',
        rob_success_rate_key='DailyWifeRobSuccessRate',
        rob_success_key='DailyWifeRobSuccessTemplate',
        rob_success_default='抢老婆成功！你把对方今天的老婆{name}抢过来了！',
        gift_enabled_key='DailyWifeGiftEnabled',
        gift_success_key='DailyWifeGiftSuccessTemplate',
        gift_success_default='你把今天的老婆{name}送给了对方！',
    ),
    # 「今日老公」同样按游戏分池：鸣潮老公沿用历史桶与配置键，其余作品各自独占桶。
    # 五个池共用同一组抢/送配置（一个「启用抢老公」开关管全部游戏）：抢夺与赠送搬的是
    # 整条记录（名称/ID/图片），不查角色对照表，所以纯上传素材的池子同样能转手。
    # 分池只影响桶与文案，玩家侧用的仍是同一句「抢老公」——具体抢哪个池由被抢方当天
    # 持有的那一个决定（组内互斥，一人一天最多一个老公）。
    'husband': DailyKindMetadata(
        bucket='husbands',
        title='鸣潮老公',
        role_mode='husband',
        # 复用老婆的抢成功率键：两者共用同一概率配置，避免出现语义重复的配置项。
        text_template_key='DailyHusbandTextTemplate',
        text_template_default='你今天的老公是{name}',
        rob_enabled_key='DailyHusbandRobEnabled',
        rob_success_rate_key='DailyWifeRobSuccessRate',
        rob_success_key='DailyHusbandRobSuccessTemplate',
        rob_success_default='抢老公成功！你把对方今天的{title}{name}抢过来了！',
        gift_enabled_key='DailyHusbandGiftEnabled',
        gift_success_key='DailyHusbandGiftSuccessTemplate',
        gift_success_default='你把今天的{title}{name}送给了对方！',
    ),
    'nte': DailyKindMetadata(
        bucket='nte_wives',
        title='异环老婆',
        role_mode='nte',
        text_template_key='DailyWifeNteTextTemplate',
        text_template_default='你今天的异环老婆是{name}。',
        rob_enabled_key='',
        rob_success_rate_key='',
        rob_success_key='',
        rob_success_default='',
        gift_enabled_key='',
        gift_success_key='',
        gift_success_default='',
    ),
    'nte_husband': DailyKindMetadata(
        bucket='nte_husbands',
        title='异环老公',
        role_mode='nte_husband',
        text_template_key='DailyNteHusbandTextTemplate',
        text_template_default='你今天的异环老公是{name}。',
        rob_enabled_key='DailyHusbandRobEnabled',
        rob_success_rate_key='DailyWifeRobSuccessRate',
        rob_success_key='DailyHusbandRobSuccessTemplate',
        rob_success_default='抢老公成功！你把对方今天的{title}{name}抢过来了！',
        gift_enabled_key='DailyHusbandGiftEnabled',
        gift_success_key='DailyHusbandGiftSuccessTemplate',
        gift_success_default='你把今天的{title}{name}送给了对方！',
    ),
    'pgr_husband': DailyKindMetadata(
        bucket='pgr_husbands',
        title='战双老公',
        role_mode='pgr_husband',
        text_template_key='DailyPgrHusbandTextTemplate',
        text_template_default='你今天的战双老公是{name}。',
        rob_enabled_key='DailyHusbandRobEnabled',
        rob_success_rate_key='DailyWifeRobSuccessRate',
        rob_success_key='DailyHusbandRobSuccessTemplate',
        rob_success_default='抢老公成功！你把对方今天的{title}{name}抢过来了！',
        gift_enabled_key='DailyHusbandGiftEnabled',
        gift_success_key='DailyHusbandGiftSuccessTemplate',
        gift_success_default='你把今天的{title}{name}送给了对方！',
    ),
    'endfield_husband': DailyKindMetadata(
        bucket='endfield_husbands',
        title='终末地老公',
        role_mode='endfield_husband',
        text_template_key='DailyEndfieldHusbandTextTemplate',
        text_template_default='你今天的终末地老公是{name}。',
        rob_enabled_key='DailyHusbandRobEnabled',
        rob_success_rate_key='DailyWifeRobSuccessRate',
        rob_success_key='DailyHusbandRobSuccessTemplate',
        rob_success_default='抢老公成功！你把对方今天的{title}{name}抢过来了！',
        gift_enabled_key='DailyHusbandGiftEnabled',
        gift_success_key='DailyHusbandGiftSuccessTemplate',
        gift_success_default='你把今天的{title}{name}送给了对方！',
    ),
    'silver_husband': DailyKindMetadata(
        bucket='silver_husbands',
        title='白银之城老公',
        role_mode='silver_husband',
        text_template_key='DailySilverHusbandTextTemplate',
        text_template_default='你今天的白银之城老公是{name}。',
        rob_enabled_key='DailyHusbandRobEnabled',
        rob_success_rate_key='DailyWifeRobSuccessRate',
        rob_success_key='DailyHusbandRobSuccessTemplate',
        rob_success_default='抢老公成功！你把对方今天的{title}{name}抢过来了！',
        gift_enabled_key='DailyHusbandGiftEnabled',
        gift_success_key='DailyHusbandGiftSuccessTemplate',
        gift_success_default='你把今天的{title}{name}送给了对方！',
    ),
    'pgr': DailyKindMetadata(
        bucket='pgr_wives',
        title='战双老婆',
        role_mode='pgr',
        text_template_key='DailyWifePgrTextTemplate',
        text_template_default='你今天的战双老婆是{name}。',
        rob_enabled_key='',
        rob_success_rate_key='',
        rob_success_key='',
        rob_success_default='',
        gift_enabled_key='',
        gift_success_key='',
        gift_success_default='',
    ),
    'endfield': DailyKindMetadata(
        bucket='endfield_wives',
        title='终末地老婆',
        role_mode='endfield',
        text_template_key='DailyWifeEndfieldTextTemplate',
        text_template_default='你今天的终末地老婆是{name}。',
        # 素材只有用户上传这一条来源，没有角色 ID 对照表，因此不参与抢/送
        rob_enabled_key='',
        rob_success_rate_key='',
        rob_success_key='',
        rob_success_default='',
        gift_enabled_key='',
        gift_success_key='',
        gift_success_default='',
    ),
    'silver': DailyKindMetadata(
        bucket='silver_wives',
        title='白银之城老婆',
        role_mode='silver',
        text_template_key='DailyWifeSilverTextTemplate',
        text_template_default='你今天的白银之城老婆是{name}。',
        rob_enabled_key='',
        rob_success_rate_key='',
        rob_success_key='',
        rob_success_default='',
        gift_enabled_key='',
        gift_success_key='',
        gift_success_default='',
    ),
    'loli': DailyKindMetadata(
        bucket='lolis',
        title='萝莉',
        # 萝莉复用 wife 的图库模式：其角色来源与老婆相同，仅存储桶与文案不同。
        role_mode='wife',
        # 萝莉没有独立文案模板，留空使调用方回落到内置的标题式文案。
        text_template_key='',
        text_template_default='',
        rob_enabled_key='DailyLoliRobEnabled',
        rob_success_rate_key='DailyLoliRobSuccessRate',
        rob_success_key='DailyLoliRobSuccessTemplate',
        rob_success_default='抢萝莉成功！你把对方今天的萝莉抢过来了！',
        gift_enabled_key='DailyLoliGiftEnabled',
        gift_success_key='DailyLoliGiftSuccessTemplate',
        gift_success_default='你把今天的萝莉送给了对方！',
    ),
    'shota': DailyKindMetadata(
        bucket='shotas',
        title='正太',
        role_mode='shota',
        text_template_key='DailyShotaTextTemplate',
        text_template_default='你今天的正太来啦！',
        rob_enabled_key='DailyShotaRobEnabled',
        rob_success_rate_key='DailyShotaRobSuccessRate',
        rob_success_key='DailyShotaRobSuccessTemplate',
        rob_success_default='抢正太成功！你把对方今天的正太抢过来了！',
        gift_enabled_key='DailyShotaGiftEnabled',
        gift_success_key='DailyShotaGiftSuccessTemplate',
        gift_success_default='你把今天的正太送给了对方！',
    ),
    'normal': DailyKindMetadata(
        bucket='normal_wives',
        title='普通老婆',
        role_mode='normal',
        text_template_key='DailyWifeNormalTextTemplate',
        text_template_default='你今天的老婆是来自{role_id}的{name}！',
        # 普通老婆与丈夫图库一样没有抢/送入口（_load_candidates 不处理这两个 role_mode），
        # 故 rob/gift 三件套留空，由 _rob_enabled / _gift_enabled 短路放行。
        rob_enabled_key='',
        rob_success_rate_key='',
        rob_success_key='',
        rob_success_default='',
        gift_enabled_key='',
        gift_success_key='',
        gift_success_default='',
    ),
}


def daily_kind_metadata(kind: str) -> DailyKindMetadata:
    # 未知 kind 回落到 wife 而不是抛 KeyError：调用方多为命令处理器，配置或命令文本
    # 写错时应退化为「按老婆处理」，避免用户侧直接收到异常。
    return DAILY_KIND_METADATA.get(kind, DAILY_KIND_METADATA['wife'])


# 「默认老婆」可选的游戏：配置项与控制台下拉、指令参数都用中文，管理员不必记 role_mode 名。
# 只列真正有抽取入口的游戏；老公/萝莉/正太/普通老婆各有自己的命令，不参与「默认老婆」。
DEFAULT_WIFE_GAME_MODES: dict[str, str] = {
    '鸣潮': 'wife',
    '异环': 'nte',
    '战双': 'pgr',
    '终末地': 'endfield',
    '白银之城': 'silver',
}

DEFAULT_WIFE_GAME = '鸣潮'


def default_wife_mode(raw: str) -> str:
    """把配置值或指令参数换成抽取模式名。

    同时接受中文游戏名与 mode 名：控制台下拉写的是中文，而老配置或用户手改的
    config.json 可能写成 `nte` 这类值，两种都要认。无法识别时按鸣潮处理，
    与 `daily_kind_metadata` 的回落策略一致——默认值失效不该让「今日老婆」报错。
    """
    text = str(raw or '').strip()
    if text in DEFAULT_WIFE_GAME_MODES:
        return DEFAULT_WIFE_GAME_MODES[text]
    if text in DEFAULT_WIFE_GAME_MODES.values():
        return text
    return 'wife'


def default_wife_game_label(mode: str) -> str:
    """模式名反查游戏名，供「默认老婆」回显与提示使用。"""
    for label, item in DEFAULT_WIFE_GAME_MODES.items():
        if item == mode:
            return label
    return DEFAULT_WIFE_GAME


# 「今日老公」与「今日老婆」一一对应：每个游戏一个老公池，素材彼此隔离。
# 鸣潮沿用历史键 `husband`（已有记录与配置都指向它），其余按 `<游戏>老公` 命名。
# 这里必须显式枚举而不是由 DAILY_KIND_METADATA 推导：元数据里还混着萝莉/正太等
# 非游戏类型，推导会把它们当成「老公游戏」。
HUSBAND_GAME_MODES: dict[str, str] = {
    '鸣潮': 'husband',
    '异环': 'nte_husband',
    '战双': 'pgr_husband',
    '终末地': 'endfield_husband',
    '白银之城': 'silver_husband',
}

HUSBAND_GAME = '鸣潮'

# 老公类型的完整集合，供每日记录清理、好感度与状态页遍历。
DAILY_HUSBAND_KINDS: tuple[str, ...] = tuple(HUSBAND_GAME_MODES.values())


def husband_mode(raw: str) -> str:
    """把游戏名或模式名换成老公模式名，无法识别时按鸣潮处理。

    与 `default_wife_mode` 同一口径：控制台与指令用中文游戏名，老配置里可能直接
    写 `nte_husband` 这类模式名，两种都要认。
    """
    text = str(raw or '').strip()
    if text in HUSBAND_GAME_MODES:
        return HUSBAND_GAME_MODES[text]
    if text in HUSBAND_GAME_MODES.values():
        return text
    return 'husband'


def husband_game_label(kind: str) -> str:
    """模式名反查游戏名；未知模式回落到鸣潮。"""
    for label, item in HUSBAND_GAME_MODES.items():
        if item == kind:
            return label
    return HUSBAND_GAME


def husband_kind_for_wife_mode(mode: str) -> str:
    """「今日老婆」当前生效的游戏（wife 模式名）→ 同游戏的老公池。

    「设置本群老婆」只存一个游戏名，而「今日老公」要与它共用这份设置，就需要这层换算：
    `endfield` → `endfield_husband`。未知模式经 `default_wife_game_label` 落到鸣潮，
    与 `default_wife_mode` 的回落口径一致——设置坏掉不该让「今日老公」抽不出人。
    """
    return HUSBAND_GAME_MODES.get(default_wife_game_label(mode), HUSBAND_GAME_MODES[HUSBAND_GAME])
