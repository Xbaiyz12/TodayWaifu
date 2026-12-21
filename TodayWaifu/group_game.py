"""本群「今日老婆」默认游戏的群级覆盖（群号 → 游戏名）。

默认抽哪个作品原本只有全局配置 `DailyWifeDefaultGame`：某个群想看终末地，只能改全服
默认，其它群被迫跟着变。本模块提供按群覆盖，未设置的群继续沿用全局值。

为什么不用配置项：这是「每个群各一份」的运行数据，塞进 config.json 后控制台会出现一个
越用越长的 JSON 字符串，管理员还得手工拼群号才能改；本模块只依赖标准库，测试可直接
用 importlib 加载。
"""

from __future__ import annotations

import os
import json
import tempfile
from pathlib import Path

from .kind_metadata import DEFAULT_WIFE_GAME_MODES, canonical_game_name

GROUP_GAME_FILE_NAME = 'group_default_game.json'

# 这些词表示「撤销本群设置、改回跟随全局」。与游戏名不会冲突（没有叫「默认」的游戏），
# 且用户手输「设置本群老婆 默认」比要求他记「清除」更自然。
GROUP_GAME_RESET_WORDS = ('默认', '跟随全局', '全局', '自动', '清除', '重置', '取消')


def _store_path() -> Path:
    # 延迟导入 paths：paths 依赖 constants/role_map_store，模块级导入会把依赖方向绕成环
    from .paths import _custom_upload_data_root

    return _custom_upload_data_root() / GROUP_GAME_FILE_NAME


def normalise_game_label(raw: object) -> str:
    """把指令参数或配置文件里的值归一成中文游戏名；无法识别时返回空串。

    同时接受中文游戏名（含简称，如「白银」）、mode 名与老配置里的值：控制台写的是
    mode，而指令参数是中文。返回空串而不是回落到鸣潮，是为了让调用方能区分「用户写错了」
    与「用户确实要鸣潮」——静默回落会让写错的人以为设置成功了。
    """
    text = canonical_game_name(str(raw or '').strip().strip('"“”‘’'))
    if not text:
        return ''
    if text in DEFAULT_WIFE_GAME_MODES:
        return text
    for label, mode in DEFAULT_WIFE_GAME_MODES.items():
        if mode == text:
            return label
    return ''


def load_group_games(path: Path | None = None) -> dict[str, str]:
    """读取 群号 → 游戏名 映射。

    文件缺失、损坏、字段类型不符或游戏名无法识别时，一律按「本群未设置」处理：
    手改文件打错一个字，不该让整群的「今日老婆」失效，回落到全局默认更安全。
    """
    target = path or _store_path()
    try:
        payload = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    games: dict[str, str] = {}
    for key, value in payload.items():
        group_id = str(key or '').strip()
        label = normalise_game_label(value)
        if group_id and label:
            games[group_id] = label
    return games


def group_game_raw(group_id: str | int | None) -> str:
    """本群单独设置的游戏名；未设置（或设置无效）时返回空串，由调用方回落到全局配置。"""
    key = str(group_id or '').strip()
    if not key:
        return ''
    return load_group_games().get(key, '')


def save_group_game(group_id: str | int | None, raw: object) -> bool:
    """写入或撤销本群的游戏设置，返回是否成功。

    `raw` 为空或属于 `GROUP_GAME_RESET_WORDS` 时删除该群的条目（改回跟随全局）。
    写盘走临时文件 + `replace`：读端可能同时被抽卡命令触发，宁可看到完整的旧文件，
    也不要解析到半截 JSON。
    """
    key = str(group_id or '').strip()
    if not key:
        return False
    label = normalise_game_label(raw)
    games = load_group_games()
    if label:
        games[key] = label
    else:
        # 撤销与「参数写错」都落到这里，先看是不是撤销词；写错时不该悄悄删掉已有设置
        if str(raw or '').strip().strip('"“”‘’') not in GROUP_GAME_RESET_WORDS:
            return False
        if key not in games:
            return True
        games.pop(key, None)

    path = _store_path()
    payload = json.dumps(games, ensure_ascii=False, sort_keys=True, indent=2) + '\n'
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 同目录唯一临时文件：多个管理员在不同群同时设置时，固定名 `.tmp` 会被互相覆盖
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp'
        )
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
            file.write(payload)
        os.replace(temporary, path)
    except OSError:
        return False
    finally:
        # 失败时临时文件会残留，虽不影响读盘，但会一直占目录
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return True


__all__ = [
    'GROUP_GAME_FILE_NAME',
    'GROUP_GAME_RESET_WORDS',
    'group_game_raw',
    'load_group_games',
    'normalise_game_label',
    'save_group_game',
]
