"""发送端图片体积上限按通道取值的契约：野机 30MB、官机压到 9MB。

`senders._shrink_limit_bytes` 决定「这张图压不压」：判错通道的后果是双向的——
野机上把 9.6MB 的立绘白压一遍（用户看到的就是原图变糊），官机上却放行 20MB
导致官方上传接口直接拒收（用户看到的是发不出图，还因为重试白等 60 秒）。

官机的 9MB 不是随便取的：10MB 是平台实测的拒收边界，压到 9.9MB 这种贴线值仍会
在 base64 膨胀与网关抖动下偶发失败，故压缩目标留一成余量；真正的「能不能发」判定
仍用 `OFFICIAL_IMAGE_MAX_BYTES`（见 `test_official_bot_recognition`）。

这里用 AST 抽出相关函数与常量单独执行，避开对 gsuid_core 运行时的依赖；被抽的
`_is_official_qq_bot` 与 `QQ_OFFICIAL_BOT_IDS` 取自 qq_official.py 原文，测的是
真实判断逻辑而不是测试里另写一份替身。
"""

from __future__ import annotations

import ast
import unittest
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SENDERS = ROOT / 'TodayWaifu' / 'senders.py'
OFFICIAL = ROOT / 'TodayWaifu' / 'qq_official.py'
MB = 1024 * 1024

_OVERRIDE: dict[str, int] = {}


def _cfg_int(key: str, default: int = 0, minimum: int = 0) -> int:
    return max(minimum, _OVERRIDE.get(key, default))


def _picked(path: Path, function_names: set[str], constant_names: set[str]) -> list[ast.stmt]:
    tree = ast.parse(path.read_text(encoding='utf-8'))
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if targets & constant_names:
                body.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in function_names:
            body.append(node)
    return body


def _load() -> dict[str, object]:
    namespace: dict[str, object] = {'_cfg_int': _cfg_int}
    for path, functions, constants in (
        (
            OFFICIAL,
            {'_official_platform_name', '_is_official_qq_bot'},
            {'QQ_OFFICIAL_BOT_IDS', 'QQ_OFFICIAL_BOT_ID_PREFIX'},
        ),
        (
            SENDERS,
            {'_is_official_bot', '_shrink_limit_bytes'},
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


class ShrinkChannelLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        _OVERRIDE.clear()

    def test_wild_bot_gets_thirty_megabytes(self) -> None:
        # 协议端（onebot）实测 30MB 仍能稳定发出，低于此值的图不该被压
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('onebot', '255602223')), 30 * MB)

    def test_official_bot_gets_nine_megabytes(self) -> None:
        # 10MB 是平台拒收边界，压缩目标留一成余量，避免压到 9.9MB 后仍被网关判超
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('qqgroup:123456', 'qq_official')), 9 * MB)
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('qq_official', '')), 9 * MB)
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('', 'qq_official')), 9 * MB)
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('qq_official_webhook', '')), 9 * MB)

    def test_missing_bot_falls_back_to_wild(self) -> None:
        # 预热等后台路径拿不到 Bot，按野机处理（宁可少压，不可误判成官机后白压）
        self.assertEqual(NS['_shrink_limit_bytes'](None), 30 * MB)

    def test_override_only_tightens(self) -> None:
        _OVERRIDE['DailyWifeImageMaxSizeMB'] = 5
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('onebot')), 5 * MB)
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('qqgroup:1')), 5 * MB)

        _OVERRIDE['DailyWifeImageMaxSizeMB'] = 40
        # 配置调大不能突破通道上限：官机仍是 9MB，野机仍是 30MB
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('onebot')), 30 * MB)
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('qqgroup:1')), 9 * MB)

    def test_zero_override_means_auto(self) -> None:
        # 0 是「按通道自动」的约定写法，不能理解成「不限制体积」
        _OVERRIDE['DailyWifeImageMaxSizeMB'] = 0
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('qqgroup:1')), 9 * MB)
        self.assertEqual(NS['_shrink_limit_bytes'](_bot('onebot')), 30 * MB)


if __name__ == '__main__':
    unittest.main()
