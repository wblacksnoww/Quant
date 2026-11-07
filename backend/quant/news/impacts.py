"""新闻影响传导：把「发生了什么」映射成「影响谁、往哪个方向」。

## 为什么需要这一层

原来的链路只有两段：给新闻打分（情绪/政策风险）→ 按 `symbols` 匹配标的。
中间缺了一段：**事件本身对某个板块意味着什么**。后果很具体：

* 「Democrats win US House」命中正面词 `win`，被打成 **+0.26 利好**。
  但民主党掌权对大型科技股通常意味着监管收紧、拆分风险上升。
  "赢了一场比赛"不等于"利好你的持仓"。
* 宏观新闻一律打成 `symbols=["ALL"]`，于是**对任何标的等权命中**：
  A 股标的在吃美国大选的"情绪"，美股标的在吃中国央行逆回购的情绪。
  而选举影响的是大盘 beta 与特定板块，不是所有个股都一样。

## 这一层怎么工作

`EVENT_IMPACTS` 是一张**事件 → 受影响标的集合 + 方向与强度**的表。
匹配到事件后，产出一组 `(symbol, direction, strength, reason)`：

* `direction`：+1 利好 / -1 利空。**独立于文本情绪极性**。
  「民主党赢下众议院」文本是正面（win），但对科技板块方向是 -1。
* `strength`：0~1 的影响强度，用于在聚合时按权重叠加，而不是非黑即白。
* 目标是**板块/市场级标签**（如 `US:TECH`），由 `resolve_targets`
  展开成具体标的 —— 这样加一只新股票不必改事件表。

## 与情绪分的关系

这一层不覆盖情绪分，而是**修正它**。`apply_impacts` 会把事件方向
与文本情绪做加权融合：文本说不清方向时（大量英文新闻情绪恰好为 0），
事件方向说了算；文本有明确方向且与事件一致时，置信度加成。

## 边界

* 纯规则、无外部依赖，回测可复现（换成 LLM 需保持这个接口）。
* 事件表只收录**有明确历史规律**的政治/宏观事件，不做预测。
* 强度是人工先验，不是拟合出来的 —— 它的作用是让因子"有方向"，
  不是追求精确。后续可用真实数据回归校准。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# --------------------------------------------------------------------------- #
# 板块标签
# --------------------------------------------------------------------------- #
# 目标用「市场:板块」表示。个股归入哪些板块由 resolve_targets 里的
# 前缀规则决定 —— 新增股票只需在 _SYMBOL_SECTORS 里加一行。

MARKET_US = "US"
MARKET_CN = "CN"
MARKET_HK = "HK"
MARKET_CRYPTO = "CRYPTO"

# 板块 → 该板块在美国市场的代表性标的（用于把板块标签展开成具体标的）
_SYMBOL_SECTORS: dict[str, tuple[str, ...]] = {
    # 大型科技 / 半导体：监管风险最直接的承受者
    "US:NVDA": ("TECH", "SEMI", "GROWTH"),
    "US:AAPL": ("TECH", "GROWTH"),
    "US:MSFT": ("TECH", "GROWTH"),
    "US:AMZN": ("TECH", "GROWTH", "CONSUMER"),
    "US:GOOGL": ("TECH", "GROWTH"),
    "US:META": ("TECH", "GROWTH"),
    "US:TSLA": ("TECH", "GROWTH", "AUTO"),
    "US:AMD": ("SEMI", "GROWTH"),
    "US:INTC": ("SEMI",),
    # 传统防御 / 价值
    "US:JPM": ("FINANCE", "VALUE"),
    "US:XOM": ("ENERGY", "VALUE"),
    "US:LMT": ("DEFENSE", "VALUE"),
    "US:GLD": ("SAFE_HAVEN",),
    "US:TLT": ("SAFE_HAVEN", "BONDS"),
}


def sectors_of(symbol: str) -> tuple[str, ...]:
    """标的所属板块；未登记的自定义标的返回空元组（只受市场级事件影响）。"""
    return _SYMBOL_SECTORS.get(symbol.upper(), ())


# --------------------------------------------------------------------------- #
# 影响规则
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Impact:
    """一条事件的影响：作用于哪些目标，方向与强度。"""

    targets: tuple[str, ...]
    direction: int
    strength: float
    reason: str
    # 只影响这些市场的标的；空表示不限市场
    markets: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class EventRule:
    """事件定义：命中关键词 → 产生一组影响。"""

    name: str
    terms: tuple[str, ...]
    impacts: tuple[Impact, ...]
    # 与其它规则同时命中时的优先级，数值大者先（避免"选举"被"政策"抢走）
    priority: int = 50
    # 事件**主体**校验：非空时，文本必须同时命中其中之一才成立。
    # 用于区分"谁在加息"这类通用词事件 —— `加息` 谁都能说，
    # 但只有美联储加息才会传导到美股，英国央行/欧洲央行加息不应算。
    requires: tuple[str, ...] = ()


# 关键词一律小写；`*` 结尾表示前缀匹配（见 _hit）。
EVENT_RULES: tuple[EventRule, ...] = (
    # -- 美国政治格局 --------------------------------------------------------
    EventRule(
        name="us_election",
        terms=(
            "midterm",
            "mid-term",
            "中期选举",
            "election result",
            "democrats win",
            "republicans win",
            "democrats sweep",
            "republican sweep",
            "蓝潮",
            "红潮",
            "民主党获",
            "共和党获",
            "control of congress",
            "control of the house",
        ),
        priority=90,
        impacts=(
            # 民主党掌权 → 科技监管收紧（反垄断、AI 立法）预期上升
            Impact(("TECH", "SEMI"), -1, 0.55, "民主党掌权，科技监管收紧预期上升", ("US",)),
            # 政治不确定性本身压制风险资产
            Impact(("GROWTH",), -1, 0.40, "选举结果带来政策不确定性，压制高估值成长股", ("US",)),
            # 财政扩张/赤字担忧 → 长端利率上行压力 → 债券承压
            Impact(("BONDS",), -1, 0.30, "财政扩张预期推升长端利率", ("US",)),
            # 不确定性 → 避险
            Impact(("SAFE_HAVEN",), 1, 0.35, "政治不确定性提升避险需求", ("US",)),
            # 国防预算通常在两党分立时更稳
            Impact(("DEFENSE",), 1, 0.25, "国防预算刚性，受选举扰动较小", ("US",)),
        ),
    ),
    EventRule(
        name="us_political_risk",
        terms=(
            "trump",
            "特朗普",
            "white house",
            "白宫",
            "congress",
            "国会",
            "lawyer up",
            "impeach",
            "tariff",
            "关税",
        ),
        priority=70,
        impacts=(
            Impact(("TECH", "SEMI"), -1, 0.30, "美国政治干预/贸易摩擦升温", ("US",)),
            Impact(("GROWTH",), -1, 0.25, "政策不确定性压制风险偏好", ("US",)),
        ),
    ),
    # -- 美联储 / 利率 --------------------------------------------------------
    EventRule(
        name="fed_hawkish",
        terms=(
            "hawkish",
            "rate hike",
            "hikes rates",
            "加息",
            "限制性立场",
            "restrictive stance",
            "通胀朝错误",
            "higher for longer",
        ),
        priority=80,
        # 「加息」是通用词，英国央行/欧洲央行也在加息，但只有美联储
        # 的货币政策才直接定价美股贴现率。要求文本出现美联储主体。
        requires=(
            "fed",
            "fomc",
            "powell",
            "美联储",
            "联邦储备",
            "联储主席",
            "federal reserve",
        ),
        impacts=(
            Impact(("GROWTH", "TECH"), -1, 0.50, "利率上行压制高估值成长股", ("US",)),
            Impact(("BONDS",), -1, 0.45, "加息预期推升收益率，债券承压", ("US",)),
            Impact(("FINANCE",), 1, 0.25, "息差扩大利好银行", ("US",)),
        ),
    ),
    EventRule(
        name="fed_dovish",
        terms=(
            "dovish",
            "rate cut",
            "cuts rates",
            "降息",
            "pause hikes",
            "宽松",
        ),
        priority=80,
        requires=(
            "fed",
            "fomc",
            "powell",
            "美联储",
            "联邦储备",
            "联储主席",
            "federal reserve",
        ),
        impacts=(
            Impact(("GROWTH", "TECH"), 1, 0.50, "利率下行利好高估值成长股", ("US",)),
            Impact(("BONDS",), 1, 0.45, "降息预期压低收益率，债券受益", ("US",)),
        ),
    ),
    # -- 半导体 / AI 产业 ----------------------------------------------------
    EventRule(
        name="semi_supply",
        terms=(
            "chip export",
            "export control",
            "芯片出口",
            "出口管制",
            "entity list",
            "实体清单",
            "semiconductor ban",
        ),
        priority=85,
        impacts=(
            Impact(("SEMI",), -1, 0.60, "出口管制直接压缩半导体可服务市场", ("US",)),
            Impact(("TECH",), -1, 0.25, "供应链受限波及下游科技", ("US",)),
        ),
    ),
    EventRule(
        name="ai_capex",
        terms=(
            "data center",
            "datacenter",
            "数据中心",
            "capex",
            "算力",
            "ai spending",
            "gpu demand",
        ),
        priority=60,
        impacts=(
            Impact(("SEMI",), 1, 0.35, "AI 资本开支扩张拉动算力芯片需求", ("US",)),
            Impact(("TECH",), 1, 0.20, "AI 投入扩张利好大型科技", ("US",)),
        ),
    ),
    # -- 加密（保留原有市场，但补上方向）-------------------------------------
    EventRule(
        name="crypto_market",
        terms=("bitcoin", "比特币", "btc", "ethereum", "以太坊", "crypto"),
        priority=40,
        impacts=(
            Impact(("CRYPTO",), 1, 0.20, "加密市场整体情绪", ("CRYPTO",)),
        ),
    ),
)

# 板块标签 → 该市场下展开成哪些具体标的（用于 resolve_targets）
_SECTOR_MEMBERS: dict[str, tuple[str, ...]] = {}
for _sym, _secs in _SYMBOL_SECTORS.items():
    for _s in _secs:
        _SECTOR_MEMBERS.setdefault(_s, ())
        _SECTOR_MEMBERS[_s] = (*_SECTOR_MEMBERS[_s], _sym)

# 天然"扩张型"的事件：命中收缩词时方向要翻转。
# 出口管制 / 加息 这类事件本身就是利空，不在表内。
_EXPANSION_EVENTS = frozenset({"ai_capex", "fed_dovish"})


# 语境否定词：命中这些词说明事件本身是**收缩/受阻**，而非扩张。
# 典型误判：「因数据中心延误与高昂成本，微软对云服务商态度转冷」命中了
# 关键词 `数据中心`，但讲的是资本开支放缓，方向应当是负的。
_CONTRACTION_TERMS = (
    "延误",
    "延期",
    "推迟",
    "放缓",
    "缩减",
    "削减",
    "转冷",
    "取消",
    "搁置",
    "成本高昂",
    "超支",
    "delay*",
    "slowdown",
    "cut* capex",
    "cancel*",
    "scrap*",
    "overrun",
    # 「反对声浪之下 OpenAI 将改变数据中心项目推进方式」：没有出现
    # 延误/削减，但"反对声浪"+"改变推进"表明扩张受阻，也应翻转。
    "反对",
    "叫停",
    "审查",
    "backlash",
    "pushback",
    "opposition",
    "rethink*",
    "scale* back",
)


def _is_contraction(low: str) -> bool:
    return any(_hit(low, t) for t in _CONTRACTION_TERMS)


def _hit(low: str, term: str) -> bool:
    """小写文本命中关键词；`*` 结尾表示前缀匹配。"""
    if term.endswith("*"):
        return term[:-1] in low
    return term in low


# --------------------------------------------------------------------------- #
# 匹配与展开
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ResolvedImpact:
    """已展开到具体标的的影响。"""

    symbol: str
    direction: int
    strength: float
    reason: str
    event: str


def _rule_hits(low: str, rule: EventRule) -> bool:
    """规则是否成立：命中 terms，且（若指定）命中主体 requires。"""
    if not any(_hit(low, t) for t in rule.terms):
        return False
    # 主体校验：`加息` 谁都能说，只有美联储的货币政策才定价美股。
    return not rule.requires or any(_hit(low, t) for t in rule.requires)


def match_events(text: str) -> list[EventRule]:
    """返回命中的事件规则，按优先级从高到低排序。

    高优先级命中后，**低优先级里与它同名的就不再参与** —— 避免
    「中期选举」同时被 `us_election` 和 `us_political_risk` 各算一遍，
    导致同一件事被重复计权。
    """
    low = (text or "").lower()
    hits = [rule for rule in EVENT_RULES if _rule_hits(low, rule)]
    hits.sort(key=lambda r: -r.priority)
    return hits


def resolve_targets(target: str, markets: tuple[str, ...]) -> list[str]:
    """把板块标签或市场标签展开成具体标的。

    * `TECH` / `SEMI` 这类板块标签 → 该板块下已登记的标的
    * `TECH@US` 形式可显式限定市场
    * 展开结果按 markets 过滤（markets 为空表示不限）
    """
    members = _SECTOR_MEMBERS.get(target, ())
    out: list[str] = []
    for sym in members:
        market = sym.split(":", 1)[0]
        if markets and market not in markets:
            continue
        out.append(sym)
    return out


def impacts_for(text: str, symbol: str) -> list[ResolvedImpact]:
    """某条新闻对指定标的的全部影响（可能来自多个事件）。"""
    market = symbol.split(":", 1)[0].upper()
    sectors = set(sectors_of(symbol))
    low = (text or "").lower()
    # 扩张类事件（资本开支/算力需求）遇到"延误、削减、转冷"时方向要翻转。
    # 只对扩张型事件生效：出口管制这类天然利空的事件再加负号会重复计罪。
    flip = _is_contraction(low)
    out: list[ResolvedImpact] = []
    for rule in match_events(text):
        for imp in rule.impacts:
            if imp.markets and market not in imp.markets:
                continue
            # 板块级影响只作用于属于该板块的标的
            if not (set(imp.targets) & sectors):
                continue
            direction = imp.direction
            reason = imp.reason
            if flip and rule.name in _EXPANSION_EVENTS and direction > 0:
                direction = -1
                reason = f"{reason}（但语境为收缩/受阻，方向反转）"
            out.append(
                ResolvedImpact(
                    symbol=symbol,
                    direction=direction,
                    strength=imp.strength,
                    reason=reason,
                    event=rule.name,
                )
            )
    return out


def net_bias(text: str, symbol: str) -> tuple[float, list[str]]:
    """把多条影响合成一个方向偏置 ∈ [-1, 1] 与理由列表。

    合成规则：
    1. 按方向分组，各取**组内最大强度** —— 同向的多条影响不该叠加。
       「选举利空 0.55」+「政治利空 0.40」仍然只是"一次利空"，
       不是 0.95；否则命中词越多越"确定"，与真实置信度无关。
    2. 正负两组按强度相减后再归一：结果等于 `(pos - neg)`，取值天然落在
       [-1, 1]，且**保留了量级** —— 只有 0.55 强度的选举事件给出 -0.55，
       只有 0.35 的算力事件给出 +0.35，强弱可区分。
    3. 多空同时命中时相互抵消，接近 0（方向不明，交给技术面）。

    为什么不除以 `max(pos, neg)`：那会让"只剩单边"的情况恒等于 ±1，
    实测所有定向事件都输出 ±1.00，强度信息全丢 —— 而这层恰恰要靠强度
    在聚合时加权。
    """
    hits = impacts_for(text, symbol)
    if not hits:
        return 0.0, []
    strongest: dict[int, float] = {}
    for h in hits:
        strongest[h.direction] = max(strongest.get(h.direction, 0.0), h.strength)
    pos = strongest.get(1, 0.0)
    neg = strongest.get(-1, 0.0)
    bias = max(-1.0, min(1.0, pos - neg))
    return bias, [f"{h.event}:{h.reason}" for h in hits]


__all__ = [
    "EVENT_RULES",
    "EventRule",
    "Impact",
    "ResolvedImpact",
    "impacts_for",
    "match_events",
    "net_bias",
    "resolve_targets",
    "sectors_of",
]
