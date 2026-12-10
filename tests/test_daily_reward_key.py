"""每日奖励的去重键按「性别组」而不是按条目类型。

组内互斥保证一个人一天最多持有一个老婆（或一个老公），所以同一个人换游戏再抽
不应该重复领奖；老婆组与老公组互不影响，各发一份。若键里带 kind，用户离婚后
换一个游戏再抽就能再领一次，老婆+老公十个池一天最多能领 10 份。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REWARD_PATH = ROOT / 'TodayWaifu' / 'daily_reward.py'
CONSTANTS_PATH = ROOT / 'TodayWaifu' / 'constants.py'

WIFE_KINDS = ('wife', 'nte', 'pgr', 'endfield', 'silver')
HUSBAND_KINDS = ('husband', 'nte_husband', 'pgr_husband', 'endfield_husband', 'silver_husband')
# 互斥集比列表集多一个 normal（普通老婆同样算「今天的老婆」，但不进合并列表）
MUTEX_WIFE_KINDS = (*WIFE_KINDS, 'normal')


def _extract(name: str, namespace: dict[str, object]) -> object:
    tree = ast.parse(REWARD_PATH.read_text(encoding='utf-8-sig'))
    node = next(
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(REWARD_PATH), 'exec'), namespace)  # noqa: S102
    return namespace[name]


def _constant(name: str) -> object:
    tree = ast.parse(CONSTANTS_PATH.read_text(encoding='utf-8-sig'))
    node = next(
        item
        for item in tree.body
        if isinstance(item, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in item.targets)
    )
    return ast.literal_eval(node.value)


class RewardKeyTests(unittest.TestCase):
    def _key(self, user_id: str, kind: str) -> str:
        namespace: dict[str, object] = {
            '_user_key': lambda ev: ev,
            'Event': object,
            'str': str,
            'DAILY_WIFE_KINDS': WIFE_KINDS,
            'DAILY_MUTEX_WIFE_KINDS': MUTEX_WIFE_KINDS,
            'DAILY_HUSBAND_KINDS': HUSBAND_KINDS,
        }
        _extract('_reward_group', namespace)
        fn = _extract('_reward_key', namespace)
        return fn(user_id, kind)

    def test_kind_lists_match_the_single_source_of_truth(self) -> None:
        # 测试里写死两份清单是为了不依赖插件导入；这里锁住它们与真值源一致
        self.assertEqual(_constant('DAILY_WIFE_KINDS'), WIFE_KINDS)
        self.assertEqual(_constant('DAILY_FAVOR_KINDS'), (*WIFE_KINDS, *HUSBAND_KINDS))

    def test_same_group_shares_one_key(self) -> None:
        # 组内换游戏不能再领一次
        self.assertEqual(self._key('10001', 'wife'), self._key('10001', 'endfield'))
        self.assertEqual(self._key('10001', 'husband'), self._key('10001', 'silver_husband'))
        self.assertEqual(self._key('10001', 'wife'), self._key('10001', 'pgr'))

    def test_two_groups_are_isolated(self) -> None:
        self.assertNotEqual(self._key('10001', 'wife'), self._key('10001', 'husband'))
        self.assertNotEqual(self._key('10001', 'endfield'), self._key('10001', 'endfield_husband'))

    def test_loli_and_shota_keep_their_own_keys(self) -> None:
        keys = {self._key('10001', kind) for kind in ('loli', 'shota', 'wife', 'husband')}
        self.assertEqual(len(keys), 4, f'萝莉/正太与两组共用了键: {keys}')

    def test_same_kind_same_user_is_stable(self) -> None:
        self.assertEqual(self._key('10001', 'wife'), self._key('10001', 'wife'))

    def test_different_users_are_isolated(self) -> None:
        self.assertNotEqual(self._key('10001', 'wife'), self._key('10002', 'wife'))


class RewardTextTests(unittest.IsolatedAsyncioTestCase):
    """文案语义：好感度那项是「本次增量 + 当前值」，不是把当前值当增量。"""

    async def _text(self, granted: tuple[int, int], gain: int) -> str:
        async def _grant(ev: object, kind: str, role_name: str) -> tuple[int, int]:
            return granted

        namespace: dict[str, object] = {
            'Event': object,
            '_grant_daily_reward': _grant,
            'daily_favor_gain': lambda: gain,
        }
        fn = _extract('_daily_reward_text', namespace)
        return await fn(object(), 'wife', '今汐')

    async def test_favor_shows_gain_and_current_value(self) -> None:
        # 90 是累计后的当前好感度，增量是配置的 10；文案必须把两者分开
        text = await self._text((20, 90), 10)
        self.assertIn('积分 +20', text)
        self.assertIn('好感度 +10', text)
        self.assertIn('当前 90', text)
        self.assertNotIn('好感度 +90', text)

    async def test_no_favor_line_without_role_name(self) -> None:
        text = await self._text((20, 0), 10)
        self.assertIn('积分 +20', text)
        self.assertNotIn('好感度', text)

    async def test_nothing_granted_yields_empty_text(self) -> None:
        self.assertEqual(await self._text((0, 0), 10), '')


if __name__ == '__main__':
    unittest.main()
