# 「再抢」是重复入口：直接再发一次「抢老婆/老公/萝莉/正太」，当天第 2 次起就会自动
# 扣积分。计次键（_rob_attempt_key 把老公各池归并成一组）、次数上限、锁定与二手校验、
# 失败退款全都走同一套代码，另立词表只是同一动作的第二种写法。
# 这里锁住删除结果，避免以后又把词表加回去、再产生「两种写法行为是否一致」的问题。
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'TodayWaifu'
ROB_PATH = PKG / 'rob.py'
HELP_PATH = ROOT / 'help.json'

PLAIN_COMMANDS = {
    'wife': ('抢老婆', '抢今日老婆', '抢婆娘'),
    'husband': ('抢老公', '抢今日老公'),
    'loli': ('抢萝莉', '抢今日萝莉'),
    'shota': ('抢正太', '抢今日正太'),
}


class SingleRobEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = ROB_PATH.read_text(encoding='utf-8-sig')

    def test_no_dedicated_retry_table_remains(self) -> None:
        self.assertNotIn('ROB_RETRY_COMMANDS', self.source)
        self.assertNotIn('_send_rob_retry_kind', self.source)

    def test_no_retry_words_remain_anywhere(self) -> None:
        # 只查命令词，不能查裸的「再抢」：「先离婚再抢吧」这类提示里本来就有这两个字，
        # 把它当成残留会让断言永远为真、失去判别力
        for leftover in ('再抢老公', '再抢一次', '再抢萝莉', '再抢正太', '重新抢'):
            self.assertNotIn(leftover, self.source)

    def test_every_kind_keeps_its_plain_command(self) -> None:
        # 删的是重复入口，不是抢夺本身：四类对象的普通命令必须仍在，且前缀与全匹配
        # 各注册一次（on_prefix 处理带目标，on_fullmatch 处理裸命令）
        for kind, words in PLAIN_COMMANDS.items():
            for word in words:
                self.assertGreaterEqual(
                    self.source.count(f"'{word}'"),
                    2,
                    f'{kind} 的「{word}」注册次数不足（前缀 + 全匹配各需一次）',
                )

    def test_help_no_longer_lists_any_retry_command(self) -> None:
        data = json.loads(HELP_PATH.read_text(encoding='utf-8'))
        items = [item for block in data.values() for item in block['data']]
        names = [item['name'] for item in items]
        for name in names:
            self.assertNotIn('再抢', name)
        # 普通抢夺条目仍在，说明删的是附加词而不是功能本身
        for name in ('抢老婆', '抢老公', '抢萝莉', '抢正太'):
            self.assertIn(name, names)


if __name__ == '__main__':
    unittest.main()
