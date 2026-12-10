"""官机下发图链路的降级行为。

QQ 官方机器人不接受裸图片段，只能「素材库上传 + Markdown」；且单张有 10MB 硬上限。
四条发图路径（审核通知、自定义角色列表、萝莉列表、帮助图）各自独立实现，任一条漏掉
通道压缩就会表现为：适配器重试 5 次、阻塞下行 60 秒，用户看到的是「发了命令没反应」。

这些是行为断言而不是源码文本匹配：`assertIn('_fit_channel_image', source)` 只能证明
这行字还在，证明不了参数与降级分支走对了。
"""

from __future__ import annotations

import ast
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
REVIEW_PATH = ROOT / 'TodayWaifu' / 'review.py'
HELP_PATH = ROOT / 'TodayWaifu' / 'help.py'
CUSTOM_PATH = ROOT / 'TodayWaifu' / 'custom_role.py'
LOLI_PATH = ROOT / 'TodayWaifu' / 'loli.py'

# 与 constants.OFFICIAL_LIST_IMAGE_LIMIT 保持一致；测试里另有一条断言锁住两者相等
LIST_LIMIT = 10


def _extract(path: Path, name: str, namespace: dict[str, object]) -> object:
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.Module(body=[future, node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), namespace)  # noqa: S102
    return namespace[name]


_TEMP_ROOT = tempfile.TemporaryDirectory(prefix='tw_official_channel_')


def _temp_files(count: int) -> list[Path]:
    """建临时 PNG；统一放在模块级临时目录里，进程退出即整目录删除。

    早先用 `NamedTemporaryFile(delete=False)` 且从不清理，在 `gettempdir()` 指向
    当前目录的环境里会往仓库根堆 `tmp*.png`，跑一次测试留一堆垃圾。
    """
    root = Path(_TEMP_ROOT.name)
    paths: list[Path] = []
    for index in range(count):
        path = root / f'probe_{index}.png'
        path.write_bytes(b'\x89PNG\r\n\x1a\n')
        paths.append(path)
    return paths


def _inline_run_blocking(func: object, *args: object, **kwargs: object) -> object:
    return func(*args, **kwargs)  # type: ignore[operator]


async def _async_run_blocking(func: object, *args: object, **kwargs: object) -> object:
    """`run_blocking` 在真实代码里是 `await run_blocking(fn, ...)`，替身必须可等待。"""
    return func(*args, **kwargs)  # type: ignore[operator]


def _passthrough_decorator(*args: object, **kwargs: object):
    """`@sv.on_fullmatch(...)` 的替身：原样返回被装饰的函数，不做注册。"""

    def _wrap(func: object) -> object:
        return func

    return _wrap


class ReviewNoticeChannelTests(unittest.IsolatedAsyncioTestCase):
    """审核通知：压不进通道上限的那张图不能发，否则整条通知被适配器拖死。"""

    def _namespace(self, fit: object, send_to: AsyncMock) -> dict[str, object]:
        namespace: dict[str, object] = {
            'Path': Path,
            'Bot': object,
            'str': str,
            'logger': Mock(),
            'LOG_PREFIX': '[TodayWaifu]',
            '_send_to': send_to,
            '_notice_text': lambda item: '待审通知',
            '_update_item': AsyncMock(),
            '_fit_image_message_from_path': fit,
        }
        _extract(REVIEW_PATH, 'send_review_notice', namespace)
        return namespace

    async def test_all_images_over_limit_returns_error_and_sends_none(self) -> None:
        paths = _temp_files(2)
        send_to = AsyncMock(return_value='mid')
        namespace = self._namespace(AsyncMock(return_value=None), send_to)
        item = {'id': 7, 'review_type': 'group', 'review_id': '100', 'images': [str(p) for p in paths]}

        error = await namespace['send_review_notice'](object(), item)

        self.assertIn('没能发到审核目标', error)
        # 只发过那条文本通知，没有任何一张图被塞进发送队列
        self.assertEqual(send_to.await_count, 1)

    async def test_partially_sent_batch_warns_about_the_missing_ones(self) -> None:
        paths = _temp_files(2)

        async def fit(path: Path, bot: object) -> str | None:
            # 第一张能发，第二张压不进上限
            return 'IMAGE' if path == paths[0] else None

        send_to = AsyncMock(return_value='mid')
        namespace = self._namespace(fit, send_to)
        item = {'id': 7, 'review_type': 'group', 'review_id': '100', 'images': [str(p) for p in paths]}

        error = await namespace['send_review_notice'](object(), item)

        self.assertIsNone(error)
        contents = [call.args[2] for call in send_to.await_args_list]
        self.assertIn('IMAGE', contents)
        warning = [text for text in contents if isinstance(text, str) and '未能发出' in text]
        self.assertEqual(len(warning), 1)
        self.assertIn('1 张图片未能发出（共 2 张）', warning[0])


class HelpImageChannelTests(unittest.IsolatedAsyncioTestCase):
    """帮助图是整张位图，同样要过通道判定。"""

    def _namespace(self, fitted: object) -> tuple[dict[str, object], dict[str, object]]:
        icon = _temp_files(1)[0]
        rendered = _temp_files(1)[0]
        mocks: dict[str, object] = {
            'safe_send': AsyncMock(return_value=['已回复']),
            'image_message': AsyncMock(return_value='IMAGE'),
            'render': AsyncMock(return_value=str(rendered)),
        }
        namespace: dict[str, object] = {
            'int': int,
            'Path': Path,
            'logger': Mock(),
            'LOG_PREFIX': '[TodayWaifu]',
            'Bot': object,
            'Event': object,
            '_show_config_path': lambda key: None,
            'HELP_ICON_PATH': icon,
            '_help_style': lambda: 2,
            'resolve_style_path': lambda style: icon.parent,
            '_help_column': lambda: 3,
            '_help_cache_key': lambda *args: 'cache-key',
            '_HELP_CACHE': {},
            '_render_help': mocks['render'],
            'run_blocking': _async_run_blocking,
            'read_file_bytes_cached': lambda path: b'help-image-bytes',
            '_fit_channel_image': AsyncMock(return_value=fitted),
            '_image_message': mocks['image_message'],
            '_safe_send': mocks['safe_send'],
            # 处理器上的 @help_sv.on_fullmatch(...) 在 exec 时会被求值，替身直接放行
            'help_sv': SimpleNamespace(on_fullmatch=_passthrough_decorator),
        }
        _extract(HELP_PATH, 'daily_wife_help', namespace)
        return namespace, mocks

    async def test_over_limit_help_image_reports_instead_of_sending(self) -> None:
        namespace, mocks = self._namespace(None)
        ev = SimpleNamespace(user_pm=6, group_id='100', user_id='1', bot_id='onebot')

        result = await namespace['daily_wife_help'](object(), ev)

        self.assertEqual(result, ['已回复'])
        sent = mocks['safe_send'].await_args.args[1]
        self.assertIn('体积上限', sent)
        # 不能退回「直接塞图片段」的老路
        mocks['image_message'].assert_not_awaited()

    async def test_fitted_help_image_is_sent_as_message(self) -> None:
        namespace, mocks = self._namespace(b'compressed')
        ev = SimpleNamespace(user_pm=6, group_id='100', user_id='1', bot_id='onebot')

        await namespace['daily_wife_help'](object(), ev)

        mocks['image_message'].assert_awaited_once_with(b'compressed')
        self.assertEqual(mocks['safe_send'].await_args.args[1], 'IMAGE')


class CustomRoleListChannelTests(unittest.IsolatedAsyncioTestCase):
    """自定义角色图片列表：官机逐张发、超限只列 ID；非官机仍走合并转发。"""

    def _namespace(
        self,
        images: list[tuple[str, str]],
        official: bool,
    ) -> tuple[dict[str, object], dict[str, object]]:
        mocks: dict[str, object] = {
            'send_role_image': AsyncMock(),
            'safe_send': AsyncMock(return_value=['已回复']),
            'image_message_from_path': AsyncMock(return_value='IMAGE'),
        }
        namespace: dict[str, object] = {
            'Path': Path,
            'str': str,
            'list': list,
            'Bot': object,
            'Event': object,
            'Message': object,
            'RoleCandidate': lambda **kwargs: SimpleNamespace(**kwargs),
            'MessageSegment': SimpleNamespace(node=lambda nodes: ('node', nodes)),
            'logger': Mock(),
            'LOG_PREFIX': '[TodayWaifu]',
            'OFFICIAL_LIST_IMAGE_LIMIT': LIST_LIMIT,
            '_qq_bot_mode_enabled': lambda: official,
            '_is_official_qq_event': lambda ev: official,
            'custom_role_target': lambda key: SimpleNamespace(
                key=key,
                title='老婆',
                delete_image_words=('删除老婆图片',),
            ),
            '_clean_upload_role_name': lambda text, strip_wife_suffix=False: '今汐',
            'run_blocking': _async_run_blocking,
            'help_sv': SimpleNamespace(on_fullmatch=_passthrough_decorator),
            'daily_subcommand_sv': SimpleNamespace(on_fullmatch=_passthrough_decorator),
            '_custom_role_image_entries': lambda name, key: ('id1', name, images),
            '_send_role_image': mocks['send_role_image'],
            '_image_message_from_path': mocks['image_message_from_path'],
            '_shrink_limit_bytes': lambda bot: 1024,
            '_safe_send': mocks['safe_send'],
        }
        _extract(CUSTOM_PATH, '_send_custom_wife_image_list', namespace)
        return namespace, mocks

    async def test_official_mode_sends_one_by_one_and_lists_the_overflow(self) -> None:
        paths = _temp_files(LIST_LIMIT + 2)
        images = [(f'hash{index}', str(path)) for index, path in enumerate(paths)]
        namespace, mocks = self._namespace(images, official=True)
        ev = SimpleNamespace(text='查看老婆图片 今汐', user_id='1', group_id='100', bot_id='qqgroup:1')

        await namespace['_send_custom_wife_image_list'](object(), ev, target='wife')

        # 逐张发：官机没有合并转发，走 node 会整条丢失
        self.assertEqual(mocks['send_role_image'].await_count, LIST_LIMIT)
        text = mocks['safe_send'].await_args.args[1]
        self.assertIn('其余 2 张只列 ID', text)
        self.assertIn('hash10', text)
        self.assertIn('hash11', text)
        self.assertNotIn('hash0', text)  # 已随图发出的不再重复列 ID

    async def test_non_official_mode_keeps_merged_forward(self) -> None:
        paths = _temp_files(2)
        images = [(f'hash{index}', str(path)) for index, path in enumerate(paths)]
        namespace, mocks = self._namespace(images, official=False)
        ev = SimpleNamespace(text='查看老婆图片 今汐', user_id='1', group_id='100', bot_id='onebot')

        await namespace['_send_custom_wife_image_list'](object(), ev, target='wife')

        mocks['send_role_image'].assert_not_awaited()
        payload = mocks['safe_send'].await_args.args[1]
        self.assertEqual(payload[0], 'node')
        # 2 张图各配一条 ID 文案，外加末尾的删除用法提示
        self.assertEqual(len(payload[1]), 5)
        self.assertIn('删除其中几张', payload[1][-1])


class LoliListChannelTests(unittest.IsolatedAsyncioTestCase):
    """萝莉列表与自定义角色列表同构，漏掉官机分支同样整条丢失。"""

    async def test_official_mode_sends_one_by_one(self) -> None:
        paths = _temp_files(LIST_LIMIT + 1)
        image_map = {f'hash{index}': str(path) for index, path in enumerate(paths)}
        send_image = AsyncMock()
        send_text = AsyncMock()
        namespace: dict[str, object] = {
            'Path': Path,
            'str': str,
            'Bot': object,
            'Event': object,
            'Message': object,
            'logger': Mock(),
            'LOG_PREFIX': '[TodayWaifu]',
            'OFFICIAL_LIST_IMAGE_LIMIT': LIST_LIMIT,
            '_qq_bot_mode_enabled': lambda: True,
            '_is_official_qq_event': lambda ev: True,
            'run_blocking': _async_run_blocking,
            '_loli_image_map': lambda: image_map,
            '_send_loli_result_image': send_image,
            '_send_loli_text': send_text,
        }
        _extract(LOLI_PATH, '_send_loli_image_list', namespace)
        ev = SimpleNamespace(user_id='1', group_id='100', bot_id='qqgroup:1')

        await namespace['_send_loli_image_list'](object(), ev)

        self.assertEqual(send_image.await_count, LIST_LIMIT)
        text = send_text.await_args.args[1]
        self.assertIn('其余 1 张只列 ID', text)


class ListLimitContractTests(unittest.TestCase):
    def test_limit_matches_the_constant(self) -> None:
        source = (ROOT / 'TodayWaifu' / 'constants.py').read_text(encoding='utf-8')
        marker = 'OFFICIAL_LIST_IMAGE_LIMIT'
        line = next(item for item in source.splitlines() if item.startswith(marker))
        self.assertEqual(int(line.split('=')[1].strip()), LIST_LIMIT)


if __name__ == '__main__':
    unittest.main()
