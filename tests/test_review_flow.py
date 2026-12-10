# AI生成
"""上传审核队列的行为测试。

不导入完整插件包：审核模块只依赖少数外部符号，这里用桩替换 `shared` / `executor` /
`image_input`，就能在缺 sqlmodel / PIL 的环境里跑通队列、权限与审核流程。注入的临时
模块在加载完成后即从 `sys.modules` 移除，避免影响同进程中的其它测试。
"""

from __future__ import annotations

import sys
import json
import time
import types
import asyncio
import unittest
import importlib.util
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
REVIEW_PATH = ROOT / 'TodayWaifu' / 'review.py'
_PKG = 'tw_review_test'

# 桩共享状态：res_root 决定数据落点，cfg 模拟插件配置，sent 收集发给用户的文字
STATE = SimpleNamespace(res_root=Path('.'), cfg={}, sent=[], saved_cfg={})


class _FakeLogger:
    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


class _FakeSV:
    """记录绑定关系的 SV 桩；审核模块在导入时就会注册全部指令。"""

    instances: dict[str, '_FakeSV'] = {}

    def __init__(self, name: str, **_kwargs: object) -> None:
        self.name = name
        self.handlers: dict[str, list[tuple[object, object]]] = {}
        _FakeSV.instances[name] = self

    def _register(self, kind: str, words: object, kwargs: dict) -> object:
        def decorator(func: object) -> object:
            self.handlers.setdefault(kind, []).append((words, func))
            return func

        return decorator

    def on_fullmatch(self, words: object, **kwargs: object) -> object:
        return self._register('fullmatch', words, kwargs)

    def on_prefix(self, words: object, **kwargs: object) -> object:
        return self._register('prefix', words, kwargs)


class _Segment:
    @staticmethod
    def at(user_id: str) -> str:
        return f'@{user_id}'


def _module(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


def _load_review() -> types.ModuleType:
    package = types.ModuleType(_PKG)
    package.__path__ = [str(REVIEW_PATH.parent)]  # type: ignore[attr-defined]
    sys.modules[_PKG] = package

    # 记录被替换的模块：测完必须还原，否则留下的空壳 `gsuid_core` 会让后续测试
    # 的 `import gsuid_core.xxx` 全部失败（`__path__` 为空，找不到子模块）
    injected = ('gsuid_core', 'gsuid_core.data_store', 'gsuid_core.models', 'gsuid_core.segment')
    saved = {name: sys.modules.get(name) for name in injected}

    def _get_res_path(parts: list[str]) -> str:
        return str(STATE.res_root.joinpath(*parts))

    _module(
        'gsuid_core',
        __path__=[],
    )
    _module('gsuid_core.data_store', get_res_path=_get_res_path)
    _module('gsuid_core.models', Message=object)
    _module('gsuid_core.segment', MessageSegment=_Segment)

    shared = _module(
        f'{_PKG}.shared',
        LOG_PREFIX='[test]',
        Bot=object,
        Event=object,
        upload_image_max_bytes=lambda: 10 * 1024 * 1024,
        DailyWifeConfig=SimpleNamespace(set_config=lambda key, value: STATE.saved_cfg.__setitem__(key, value)),
        logger=_FakeLogger(),
        _cfg=lambda key: STATE.cfg.get(key, ''),
        _cfg_bool=lambda key, default=False: STATE.cfg.get(key, default),
        # 插件白名单会让上传者免审，这里默认不命中，保持原有「非主人走审核」的用例语义
        _is_master=lambda ev: STATE.cfg.get('__is_master__', False),
        review_sv=_FakeSV('审核'),
        review_admin_sv=_FakeSV('审核设置'),
        review_view_sv=_FakeSV('审核查询'),
        # 待审图片发送前要按通道上限压缩（野机 30MB / 官机 10MB），桩按官机取值
        _shrink_limit_bytes=lambda bot=None: 10 * 1024 * 1024,
    )

    async def _safe_send(_bot, message, *_args, **_kwargs):
        STATE.sent.append(message)
        return None

    async def _image_message_from_path(path, _limit=None):
        return f'img:{Path(str(path)).name}'

    async def _fit_image_message_from_path(path, _bot=None):
        # 审核通知现在按「通道能不能发」判定：与 _image_message_from_path 同形，
        # 差异只在官机压不进上限时返回 None（本套用例不覆盖该分支）。
        return f'img:{Path(str(path)).name}'

    async def _run_blocking(func, *args, **kwargs):
        return func(*args, **kwargs)

    def _prepare_upload_image(source, _max_bytes):
        path = Path(str(source))
        if not path.is_file():
            return None
        return path.read_bytes(), path.suffix

    shared._safe_send = _safe_send
    shared._image_message_from_path = _image_message_from_path
    shared._fit_image_message_from_path = _fit_image_message_from_path
    _module(f'{_PKG}.executor', run_blocking=_run_blocking)
    _module(f'{_PKG}.image_input', prepare_upload_image=_prepare_upload_image)

    spec = importlib.util.spec_from_file_location(f'{_PKG}.review', REVIEW_PATH)
    review_module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = review_module
    assert spec.loader is not None
    spec.loader.exec_module(review_module)

    # 移除临时桩：被测模块已持有引用，函数内的延迟导入会走各自的兜底分支。
    # 父包必须留下——审核通过时的入库函数是按 `包名.模块名` 延迟导入的，
    # 缺了父包会一律走进「入库失败」，测试就测不到真正的分支。
    for name in (f'{_PKG}.shared', f'{_PKG}.executor', f'{_PKG}.image_input'):
        sys.modules.pop(name, None)
    for name, original in saved.items():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original
    return review_module


review = _load_review()


def _write_image(path: Path, payload: bytes = b'\x89PNG\r\n\x1a\nfake') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _event(**overrides: object):
    base = {
        'user_id': '111',
        'user_type': 'group',
        'group_id': '222',
        'user_pm': 6,
        'reply_id': '',
        'WS_BOT_ID': 'ws1',
        'bot_id': 'Bot',
        'bot_self_id': '1',
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, object]] = []

    async def target_send(self, message, target_type, target_id, *_args, **_kwargs):
        self.sent.append((target_type, target_id, message))
        return ['9001']


class _NoIdBot(_FakeBot):
    """模拟「消息发出去了但适配器不回 message_id」的桥接层。"""

    async def target_send(self, message, target_type, target_id, *_args, **_kwargs):
        self.sent.append((target_type, target_id, message))
        return []


class ReviewTargetTests(unittest.TestCase):
    def test_parses_group_and_direct_forms(self) -> None:
        self.assertEqual(review.parse_review_target('群:123456'), ('group', '123456'))
        self.assertEqual(review.parse_review_target('群 123456'), ('group', '123456'))
        self.assertEqual(review.parse_review_target('group:123456'), ('group', '123456'))
        self.assertEqual(review.parse_review_target('人:888'), ('direct', '888'))
        self.assertEqual(review.parse_review_target('user 888'), ('direct', '888'))

    def test_bare_digits_default_to_group(self) -> None:
        # 群号与 QQ 号取值范围重叠，无法从数字判断；默认按群处理更贴合「审核群」的用法
        self.assertEqual(review.parse_review_target('123456'), ('group', '123456'))

    def test_invalid_or_empty_returns_none(self) -> None:
        self.assertIsNone(review.parse_review_target(''))
        self.assertIsNone(review.parse_review_target('   '))
        self.assertIsNone(review.parse_review_target('审核群'))
        self.assertIsNone(review.parse_review_target('群:abc'))

    def test_format_matches_target_kind(self) -> None:
        self.assertEqual(review.format_review_target(('group', '1')), '审核群 1')
        self.assertEqual(review.format_review_target(('direct', '2')), '审核人 2')
        self.assertEqual(review.format_review_target(None), '未设置')


class ReviewGateTests(unittest.TestCase):
    def setUp(self) -> None:
        STATE.cfg = {}

    def test_enabled_without_target_blocks_upload(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': ''}
        self.assertEqual(review.review_gate(), ('error', None))

    def test_enabled_with_target_queues(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:1'}
        self.assertEqual(review.review_gate(), ('queue', ('group', '1')))

    def test_disabled_passes_through(self) -> None:
        # 关闭审核时必须回落到旧的「上传即入库」，不能被「未设目标」拦住
        STATE.cfg = {'DailyWifeReviewEnabled': False, 'DailyWifeReviewTarget': ''}
        self.assertEqual(review.review_gate(), ('pass', None))


class PerBotReviewTargetTests(unittest.TestCase):
    """审核目标按机器人分开：官机与 onebot 能到达的会话不同，不能共用一套目标。"""

    def setUp(self) -> None:
        STATE.cfg = {}
        STATE.saved_cfg = {}

    def test_bot_key_combines_platform_and_account(self) -> None:
        self.assertEqual(review.review_bot_key('qq_official', 'SP玄翎'), 'qq_official:SP玄翎')
        self.assertEqual(review.review_bot_key('onebot', ''), 'onebot')
        self.assertEqual(review.review_bot_key('', 'x'), '')

    def test_override_wins_and_others_fall_back(self) -> None:
        STATE.cfg = {
            'DailyWifeReviewEnabled': True,
            'DailyWifeReviewTarget': '群:111',
            'DailyWifeReviewTargets': json.dumps({'qq_official:SP玄翎': '群:222'}),
        }
        self.assertEqual(review.review_gate('qq_official:SP玄翎'), ('queue', ('group', '222')))
        self.assertEqual(review.review_gate('onebot:255602223'), ('queue', ('group', '111')))
        # 不传 bot_key 时只看全局目标，保持旧调用与旧配置的行为
        self.assertEqual(review.review_gate(), ('queue', ('group', '111')))

    def test_malformed_map_falls_back_to_default(self) -> None:
        STATE.cfg = {
            'DailyWifeReviewEnabled': True,
            'DailyWifeReviewTarget': '群:111',
            'DailyWifeReviewTargets': '{not json',
        }
        self.assertEqual(review.review_gate('qq_official:SP玄翎'), ('queue', ('group', '111')))

    def test_save_only_touches_current_bot(self) -> None:
        STATE.cfg = {'DailyWifeReviewTargets': json.dumps({'onebot:1': '群:1'})}
        review._save_review_config('群:2', 'qq_official:SP玄翎')
        saved = json.loads(STATE.saved_cfg['DailyWifeReviewTargets'])
        self.assertEqual(saved, {'onebot:1': '群:1', 'qq_official:SP玄翎': '群:2'})
        self.assertTrue(STATE.saved_cfg['DailyWifeReviewEnabled'])

    def test_save_without_bot_key_writes_global(self) -> None:
        review._save_review_config('群:9')
        self.assertEqual(STATE.saved_cfg['DailyWifeReviewTarget'], '群:9')
        self.assertNotIn('DailyWifeReviewTargets', STATE.saved_cfg)


class ReviewQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        STATE.res_root = self.root
        STATE.sent = []
        STATE.saved_cfg = {}
        self.image = _write_image(self.root / 'src.png')

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _enqueue(self, refs=None):
        return asyncio.run(
            review.enqueue_upload(
                _event(),
                kind='custom',
                target='wife',
                role_name='娜波摩',
                title='鸣潮老婆',
                image_refs=tuple(refs or (str(self.image),)),
                review_target=('group', '999'),
            )
        )

    def test_enqueue_stages_images_and_persists(self) -> None:
        item, error, failed = self._enqueue()
        self.assertIsNone(error)
        self.assertEqual(failed, 0)
        assert item is not None
        self.assertEqual(len(item['images']), 1)
        self.assertTrue(Path(item['images'][0]).is_file())
        # 队列必须落盘：进程重启后待审图片仍要被找回
        data = json.loads((self.root / 'TodayWaifu' / 'review' / 'queue.json').read_text(encoding='utf-8'))
        self.assertEqual(len(data['items']), 1)
        self.assertEqual(data['items'][0]['role_name'], '娜波摩')

    def test_unreadable_source_creates_no_entry(self) -> None:
        item, error, failed = self._enqueue([str(self.root / 'missing.png')])
        self.assertIsNone(item)
        self.assertIsNotNone(error)
        self.assertEqual(failed, 1)
        self.assertEqual(asyncio.run(review.pending_items()), [])

    def test_corrupted_next_id_cannot_reuse_an_existing_entry(self) -> None:
        # next_id 被手改成 1（或写坏）时必须抬到「现有最大 id + 1」：否则新条目会复用
        # 同一个 pending/<id> 目录，把别人正在等审的图片覆盖掉
        first, error, _ = self._enqueue()
        self.assertIsNone(error)
        queue_path = self.root / 'TodayWaifu' / 'review' / 'queue.json'
        payload = json.loads(queue_path.read_text(encoding='utf-8'))
        payload['next_id'] = 1
        queue_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')

        second, error, _ = self._enqueue()
        self.assertIsNone(error)
        self.assertNotEqual(first['id'], second['id'])
        # 两批图片必须各自独立存在
        self.assertTrue(Path(first['images'][0]).is_file())
        self.assertTrue(Path(second['images'][0]).is_file())

    def test_find_by_reply_tolerates_prefix(self) -> None:
        item, _, _ = self._enqueue()
        assert item is not None
        item['review_msg_id'] = '9001'
        asyncio.run(review._update_item(item))
        # 适配器可能给 id 加上负号/前缀，按数字段比较才能认领到同一条审核
        found = asyncio.run(review.find_by_reply('-9001'))
        self.assertIsNotNone(found)
        self.assertEqual(found['id'], item['id'])

    def test_take_item_only_succeeds_once(self) -> None:
        item, _, _ = self._enqueue()
        assert item is not None
        first = asyncio.run(review.take_item(item['id']))
        second = asyncio.run(review.take_item(item['id']))
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_expired_items_are_pruned_with_files(self) -> None:
        item, _, _ = self._enqueue()
        assert item is not None
        item['created_at'] = time.time() - review.REVIEW_TTL_SECONDS - 10
        asyncio.run(review._update_item(item))

        self.assertEqual(asyncio.run(review.pending_items()), [])
        self.assertFalse(Path(item['images'][0]).parent.is_dir())


class UploadQuotaTests(unittest.TestCase):
    """上传配额：只限单张体积时，任何人都能靠「多发几条」把磁盘写满。"""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        STATE.res_root = self.root
        STATE.sent = []
        STATE.saved_cfg = {}
        self.image = _write_image(self.root / 'src.png')

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _enqueue(self, refs=None, **overrides: object):
        return asyncio.run(
            review.enqueue_upload(
                _event(**overrides),
                kind='custom',
                target='wife',
                role_name='娜波摩',
                title='鸣潮老婆',
                image_refs=tuple(refs or (str(self.image),)),
                review_target=('group', '999'),
            )
        )

    def test_batch_count_limit_rejects_before_staging(self) -> None:
        refs = [str(self.image)] * (review.UPLOAD_MAX_IMAGES_PER_BATCH + 1)
        item, error, failed = self._enqueue(refs)
        self.assertIsNone(item)
        self.assertIn(str(review.UPLOAD_MAX_IMAGES_PER_BATCH), str(error))
        self.assertEqual(failed, 0)
        # 拒收必须发生在落盘前：否则「先写满再报错」等于配额完全没起作用
        self.assertEqual(asyncio.run(review.pending_items()), [])
        self.assertFalse((self.root / 'TodayWaifu' / 'review' / 'queue.json').exists())

    def test_per_user_pending_limit(self) -> None:
        target = review.MAX_PENDING_ITEMS_PER_USER
        for _ in range(target):
            item, error, _ = self._enqueue()
            self.assertIsNone(error)
            self.assertIsNotNone(item)

        item, error, failed = self._enqueue()
        self.assertIsNone(item)
        self.assertIn('等待审核', str(error))
        self.assertEqual(failed, 0)
        self.assertEqual(len(asyncio.run(review.pending_items())), target)

    def test_quota_is_per_user_not_global(self) -> None:
        for _ in range(review.MAX_PENDING_ITEMS_PER_USER):
            self._enqueue()
        # 另一个用户不应被前一个用户的待审批次挤占
        item, error, _ = self._enqueue(user_id='222')
        self.assertIsNone(error)
        self.assertIsNotNone(item)

    def test_total_pending_bytes_limit(self) -> None:
        # 先落一批文件，再压低总量上限：只有已用量超过上限时才会拒收后续上传
        first, error, _ = self._enqueue()
        self.assertIsNone(error)
        self.assertIsNotNone(first)
        original = review.MAX_PENDING_TOTAL_BYTES
        try:
            review.MAX_PENDING_TOTAL_BYTES = 1
            item, error, _ = self._enqueue()
        finally:
            review.MAX_PENDING_TOTAL_BYTES = original
        self.assertIsNone(item)
        self.assertIn('总量已达上限', str(error))
        # 已落盘的那批不应被配额检查误删
        self.assertEqual(len(asyncio.run(review.pending_items())), 1)


class ReviewerPermissionTests(unittest.TestCase):
    def test_group_review_requires_owner_level(self) -> None:
        item = {'review_type': 'group', 'review_id': '999'}
        self.assertTrue(review._reviewer_allowed(_event(user_pm=0), item))
        self.assertTrue(review._reviewer_allowed(_event(user_pm=2, group_id='999'), item))
        # 群主只在自己的群有效：别的群群主不能决定本群待审图片是否入库
        self.assertFalse(review._reviewer_allowed(_event(user_pm=2, group_id='222'), item))
        # 3 = 群管理，4/5 = 其他，6 = 普通成员：都不该能决定图片是否入库
        self.assertFalse(review._reviewer_allowed(_event(user_pm=3, group_id='999'), item))
        self.assertFalse(review._reviewer_allowed(_event(user_pm=6, group_id='999'), item))
        # 主人/超管保留跨群代审能力（审核群迁移、原群解散时仍能处理积压）
        self.assertTrue(review._reviewer_allowed(_event(user_pm=1, group_id='222'), item))

    def test_direct_review_only_accepts_the_named_user(self) -> None:
        item = {'review_type': 'direct', 'review_id': '888'}
        # 私聊里的 user_pm 与「群主」无关，指定到人时只认本人
        self.assertTrue(review._reviewer_allowed(_event(user_id='888', user_pm=6), item))
        self.assertFalse(review._reviewer_allowed(_event(user_id='999', user_pm=0), item))


class ReviewFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        STATE.res_root = self.root
        STATE.sent = []
        STATE.saved_cfg = {}
        self.image = _write_image(self.root / 'src.png')
        self.bot = _FakeBot()
        self.finalized: list[dict] = []
        self._install_finalizer(True)

    def tearDown(self) -> None:
        sys.modules.pop(f'{_PKG}.custom_role', None)
        self.tmp.cleanup()

    def _install_finalizer(self, ok: bool) -> None:
        async def _finalize(item: dict):
            self.finalized.append(item)
            if not ok:
                return False, '【娜波摩】入库失败：磁盘只读'
            return True, '上传成功：鸣潮老婆【娜波摩】1 张'

        _module(f'{_PKG}.custom_role', _finalize_reviewed_custom_upload=_finalize)

    def _submit(self, **overrides: object):
        return asyncio.run(
            review._submit_to_review(
                self.bot,
                _event(**overrides),
                kind='custom',
                target='wife',
                role_name='娜波摩',
                title='鸣潮老婆',
                image_refs=(str(self.image),),
            )
        )

    def test_master_and_superuser_skip_review(self) -> None:
        # 审核开着也必须让主人/超管直接入库：让他们审自己传的图没有收益
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        for pm in (0, 1):
            with self.subTest(user_pm=pm):
                self.assertFalse(self._submit(user_pm=pm))
        self.assertEqual(STATE.sent, [])
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(asyncio.run(review.pending_items()), [])

    def test_master_can_upload_without_review_target(self) -> None:
        # 「还没设审核目标」只该挡住普通成员，不能把管理员补图的路一起堵死
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': ''}
        self.assertFalse(self._submit(user_pm=0))
        self.assertEqual(STATE.sent, [])

    def test_group_owner_still_goes_through_review(self) -> None:
        # 群主只是审核人，上传仍要走队列；否则「群主」与「管理员」的边界就模糊了
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self.assertTrue(self._submit(user_pm=2))
        self.assertEqual(len(asyncio.run(review.pending_items())), 1)

    def test_missing_target_refuses_upload_with_instructions(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': ''}
        handled = self._submit()
        self.assertTrue(handled)
        self.assertIn('还没有设置审核人', str(STATE.sent[-1]))
        self.assertEqual(asyncio.run(review.pending_items()), [])

    def test_disabled_review_delegates_to_old_upload_path(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': False, 'DailyWifeReviewTarget': ''}
        self.assertFalse(self._submit())
        self.assertEqual(STATE.sent, [])

    def test_staged_upload_sends_notice_with_images(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self.assertTrue(self._submit())
        # 最后一条必须带上待审图片本身，审核人才看得到要审什么
        self.assertTrue(str(self.bot.sent[-1][2]).startswith('img:'))
        self.assertIn('已提交审核', str(STATE.sent[-1]))

    def test_send_result_classifies_delivery_shapes(self) -> None:
        self.assertEqual(review._send_result(['9001']), '9001')
        self.assertEqual(review._send_result([]), '')
        self.assertIsNone(review._send_result(None))

    def test_notice_without_message_id_keeps_item(self) -> None:
        # 通知发出去但适配器不回 message_id：不能误判成发送失败把整批图丢掉，
        # 应降级为「同意上传 #编号」审核
        self.bot = _NoIdBot()
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self.assertTrue(self._submit())
        items = asyncio.run(review.pending_items())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['review_msg_id'], '')
        self.assertIn('已提交审核', str(STATE.sent[-1]))

    def test_approve_by_item_number_without_reply(self) -> None:
        self.bot = _NoIdBot()
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self._submit()
        item = asyncio.run(review.pending_items())[0]

        ev = _event(user_id='333', user_pm=2, reply_id='', text=f'#{item["id"]}', group_id='999')
        asyncio.run(review.review_approve(self.bot, ev))

        self.assertEqual(len(self.finalized), 1)
        self.assertEqual(asyncio.run(review.pending_items()), [])
        self.assertIn('@111', str(self.bot.sent[-1][2]))

    def test_number_review_respects_reviewer_permission(self) -> None:
        self.bot = _NoIdBot()
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self._submit()
        item = asyncio.run(review.pending_items())[0]

        ev = _event(user_id='333', user_pm=6, reply_id='', text=f'#{item["id"]}')
        asyncio.run(review.review_approve(self.bot, ev))

        self.assertEqual(self.finalized, [])
        self.assertEqual(len(asyncio.run(review.pending_items())), 1)
        self.assertIn('群主及以上', str(STATE.sent[-1]))

    def test_approve_finalizes_and_notifies_uploader(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self._submit()
        notice_id = asyncio.run(review.pending_items())[0]['review_msg_id']
        self.assertTrue(notice_id)

        asyncio.run(
            review.review_approve(
                self.bot,
                _event(user_id='333', user_pm=2, reply_id=notice_id, group_id='999'),
            )
        )

        self.assertEqual(len(self.finalized), 1)
        self.assertEqual(asyncio.run(review.pending_items()), [])
        # 回执发回上传者所在群并 @ 他，否则群里没人知道这条结果是在说谁
        target_type, target_id, message = self.bot.sent[-1]
        self.assertEqual((target_type, target_id), ('group', '222'))
        self.assertIn('@111', str(message))
        self.assertIn('上传成功', str(message))

    def test_approve_failure_reports_failure_to_uploader(self) -> None:
        self._install_finalizer(False)
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self._submit()
        notice_id = asyncio.run(review.pending_items())[0]['review_msg_id']

        asyncio.run(review.review_approve(self.bot, _event(user_pm=2, reply_id=notice_id, group_id='999')))

        self.assertIn('入库失败', str(self.bot.sent[-1][2]))

    def test_reject_discards_images_and_notifies(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self._submit()
        item = asyncio.run(review.pending_items())[0]
        pending_dir = Path(item['images'][0]).parent

        asyncio.run(review.review_reject(self.bot, _event(user_pm=2, reply_id=item['review_msg_id'], group_id='999')))

        self.assertFalse(pending_dir.exists())
        self.assertEqual(self.finalized, [])
        self.assertIn('被拒绝', str(self.bot.sent[-1][2]))

    def test_second_review_is_rejected_after_processing(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self._submit()
        notice_id = asyncio.run(review.pending_items())[0]['review_msg_id']
        asyncio.run(review.review_approve(self.bot, _event(user_pm=2, reply_id=notice_id, group_id='999')))

        asyncio.run(review.review_reject(self.bot, _event(user_pm=2, reply_id=notice_id, group_id='999')))

        self.assertEqual(len(self.finalized), 1)
        self.assertIn('已经被处理过', str(STATE.sent[-1]))

    def test_member_cannot_approve_group_review(self) -> None:
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self._submit()
        notice_id = asyncio.run(review.pending_items())[0]['review_msg_id']

        asyncio.run(review.review_approve(self.bot, _event(user_pm=6, reply_id=notice_id, group_id='999')))

        self.assertEqual(self.finalized, [])
        self.assertIn('只有群主及以上', str(STATE.sent[-1]))
        self.assertEqual(len(asyncio.run(review.pending_items())), 1)

    def test_other_group_owner_cannot_review(self) -> None:
        # 待审上传投递到审核群 999，群 222 的群主不能处理：否则任意群的群主都能
        # 通过/驳回本属其它群的图，并在通知里看到上传者 QQ 与角色名
        STATE.cfg = {'DailyWifeReviewEnabled': True, 'DailyWifeReviewTarget': '群:999'}
        self._submit()
        item = asyncio.run(review.pending_items())[0]

        asyncio.run(
            review.review_approve(
                self.bot,
                _event(user_pm=2, reply_id=item['review_msg_id'], group_id='222'),
            )
        )

        self.assertEqual(self.finalized, [])
        self.assertEqual(len(asyncio.run(review.pending_items())), 1)
        self.assertIn('只有群主及以上', str(STATE.sent[-1]))


class NotifyUploaderTests(unittest.TestCase):
    """回执送达与否必须如实回报。

    群解散、机器人被踢、对方关掉私聊时这条消息发不出去，而审核人看到的仍是
    「已通过/已拒绝」：不回报就会让管理员以为上传者已经收到结果。
    """

    ITEM = {'user_id': '111', 'user_type': 'group', 'group_id': '222'}

    def test_returns_false_when_send_fails(self) -> None:
        seen: list[object] = []

        async def _fail(*_args: object, **kwargs: object) -> None:
            seen.append(kwargs.get('need_id'))
            return None

        original = review._send_to
        review._send_to = _fail
        try:
            ok = asyncio.run(review.notify_uploader(SimpleNamespace(), self.ITEM, 'x'))
        finally:
            review._send_to = original
        self.assertFalse(ok)
        # 必须用 need_id=False：@ 消息不保证回消息 id，按 id 判成败会误报失败
        self.assertEqual(seen, [False])

    def test_returns_true_when_sent_without_message_id(self) -> None:
        async def _ok(*_args: object, **_kwargs: object) -> str:
            # need_id=False 时成功统一回空串
            return ''

        original = review._send_to
        review._send_to = _ok
        try:
            self.assertTrue(asyncio.run(review.notify_uploader(SimpleNamespace(), self.ITEM, 'x')))
        finally:
            review._send_to = original

    def test_missing_uploader_is_reported_as_not_delivered(self) -> None:
        # 老条目可能没有 user_id，此时没有任何可发的对象
        self.assertFalse(asyncio.run(review.notify_uploader(SimpleNamespace(), {}, 'x')))


if __name__ == '__main__':
    unittest.main()
