"""官机识别与「发不出去的图」的兜底契约。

线上故障：AstrBot 的 gscore 适配器上报的 bot_id 是平台名 ``qq_official``，而插件的
白名单只有 ``qqgroup``/``qqguild``（GsCore 自带官方 bot 的写法）。判定恒为假，于是：

1. 图片按野机的 30MB 上限原样 base64 下发，官机上传接口对 ≥10MB 一律 400 拒绝；
2. 被拒后适配器重试 5 次、白等 60 秒，且它是串行消费 WS 下行帧，同批排在后面的文字
   回复一起被堵住——用户看到的就是「发指令很久没反应，甚至没回复」。

本文件锁三件事：前缀识别（含 ``qq_official`` 变体）、官机压缩目标低于拒收边界、
压不进上限的图直接放弃并让文字照常发出。全部用 AST 抽原文实现执行，不写替身逻辑。
"""

from __future__ import annotations

import ast
import asyncio
import unittest
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SENDERS = ROOT / 'TodayWaifu' / 'senders.py'
OFFICIAL = ROOT / 'TodayWaifu' / 'qq_official.py'
MB = 1024 * 1024


def _picked(path: Path, function_names: set[str], constant_names: set[str]) -> list[ast.stmt]:
    tree = ast.parse(path.read_text(encoding='utf-8'))
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if targets & constant_names:
                body.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in function_names:
            body.append(node)
    return body


async def _run_blocking(func: object, *args: object) -> object:
    """替身 `run_blocking`：直接调用，不建线程池。"""
    return func(*args)  # type: ignore[operator]


class _Logger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str) -> None:
        self.warnings.append(message)


def _load() -> dict[str, object]:
    namespace: dict[str, object] = {
        'run_blocking': _run_blocking,
        # 压缩原样返回，模拟「动图 / 超 4000 万像素 / 解码失败」这几类压不动的图
        '_shrink_image_sync': lambda image, limit=None: image,
        '_cfg_int': lambda key, default=0, minimum=0: default,
        'LOG_PREFIX': '[测试]',
        'logger': _Logger(),
    }
    for path, functions, constants in (
        (
            OFFICIAL,
            {'_official_platform_name', '_is_official_qq_bot', '_is_official_qq_event'},
            {'QQ_OFFICIAL_BOT_IDS', 'QQ_OFFICIAL_BOT_ID_PREFIX'},
        ),
        (
            SENDERS,
            {'_is_official_bot', '_shrink_limit_bytes', '_fit_channel_image'},
            {'WILD_IMAGE_MAX_BYTES', 'OFFICIAL_IMAGE_MAX_BYTES', 'OFFICIAL_IMAGE_TARGET_BYTES'},
        ),
    ):
        body = _picked(path, functions, constants)
        module = ast.fix_missing_locations(ast.Module(body=body, type_ignores=[]))
        exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102 - 只执行抽出的纯函数
    return namespace


NS = _load()


def _bot(real_bot_id: str, bot_id: str = '') -> SimpleNamespace:
    return SimpleNamespace(ev=SimpleNamespace(real_bot_id=real_bot_id, bot_id=bot_id))


class OfficialBotRecognitionTests(unittest.TestCase):
    def test_astrbot_adapter_bot_id_is_recognized(self) -> None:
        # 回归点：适配器填的就是平台名，漏掉它等于全部官机专用逻辑失效
        self.assertTrue(NS['_is_official_qq_bot'](_bot('qq_official')))
        self.assertTrue(NS['_is_official_qq_bot'](_bot('', 'qq_official')))
        self.assertTrue(NS['_is_official_qq_bot'](_bot('qq_official_webhook')))

    def test_gscore_native_ids_still_recognized(self) -> None:
        # 老部署（GsCore 自带官方 bot）不能被这次修复弄坏
        self.assertTrue(NS['_is_official_qq_bot'](_bot('qqgroup:12345')))
        self.assertTrue(NS['_is_official_qq_bot'](_bot('qqguild:99')))

    def test_unknown_variants_match_by_prefix(self) -> None:
        # 新平台后缀不必逐项登记：前缀相同即视为官机
        self.assertTrue(NS['_is_official_qq_bot'](_bot('qq_official_intl:1')))

    def test_non_official_bots_are_excluded(self) -> None:
        # 野机不能误判成官机：那会把立绘白压一遍，画质白白下降
        for bot_id in ('onebot', 'onebot_v12', 'astrbot', '', 'qq_group'):
            with self.subTest(bot_id=bot_id):
                self.assertFalse(NS['_is_official_qq_bot'](_bot(bot_id)))
                self.assertFalse(NS['_is_official_qq_bot'](_bot('', bot_id)))

    def test_event_only_path_sees_all_three_fields(self) -> None:
        # 列表类命令只有 Event：适配器可能只填其一的字段上都要能认出来
        event_only = NS['_is_official_qq_event']
        self.assertTrue(event_only(SimpleNamespace(real_bot_id='qq_official', bot_id='')))
        self.assertTrue(event_only(SimpleNamespace(real_bot_id='', bot_id='qq_official')))
        self.assertTrue(event_only(SimpleNamespace(real_bot_id='', bot_id='', WS_BOT_ID='qq_official')))
        self.assertFalse(event_only(SimpleNamespace(real_bot_id='', bot_id='', WS_BOT_ID='AstrBot')))


class OfficialImageGuardTests(unittest.TestCase):
    def test_target_stays_below_the_rejection_boundary(self) -> None:
        # 平台在 10MB 处拒收，压缩目标必须留余量；两者混淆会让压在 9.9MB 的图继续失败
        self.assertLess(NS['OFFICIAL_IMAGE_TARGET_BYTES'], NS['OFFICIAL_IMAGE_MAX_BYTES'])
        self.assertEqual(NS['OFFICIAL_IMAGE_MAX_BYTES'], 10 * MB)

    def test_image_within_limit_passes_through_on_both_channels(self) -> None:
        image = b'x' * (5 * MB)
        fit = NS['_fit_channel_image']
        self.assertEqual(asyncio.run(fit(image, _bot('qq_official'))), image)
        self.assertEqual(asyncio.run(fit(image, _bot('onebot'))), image)

    def test_unshrinkable_oversized_image_is_dropped_on_official_channel(self) -> None:
        # 压不动的图交给官机只会被拒 + 重试 60 秒，宁可这一张不发
        image = b'x' * (11 * MB)
        self.assertIsNone(asyncio.run(NS['_fit_channel_image'](image, _bot('qq_official'))))

    def test_wild_channel_never_drops(self) -> None:
        # 野机 30MB 内都能发，11MB 的原图不该被吞
        image = b'x' * (11 * MB)
        self.assertEqual(asyncio.run(NS['_fit_channel_image'](image, _bot('onebot'))), image)


class SendPathUsesGuardTests(unittest.TestCase):
    def test_every_image_path_goes_through_the_guard(self) -> None:
        # 新增图片投递路径时容易直接调 _shrink_image_sync：那样官机的超限图会绕过兜底，
        # 又回到「整帧被拒 + 全群排队」的老路上。
        source = SENDERS.read_text(encoding='utf-8')
        for name in (
            '_deliver_role_image',
            '_deliver_loli_result_image',
            '_send_local_image',
            '_send_plain_member_avatar',
            '_send_member_petpet',
        ):
            start = source.index(f'async def {name}(')
            following = source.find('\nasync def ', start + 1)
            block = source[start : following if following >= 0 else None]
            with self.subTest(function=name):
                self.assertIn('_fit_channel_image(', block)


if __name__ == '__main__':
    unittest.main()
