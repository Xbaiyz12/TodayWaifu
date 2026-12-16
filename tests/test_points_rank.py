"""「积分排行」的契约：本群榜只排本群成员、全服榜不依赖群名单、同分同名次、自己一定有名次。

积分表没有群维度，「本群排行」是「当前机器人的积分行 ∩ 本群成员名单」的交集——这条边界
一旦松掉，别的群的余额就会漏进本群榜单。「全服总榜」反过来不能读群名单：上榜的人可能散在
别的群，本群名单里根本没有他，按成员过滤会让总榜永远只有本群那几个人。

名次则回答「有多少人排在我前面」，同分必须同名次；把自己漏掉则会让用户查完仍不知道第几。

本文件跑真实处理器与真实排序函数（渲染层与头像抓取打桩），而不是比对源码文本。
"""

from __future__ import annotations

import ast
import sys
import time
import types
import random
import asyncio
import tempfile
import unittest
import functools
from types import SimpleNamespace
from pathlib import Path
from dataclasses import dataclass
from unittest.mock import Mock, AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / 'TodayWaifu' / 'points_rank.py'


@dataclass(frozen=True)
class RankEntry:
    """与 points_card.RankEntry 同形：测试不加载 PIL，只核对送进渲染层的字段。"""

    rank: int
    name: str
    points: int
    is_me: bool = False
    avatar: bytes | None = None


USER = '20001'
PNG = b'\x89PNG-fake'

_HANDLERS = (
    'RankRow',
    '_RANK_LIMIT',
    '_RANK_FOOTER',
    '_rank_rows',
    '_empty_hint',
    '_board_note',
    '_global_note',
    '_send_rank_image',
    '_send_points_rank',
    '_resolve_global_names',
    '_send_global_rank',
)


def _load(names: tuple[str, ...], namespace: dict[str, object]) -> dict[str, object]:
    """抽出指定函数、类与常量并去掉装饰器：装饰器依赖 gsuid_core 的 SV，测试环境没有。

    常量必须一并抽出：``_RANK_LIMIT`` 决定榜单长度，测试若另写一份 20，就等于没有
    校验「前 20 名」这个承诺。
    """
    tree = ast.parse(MODULE.read_text(encoding='utf-8-sig'))
    found: list[ast.stmt] = []
    provided: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            # 函数上的装饰器是 SV 注册，测试环境没有 core，去掉；类上的 @dataclass 必须保留，
            # 否则 RankRow 没有 __init__，构造就失败。
            node.decorator_list = []
            found.append(node)
            provided.add(node.name)
        elif isinstance(node, ast.ClassDef) and node.name in names:
            found.append(node)
            provided.add(node.name)
        elif isinstance(node, ast.Assign):
            targets = {target.id for target in node.targets if isinstance(target, ast.Name)}
            if targets & set(names):
                found.append(node)
                provided |= targets
    missing = set(names) - provided
    if missing:
        raise AssertionError(f'points_rank.py 里找不到 {sorted(missing)}')
    module = ast.Module(body=found, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(MODULE), 'exec'), namespace)  # noqa: S102
    return namespace


class RankRowsTests(unittest.TestCase):
    """排序与名次：纯函数，先钉死口径再谈格式。"""

    def setUp(self) -> None:
        self.ns = _load(
            ('RankRow', '_RANK_LIMIT', '_rank_rows', '_empty_hint', '_board_note', '_global_note'),
            {'dataclass': dataclass, '_RANK_LIMIT': 20},
        )

    def _rows(self, points: dict[str, int], names: dict[str, str]) -> list[object]:
        return self.ns['_rank_rows'](points, names)  # type: ignore[operator]

    def test_ties_share_rank_and_next_rank_counts_people_above(self) -> None:
        # 甲、乙同分：都算第 1 名；丙前面有两个人，所以是第 3 名而不是第 2 名
        rows = self._rows({'a': 300, 'b': 300, 'c': 100}, {'a': '甲', 'b': '乙', 'c': '丙'})
        self.assertEqual([(row.rank, row.points) for row in rows], [(1, 300), (1, 300), (3, 100)])

    def test_zero_and_negative_balances_do_not_make_the_board(self) -> None:
        # 0 分的人上榜只会把「有人拿到积分」这件事冲淡，负分更不该出现
        self.assertEqual(self._rows({'a': 0, 'b': -5}, {'a': '甲', 'b': '乙'}), [])

    def test_order_is_independent_of_dict_insertion_order(self) -> None:
        # 同分行的先后不能取决于数据库返回顺序：否则同一份数据两次查询给出不同名次，
        # 用户会以为自己的积分变了
        first = self._rows({'a': 100, 'b': 100}, {'a': '甲', 'b': '乙'})
        second = self._rows({'b': 100, 'a': 100}, {'b': '乙', 'a': '甲'})
        self.assertEqual([row.user_id for row in first], [row.user_id for row in second])

    def test_avatar_source_survives_into_the_row(self) -> None:
        # 头像地址要跟着行走：丢掉它，20 行的榜就只剩首字占位圆
        rows = self._rows({'a': 10}, {'a': '甲'})
        self.assertEqual(rows[0].avatar, '')
        rows = self.ns['_rank_rows']({'a': 10}, {'a': '甲'}, {'a': 'https://x/a.png'})  # type: ignore[operator]
        self.assertEqual(rows[0].avatar, 'https://x/a.png')

    def test_empty_board_points_at_the_daily_gain(self) -> None:
        text = self.ns['_empty_hint'](20)  # type: ignore[operator]
        self.assertIn('还没有人拿到积分', text)
        self.assertIn('20', text)

    def test_board_note_is_silent_when_self_is_on_the_board(self) -> None:
        rows = self._rows({'a': 300, 'b': 100}, {'a': '甲', 'b': '乙'})
        self.assertEqual(self.ns['_board_note'](rows, 'b', 20), '')  # type: ignore[operator]

    def test_board_note_gives_the_rank_when_self_is_below_the_cut(self) -> None:
        # 23 个人，自己排第 23：榜单只列前 20，但必须告诉用户自己是第几
        points = {str(index): 1000 - index for index in range(23)}
        names = {str(index): f'成员{index}' for index in range(23)}
        rows = self._rows(points, names)
        note = self.ns['_board_note'](rows, '22', 20)  # type: ignore[operator]
        self.assertIn('第 23 名', note)
        self.assertIn('978', note)

    def test_board_note_explains_how_to_get_the_first_point(self) -> None:
        note = self.ns['_board_note'](self._rows({'a': 10}, {'a': '甲'}), USER, 20)  # type: ignore[operator]
        self.assertIn('还没有积分', note)

    def test_global_note_is_silent_for_someone_already_on_the_board(self) -> None:
        self.assertEqual(self.ns['_global_note']('a', ['a', 'b'], 300, 1, 20), '')  # type: ignore[operator]

    def test_global_note_reports_the_rank_outside_the_board(self) -> None:
        note = self.ns['_global_note']('z', ['a', 'b'], 88, 25, 20)  # type: ignore[operator]
        self.assertIn('第 25 名', note)
        self.assertIn('88', note)

    def test_global_note_never_invents_a_rank_for_a_zero_balance(self) -> None:
        # 0 分不该被算成「第 N 名」：唯一能确定的是他还没上榜
        note = self.ns['_global_note']('z', ['a', 'b'], 0, 0, 20)  # type: ignore[operator]
        self.assertIn('还没有积分', note)


class RankCommandTests(unittest.IsolatedAsyncioTestCase):
    """处理器边界：私聊/关闭/空名单/库异常，以及两个榜各自的取数口径。"""

    def _build(
        self,
        *,
        members: tuple[SimpleNamespace, ...] = (),
        points: dict[str, int] | None = None,
        top: list[tuple[str, int]] | None = None,
        balance: int = 0,
        ahead: int = 0,
        economy: bool = True,
        error: Exception | None = None,
        balance_error: Exception | None = None,
        names: dict[str, str] | None = None,
    ) -> tuple[dict[str, object], dict[str, AsyncMock]]:
        send = AsyncMock(return_value=[])
        get_map = AsyncMock(side_effect=error) if error else AsyncMock(return_value=points or {})
        get_top = AsyncMock(side_effect=error) if error else AsyncMock(return_value=top or [])
        get_balance = AsyncMock(side_effect=balance_error) if balance_error else AsyncMock(return_value=balance)
        render = Mock(return_value=PNG)

        async def inline(func, *args):  # noqa: ANN001 - 替代 run_blocking，原地执行
            return func(*args)

        class FakeCoreUser:
            @staticmethod
            async def get_names_by_ids(user_ids):  # noqa: ANN001
                return dict(names or {})

        namespace = _load(
            _HANDLERS,
            {
                'dataclass': dataclass,
                'RankEntry': RankEntry,
                'asyncio': asyncio,
                'partial': functools.partial,
                'LOG_PREFIX': '[test]',
                'logger': SimpleNamespace(
                    debug=lambda *a, **k: None,
                    warning=lambda *a, **k: None,
                ),
                '_safe_send': send,
                'economy_enabled': lambda: economy,
                '_load_group_member_candidates': AsyncMock(return_value=members),
                '_user_key': lambda ev, user_id=None: str(ev.user_id if user_id is None else user_id),
                'name_from_event': lambda ev, user_id=None: '我',
                'usable_name': lambda value, user_id=None: str(value or ''),
                'placeholder_name': lambda user_id: str(user_id),
                '_get_points_map': get_map,
                '_get_top_points': get_top,
                '_get_balance': get_balance,
                '_count_users_above': AsyncMock(return_value=ahead),
                'daily_points': lambda: 20,
                'CoreUser': FakeCoreUser,
                'SQLAlchemyError': RuntimeError,
                '_resolve_member_avatar': lambda user_id, source: '',
                '_download_member_avatar': lambda url: None,
                '_fetch_avatars': AsyncMock(return_value={}),
                '_fetch_wife_background': AsyncMock(return_value=None),
                'render_rank_card': render,
                '_fit_channel_image': AsyncMock(return_value=PNG),
                '_image_message': AsyncMock(return_value='IMG'),
                'run_blocking': inline,
                'Bot': object,
                'Event': object,
            },
        )
        return namespace, {'send': send, 'get_map': get_map, 'get_top': get_top, 'render': render}

    def _event(self, group_id: str | None = '100') -> SimpleNamespace:
        return SimpleNamespace(group_id=group_id, user_id=USER, bot_id='onebot')

    def _member(self, user_id: str, name: str, avatar: str = '') -> SimpleNamespace:
        return SimpleNamespace(user_id=user_id, name=name, avatar=avatar)

    def _card_rows(self, mocks: dict[str, AsyncMock]) -> list[object]:
        return list(mocks['render'].call_args.kwargs['rows'])

    async def test_private_chat_is_refused_without_reading_members(self) -> None:
        namespace, mocks = self._build()
        await namespace['_send_points_rank'](object(), self._event(group_id=None))  # type: ignore[operator]

        mocks['get_map'].assert_not_awaited()
        self.assertIn('只能在群里用', mocks['send'].await_args.args[1])

    async def test_closed_economy_says_so_instead_of_an_empty_board(self) -> None:
        namespace, mocks = self._build(economy=False)
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        mocks['get_map'].assert_not_awaited()
        mocks['get_top'].assert_not_awaited()
        self.assertIn('已关闭', mocks['send'].await_args.args[1])

    async def test_missing_member_list_is_explained(self) -> None:
        namespace, mocks = self._build(members=())
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        mocks['get_map'].assert_not_awaited()
        self.assertIn('成员名单', mocks['send'].await_args.args[1])

    async def test_board_only_counts_current_group_members(self) -> None:
        # 只查「成员 ID + 自己」这一批：外群用户的积分行不会进入榜单
        namespace, mocks = self._build(
            members=(self._member('1', '甲'), self._member('2', '乙')),
            points={'1': 300, '2': 100},
        )
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        queried = set(mocks['get_map'].await_args.args[0])
        self.assertEqual(queried, {'1', '2', str(USER)})
        self.assertEqual([row.name for row in self._card_rows(mocks)], ['甲', '乙'])

    async def test_board_caps_at_the_configured_limit(self) -> None:
        # 30 个成员、30 条积分：卡片只拿前 20 行，多出来的不进图
        members = tuple(self._member(str(index), f'成员{index}') for index in range(30))
        points = {str(index): 1000 - index for index in range(30)}
        namespace, mocks = self._build(members=members, points=points)
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        rows = self._card_rows(mocks)
        self.assertEqual(len(rows), 20)
        self.assertEqual(rows[0].points, 1000)
        self.assertEqual(rows[-1].points, 981)
        self.assertIn('显示前 20 名', mocks['render'].call_args.kwargs['subtitle'])

    async def test_caller_is_counted_even_when_member_cache_misses_them(self) -> None:
        # 成员名单有 60 秒缓存：刚进群发第一条消息时自己可能还不在名单里，
        # 但「我第几」正是用户第一眼看的那一行
        namespace, mocks = self._build(members=(self._member('2', '乙'),), points={str(USER): 50})
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        self.assertIn(str(USER), set(mocks['get_map'].await_args.args[0]))
        self.assertTrue(any(row.is_me for row in self._card_rows(mocks)))

    async def test_database_failure_is_told_to_the_user(self) -> None:
        # 两个榜的取数函数都把库异常收敛成用户可读的 RuntimeError；处理器必须转达，
        # 否则异常冒到 SV 层会被吞成「命令无响应」
        error = RuntimeError('查询积分排行失败，请稍后再试')
        namespace, mocks = self._build(members=(self._member('1', '甲'),), error=error)
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]
        self.assertEqual(mocks['send'].await_args.args[1], str(error))

        namespace, mocks = self._build(error=error)
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]
        self.assertEqual(mocks['send'].await_args.args[1], str(error))

    async def test_empty_board_is_a_text_hint_not_a_blank_card(self) -> None:
        namespace, mocks = self._build(members=(self._member('1', '甲'),), points={})
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        mocks['render'].assert_not_called()
        self.assertIn('还没有人拿到积分', mocks['send'].await_args.args[1])

    async def test_global_board_does_not_need_the_group_member_list(self) -> None:
        # 总榜的人可能散在别的群：读本群名单会把总榜过滤成「只有本群那几个人」
        namespace, mocks = self._build(top=[('1', 300), ('2', 100)], names={'1': '甲', '2': '乙'})
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        namespace['_load_group_member_candidates'].assert_not_awaited()  # type: ignore[attr-defined]
        mocks['get_top'].assert_awaited_once_with('onebot', 20)
        self.assertEqual([row.name for row in self._card_rows(mocks)], ['甲', '乙'])

    async def test_global_board_falls_back_to_id_when_the_name_is_unknown(self) -> None:
        namespace, mocks = self._build(top=[('123456', 300)], names={})
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        self.assertEqual(self._card_rows(mocks)[0].name, '123456')

    async def test_global_board_gives_a_rank_for_someone_outside_the_top(self) -> None:
        # 不在前 20 的人也要知道自己第几：名次由「严格高于我的人数 + 1」现算
        namespace, mocks = self._build(top=[('1', 300)], balance=88, ahead=42, names={'1': '甲'})
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        note = mocks['render'].call_args.kwargs['me_note']
        self.assertIn('第 43 名', note)
        self.assertIn('88', note)

    async def test_global_board_marks_the_caller_when_they_are_on_it(self) -> None:
        namespace, mocks = self._build(
            top=[('1', 300), (str(USER), 200)], balance=200, names={'1': '甲', str(USER): '我'}
        )
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        self.assertEqual(mocks['render'].call_args.kwargs['me_note'], '')
        self.assertTrue(any(row.is_me for row in self._card_rows(mocks)))

    async def test_global_board_does_not_lie_about_a_failed_rank_lookup(self) -> None:
        # 名次查询失败时说「你还没有积分」会把用户引向错误结论：他可能分很高，只是查不出来
        namespace, mocks = self._build(
            top=[('1', 300)],
            names={'1': '甲'},
            balance_error=RuntimeError('查询积分失败，请稍后再试'),
        )
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        note = mocks['render'].call_args.kwargs['me_note']
        self.assertIn('暂时算不出', note)
        self.assertNotIn('还没有积分', note)

    async def test_global_board_without_any_points_points_at_the_daily_gain(self) -> None:
        namespace, mocks = self._build(top=[])
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        mocks['render'].assert_not_called()
        text = mocks['send'].await_args.args[1]
        self.assertIn('全服', text)
        self.assertIn('20', text)

    async def test_image_is_sent_after_rendering(self) -> None:
        namespace, mocks = self._build(
            members=(self._member('1', '甲'), self._member('2', '乙')), points={'1': 300, '2': 100}
        )
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        mocks['render'].assert_called_once()
        self.assertEqual(mocks['send'].await_args.args[1], 'IMG')

    async def test_wife_background_bytes_reach_the_renderer(self) -> None:
        # 排行卡用老婆立绘当底：取到的字节要原样传给渲染层；取不到时传 None 由渲染层回退渐变
        namespace, mocks = self._build(members=(self._member('1', '甲'),), points={'1': 300})
        namespace['_fetch_wife_background'] = AsyncMock(return_value=b'WIFE-BG')  # type: ignore[assignment]
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]
        self.assertEqual(mocks['render'].call_args.kwargs['background'], b'WIFE-BG')

        namespace, mocks = self._build(members=(self._member('1', '甲'),), points={'1': 300})
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]
        self.assertIsNone(mocks['render'].call_args.kwargs['background'])

    async def test_background_fetch_failure_never_blocks_the_board(self) -> None:
        # 背景图只是装饰：候选加载/下载任何异常都吞成 None，绝不能把榜单变成报错
        called: list[str] = []

        async def boom() -> bytes | None:
            called.append('boom')
            raise RuntimeError('图库挂了')

        ns = _load(
            ('_fetch_wife_background', '_BACKGROUND_BUDGET_SECONDS'),
            {
                'asyncio': asyncio,
                '_resolve_wife_background': boom,
                'logger': SimpleNamespace(debug=lambda *a, **k: None),
                'LOG_PREFIX': '[test]',
            },
        )
        self.assertIsNone(await ns['_fetch_wife_background']())  # type: ignore[operator]
        self.assertEqual(called, ['boom'])

    def _background_namespace(
        self,
        *,
        images: tuple[str, ...],
        cached: dict[str, bytes] | None = None,
        download: AsyncMock | None = None,
        local_bytes: bytes | None = None,
    ) -> tuple[dict[str, object], AsyncMock]:
        """抽出背景取图函数，并把相对导入替换成可控的假模块（缓存/图库/本地文件）。"""
        roles = (SimpleNamespace(images=images),) if images else ()
        load_candidates = AsyncMock(return_value=(roles or None, None))
        read_cache = Mock(side_effect=lambda root, url: (cached or {}).get(url))
        read_file = Mock(return_value=local_bytes if local_bytes is not None else b'LOCAL')
        download = download or AsyncMock(return_value=None)

        modules: dict[str, object] = {
            'review_pkg': types.ModuleType('review_pkg'),
            'review_pkg.sub': types.ModuleType('review_pkg.sub'),
            'review_pkg.sub.paths': types.ModuleType('review_pkg.sub.paths'),
            'review_pkg.sub.gallery': types.ModuleType('review_pkg.sub.gallery'),
            'review_pkg.sub.file_cache': types.ModuleType('review_pkg.sub.file_cache'),
        }
        paths_mod = modules['review_pkg.sub.paths']
        paths_mod._gallery_image_cache_root = lambda: Path('/fake/cache')  # type: ignore[attr-defined]
        gallery_mod = modules['review_pkg.sub.gallery']
        gallery_mod._load_candidates = load_candidates  # type: ignore[attr-defined]
        gallery_mod._download_image = download  # type: ignore[attr-defined]
        file_cache_mod = modules['review_pkg.sub.file_cache']
        file_cache_mod.read_url_cache = read_cache  # type: ignore[attr-defined]
        file_cache_mod.read_file_bytes_cached = read_file  # type: ignore[attr-defined]

        async def inline(func, *args):  # noqa: ANN001 - 替代 run_blocking，原地执行
            return func(*args)

        # 被测函数在调用时才做相对导入，假模块必须保留到断言结束之后
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        ns = _load(
            (
                '_fetch_wife_background',
                '_resolve_wife_background',
                '_BACKGROUND_BUDGET_SECONDS',
                '_BACKGROUND_CACHE_SCAN',
                '_BACKGROUND_DOWNLOAD_TRIES',
            ),
            {
                'asyncio': asyncio,
                'random': random,
                'Path': Path,
                'run_blocking': inline,
                'logger': SimpleNamespace(debug=lambda *a, **k: None, warning=lambda *a, **k: None),
                'LOG_PREFIX': '[test]',
                '__name__': 'review_pkg.sub.points_rank',
                '__package__': 'review_pkg.sub',
            },
        )
        return ns, download

    async def test_background_uses_cached_wife_image_without_downloading(self) -> None:
        # 缓存优先：命中已落盘的图库缓存时立即返回，零网络请求
        url = 'https://img.example/a.png'
        ns, download = self._background_namespace(images=(url,), cached={url: b'CACHED'})
        self.assertEqual(await ns['_fetch_wife_background'](), b'CACHED')  # type: ignore[operator]
        download.assert_not_awaited()

    async def test_background_downloads_http_ref_when_cache_is_empty(self) -> None:
        # 缓存抽查全空才下载兜底，且只下载 http 候选
        url = 'https://img.example/a.png'
        download = AsyncMock(return_value=b'DOWNLOADED')
        ns, _ = self._background_namespace(images=('/missing/local.png', url), download=download)
        self.assertEqual(await ns['_fetch_wife_background'](), b'DOWNLOADED')  # type: ignore[operator]
        download.assert_awaited_once_with(url)

    async def test_background_reads_existing_local_wife_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / 'wife.png'
            local.write_bytes(b'x')
            ns, download = self._background_namespace(images=(str(local),), local_bytes=b'LOCAL')
            self.assertEqual(await ns['_fetch_wife_background'](), b'LOCAL')  # type: ignore[operator]
            download.assert_not_awaited()

    async def test_background_without_candidates_falls_back_silently(self) -> None:
        ns, download = self._background_namespace(images=())
        self.assertIsNone(await ns['_fetch_wife_background']())  # type: ignore[operator]
        download.assert_not_awaited()

    async def test_background_gives_up_after_its_time_budget(self) -> None:
        async def slow() -> bytes | None:
            await asyncio.sleep(5)
            return b'LATE'

        ns = _load(
            ('_fetch_wife_background', '_BACKGROUND_BUDGET_SECONDS'),
            {
                'asyncio': asyncio,
                '_resolve_wife_background': slow,
                'logger': SimpleNamespace(debug=lambda *a, **k: None),
                'LOG_PREFIX': '[test]',
            },
        )
        ns['_BACKGROUND_BUDGET_SECONDS'] = 0.05
        started = time.monotonic()
        self.assertIsNone(await ns['_fetch_wife_background']())  # type: ignore[operator]
        self.assertLess(time.monotonic() - started, 1.0)

    async def test_personal_card_avatar_is_fetched_for_a_caller_below_the_cut(self) -> None:
        # 自己不在前 20 时榜单里没有自己的行，个人成绩卡的头像要单独补抓并传进渲染层
        namespace, mocks = self._build(top=[('1', 300)], balance=88, ahead=42, names={'1': '甲'})
        namespace['_fetch_avatars'] = AsyncMock(return_value={str(USER): b'ME-AV'})  # type: ignore[assignment]
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        fetched = namespace['_fetch_avatars'].await_args.args[0]
        self.assertEqual([row.user_id for row in fetched], ['1', str(USER)])
        kwargs = mocks['render'].call_args.kwargs
        self.assertEqual(kwargs['me_avatar'], b'ME-AV')
        self.assertEqual(kwargs['me_rank'], 43)

    async def test_personal_card_avatar_source_comes_from_the_member_list(self) -> None:
        members = tuple(self._member(str(index), f'成员{index}') for index in range(20)) + (
            self._member(str(USER), '我', 'https://avatar.example/me.png'),
        )
        points = {member.user_id: 1000 - index for index, member in enumerate(members)}
        namespace, _mocks = self._build(members=members, points=points)
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        fetched = namespace['_fetch_avatars'].await_args.args[0]
        mine = [row for row in fetched if row.user_id == str(USER)]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0].avatar, 'https://avatar.example/me.png')

    async def test_caller_already_on_the_board_is_not_fetched_twice(self) -> None:
        namespace, _mocks = self._build(
            top=[('1', 300), (str(USER), 200)], balance=200, names={'1': '甲', str(USER): '我'}
        )
        await namespace['_send_global_rank'](object(), self._event())  # type: ignore[operator]

        fetched = namespace['_fetch_avatars'].await_args.args[0]
        self.assertEqual([row.user_id for row in fetched], ['1', str(USER)])

    async def test_unshrinkable_image_is_reported_instead_of_dropped_silently(self) -> None:
        namespace, mocks = self._build(members=(self._member('1', '甲'),), points={'1': 300})
        namespace['_fit_channel_image'] = AsyncMock(return_value=None)  # type: ignore[assignment]
        await namespace['_send_points_rank'](object(), self._event())  # type: ignore[operator]

        self.assertIn('体积上限', mocks['send'].await_args.args[1])


if __name__ == '__main__':
    unittest.main()
