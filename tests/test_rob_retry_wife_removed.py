# 「再抢老婆」是一个重复入口：直接发「抢老婆」在第 2、3 次本来就会自动扣积分
# （_send_rob_daily 的 charged 分支），另立一套词只是同一动作的第二种写法。
# 这里锁住删除结果，避免以后又把词表加回去造成两套入口行为不一致。
import ast
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'TodayWaifu'
ROB_PATH = PKG / 'rob.py'
HELP_PATH = ROOT / 'help.json'


def _retry_commands() -> dict:
    tree = ast.parse(ROB_PATH.read_text(encoding='utf-8-sig'))
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, 'target', None)]
        if any(isinstance(target, ast.Name) and target.id == 'ROB_RETRY_COMMANDS' for target in targets):
            return ast.literal_eval(node.value)
    raise AssertionError('rob.py 里找不到 ROB_RETRY_COMMANDS')


class RemoveRetryWifeTests(unittest.TestCase):
    def test_wife_has_no_retry_words(self) -> None:
        self.assertNotIn('wife', _retry_commands())

    def test_other_kinds_keep_their_retry_words(self) -> None:
        commands = _retry_commands()
        for kind in ('husband', 'loli', 'shota'):
            self.assertIn(kind, commands)
            self.assertTrue(commands[kind], kind)

    def test_no_retry_wife_handler_or_word_remains(self) -> None:
        source = ROB_PATH.read_text(encoding='utf-8-sig')
        for leftover in ('rob_retry_wife', '再抢老婆', '重新抢老婆'):
            self.assertNotIn(leftover, source)

    def test_plain_rob_wife_still_registered(self) -> None:
        # 删的是重复入口，不是抢老婆本身
        source = ROB_PATH.read_text(encoding='utf-8-sig')
        self.assertIn('async def rob_wife(bot: Bot, ev: Event)', source)
        self.assertIn("('抢老婆', '抢今日老婆', '抢婆娘')", source)

    def test_help_no_longer_lists_the_command(self) -> None:
        data = json.loads(HELP_PATH.read_text(encoding='utf-8'))
        names = [item['name'] for block in data.values() for item in block['data']]
        self.assertNotIn('再抢老婆', names)
        self.assertIn('抢老婆', names)


if __name__ == '__main__':
    unittest.main()
