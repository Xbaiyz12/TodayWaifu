from __future__ import annotations

from typing import Dict

from gsuid_core.data_store import get_res_path
from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsDivider,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsImageConfig,
    GsListStrConfig,
)

from .official_gallery import DEFAULT_GALLERY_BASE_URL

SHOW_CONFIG_PATH = get_res_path(['TodayWaifu', 'show'])

CONFIG_DEFAULT: Dict[str, GSC] = {
    '_DividerDefaultGame': GsDivider('默认老婆', ''),
    'DailyWifeDefaultGame': GsStrConfig(
        '默认老婆游戏',
        '不带游戏名的「今日老婆」「老婆列表」等命令抽哪个作品；'
        '也可在群里发送「设置默认老婆 异环」修改。所选作品未启用时自动回落到鸣潮',
        '鸣潮',
        options=['鸣潮', '异环', '战双', '终末地', '白银之城'],
    ),
    '_DividerReview': GsDivider('上传审核', ''),
    'DailyWifeReviewEnabled': GsBoolConfig(
        '上传需要审核',
        '开启后，所有「上传 XX 图片」命令都不会直接入库：图片先暂存，并发给下方设置的审核人/审核群，'
        '由对方引用审核通知回复「同意上传 / 拒绝上传」后才写入图库。关闭则恢复为上传即入库',
        True,
    ),
    'DailyWifeReviewTarget': GsStrConfig(
        '审核人或审核群',
        '待审图片发给谁：填「群:群号」发到该群，填「人:QQ号」私聊该人；纯数字按群号处理。'
        '留空时上传会被拒绝，直到设置完成。也可在群里发送「设置老婆审核 群 群号」',
        '',
    ),
    'DailyWifeReviewTargets': GsStrConfig(
        '分机器人的审核目标（JSON）',
        '不同机器人能到达的会话不同：官机(QQ官方机器人)发不进 onebot 的群，反之亦然。'
        '这里按「机器人标识」分别配置，命中时覆盖上面的「审核人或审核群」，未命中则用上面的默认值。'
        '一般不用手改：在群里对某个机器人发送「设置老婆审核 当前群」会自动写入对应条目',
        '',
    ),
    '_DividerImageSource': GsDivider('图片数据源', ''),
    'DailyWifeImageSource': GsStrConfig(
        '图片数据源',
        '选择 local 使用本地 XWUID 图片目录；选择 gallery 使用远程图库接口。'
        '图库图片可能存在内容风险，请自行决定是否启用；'
        '使用风险自行承担，插件作者不承担责任',
        'local',
        options=['local', 'gallery'],
    ),
    'DailyWifeNteImageSource': GsStrConfig(
        '异环老婆图片数据源',
        '选择 local 只使用本地图片目录，本地没有图片的角色会被跳过；'
        '选择 gallery 在本地没有图片时使用 NTEUID 官方资源地址兜底。默认 gallery',
        'gallery',
        options=['local', 'gallery'],
    ),
    'DailyWifePgrImageSource': GsStrConfig(
        '战双老婆图片数据源',
        '选择 local 只使用本地战双图库目录；选择 gallery 优先使用远程图库接口，接口不可用时回退本地。默认 gallery',
        'gallery',
        options=['local', 'gallery'],
    ),
    'DailyLoliImageSource': GsStrConfig(
        '萝莉图片数据源',
        '选择 local 只使用本地萝莉图库；选择 gallery 优先使用远程图库接口，接口不可用时回退本地。默认 gallery',
        'gallery',
        options=['local', 'gallery'],
    ),
    'DailyWifeCustomRolePilePath': GsStrConfig(
        '本地角色图片目录',
        '图片数据源为 local 时生效。留空时自动查找 gsuid_core/data/XutheringWavesUID/custom_role_pile',
        '',
    ),
    'DailyWifeRoleMapPath': GsStrConfig(
        '角色 ID 对照表路径',
        '留空时使用插件内置 role_id_map.json 的 wife 节',
        '',
    ),
    'DailyWifeWifeRoleMapPath': GsStrConfig(
        '老婆角色 ID 对照表路径',
        '留空时回退旧配置项「角色 ID 对照表路径」，再回退插件内置 role_id_map.json 的 wife 节',
        '',
    ),
    'DailyWifeHusbandRoleMapPath': GsStrConfig(
        '老公角色 ID 对照表路径',
        '留空时使用插件内置 role_id_map.json 的 husband 节',
        '',
    ),
    'DailyWifeApiUrl': GsStrConfig(
        '图库接口统一地址',
        '今日老婆全套图库接口统一地址（默认使用官方地址，可在控制台改）。'
        '包含鸣潮/普通老婆/萝莉/正太/战双全套图库。'
        '启用图库即表示已知晓图片内容风险并自行承担',
        DEFAULT_GALLERY_BASE_URL,
    ),
    'DailyWifeApiNoR18': GsBoolConfig(
        '排除 R18 图片',
        '开启后，鸣潮/萝莉/正太三类图库改用服务端的 nor18 端点，只返回不含 R18 的图片；'
        '战双与测试图库本身没有 R18 内容，不受此项影响。默认关闭（与升级前行为一致）',
        False,
    ),
    'DailyWifeNormalEnabled': GsBoolConfig(
        '启用普通老婆',
        '开启后“今日老婆”指令使用普通老婆远程图库，遵循今日老婆限制',
        False,
    ),
    'DailyWifePrefetchEnabled': GsBoolConfig(
        '零点前预热图库图片',
        '每天 23:20 开始按低速率把候选角色图片预先下载到本地缓存，避免 0 点日期翻转后全员同时下载造成卡顿；'
        '仅图库模式生效，限时限量且可被取消，同一天最多预热一次（重启不会重跑整库下载）',
        False,
    ),
    'DailyWifeGalleryCacheMaxMB': GsIntConfig(
        '图库缓存容量上限(MB)',
        '本地图库图片缓存的总容量上限，超出后自动淘汰最旧的文件；设为 0 表示不限制',
        512,
        102400,
    ),
    'DailyWifeRecordRetentionDays': GsIntConfig(
        '每日记录保留天数',
        '超过该天数的每日老婆记录会被定期清理，避免数据表随天数无限增长；设为 0 表示永久保留',
        30,
        3650,
    ),
    'DailyWifePrefetchImagesPerRole': GsIntConfig(
        '每个角色预热图片数',
        '预热时每个角色最多下载几张图。数值越大命中率越高、占用带宽越多；设为 0 可只保留开关效果',
        2,
        20,
    ),
    'DailyWifeNormalTextTemplate': GsStrConfig(
        '今日普通老婆文字模板',
        '可用变量：{name} 角色名，{role_id} 作品名',
        '你今天的老婆是来自{role_id}的{name}！',
    ),
    'DailyWifeGalleryToken': GsStrConfig(
        '图库访问令牌',
        '图库接口启用令牌鉴权后必填。进 QQ 交流群 1041664919 '
        '(https://qm.qq.com/q/uzIKKiRsQ2) 获取并前往 https://twf.xlinxc.cn 申请；留空则不携带令牌',
        '',
    ),
    '_DividerNteWife': GsDivider('异环老婆', ''),
    'DailyWifeNteEnabled': GsBoolConfig(
        '启用今日异环老婆',
        '开启后可使用“今日异环老婆”；优先读取 NTEUID 自定义面板图，没有时使用默认角色立绘',
        False,
    ),
    'DailyWifeNteRoleMapPath': GsStrConfig(
        '异环角色 ID 对照表路径',
        '留空时使用插件内置 role_id_map.json 的 nte 节',
        '',
    ),
    'DailyWifeNteCustomPanelPath': GsStrConfig(
        '异环自定义面板图目录',
        '留空时自动查找 gsuid_core/data/NTEUID/custom/panel；目录下按角色 ID 分文件夹',
        '',
    ),
    'DailyWifeNteDefaultPanelPath': GsStrConfig(
        '异环默认角色立绘目录',
        '留空时自动查找 gsuid_core/data/NTEUID/role/detail；本地没有图片时使用 NTEUID 官方资源地址',
        '',
    ),
    'DailyWifeNteTextTemplate': GsStrConfig(
        '今日异环老婆文字模板',
        '可用变量：{name} 角色名，{role_id} 角色 ID',
        '你今天的异环老婆是{name}。',
    ),
    '_DividerPgrWife': GsDivider('战双老婆', ''),
    'DailyWifePgrEnabled': GsBoolConfig(
        '启用今日战双老婆',
        '开启后可使用“今日战双老婆”或“jrzslp”从本地战双图库抽取',
        True,
    ),
    'DailyWifePgrGalleryPath': GsStrConfig(
        '战双老婆图库目录',
        '留空使用 data/TodayWaifu/pgr_wife；每个角色建一个同名文件夹，图片可放在其任意子目录',
        '',
    ),
    'DailyWifePgrTextTemplate': GsStrConfig(
        '今日战双老婆文字模板',
        '可用变量：{name} 角色名，{role_id} 文件夹名称',
        '你今天的战双老婆是{name}。',
    ),
    '_DividerEndfieldWife': GsDivider('终末地老婆', ''),
    'DailyWifeEndfieldEnabled': GsBoolConfig(
        '启用今日终末地老婆',
        '开启后可使用“今日终末地老婆”；素材完全来自自定义上传（创建终末地老婆 / 上传终末地老婆图片）',
        True,
    ),
    'DailyWifeEndfieldTextTemplate': GsStrConfig(
        '今日终末地老婆文字模板',
        '可用变量：{name} 角色名，{role_id} 角色 ID',
        '你今天的终末地老婆是{name}。',
    ),
    '_DividerSilverWife': GsDivider('白银之城老婆', ''),
    'DailyWifeSilverEnabled': GsBoolConfig(
        '启用今日白银之城老婆',
        '开启后可使用“今日白银之城老婆”；素材完全来自自定义上传（创建白银之城老婆 / 上传白银之城老婆图片）',
        True,
    ),
    'DailyWifeSilverTextTemplate': GsStrConfig(
        '今日白银之城老婆文字模板',
        '可用变量：{name} 角色名，{role_id} 角色 ID',
        '你今天的白银之城老婆是{name}。',
    ),
    '_DividerBasicReply': GsDivider('基础回复设置', ''),
    'DailyWifeSendText': GsBoolConfig(
        '发送文字说明',
        '开启后图片前附带"你今天的老婆是xxx"',
        True,
    ),
    'DailyWifeAtUser': GsBoolConfig(
        '发送时艾特触发者',
        '开启后发送今日老婆结果时会艾特触发者',
        True,
    ),
    'DailyWifeShowRoleId': GsBoolConfig(
        '显示角色 ID',
        '开启后文字说明会额外附带一行"角色ID：xxx"',
        False,
    ),
    'DailyWifeUploadImageMaxMB': GsIntConfig(
        '上传图片体积上限(MB)',
        (
            '上传的自定义角色图片按原图保存，不做压缩、缩放或转码；超过该体积的图片会被拒收并计入失败。'
            '本项只管入库，默认 64MB，4K 截图、无损 PNG 等较大的原图可按需调大（最多 512）。'
            '抽卡发送时的压缩由「角色图片最大体积(MB)」单独控制，与本项无关'
        ),
        64,
        512,
    ),
    'DailyWifeImageMaxSizeMB': GsIntConfig(
        '角色图片最大体积(MB)',
        (
            '发送图片前按通道自动限流：野机（协议端，onebot 等）单张 30MB，官机（QQ 官方机器人）'
            '压到 9MB（平台实测 10MB 就会被拒收，留一成余量避免压线失败）。未超限的图片原样发出，'
            '不压缩、不缩放；超过才压到上限以内。'
            '本项用于临时收紧：填非 0 值时取「通道上限」与「本值」中较小的那个；填 0 表示按通道自动'
        ),
        0,
        50,
    ),
    'DailyWifeSendRoleQuote': GsBoolConfig(
        '发送角色剧情与对话台词',
        '开启后抽取今日老婆时，在文字后附带角色剧情或对话台词',
        False,
    ),
    'DailyWifeShowUserId': GsBoolConfig(
        '显示触发者 ID',
        ('开启后文字说明额外附带一行“你的ID：xxx”，方便 QQ 官方机器人等平台的群友复制 OpenID 进行抢老婆/送老婆'),
        False,
    ),
    'DailyWifeDebugMode': GsBoolConfig(
        '主人 Debug 模式',
        '开启后机器人主人每次抽取都会临时随机重抽，不读取或写入当天记录，便于调试',
        False,
    ),
    '_DividerDailyWife': GsDivider('今日老婆', ''),
    'DailyWifeTextTemplate': GsStrConfig(
        '今日老婆文字模板',
        '今日老婆的文字说明模板，可用变量：{name} 角色名，{role_id} 数字 ID',
        '你今天的老婆是{name}',
    ),
    '_DividerGroupMember': GsDivider('群友玩法', ''),
    'DailyWifeEnableGroupMember': GsBoolConfig(
        '今日老婆概率抽群友',
        '开启后「今日老婆」会按配置概率从本群 GSCore 成员缓存里抽取群友，未命中或获取失败时仍抽鸣潮角色',
        False,
    ),
    'DailyWifeGroupMemberProbability': GsStrConfig(
        '今日老婆抽群友概率',
        '0 到 1 之间的小数，例如 0.1 表示 10% 概率抽群友；仅在开启今日老婆概率抽群友后生效',
        '0.1',
    ),
    'DailyWifeGroupMemberTextTemplate': GsStrConfig(
        '今日老婆抽群友文字模板',
        '今日老婆命中群友时的文字说明模板，可用变量：{name} 群友昵称，{user_id} 群友 QQ',
        '你今天的老婆是{name}',
    ),
    'DailyWifeMarryGroupMemberEnabled': GsBoolConfig(
        '启用娶群友',
        '开启后可使用「娶群友」与「强娶」：前者从本群 GSCore 成员缓存里随机抽取，'
        '后者按艾特或 QQ 号指定群友（官机直接艾特）；两条命令共用每天一个的名额',
        False,
    ),
    'DailyWifeMarryGroupMemberTextTemplate': GsStrConfig(
        '娶群友/强娶文字模板',
        '「娶群友」「强娶」的文字说明模板，可用变量：{name} 群友昵称，{user_id} 群友 QQ',
        '你娶到的群友是{name}',
    ),
    '_DividerDailyHusband': GsDivider('今日老公', ''),
    'DailyWifeHusbandEnabled': GsBoolConfig(
        '启用今日老公',
        '开启后可使用「今日老公」「今日异环老公」「今日战双老公」「今日终末地老公」'
        '「今日白银之城老公」，每个游戏各自一个池子；关闭后这些命令都不生效',
        False,
    ),
    'DailyHusbandTextTemplate': GsStrConfig(
        '今日老公文字模板',
        '今日老公（鸣潮）的文字说明模板，可用变量：{name} 角色名，{role_id} 数字 ID',
        '你今天的老公是{name}',
    ),
    # 其余游戏的老公素材完全来自用户上传，文案各自独立，便于按作品调整措辞。
    'DailyNteHusbandTextTemplate': GsStrConfig(
        '今日异环老公文字模板',
        '今日异环老公的文字说明模板，可用变量：{name} 角色名',
        '你今天的异环老公是{name}。',
    ),
    'DailyPgrHusbandTextTemplate': GsStrConfig(
        '今日战双老公文字模板',
        '今日战双老公的文字说明模板，可用变量：{name} 角色名',
        '你今天的战双老公是{name}。',
    ),
    'DailyEndfieldHusbandTextTemplate': GsStrConfig(
        '今日终末地老公文字模板',
        '今日终末地老公的文字说明模板，可用变量：{name} 角色名',
        '你今天的终末地老公是{name}。',
    ),
    'DailySilverHusbandTextTemplate': GsStrConfig(
        '今日白银之城老公文字模板',
        '今日白银之城老公的文字说明模板，可用变量：{name} 角色名',
        '你今天的白银之城老公是{name}。',
    ),
    '_DividerDailyLoli': GsDivider('今日萝莉', ''),
    'DailyLoliEnabled': GsBoolConfig(
        '启用今日萝莉',
        '开启后可使用「今日萝莉」命令；关闭后命令不生效。图片内容风险请自行承担',
        True,
    ),
    '_DividerDailyShota': GsDivider('今日正太', ''),
    'DailyShotaEnabled': GsBoolConfig(
        '启用今日正太',
        '开启后可使用「今日正太」命令；关闭后命令不生效',
        True,
    ),
    'DailyShotaTextTemplate': GsStrConfig(
        '今日正太文字模板',
        '今日正太的文字说明模板',
        '你今天的正太来啦！',
    ),
    '_DividerMasterWhitelist': GsDivider('主人权限白名单', ''),
    'DailyWifeMasterWhitelist': GsListStrConfig(
        '主人权限白名单 QQ',
        '填写 QQ 号或 openid 列表；名单内的用户在本插件内享有与主人相同的权限：'
        '指定角色免费、抢老婆不受每日次数限制、可使用 Debug 预览、'
        '可管理本群（设置本群默认游戏、拉黑/解除拉黑本群）。'
        'QQ 官方机器人不提供群主/管理员身份，官机群的管理员请加入此名单授权。'
        '只影响今日老婆插件，不改变 GsCore 全局主人名单。',
        [],
    ),
    '_DividerGroupBlock': GsDivider('拉黑群', ''),
    'DailyWifeBlockedGroups': GsListStrConfig(
        '拉黑群名单',
        '填写群标识列表（QQ 群号，或 QQ 官方机器人的 32 位 group_openid）；'
        '名单内的群在本插件内完全静默：不响应任何命令，也不抽卡、不扣积分，'
        '其它插件不受影响。群主/群管理员可在群里发送「拉黑群」加入、发送「解除拉黑群」移出。',
        [],
    ),
    '_DividerRob': GsDivider('抢夺设置', ''),
    'DailyWifeRobProtectedUsers': GsListStrConfig(
        '抢老婆/抢老公保护 QQ',
        '填写需要保护的 QQ 号列表；名单全局生效，名单中的用户不能被抢老婆或抢老公。',
        [],
    ),
    'DailyWifeRobEnabled': GsBoolConfig(
        '启用抢老婆',
        '开启后可以使用"抢老婆 @对方"抢对方当天老婆',
        True,
    ),
    'DailyWifeRobSuccessRate': GsStrConfig(
        '抢老婆/老公成功率',
        '0 到 1 之间的小数，例如 0.5 表示 50%；抢老公也复用这个成功率。'
        '所有角色对所有人默认 80 好感度，好感度最多再给 ±20% 的加减（例如基础 50% 时实际在 30%~70% 之间）',
        '0.5',
    ),
    '_DividerDailyWifeEconomy': GsDivider('好感度与积分', ''),
    'DailyWifeEconomyEnabled': GsBoolConfig(
        '启用好感度与积分',
        '关闭后不发放每日积分与好感度，抢老婆也不扣积分、不受好感度影响',
        True,
    ),
    'DailyWifeDailyPoints': GsIntConfig(
        '每日积分数',
        '每天首次「今日老婆/今日老公/今日战双老婆/今日异环老婆」发放的积分',
        20,
    ),
    'DailyWifeDailyFavor': GsIntConfig(
        '每日好感度',
        '每天首次抽取给该角色的好感度，仅对带角色名的条目生效',
        10,
    ),
    'DailyWifeRobDailyLimit': GsIntConfig(
        '抢老婆每日次数',
        '每天最多抢几次：第 1 次免费，之后每次扣积分',
        3,
    ),
    'DailyWifeRobCost': GsIntConfig(
        '抢老婆每次消耗积分',
        '第 2 次起每次抢老婆消耗的积分',
        10,
    ),
    'DailyWifeSpecifyCost': GsIntConfig(
        '指定老婆消耗积分',
        '所有人均可指定角色；主人免费，其余用户按此值扣积分',
        100,
    ),
    'DailyWifeMarryMemberCost': GsIntConfig(
        '强娶消耗积分',
        '「强娶」每次消耗的积分；主人名单免费，填 0 全部免费。积分功能关闭时不论此项均免费',
        30,
    ),
    'DailyWifeRerollCost': GsIntConfig(
        '换老婆消耗积分',
        '换老婆会直接替换当前老婆并重抽，按此值扣积分',
        10,
    ),
    'DailyWifeRobSuccessTemplate': GsStrConfig(
        '抢老婆成功文案',
        '可用变量：{name} 角色名，{role_id} 数字 ID，{target} 被抢用户 ID，{title} 条目名（老婆/鸣潮老公/异环老公……）',
        '抢老婆成功！你把对方今天的{title}{name}抢过来了！',
    ),
    'DailyHusbandRobEnabled': GsBoolConfig(
        '启用抢老公',
        '开启后可以使用“抢老公 @对方”抢对方当天老公；鸣潮/异环/战双/终末地/白银之城'
        '通用，抢的是对方当前实际持有的那一个（一人一天只有一个老公）',
        True,
    ),
    'DailyHusbandRobSuccessTemplate': GsStrConfig(
        '抢老公成功文案',
        '可用变量：{name} 角色名，{role_id} 数字 ID，{target} 被抢用户 ID，{title} 条目名（鸣潮老公/异环老公……）',
        '抢老公成功！你把对方今天的{title}{name}抢过来了！',
    ),
    'DailyLoliRobEnabled': GsBoolConfig(
        '启用抢萝莉',
        '开启后可以使用"抢萝莉 @对方"抢对方当天萝莉',
        True,
    ),
    'DailyLoliRobSuccessRate': GsStrConfig(
        '抢萝莉成功率',
        '0 到 1 之间的小数，例如 0.5 表示 50%；萝莉没有具体角色，不受好感度影响',
        '0.5',
    ),
    'DailyLoliRobSuccessTemplate': GsStrConfig(
        '抢萝莉成功文案',
        '可用变量：{name} 名称，{role_id} 图片标识，{target} 被抢用户 ID',
        '抢萝莉成功！你把对方今天的萝莉抢过来了！',
    ),
    'DailyShotaRobEnabled': GsBoolConfig(
        '启用抢正太',
        '开启后可以使用"抢正太 @对方"抢对方当天正太',
        True,
    ),
    'DailyShotaRobSuccessRate': GsStrConfig(
        '抢正太成功率',
        '0 到 1 之间的小数，例如 0.5 表示 50%；正太没有具体角色，不受好感度影响',
        '0.5',
    ),
    'DailyShotaRobSuccessTemplate': GsStrConfig(
        '抢正太成功文案',
        '可用变量：{name} 名称，{role_id} 图片标识，{target} 被抢用户 ID',
        '抢正太成功！你把对方今天的正太抢过来了！',
    ),
    '_DividerGift': GsDivider('赠送设置', ''),
    'DailyWifeGiftEnabled': GsBoolConfig(
        '启用送老婆',
        '开启后可以使用“送老婆 @对方”，对方发送“接受老婆赠送”后完成赠送',
        True,
    ),
    'DailyWifeGiftSuccessTemplate': GsStrConfig(
        '送老婆成功文案',
        '可用变量：{name} 角色名，{role_id} 数字 ID，{target} 接收用户 ID，{title} 条目名（老婆/鸣潮老公/异环老公……）',
        '你把今天的{title}{name}送给了对方！',
    ),
    'DailyHusbandGiftEnabled': GsBoolConfig(
        '启用送老公',
        '开启后可以使用“送老公 @对方”，对方发送“接受老公赠送”后完成赠送；'
        '鸣潮/异环/战双/终末地/白银之城通用，送的是你当前实际持有的那一个',
        True,
    ),
    'DailyHusbandGiftSuccessTemplate': GsStrConfig(
        '送老公成功文案',
        '可用变量：{name} 角色名，{role_id} 数字 ID，{target} 接收用户 ID，{title} 条目名（鸣潮老公/异环老公……）',
        '你把今天的{title}{name}送给了对方！',
    ),
    'DailyLoliGiftEnabled': GsBoolConfig(
        '启用送萝莉',
        '开启后可以使用“送萝莉 @对方”，对方发送“接受萝莉赠送”后完成赠送',
        True,
    ),
    'DailyLoliGiftSuccessTemplate': GsStrConfig(
        '送萝莉成功文案',
        '可用变量：{name} 名称，{role_id} 图片标识，{target} 接收用户 ID',
        '你把今天的萝莉送给了对方！',
    ),
    'DailyShotaGiftEnabled': GsBoolConfig(
        '启用送正太',
        '开启后可以使用“送正太 @对方”，对方发送“接受正太赠送”后完成赠送',
        True,
    ),
    'DailyShotaGiftSuccessTemplate': GsStrConfig(
        '送正太成功文案',
        '可用变量：{name} 名称，{role_id} 图片标识，{target} 接收用户 ID',
        '你把今天的正太送给了对方！',
    ),
}

APPEARANCE_CONFIG_DEFAULT: Dict[str, GSC] = {
    'DailyWifeHelpBannerBgUpload': GsImageConfig(
        '帮助横幅图',
        '自定义「今日老婆帮助」顶部横幅图，留空或文件不存在时使用插件默认横幅',
        str(SHOW_CONFIG_PATH / 'help_banner.png'),
        str(SHOW_CONFIG_PATH),
        'help_banner',
        'png',
    ),
    'DailyWifeHelpBgUpload': GsImageConfig(
        '帮助背景图',
        '自定义「今日老婆帮助」整体背景图，留空或文件不存在时使用插件默认背景',
        str(SHOW_CONFIG_PATH / 'help_bg.png'),
        str(SHOW_CONFIG_PATH),
        'help_bg',
        'png',
    ),
    'DailyWifeHelpIconUpload': GsImageConfig(
        '帮助头像',
        '自定义「今日老婆帮助」左上角头像，建议使用方形图片',
        str(SHOW_CONFIG_PATH / 'help_icon.png'),
        str(SHOW_CONFIG_PATH),
        'help_icon',
        'png',
    ),
    'DailyWifeHelpStyle': GsIntConfig(
        '帮助图风格',
        '控制帮助图整体配色：1=二次元风格（立绘横幅+渐变分类条），2=手绘风格（柔和手绘底+爱心分类条）。默认 2',
        2,
        2,
        options=[1, 2],
    ),
    'DailyWifeHelpColumn': GsIntConfig(
        '帮助图宽度(每行列数)',
        '控制帮助图一行放几条命令：4 更紧凑，3 留白更多。数值越大画布越宽；上限 5，超过会溢出画布',
        3,
        5,
    ),
}

# 第 3 页：QQ 机器人配置
#
# 该页承载「QQ 官方机器人模式」的全局总开关与其所需的素材图床参数。QQ 官方机器人
# 无法直接下发图片二进制，只能下发带图片链接的 Markdown，因此开启后必须先把结果图
# 上传到 QQ 开放平台的「素材管理」图库，再以 ``qqbot-media://`` 引用发送。
#
# 总开关默认关闭：关闭时本页其余项均不参与运行，插件继续以 ``base64://`` 图片段走
# 普通个人账号（OB11）协议发送。
QQ_BOT_CONFIG_DEFAULT: Dict[str, GSC] = {
    'DailyWifeQqBotMode': GsBoolConfig(
        '是否开启QQ机器人模式',
        '全局总开关。开启后走 QQ 官方机器人模式：结果图上传到 QQ 开放平台的素材图库，'
        '再以 Markdown 艾特触发者发送；关闭后走普通个人账号（OB11）协议发送，'
        '本页其余配置项均不生效',
        False,
    ),
    '_DividerQqBotMedia': GsDivider('QQ 官方素材图床', ''),
    'DailyWifeQqBotMediaEnabled': GsBoolConfig(
        '启用 QQ 素材图床',
        '开启后结果图上传到 QQ 开放平台的「素材管理」，用平台返回的 qqbot-media:// 引用写进 Markdown，'
        '不需要自建公网图床。'
        '平台限制单机器人 100 张有效素材，超出会被拒绝，故本插件会自动清理最久未用的素材',
        False,
    ),
    'DailyWifeQqBotMediaAppId': GsStrConfig(
        '机器人 AppID',
        '开放平台管理端里该机器人的 AppID，用于换取 access_token（每个 AppID 各算 100 张配额）',
        '',
    ),
    'DailyWifeQqBotMediaAppSecret': GsStrConfig(
        '机器人 AppSecret',
        '与 AppID 配套的 ClientSecret，仅保存在本机运行配置中，切勿泄露',
        '',
        secret=True,
    ),
    'DailyWifeQqBotMediaApiBase': GsStrConfig(
        '素材接口基址',
        '默认 https://api.bot.qq.com；开放平台若调整域名或走测试环境时改这里',
        'https://api.bot.qq.com',
    ),
    '_DividerQqBotMediaQuota': GsDivider('素材配额与清理', ''),
    'DailyWifeQqBotMediaQuota': GsIntConfig(
        '素材数量上限(张)',
        '平台硬上限 100 张，填更大的值按 100 生效。用于在配额吃紧前主动清理，而不是等到被平台拒绝',
        100,
        100,
    ),
    'DailyWifeQqBotMediaReserve': GsIntConfig(
        '预留配额(张)',
        '始终空出几张不用，方便你在开放平台手动上传素材；'
        '有效素材达到「上限 − 预留」时，插件会删除最久未被引用的素材再上传',
        10,
        100,
    ),
    '_DividerQqBotMeme': GsDivider('摸头表情包', ''),
    'DailyWifeMemeGeneratorUrl': GsStrConfig(
        '表情包后端地址',
        '「摸头 / 群友摸头」命令所用的 meme-generator 后端地址，留空则摸头不可用。'
        '只填写自己信任的后端：头像会上传到该地址生成表情包',
        '',
    ),
}
