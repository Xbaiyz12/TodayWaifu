# 每日对象类型元数据表的契约：桶名、配置键与默认文案必须单一真值源且彼此自洽。
#
# 抽卡、抢、送与配置引用守卫四条流程共用同一张类型表。这些字段原先散落在各流程代码中，
# 任一处漏改即产生两类静默故障：配置项写了却不生效（键名拼写或归属不一致），以及默认文案
# 与键对不上。d7461ab 还发现 `normal` 引用了 config_default 中不存在的键，每次取值都退化到
# 兜底分支并输出告警；因此这里逐字段锁定桶名与配置键的归属。
#
# 未知类型回退到 wife 的行文见 `test_unknown_kind_keeps_legacy_wife_fallback`：该回退是历史
# 兼容路径，一旦改为抛错，仍携带未登记类型的旧数据在升级后会直接读取失败。
import sys
import unittest
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / 'TodayWaifu' / 'kind_metadata.py'


def _load_module():
    # 以模块名登记进 sys.modules 是加载成功的必要条件：dataclass 在装饰期会回调
    # sys.modules[cls.__module__]，不登记时该查询返回 None，执行即抛 AttributeError。
    # 按文件路径独立加载则使其不依赖 gsuid_core。
    spec = importlib.util.spec_from_file_location('todaywaifu_kind_metadata', MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError('cannot load kind_metadata module')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class DailyKindMetadataTests(unittest.TestCase):
    def test_known_kinds_have_centralized_metadata(self) -> None:
        # 逐字段覆盖各类型：任一字段被改成相邻类型的值（例如把 shota 的桶写成 wives）
        # 都不会有异常，只会在运行时表现为「抽到的角色串台」，故必须在此显式核对。
        kinds = _load_module()
        self.assertEqual(
            set(kinds.DAILY_KIND_METADATA),
            {
                'wife',
                'husband',
                'nte_husband',
                'pgr_husband',
                'endfield_husband',
                'silver_husband',
                'loli',
                'shota',
                'nte',
                'pgr',
                'endfield',
                'silver',
                'normal',
            },
        )
        self.assertEqual(kinds.daily_kind_metadata('wife').bucket, 'wives')
        self.assertEqual(kinds.daily_kind_metadata('husband').title, '鸣潮老公')
        self.assertEqual(kinds.daily_kind_metadata('loli').rob_enabled_key, 'DailyLoliRobEnabled')
        self.assertEqual(kinds.daily_kind_metadata('shota').bucket, 'shotas')
        self.assertEqual(kinds.daily_kind_metadata('shota').title, '正太')
        self.assertEqual(kinds.daily_kind_metadata('shota').text_template_default, '你今天的正太来啦！')
        self.assertEqual(kinds.daily_kind_metadata('nte').bucket, 'nte_wives')
        self.assertEqual(kinds.daily_kind_metadata('nte').role_mode, 'nte')
        self.assertEqual(kinds.daily_kind_metadata('pgr').bucket, 'pgr_wives')
        self.assertEqual(kinds.daily_kind_metadata('pgr').text_template_key, 'DailyWifePgrTextTemplate')
        # 终末地与白银之城没有官方图源，素材全来自用户上传；文案键必须与 config_default 对齐，
        # 写错只会静默回落到兜底文案，用户看不出配置没生效
        self.assertEqual(kinds.daily_kind_metadata('endfield').bucket, 'endfield_wives')
        self.assertEqual(kinds.daily_kind_metadata('endfield').role_mode, 'endfield')
        self.assertEqual(kinds.daily_kind_metadata('endfield').text_template_key, 'DailyWifeEndfieldTextTemplate')
        self.assertEqual(kinds.daily_kind_metadata('silver').bucket, 'silver_wives')
        self.assertEqual(kinds.daily_kind_metadata('silver').role_mode, 'silver')
        self.assertEqual(kinds.daily_kind_metadata('silver').text_template_key, 'DailyWifeSilverTextTemplate')
        # 二者没有角色 ID 对照表，因此不能登记抢/送配置键，否则会读到不存在的配置项
        for kind in ('endfield', 'silver'):
            self.assertEqual(kinds.daily_kind_metadata(kind).rob_enabled_key, '')
            self.assertEqual(kinds.daily_kind_metadata(kind).gift_enabled_key, '')
        self.assertEqual(kinds.daily_kind_metadata('normal').bucket, 'normal_wives')
        self.assertEqual(kinds.daily_kind_metadata('normal').role_mode, 'normal')
        self.assertEqual(kinds.daily_kind_metadata('normal').text_template_key, 'DailyWifeNormalTextTemplate')
        # 五个老公池共用一份抢/送文案配置，默认文案因此用 {title} 占位而不是写死游戏名：
        # 写死的话，用户清空配置后所有池都会显示「鸣潮老公」，与他实际抢到的池子不符。
        self.assertEqual(
            kinds.daily_kind_metadata('husband').gift_success_default,
            '你把今天的{title}{name}送给了对方！',
        )

    def test_every_game_has_an_isolated_husband_kind(self) -> None:
        # 老公按游戏分池：桶名、展示名、角色模式与文案键都必须各不相同，
        # 任一项重复都会让某个游戏的老公与他人的记录串台。
        kinds = _load_module()
        for game, kind in kinds.HUSBAND_GAME_MODES.items():
            metadata = kinds.daily_kind_metadata(kind)
            self.assertEqual(metadata.role_mode, kind, game)
            self.assertIn(game, metadata.title, game)
            self.assertIn('老公', metadata.title, game)
        buckets = {kinds.daily_kind_metadata(kind).bucket for kind in kinds.DAILY_HUSBAND_KINDS}
        self.assertEqual(len(buckets), len(kinds.DAILY_HUSBAND_KINDS))
        templates = {kinds.daily_kind_metadata(kind).text_template_key for kind in kinds.DAILY_HUSBAND_KINDS}
        self.assertEqual(len(templates), len(kinds.DAILY_HUSBAND_KINDS))
        # 五个老公池共用同一组抢/送配置：玩家开的是「抢老公」这件事，不是某个作品。
        # 默认文案用 {title} 占位，由渲染时填入具体池名（鸣潮老公/异环老公……），
        # 这样共用键与「每池文案不同」不再矛盾。
        rob_keys = {kinds.daily_kind_metadata(kind).rob_enabled_key for kind in kinds.DAILY_HUSBAND_KINDS}
        gift_keys = {kinds.daily_kind_metadata(kind).gift_enabled_key for kind in kinds.DAILY_HUSBAND_KINDS}
        self.assertEqual(rob_keys, {'DailyHusbandRobEnabled'})
        self.assertEqual(gift_keys, {'DailyHusbandGiftEnabled'})
        for kind in kinds.DAILY_HUSBAND_KINDS:
            metadata = kinds.daily_kind_metadata(kind)
            self.assertIn('{title}', metadata.rob_success_default, kind)
            self.assertIn('{title}', metadata.gift_success_default, kind)

    def test_husband_game_labels_round_trip(self) -> None:
        kinds = _load_module()
        for game in kinds.HUSBAND_GAME_MODES:
            self.assertEqual(kinds.husband_game_label(kinds.husband_mode(game)), game)
            self.assertEqual(kinds.husband_mode(game), kinds.HUSBAND_GAME_MODES[game])
        # 未知写法按鸣潮处理，与 daily_kind_metadata 的回落策略一致
        self.assertEqual(kinds.husband_mode('不存在的游戏'), 'husband')

    def test_unknown_kind_keeps_legacy_wife_fallback(self) -> None:
        # 返回同一对象（is 而非 ==）而非等价副本：调用方可能依赖恒等性做缓存或比较，
        # 且回退必须是既有记录可读的历史兼容路径，不得改为抛错。
        kinds = _load_module()
        self.assertIs(kinds.daily_kind_metadata('unknown'), kinds.DAILY_KIND_METADATA['wife'])

    def test_metadata_includes_templates_and_config_keys(self) -> None:
        # 萝莉与正太都填有抢/送配置键，其键名必须与 config_default 中的实际键名逐字一致：
        # 键名写错不会报错，只会让 `_rob_enabled` / `_gift_enabled` 落到配置兜底值，
        # 开关随之静默失效。
        kinds = _load_module()
        loli = kinds.daily_kind_metadata('loli')
        self.assertEqual(loli.rob_success_rate_key, 'DailyLoliRobSuccessRate')
        self.assertEqual(loli.rob_success_default, '抢萝莉成功！你把对方今天的萝莉抢过来了！')
        self.assertEqual(loli.gift_enabled_key, 'DailyLoliGiftEnabled')
        self.assertEqual(loli.gift_success_key, 'DailyLoliGiftSuccessTemplate')
        shota = kinds.daily_kind_metadata('shota')
        self.assertEqual(shota.rob_enabled_key, 'DailyShotaRobEnabled')
        self.assertEqual(shota.gift_enabled_key, 'DailyShotaGiftEnabled')
        self.assertEqual(shota.rob_success_default, '抢正太成功！你把对方今天的正太抢过来了！')
        self.assertEqual(shota.gift_success_default, '你把今天的正太送给了对方！')


if __name__ == '__main__':
    unittest.main()
