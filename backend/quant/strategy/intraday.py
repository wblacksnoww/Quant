"""盘中触发：用日线 OHLC 模拟「盘中就能止损/止盈」。

**为什么需要这个模块**

日线策略的天然缺陷是**一天只有一次决策机会**：收盘算信号、次日开盘执行。
实测 2026-11-05（NVDA 单日 −9.26%）这一天：

    前收 200.13 → 开盘 196.07（缺口 −2.03%）→ 收盘 181.60（盘中 −7.38%）

那 80% 的跌幅发生在**盘中**，次日开盘才反应等于已经跌完。任何日线策略
都无法规避，这不是调参问题。

**没有分钟数据怎么办**

股票日线数据源不提供分钟线（``DataProvider.intraday`` 仅 A 股/加密可用），
但日线 bar 自带 ``open/high/low/close`` —— 这已经足够判断**当天价格是否
穿越了某个触发线**。行业标准做法是：

1. 用上一根 bar 收盘算出的触发价（如止损线）作为条件价；
2. 若当天 ``low`` 触及该价位，视为盘中触发，按条件价成交；
3. 当日缺口穿越（``open`` 已在条件价之下）时按 ``open`` 成交 —— 更保守；
4. 触发后当天不再加仓（避免同一根 bar 反复进出）。

这个模型**不含未来函数**：触发判断只用到当天已知的 OHLC 与上一根 bar
算出的条件价，不含当日收盘后的信息。它也无法还原盘中路径（先触低点还是
先触高点），所以同一根 bar 上多空两个触发线都命中时，**一律按不利方向
处理**（保守假设），并把该情况记入 ``ambiguous`` 供审计。

**职责边界**

本模块只回答一个问题：「这一根 bar 里，价格有没有触发我的条件线，按什么
价成交」。它不决定触发价、不改账户、不发订单 —— 那些属于策略与账户。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from ..core.types import Bar


class TriggerKind(str, Enum):
    """触发类型。"""

    STOP_LOSS = "stop_loss"  # 跌破止损线，卖出
    TAKE_PROFIT = "take_profit"  # 涨过止盈线，卖出
    NEWS_EXIT = "news_exit"  # 新闻转空，直接离场
    NONE = "none"


class FillReference(str, Enum):
    """成交价参考基准。"""

    TRIGGER_PRICE = "trigger_price"  # 按条件价成交（盘中穿越的常态）
    OPEN = "open"  # 开盘即跳空穿越，按开盘价成交（更真实）
    LOWER = "lower"  # 取两者中更不利的一方（保守）


@dataclass(frozen=True, slots=True)
class TriggerSpec:
    """一条触发规则。

    :param kind: 触发类型，决定方向与语义
    :param price: 条件价（由策略在上一根 bar 收盘后算出）
    :param reference: 成交价基准
    """

    kind: TriggerKind
    price: float
    reference: FillReference = FillReference.LOWER


@dataclass(frozen=True, slots=True)
class TriggerResult:
    """单根 bar 的触发判定结果。"""

    triggered: bool = False
    kind: TriggerKind = TriggerKind.NONE
    fill_price: float = 0.0
    # 同一根 bar 上多个条件线都命中，无法判断盘中先后 —— 已按保守方向处理
    ambiguous: bool = False
    detail: str = ""

    @property
    def is_exit(self) -> bool:
        return self.triggered and self.kind is not TriggerKind.NONE


def evaluate_exit(
    bar: Bar,
    *,
    stop_loss: float | None = None,
    take_profit: float | None = None,
    news_exit: bool = False,
) -> TriggerResult:
    """判断这根 bar 内部是否触发了离场条件。

    优先级：止损 > 新闻离场 > 止盈。**止损优先是因为它是风险控制**，
    在同一根 bar 无法区分先后时，假设先止损是保守且符合风控直觉的选择。

    :param bar: 当前 bar（日线含完整 OHLC）
    :param stop_loss: 止损价，低于它视为触发；None 表示不启用
    :param take_profit: 止盈价，高于它视为触发；None 表示不启用
    :param news_exit: 新闻因子是否已转为离场信号（收盘后可得，作用于次日）
    """
    hits: list[tuple[TriggerKind, TriggerSpec]] = []

    if stop_loss is not None and stop_loss > 0 and bar.low <= stop_loss:
        hits.append((TriggerKind.STOP_LOSS, TriggerSpec(TriggerKind.STOP_LOSS, stop_loss)))
    if take_profit is not None and take_profit > 0 and bar.high >= take_profit:
        hits.append((TriggerKind.TAKE_PROFIT, TriggerSpec(TriggerKind.TAKE_PROFIT, take_profit)))

    # 跳空开盘直接越过条件价：按开盘价成交更真实（止损价根本成交不到）
    if hits:
        kind, spec = hits[0]
        price = _resolve_fill(bar, spec)
        ambiguous = len(hits) > 1
        detail = f"{kind.value} 触发：{bar.low:.2f}~{bar.high:.2f} 穿越 {spec.price:.2f}"
        if ambiguous:
            detail += f"（同 bar 内 {len(hits)} 条线均命中，按保守方向取 {kind.value}）"
        return TriggerResult(
            triggered=True,
            kind=kind,
            fill_price=price,
            ambiguous=ambiguous,
            detail=detail,
        )

    # 新闻离场不依赖价格，按收盘价执行（信号本身来自收盘后）
    if news_exit:
        return TriggerResult(
            triggered=True,
            kind=TriggerKind.NEWS_EXIT,
            fill_price=bar.close,
            detail="新闻因子转空，收盘离场",
        )

    return TriggerResult()


def _resolve_fill(bar: Bar, spec: TriggerSpec) -> float:
    """按基准决定成交价。

    关键在于**两种触发类型的「保守」方向相反**，不能一律取 min/max：

    * **止损**：开盘跳空跌破止损线时，止损价根本成交不到，只能按更低的
      开盘价成交。取 ``min(止损价, 开盘价)`` —— 这是更不利的价格，
      符合「宁可高估亏损」的风控直觉。
    * **止盈**：开盘跳空高开越过止盈线时，实际能卖在更高的开盘价。此时
      按更低的止盈价算反而是**低估**了收益。正确的保守做法是承认跳空
      带来的额外收益，按 ``max(止盈价, 开盘价)``。

    统一的表述是：**取盘中真实可达的那个价格**。开盘价已经越过条件价时，
    条件价不可达，只能用开盘价；否则条件价就是成交价。
    """
    if spec.reference is FillReference.TRIGGER_PRICE:
        return spec.price
    if spec.reference is FillReference.OPEN:
        return bar.open
    # LOWER：按「盘中真实可达价」取，方向由触发类型决定
    if spec.kind is TriggerKind.STOP_LOSS:
        # 卖出止损：跳空低开则成交在开盘，否则成交在止损价
        return min(spec.price, bar.open)
    # 卖出止盈：跳空高开则成交在开盘，否则成交在止盈价
    return max(spec.price, bar.open)


@dataclass
class IntradayGuard:
    """盘中守卫：为一组标的维护当日触发状态。

    状态很小（每个标的今天是否已触发过），但**必要性很高**：没有它，
    同一根 bar 反复评估会重复产生离场信号，导致账户反复卖出。
    """

    _fired: dict[str, TriggerKind] = field(default_factory=dict)
    _day: object | None = None

    def reset_if_new_day(self, day: object) -> bool:
        """跨日时清空状态，返回是否发生了重置。"""
        if self._day == day:
            return False
        self._day = day
        self._fired.clear()
        return True

    def already_fired(self, symbol: str) -> bool:
        return symbol in self._fired

    def mark(self, symbol: str, kind: TriggerKind) -> None:
        self._fired[symbol] = kind

    def evaluate(
        self,
        bar: Bar,
        *,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        news_exit: bool = False,
    ) -> TriggerResult:
        """带状态评估：当日已触发过的标的不再重复触发。"""
        self.reset_if_new_day(bar.dt.date())
        if self.already_fired(bar.symbol):
            return TriggerResult(detail="当日已触发过，跳过")

        result = evaluate_exit(bar, stop_loss=stop_loss, take_profit=take_profit, news_exit=news_exit)
        if result.triggered:
            self.mark(bar.symbol, result.kind)
        return result


__all__ = [
    "FillReference",
    "IntradayGuard",
    "TriggerKind",
    "TriggerResult",
    "TriggerSpec",
    "evaluate_exit",
]
