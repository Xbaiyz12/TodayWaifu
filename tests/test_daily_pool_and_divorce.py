# 异环角色池与统一离婚的回归守卫。
#
# 两处历史故障促成本文件：其一，异环对照表混入男性角色与两位主角，抽取结果中出现不应
# 发放的候选，修复方式是在读表后按名单与关键词过滤（828833c）；其二，离婚的作用范围。
# 各模式有独立命令（老公离婚 / 萝莉离婚 / 战双老婆离婚…），因此写回只能针对用户指定的
# 那一个桶。曾经存在的 _mark_all_daily_records_divorced 会一次清空所有池，离「老婆」时
# 连「老公」「萝莉」一起离掉，与分模式命令冲突，已删除；此处改为锁住「只写当前桶」。
#
# 被测函数带相对导入，测试统一按 AST 抽取单个函数后编译执行，并只注入该函数真正引用的
# 名称，从而在不加载插件运行时的前提下锁定其行为。
import ast
import json
import unittest
from typing import Any
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _extract_function(path: Path, name: str, globals_dict: dict[str, Any]):
    # 源文件带 UTF-8 BOM（由编辑器写入），必须以 utf-8-sig 解码，否则首行 token 解析失败。
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    function = next(
        node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )
    # 惰性注解要求目标模块已启用 future import；抽取后的片段脱离原模块，需补回该导入。
    future = ast.ImportFrom(
        module='__future__',
        names=[ast.alias(name='annotations')],
        level=0,
    )
    module = ast.Module(body=[future, function], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(path), 'exec'), globals_dict)
    return globals_dict[name]


class NteRosterTests(unittest.TestCase):
    def test_builtin_nte_map_contains_all_current_non_protagonist_women(self) -> None:
        # 以全等断言固定名单，而非检查包含关系：异环对照表曾混入男性角色与两位主角，
        # 漏过滤会让其在融合模式下被抽中；名单扩增必须伴随本断言的显式更新。
        role_map = json.loads((ROOT / 'role_id_map.json').read_text(encoding='utf-8'))
        names = set(role_map['nte'].values())
        self.assertEqual(
            names,
            {
                '早雾',
                '安魂曲',
                '娜娜莉',
                '薄荷',
                '哈尼娅',
                '哈索尔',
                '残虹',
                '法帝娅',
                '黑羽',
                '浔',
                '达芙蒂尔',
                '九原',
                '明音凛',
                '海月',
                '灵可',
                '小吱',
                '伊洛伊',
                '真红',
                '绘莉',
                '妮夏',
                '曳尔沐',
            },
        )

    def test_nte_filter_rejects_men_and_both_protagonists(self) -> None:
        # 关键词匹配在归一化后的名称上进行：对照表中主角写法存在「异能者·零(男)」等多种
        # 变体，仅按精确名单比对会大量漏判，故同时覆盖名单与关键词两条分支。
        roles_path = ROOT / 'TodayWaifu' / 'roles.py'
        is_excluded = _extract_function(
            roles_path,
            '_is_excluded_nte_role',
            {
                '_normalize_role_name': lambda name: name.replace('・', '·').strip(),
                'NTE_EXCLUDED_ROLE_NAMES': {
                    '翳',
                    '埃德嘉',
                    '白藏',
                    '阿德勒',
                    '卡厄斯',
                },
                'NTE_EXCLUDED_ROLE_KEYWORDS': (
                    '异能者·零',
                    '异能者零',
                    '男主',
                    '女主',
                ),
            },
        )

        for name in ('翳', '埃德嘉', '白藏', '阿德勒', '卡厄斯'):
            self.assertTrue(is_excluded(name), name)
        for name in ('异能者·零(男)', '异能者·零(女)', '男主', '女主'):
            self.assertTrue(is_excluded(name), name)
        for name in ('早雾', '安魂曲', '伊洛伊', '真红'):
            self.assertFalse(is_excluded(name), name)

        # 过滤必须接在读表之后：被排除的名称一旦进入 role_map，下游按 ID 建候选时无从区分。
        source = roles_path.read_text(encoding='utf-8-sig')
        self.assertIn('if not _is_excluded_nte_role(role_name)', source)


class DivorceScopeTests(unittest.TestCase):
    def test_divorce_only_writes_the_requested_bucket(self) -> None:
        # 写回必须只有「当前桶 + 当前用户」这一条：跨池清理会让「离婚」把「老公离婚」
        # 该管的东西也一起离掉，而各模式本就有各自的命令。
        source = (ROOT / 'TodayWaifu' / 'divorce.py').read_text(encoding='utf-8-sig')
        self.assertIn(
            'await _save_daily_records(ev, [(bucket_name, user_key, updated_record)])',
            source,
        )
        self.assertNotIn('ALL_DAILY_RECORD_KINDS', source)
        # 每张记录表都要有独立入口；漏一个等于该模式没有离婚出口，用户只能等次日。
        for fn, kind in (
            ('divorce_wife', 'wife'),
            ('divorce_husband', 'husband'),
            ('divorce_loli', 'loli'),
            ('divorce_shota', 'shota'),
            ('divorce_nte', 'nte'),
            ('divorce_pgr', 'pgr'),
            ('divorce_endfield', 'endfield'),
            ('divorce_silver', 'silver'),
        ):
            start = source.index(f'async def {fn}(')
            end = source.find('\nasync def ', start + 1)
            block = source[start : end if end >= 0 else None]
            if kind == 'husband':
                # 裸词「老公离婚」不写死鸣潮：出入口跟随本群默认游戏，具体池由解析函数给出
                # （解析规则本身由 test_husband_follows_group_game 覆盖）
                self.assertIn('husband_target_for_event(', block, f'{fn} 未跟随本群默认游戏')
                continue
            self.assertIn(f"'{kind}'", block, f'{fn} 未按模式调用 _send_divorce')

    def test_divorced_state_takes_precedence_over_old_transfer_flags(self) -> None:
        # 同一条记录可能同时带 stolen_by、gifted_to 与 divorced：这些字段由互不协调的抢、
        # 送路径写入。若判定顺序反转，显式离婚会被误报为「被抢走」，用户看到的原因与事实不符。
        wife_state = _extract_function(
            ROOT / 'TodayWaifu' / 'daily_store.py',
            '_wife_state',
            {'Any': Any},
        )

        self.assertEqual(
            wife_state(
                {
                    'name': '露西亚',
                    'stolen_by': 'u2',
                    'gifted_to': 'u3',
                    'divorced': True,
                }
            ),
            'divorced',
        )

    def test_loli_divorce_result_hides_internal_image_id(self) -> None:
        # 萝莉记录名取自图片文件名（如「萝莉图b1b06da1」），直接回显会向用户暴露内部图片
        # 标识，且与用户所见的「今日萝莉」不一致（8c89b79）。
        result_name = _extract_function(
            ROOT / 'TodayWaifu' / 'divorce.py',
            '_divorce_result_name',
            {},
        )

        self.assertEqual(result_name('loli', '萝莉图b1b06da1'), '今日萝莉')
        self.assertEqual(result_name('pgr', '露西亚'), '露西亚')


if __name__ == '__main__':
    unittest.main()
