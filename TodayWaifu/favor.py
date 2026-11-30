"""今日老婆好感度：角色对用户的态度，并换算成抢夺成功率的修正。

只有「有角色名」的条目才有好感度：今日老婆 / 今日老公 / 今日战双老婆 / 今日异环老婆。
萝莉、正太没有具体角色，不参与好感度。

规则（与需求一致）：
- 基准值是 80：**所有角色对所有人默认 80 点**，这一档不加不减，抢夺成功率就等于配置值；
- 好感度只影响抢夺成功率，最多给到 ±20 个百分点（5% 一格），所以实际成功率永远不会
  跌破「配置值 −20%」，玩得再久也不会出现抢不动；
- 抢别人老婆时，**被抢的角色**对抢的人降好感（被抢的人不掉）；
- 离婚时**该角色**对离婚的人降好感；
- 每天首次有效「今日老婆类」指令给对应角色一份保底好感度。

为什么用「档位」而不是线性概率系数：
线性换算（每点 0.2%）在提示里只能写成「好感加成 −7%」这类双重否定的表述——
玩家看到一个负号，却分不清是谁被削弱、是谁被加强。分档之后每次只说一件事：
对方的好感度落在哪一档，以及它对你这次成功率的具体影响是多少。
概率公式也因此只在本模块里算一遍，命令处理器不再各自拼装，避免文案与实际判定对不上。
"""

from __future__ import annotations

from dataclasses import dataclass

from .constants import _cfg_int
from .economy_models import DEFAULT_FAVOR, DailyWifeFavor

# 好感度基准值：这一档不加不减。所有角色对所有人默认就是它（见 economy_models.DEFAULT_FAVOR）。
FAVOR_BASELINE = DEFAULT_FAVOR
# 好感度能给成功率带来的最大修正（正负各 20 个百分点）：无论好感度多高都不会更难抢。
FAVOR_MAX_RATE_DELTA = 0.20

# 每日首次抽取给该角色的好感度（配置项，缺省 10）。
DAILY_FAVOR_GAIN = 10
# 抢走别人老婆时，角色对抢夺者的好感度下降。
ROB_FAVOR_LOSS = 20
# 抢夺失败时同样下降，但只扣一半：动手来抢就让角色不快，没抢成罚得轻些。
ROB_FAVOR_LOSS_FAILED = 10
# 离婚时，角色对提出离婚者的好感度下降。
DIVORCE_FAVOR_LOSS = 15
# 送老婆成功时，角色对赠送者的好感度下降（被转手，角色不乐意）。
GIFT_FAVOR_LOSS = 10


@dataclass(frozen=True, slots=True)
class FavorDefense:
    """把好感度换算成可直接展示、可直接参与判定的档位。

    `rate_delta` 是**对抢夺成功率的有符号修正**：负数是角色舍不得走（更难抢），
    正数是角色对当前持有者好感偏低（更好抢）。判定与文案都只读这一个字段，
    因此「提示里写的加减」与「实际掷骰用的概率」不可能不一致。
    """

    favor: int
    label: str
    rate_delta: float

    @property
    def offset(self) -> int:
        """相对基准 80 的差值，正数=比默认更亲近，负数=比默认更疏远。"""
        return self.favor - FAVOR_BASELINE

    @property
    def rate_text(self) -> str:
        """带符号的修正文案，例如 `-10%` / `+15%` / `0%`。"""
        if not self.rate_delta:
            return '0%'
        sign = '+' if self.rate_delta > 0 else '-'
        return f'{sign}{abs(self.rate_delta):.0%}'

    @property
    def summary(self) -> str:
        """一句话描述这一档，例如 `好感度 80「相安无事」`。"""
        return f'好感度 {self.favor}「{self.label}」'


# 档位表：(差值区间下限, 名称, 成功率修正)。按差值升序排列，取「最后一个区间下限 <= 当前差值」
# 的档，因此正负两侧完全对称：基准 80 为 0 修正，往两边每 20 点一档、每档 5%，
# 差值到 ±61 以外就落在最外档（封顶 ±20%）。
# 差值来自既有的累积速率：抽卡 +10/天、抢夺 -20（失败 -10）、离婚 -15、送人 -10，
# 而存储层把好感度锁在 0 以上（见 economy_models.add_favor），
# 所以差值再低也只到 -80，落在「形同陌路」这一档。
_FAVOR_TIERS: tuple[tuple[int, str, float], ...] = (
    (-10**9, '形同陌路', 0.20),
    (-60, '心生芥蒂', 0.15),
    (-40, '有点疏远', 0.10),
    (-20, '略有不满', 0.05),
    (0, '相安无事', 0.0),
    (1, '略有好感', -0.05),
    (21, '颇为亲近', -0.10),
    (41, '情投意合', -0.15),
    (61, '死心塌地', -0.20),
)


def _coerce_favor(favor: object) -> int:
    """把任意输入规整成合法好感度：非法值与负数一律按 0 处理，不抛异常。"""
    try:
        return max(0, int(favor))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def favor_defense(favor: int) -> FavorDefense:
    """好感度 → 档位；基准 80 为 0 修正，两侧对称，修正封顶 ±20%。"""
    value = _coerce_favor(favor)
    offset = value - FAVOR_BASELINE
    label, rate_delta = _FAVOR_TIERS[0][1], _FAVOR_TIERS[0][2]
    for threshold, tier_label, tier_delta in _FAVOR_TIERS:
        if offset < threshold:
            break
        label, rate_delta = tier_label, tier_delta
    # 双保险：档位表以后被改动也不会突破「最多 ±20」这条对外承诺
    rate_delta = max(-FAVOR_MAX_RATE_DELTA, min(FAVOR_MAX_RATE_DELTA, rate_delta))
    return FavorDefense(favor=value, label=label, rate_delta=rate_delta)


def daily_favor_gain() -> int:
    """每日发放好感度值；非法配置回落缺省值。"""
    try:
        return _cfg_int('DailyWifeDailyFavor', DAILY_FAVOR_GAIN)
    except (TypeError, ValueError):
        return DAILY_FAVOR_GAIN


async def get_role_favor(user_id: str, bot_id: str, role_name: str) -> int:
    """读取角色对某用户的好感度；无记录为基准值 80。"""
    if not role_name:
        return FAVOR_BASELINE
    return await DailyWifeFavor.get_favor(user_id, bot_id, role_name)


async def add_role_favor(user_id: str, bot_id: str, role_name: str, delta: int) -> int:
    """调整角色对某用户的好感度并返回新值；角色名为空时视为不支持，直接返回基准值。"""
    if not role_name or delta == 0:
        return FAVOR_BASELINE
    return await DailyWifeFavor.add_favor(user_id, bot_id, role_name, delta)


async def reward_daily_favor(user_id: str, bot_id: str, role_name: str) -> int:
    """每日抽取发放好感度；返回调整后的当前好感度（不是本次增量）。"""
    if not role_name:
        return 0
    return await add_role_favor(user_id, bot_id, role_name, daily_favor_gain())


async def penalize_rob(robber_id: str, bot_id: str, role_name: str, loss: int | None = None) -> int:
    """抢夺后，该角色对抢夺者的好感度下降；失败也掉，只是扣得更少。"""
    amount = ROB_FAVOR_LOSS if loss is None else loss
    return await add_role_favor(robber_id, bot_id, role_name, -amount)


async def penalize_divorce(user_id: str, bot_id: str, role_name: str) -> int:
    """离婚后，角色对提出者的好感度下降。"""
    return await add_role_favor(user_id, bot_id, role_name, -DIVORCE_FAVOR_LOSS)


async def penalize_gift(giver_id: str, bot_id: str, role_name: str) -> int:
    """把角色送人后，角色对赠送者的好感度下降。"""
    return await add_role_favor(giver_id, bot_id, role_name, -GIFT_FAVOR_LOSS)
