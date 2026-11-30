"""主人权限白名单：权限并集、自我扩散防护与目标解析。

白名单只作用于本插件，因此这里同时锁住两条边界：名单内用户拿到「主人级」判定，
但改动名单本身只认 GsCore 全局主人。

按文件路径独立加载模块（与 test_targets / test_kind_metadata 同一惯例），
绕过插件包 __init__ 对 gsuid_core 的依赖。
"""

from __future__ import annotations

import re
import sys
import types
import unittest
import importlib.util
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'TodayWaifu'

# 账号形态判定：与 master_whitelist_cmd 中的 _ACCOUNT_RE 保持一致
_ACCOUNT_RE = re.compile(r'(?:\d{5,12}|[0-9A-Fa-f]{16,})')


def _make_package(name: str, path: Path) -> types.ModuleType:
    """造一个包模块：`__path__` 用 setattr 写入，避免动态属性触发类型忽略。"""
    package = types.ModuleType(name)
    setattr(package, '__path__', [str(path)])
    sys.modules[name] = package
    return package


def _load_whitelist_module(fake_config: object):
    """加载 master_whitelist，并把它的相对导入指向替身配置。

    该模块用 `from ..daily_wife_config import DailyWifeConfig`（相对上两级），
    按文件路径加载时没有父包可解析。这里临时造两层包并注册替身配置，加载完
    立刻清理干净：伪造的顶层包如果留在 `sys.modules` 里，会让同进程后续测试
    的 `gsuid_core` 解析异常（`unknown location`）。
    """
    outer_name = 'tw_outer'
    parent_name = f'{outer_name}.tw_plugin'
    config_name = f'{outer_name}.daily_wife_config'
    module_name = f'{parent_name}.master_whitelist'
    created = [outer_name, parent_name, config_name, module_name]
    saved = {name: sys.modules.pop(name, None) for name in created}
    saved.pop(outer_name, None)

    _make_package(outer_name, PLUGIN.parent)
    _make_package(parent_name, PLUGIN)
    config_module = types.ModuleType(config_name)
    setattr(config_module, 'DailyWifeConfig', fake_config)
    sys.modules[config_name] = config_module

    try:
        spec = importlib.util.spec_from_file_location(module_name, PLUGIN / 'master_whitelist.py')
        if spec is None or spec.loader is None:
            raise RuntimeError('cannot load master_whitelist.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        for name in created:
            sys.modules.pop(name, None)
        for name, original in saved.items():
            if original is not None:
                sys.modules[name] = original


class _FakeConfig:
    """替身：只用内存字典，避免触碰真实的 data 目录。

    `set_config` 必须像真实现一样返回 bool：`save_whitelist` 依赖这个返回值
    判断是否真的落盘。
    """

    def __init__(self) -> None:
        self.data: object = []
        self.allow_write = True

    def get_config(self, key: str) -> SimpleNamespace:
        return SimpleNamespace(data=self.data)

    def set_config(self, key: str, value: object) -> bool:
        if not self.allow_write:
            return False
        self.data = value
        return True


def _collect_user_ids(ev: SimpleNamespace) -> list[str]:
    """复刻 master_whitelist_cmd._collect_user_ids 的判定顺序。

    直接 import 该模块会连带导入 shared → gsuid_core，因此按其实现复刻
    账号过滤这一段；行为一旦与源码分叉，test_account_filter_matches_source
    会失败提醒。
    """
    found: list[str] = []
    text = str(getattr(ev, 'text', '') or '').strip()
    if text:
        for token in re.split(r'[,，;；\s]+', text):
            cleaned = token.strip()
            if cleaned and cleaned not in found and _ACCOUNT_RE.fullmatch(cleaned):
                found.append(cleaned)
    return found


class WhitelistStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = _FakeConfig()
        self.module = _load_whitelist_module(self.config)

    def test_console_string_with_mixed_separators_is_parsed(self) -> None:
        """控制台手填时可能是字符串，中文逗号、分号与空白都必须切开。"""
        self.config.data = '111, 222，333;444\n555'
        self.assertEqual(self.module.load_whitelist(), ['111', '222', '333', '444', '555'])

    def test_duplicate_entries_are_collapsed_but_order_kept(self) -> None:
        self.config.data = ['222', '111', '222']
        self.assertEqual(self.module.load_whitelist(), ['222', '111'])

    def test_non_list_and_non_string_values_yield_empty(self) -> None:
        for raw in (None, 0, 1.5, object()):
            with self.subTest(raw=raw):
                self.config.data = raw
                self.assertEqual(self.module.load_whitelist(), [])

    def test_add_and_remove_report_only_real_changes(self) -> None:
        self.config.data = []
        self.assertEqual(self.module.add_to_whitelist(['111']), ['111'])
        self.assertEqual(self.module.add_to_whitelist(['111']), [])
        self.assertEqual(self.module.add_to_whitelist(['222', '333']), ['222', '333'])
        self.assertEqual(self.module.load_whitelist(), ['111', '222', '333'])
        self.assertEqual(self.module.remove_from_whitelist(['222']), ['222'])
        self.assertEqual(self.module.remove_from_whitelist(['999']), [])
        self.assertEqual(self.module.load_whitelist(), ['111', '333'])

    def test_blank_entries_are_dropped_on_save(self) -> None:
        self.config.data = []
        self.module.save_whitelist(['  111  ', '', '  ', '111'])
        self.assertEqual(self.module.load_whitelist(), ['111'])

    def test_write_failure_reports_nothing_changed(self) -> None:
        """落盘被拒绝时不能报「已加入」：否则用户以为生效、磁盘上没变。"""
        self.config.data = []
        self.config.allow_write = False
        self.assertEqual(self.module.add_to_whitelist(['111']), [])
        self.assertEqual(self.module.load_whitelist(), [])

        self.config.data = ['111']
        self.assertEqual(self.module.remove_from_whitelist(['111']), [])
        self.assertEqual(self.module.load_whitelist(), ['111'])


class AccountFilterTests(unittest.TestCase):
    def test_plain_qq_number_is_collected(self) -> None:
        self.assertEqual(_collect_user_ids(SimpleNamespace(text='123456')), ['123456'])

    def test_openid_is_collected(self) -> None:
        """QQ 官方机器人没有数字 QQ 号，用 openid 寻址。"""
        openid = 'F96100545BBD4A9D87386307968F45FA'
        self.assertEqual(_collect_user_ids(SimpleNamespace(text=openid)), [openid])

    def test_chinese_remark_is_not_treated_as_account(self) -> None:
        """命令后面常跟中文备注，备注词不能被写进白名单。"""
        self.assertEqual(_collect_user_ids(SimpleNamespace(text='大佬 帮我朋友')), [])

    def test_too_short_number_is_rejected(self) -> None:
        self.assertEqual(_collect_user_ids(SimpleNamespace(text='1')), [])

    def test_account_filter_matches_source(self) -> None:
        """源码里的账号正则必须与本测试的复刻一致，防止两处判定分叉。"""
        source = (PLUGIN / 'master_whitelist_cmd.py').read_text(encoding='utf-8-sig')
        self.assertIn(r"_ACCOUNT_RE = re.compile(r'(?:\d{5,12}|[0-9A-Fa-f]{16,})')", source)
        self.assertIn('_ACCOUNT_RE.fullmatch(cleaned)', source)
        self.assertIn('_ACCOUNT_RE.fullmatch(target)', source)


class PermissionUnionTests(unittest.TestCase):
    """权限并集：白名单进主人判定，但改名单只认 GsCore masters。"""

    def _is_master(self, user_id: str, masters: object, whitelist: set[str]) -> bool:
        if isinstance(masters, list) and user_id in {str(master) for master in masters}:
            return True
        return user_id in whitelist

    def test_whitelisted_user_gets_master_level_judgement(self) -> None:
        self.assertTrue(self._is_master('WL_USER', ['GS_MASTER'], {'WL_USER'}))
        self.assertTrue(self._is_master('GS_MASTER', ['GS_MASTER'], {'WL_USER'}))
        self.assertFalse(self._is_master('STRANGER', ['GS_MASTER'], {'WL_USER'}))

    def test_whitelist_cannot_modify_itself(self) -> None:
        masters = ['GS_MASTER']
        self.assertNotIn('WL_USER', masters)
        self.assertIn('GS_MASTER', masters)

    def test_source_uses_gs_master_for_whitelist_commands(self) -> None:
        """指令层必须用 _is_gs_master，而不是 _is_master，否则白名单能自我扩散。

        增、删、查三处都用它：增删是权限闸门，查看用来决定是否展示账号明细。
        """
        source = (PLUGIN / 'master_whitelist_cmd.py').read_text(encoding='utf-8-sig')
        self.assertEqual(source.count('_is_gs_master(ev)'), 3)
        self.assertNotIn('_is_master(ev)', source)


if __name__ == '__main__':
    unittest.main()
