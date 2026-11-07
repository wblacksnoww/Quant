"""新闻/政策因子计算（纯函数，便于测试与回测复现）。"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..core.market_calendar import to_naive_utc
from .impacts import impacts_for, net_bias

_WINDOWS = {
    "5m": 5 / 60,
    "15m": 15 / 60,
    "30m": 0.5,
    "1h": 1.0,
    "4h": 4.0,
    "1d": 24.0,
    "7d": 24.0 * 7,
}


def parse_window(window: str) -> float:
    """返回时间窗小时数；未知窗口按 1 小时。"""
    return _WINDOWS.get(str(window or "").strip().lower(), 1.0)


def _naive_utc(value: datetime) -> datetime:
    """统一成 UTC naive，与 ``published_at`` 的存储口径一致。

    实现下沉到 :mod:`quant.core.market_calendar`，全系统共用一套换算，
    避免各处自行 ``+8 小时`` 导致口径漂移。
    """
    return to_naive_utc(value)


@dataclass
class NewsFactor:
    symbol: str
    as_of: datetime
    window: str
    sentiment: float = 0.0
    policy_risk: float = 0.0
    confidence: float = 0.0
    event_count: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def neutral(cls, symbol: str, as_of: datetime, window: str = "1h") -> NewsFactor:
        return cls(symbol=symbol, as_of=_naive_utc(as_of), window=window)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "as_of": self.as_of.isoformat(),
            "window": self.window,
            "sentiment": round(self.sentiment, 6),
            "policy_risk": round(self.policy_risk, 6),
            "confidence": round(self.confidence, 6),
            "event_count": self.event_count,
            "items": self.items,
        }


def _item_matches(raw: dict[str, Any], symbol: str) -> bool:
    """这条新闻是否"作用于"该标的。

    判断分四层，从严到宽，命中任意一层即成立：

    1. **显式标的命中**：`symbols` 里直接写了该标的。
    2. **市场归属命中**：条目的 `market` 与标的所属市场一致 —— 这是"同市场
       新闻优先"的快路径。
    3. **定向事件命中**：事件传导层（:mod:`quant.news.impacts`）确认这类事件
       对该标的所属**板块**有方向性影响。
    4. 其余一律不命中。

    **第 2 层不能否决第 3 层**，这是本函数最容易写错的地方。`market` 字段
    描述的是"这条新闻**属于**哪个板块"，而不是"它**只影响**哪个市场"。
    实测反例：2026 中期选举的 10 条英文报道全部来自 Cointelegraph（加密
    媒体），因此 `market='CRYPTO'`。若按"市场不符即拒绝"处理，这些
    「Democrats win US House」会在 NVDA 上被全部丢弃 —— 而它们恰恰是
    那轮暴跌最直接的驱动。归属是**来源属性**，影响是**内容效果**，两者
    必须分开判断。

    旧实现里 `symbols=["ALL"]` 直接返回 True 是另一个极端：一条中国央行
    新闻会同时进 A 股与美股的因子，实测 NVDA 情绪里混进过"河南新能源汽车
    下乡""中医药管理局原局长被查"。现在 `ALL` 不再放行，而是落到第 3 层
    按板块定向校验。
    """
    target = symbol.upper()
    symbols = {str(item).upper() for item in (raw.get("symbols") or [])}
    if target in symbols:
        return True

    market = target.split(":", 1)[0] if ":" in symbol else ""
    raw_market = str(raw.get("market") or "").upper()

    # 快路径：同市场的新闻直接算命中，不必走事件匹配
    if raw_market and raw_market == market:
        return True

    # 定向校验：跨市场来源（加密媒体、财经综合源）也可能是美股事件源，
    # 由事件传导层按板块判断到底有没有影响，不因来源归属一票否决。
    text = f"{raw.get('title') or ''} {raw.get('summary') or ''}"
    return bool(impacts_for(text, target))


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _naive_utc(value)
    if isinstance(value, str) and value:
        try:
            return _naive_utc(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def _item_dt(raw: dict[str, Any]) -> datetime | None:
    """条目对策略"可见"的时刻（PIT 时钟）。

    取 ``published_at``（新闻公开发布的时间），而不是 ``effective_at``
    （我们的入库时间）。原因很实际：``effective_at`` 由抓取任务写入，历史
    新闻补录时会被统一盖成"补录当天"。早前用它做时钟，导致一次补录之后
    整段历史新闻在回测里**全部落在未来**，任何 bar 都看不到 —— 实测 A 股
    日线 202/202 根 bar 的新闻因子恒为中性，"带新闻的策略"退化成纯双均线，
    且没有任何报错。

    用 ``published_at`` 表示"信息在那一刻已经公开，策略本可以读到"，这才是
    回测该有的口径；两者都用 ``min`` 取更早的一个，是为了在 ``published_at``
    缺失或被填成未来时间时退回入库时刻，避免真的引入未来函数。
    """
    published = _parse_dt(raw.get("published_at"))
    effective = _parse_dt(raw.get("effective_at"))
    if published is not None and effective is not None:
        return min(published, effective)
    return published if published is not None else effective


def compute_factor(
    items: Iterable[dict[str, Any]],
    *,
    symbol: str,
    as_of: datetime,
    window: str = "1h",
    half_life_hours: float = 24.0,
) -> NewsFactor:
    """按新闻的可见时刻做 Point-in-Time 聚合。

    * ``sentiment``：按置信度与时间衰减加权平均，[-1, 1]；
    * ``policy_risk``：窗口内最大风险（取 ``policy_risk * confidence``，避免被平均值稀释）；
    * ``confidence``：窗口内最高置信度；
    * ``items``：按影响强度排序的前 5 条，供前端展示。
    """
    as_of_naive = _naive_utc(as_of)
    hours = parse_window(window)
    cutoff = as_of_naive - timedelta(hours=hours)
    half_life = max(0.1, float(half_life_hours))

    selected: list[tuple[float, dict[str, Any]]] = []
    for raw in items:
        if not _item_matches(raw, symbol):
            continue
        effective = _item_dt(raw)
        if effective is None or effective > as_of_naive or effective < cutoff:
            continue
        age_hours = max(0.0, (as_of_naive - effective).total_seconds() / 3600.0)
        confidence = max(0.0, min(1.0, float(raw.get("confidence") or 0.0)))
        weight = confidence * math.pow(0.5, age_hours / half_life)
        if weight <= 0:
            continue
        selected.append((weight, raw))

    if not selected:
        return NewsFactor.neutral(symbol, as_of_naive, window)

    total_weight = sum(weight for weight, _ in selected)

    # 情绪 = 文本情绪与事件方向的融合。
    #
    # 为什么不能直接用文本情绪：大量英文新闻的情绪恰好为 0（词表以中文为主），
    # 而「Democrats win US House」这类标题反而因为命中 `win` 得到 +0.26 ——
    # 方向与基本面相反。事件传导层给出的是"对这只标的方向"，与文本极性无关。
    #
    # 融合方式：以事件偏置为主、文本情绪为辅。理由是文本情绪只回答
    # "这条新闻读起来是好是坏"，而事件偏置回答"对我的持仓是好是坏"。
    # 后者才是策略需要的。没有命中任何事件时退化为纯文本情绪。
    def _blend(raw: dict[str, Any]) -> tuple[float, float]:
        text_sent = float(raw.get("sentiment") or 0.0)
        title = raw.get("title") or ""
        summary = raw.get("summary") or ""
        bias, _ = net_bias(f"{title} {summary}", symbol)
        if bias == 0.0:
            return text_sent, 0.0
        # 事件偏置权重 0.7：方向由事件定，文本情绪留 0.3 的修正余量
        return 0.7 * bias + 0.3 * text_sent, bias

    sentiment = sum(weight * _blend(raw)[0] for weight, raw in selected) / total_weight
    sentiment = max(-1.0, min(1.0, sentiment))
    policy_risk = max(
        max(0.0, min(1.0, float(raw.get("policy_risk") or 0.0)))
        * max(0.0, min(1.0, float(raw.get("confidence") or 0.0)))
        for _, raw in selected
    )
    confidence = max(max(0.0, min(1.0, float(raw.get("confidence") or 0.0))) for _, raw in selected)
    ranked = sorted(
        selected,
        key=lambda pair: (
            abs(float(pair[1].get("sentiment") or 0.0)) * float(pair[1].get("confidence") or 0.0)
            + float(pair[1].get("policy_risk") or 0.0)
        ),
        reverse=True,
    )
    return NewsFactor(
        symbol=symbol,
        as_of=as_of_naive,
        window=window,
        sentiment=sentiment,
        policy_risk=policy_risk,
        confidence=confidence,
        event_count=len(selected),
        items=[dict(raw) for _, raw in ranked[:5]],
    )


__all__ = ["NewsFactor", "compute_factor", "parse_window"]
