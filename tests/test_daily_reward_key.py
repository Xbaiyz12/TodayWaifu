"""每日奖励的去重键必须带条目类型。

需求是「今日老婆 / 今日老公 / 今日战双老婆 / 今日异环老婆 各得一次 20 积分 + 10 好感」。
原实现只按用户去重，当天抽了老婆之后再抽老公/战双/异环会直接命中已发标记、拿不到奖励，
这条测试锁住键里必须含 kind。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REWARD_PATH = ROOT / 'TodayWaifu' / 'daily_reward.py'


def _extract(name: str, namespace: dict[str, object]) -> object:
    tree = ast.parse(REWARD_PATH.read_text(encoding='utf-8-sig'))
    node = next(
        item
        for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(REWARD_PATH), 'exec'), namespace)  # noqa: S102
    return namespace[name]


class RewardKeyTests(unittest.TestCase):
    def _key(self, user_id: str, kind: str) -> str:
        namespace: dict[str, object] = {
            '_user_key': lambda ev: ev,
            'Event': object,
            'str': str,
        }
        fn = _extract('_reward_key', namespace)
        return fn(user_id, kind)

    def test_four_kinds_do_not_share_one_key(self) -> None:
        # 四类带角色名的抽取各自发一次：键必须互不相同
        keys = {self._key('10001', kind) for kind in ('wife', 'husband', 'pgr', 'nte')}
        self.assertEqual(len(keys), 4, f'四类指令共用了同一个键: {keys}')

    def test_same_kind_same_user_is_stable(self) -> None:
        # 同一用户同一类型重复抽卡要命中同一个键，否则会一天发多次
        self.assertEqual(self._key('10001', 'wife'), self._key('10001', 'wife'))

    def test_different_users_are_isolated(self) -> None:
        self.assertNotEqual(self._key('10001', 'wife'), self._key('10002', 'wife'))


if __name__ == '__main__':
    unittest.main()
