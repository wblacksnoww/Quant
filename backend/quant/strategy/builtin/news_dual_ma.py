"""双均线 + 新闻/政策过滤：演示"信息面因子 + 统一退出决策"。

## 为什么是 spec 驱动

这个策略**不再自己算指标**。它把参数翻译成一份 spec v1，交给 C++
``SpecEvaluator`` 求值 —— 与拼装策略、与交易网关共用同一份解释器。

新闻因子通过 ``extras`` 列传入 C++（``Columns::at()`` 原生支持任意字段名），
所以"技术信号 + 新闻门槛"这类组合不需要 C++ 侧新增策略类型。

这样做的收益：回测 / 纸盘 / 实盘三处跑的是**同一段求值代码**，
不会出现"回测里新闻过滤生效、实盘里失效"这种无声漂移。

## 逻辑

* 入场：快慢均线金叉，且通过新闻门槛（置信度 / 情绪 / 政策风险）；
* 出场：止损、止盈、政策风险、负面情绪、死叉 —— 收敛成唯一动作并带结构化原因。
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from ...core.types import Bar
from ..base import ParamSpec, Strategy
from ..builtin.dual_ma import DualMaStrategy
from ..custom_fields import news_field
from ..exits import ExitDecision, ExitReason
from ..indicators import crossover, sma
from ..registry import register_strategy

STRATEGY_ID = "news_dual_ma"


def build_spec(
    *,
    fast: int = 10,
    slow: int = 30,
    position_pct: float = 0.95,
    stop_loss: float = 0.08,
    take_profit: float = 0.0,
    news_window: str = "1h",
    min_confidence: float = 0.0,
    min_sentiment: float = -1.0,
    max_policy_risk: float = 1.0,
    require_news: bool = False,
    exit_policy_risk: float = 1.0,
    exit_sentiment: float = -1.0,
) -> dict[str, Any]:
    """把策略参数翻译成 spec v1（C++ 可直接编译的那种）。

    新闻字段名与聚合窗口绑定（见 ``custom_fields.NEWS_FIELDS``）：
    ``news_sentiment`` 是 1h 窗口，``news_sentiment_1d`` 是 1d 窗口。
    这里按 ``news_window`` 取对应后缀 —— 早前写成"不是 1h 就用 _1d"，
    于是选 15m / 4h 都会悄悄落到 1d 字段，参数与行为不一致。
    """
    sentiment_field = news_field("sentiment", news_window)
    confidence_field = news_field("confidence", news_window)
    policy_field = news_field("policy_risk", news_window)
    count_field = news_field("event_count", news_window)

    sma_fast = {"kind": "indicator", "name": "sma", "params": {"period": int(fast)}}
    sma_slow = {"kind": "indicator", "name": "sma", "params": {"period": int(slow)}}

    entry: list[dict[str, Any]] = [
        {"type": "cross_above", "left": sma_fast, "right": sma_slow},
    ]
    # 新闻条件始终显式写入 spec —— 即使取默认值。
    # 早期实现只在"参数比默认更严"时才加条件，结果 min_sentiment=-1.0（默认）
    # 完全不产生新闻条件，spec 退化成纯双均线，新闻数据也就不必物化
    # （factor() 零调用）。那会让"新闻策略"名不副实，且掩盖了新闻链路故障。
    entry.append(
        {
            "type": "gte",
            "left": {"kind": "field", "field": sentiment_field},
            "right": {"kind": "const", "value": float(min_sentiment)},
        }
    )
    entry.append(
        {
            "type": "gte",
            "left": {"kind": "field", "field": confidence_field},
            "right": {"kind": "const", "value": float(min_confidence)},
        }
    )
    if require_news:
        entry.append(
            {
                "type": "gt",
                "left": {"kind": "field", "field": count_field},
                "right": {"kind": "const", "value": 0.0},
            }
        )
    if max_policy_risk < 1.0:
        entry.append(
            {
                "type": "lte",
                "left": {"kind": "field", "field": policy_field},
                "right": {"kind": "const", "value": float(max_policy_risk)},
            }
        )

    # 出场条件：死叉为主；政策风险/情绪转负是"必须走"的硬约束。
    # 这两个参数早前在 ParamSpec 里有、spec 里却没用，等于界面上调了不生效。
    # 默认阈值（1.0 / -1.0）下不添加条件，既有回测基线逐点不变。
    exit_conds: list[dict[str, Any]] = [
        {"type": "cross_below", "left": sma_fast, "right": sma_slow},
    ]
    if float(exit_policy_risk) < 1.0:
        exit_conds.append(
            {
                "type": "gte",
                "left": {"kind": "field", "field": policy_field},
                "right": {"kind": "const", "value": float(exit_policy_risk)},
            }
        )
    if float(exit_sentiment) > -1.0:
        exit_conds.append(
            {
                "type": "lte",
                "left": {"kind": "field", "field": sentiment_field},
                "right": {"kind": "const", "value": float(exit_sentiment)},
            }
        )

    return {
        "version": 1,
        "description": f"双均线 {fast}/{slow} + 新闻过滤（{news_window}）",
        "category": "trend",
        "entry": entry,
        "exit": exit_conds,
        "position_pct": float(position_pct),
        "stop_loss": float(stop_loss),
        "take_profit": float(take_profit),
    }


@register_strategy
class NewsDualMaStrategy(Strategy):
    strategy_id = STRATEGY_ID
    display_name = "双均线 + 新闻政策"
    category = "trend"
    description = (
        "双均线金叉入场，叠加新闻/政策因子过滤：政策风险过高或情绪转负时退出。"
        "需要先在「新闻」页录入带情绪与政策风险的历史/实时新闻。"
        "信号由 C++ 解释器求值，与拼装策略、交易网关共用同一份实现。"
    )
    long_note = "金叉且新闻因子过关（情绪、政策风险都在阈值内）时入场，新闻转向不利时清仓。"
    short_note = (
        "做空时信号反向：金叉且新闻过关时开空、新闻转向不利时平空，"
        "新闻过滤照常生效。与双均线一样属于逆势做空，不是「利空做空」策略。"
    )

    param_specs = DualMaStrategy.param_specs + (
        ParamSpec(
            "news_window",
            "choice",
            "1h",
            choices=("15m", "1h", "4h", "1d"),
            description="新闻因子聚合窗口",
        ),
        ParamSpec("min_confidence", "float", 0.0, 0.0, 1.0, 0.05, description="入场所需最低新闻置信度"),
        ParamSpec("min_sentiment", "float", -1.0, -1.0, 1.0, 0.05, description="入场最低情绪（-1~1）"),
        ParamSpec("max_policy_risk", "float", 1.0, 0.0, 1.0, 0.05, description="入场允许的最高政策风险"),
        ParamSpec("exit_policy_risk", "float", 1.0, 0.0, 1.0, 0.05, description="触发清仓的政策风险阈值"),
        ParamSpec("exit_sentiment", "float", -1.0, -1.0, 1.0, 0.05, description="触发清仓的情绪阈值"),
        ParamSpec("require_news", "bool", False, description="没有新闻时是否禁止入场"),
        ParamSpec("news_half_life", "float", 24.0, 1.0, 168.0, 1.0, description="新闻衰减半衰期（小时）"),
    )

    def __init__(self, ctx, params=None):
        super().__init__(ctx, params)
        if self.params["fast"] >= self.params["slow"]:
            raise ValueError("fast 必须小于 slow")
        # 把参数翻译成 spec，后续信号求值全部交给 C++
        self.spec = build_spec(
            fast=int(self.params["fast"]),
            slow=int(self.params["slow"]),
            position_pct=float(self.params["position_pct"]),
            stop_loss=float(self.params["stop_loss"]),
            take_profit=float(self.params["take_profit"]),
            news_window=str(self.params["news_window"]),
            min_confidence=float(self.params["min_confidence"]),
            min_sentiment=float(self.params["min_sentiment"]),
            max_policy_risk=float(self.params["max_policy_risk"]),
            require_news=bool(self.params["require_news"]),
            # 与 Python 腿的出场规则保持同一套阈值，避免"回测不触发、实盘触发"
            exit_policy_risk=float(self.params["exit_policy_risk"]),
            exit_sentiment=float(self.params["exit_sentiment"]),
        )

    def on_bar(self, bar: Bar) -> None:
        """Python 信号腿（纸盘 / 实盘用）。

        回测里这个策略交给 C++ spec 求值（见 ``NATIVE_STRATEGIES``），走不到
        这里；但纸盘/实盘是以 ``TradingSession`` 为核心的 Python 增量链路。
        早期实现在这里直接抛 ``NotImplementedError``，等于"新闻策略永远不能
        实盘"—— 一启动就崩，用户只会以为新闻数据坏了。

        这里按 :func:`build_spec` 的同一套条件逐条实现，并补上 spec 里漏掉的
        两条**出场**规则（政策风险、情绪转负），保证两条执行路径语义一致。

        价格一律走 ``self.price()``：刷新链路下它返回的是"此刻的实时价"，
        而不是未定型活 bar 的 close。新闻因子与价格共用同一个 ``ctx.now``，
        这就是"对新闻还要当时的价格"。
        """
        frame = self.history(bar.symbol)
        need = int(self.params["slow"]) + 2
        if len(frame) < need:
            return
        pos = self.position(bar.symbol)
        if self.has_open_order(bar.symbol):
            return

        close: pd.Series = frame["close"]
        fast_ma = sma(close, int(self.params["fast"]))
        slow_ma = sma(close, int(self.params["slow"]))
        signal = float(crossover(fast_ma, slow_ma).iloc[-1])

        window = str(self.params["news_window"])
        factor = self.ctx.news_factor(
            bar.symbol,
            window=window,
            half_life_hours=float(self.params["news_half_life"]),
        )
        price = self.price(bar.symbol)
        max_policy = float(self.params["max_policy_risk"])

        # --- 持仓管理：多条退出规则 → 一个动作 ---------------------------- #
        decisions: list[ExitDecision] = []
        if not pos.is_flat and pos.available > 0:
            cost = pos.avg_cost
            if cost > 0:
                pnl = price / cost - 1.0
                if float(self.params["stop_loss"]) > 0 and pnl <= -float(self.params["stop_loss"]):
                    self.log(f"{bar.symbol} 触发止损 {pnl:.2%}")
                    decisions.append(
                        ExitDecision("close", ExitReason.STOP_LOSS, priority=100, detail={"pnl": pnl})
                    )
                if float(self.params["take_profit"]) > 0 and pnl >= float(self.params["take_profit"]):
                    self.log(f"{bar.symbol} 触发止盈 {pnl:.2%}")
                    decisions.append(
                        ExitDecision("close", ExitReason.TAKE_PROFIT, priority=80, detail={"pnl": pnl})
                    )
            # 政策风险是硬约束，优先于技术信号
            exit_policy = float(self.params["exit_policy_risk"])
            if exit_policy < 1.0 and factor.policy_risk >= exit_policy:
                self.log(f"{bar.symbol} 政策风险 {factor.policy_risk:.2f} 超过阈值 {exit_policy:.2f}")
                decisions.append(
                    ExitDecision(
                        "close",
                        ExitReason.POLICY_RISK,
                        priority=95,
                        detail={"policy_risk": factor.policy_risk, "threshold": exit_policy},
                    )
                )
            exit_sentiment = float(self.params["exit_sentiment"])
            if exit_sentiment > -1.0 and factor.sentiment <= exit_sentiment:
                self.log(f"{bar.symbol} 新闻情绪 {factor.sentiment:.2f} 跌破阈值 {exit_sentiment:.2f}")
                decisions.append(
                    ExitDecision(
                        "close",
                        ExitReason.NEWS_RISK,
                        priority=90,
                        detail={"sentiment": factor.sentiment, "threshold": exit_sentiment},
                    )
                )
            if signal < 0:
                decisions.append(ExitDecision("close", ExitReason.SIGNAL, priority=50))

        if decisions:
            self.apply_exit(bar.symbol, decisions)
            return

        # --- 入场：金叉 + 新闻门槛 ---------------------------------------- #
        if signal <= 0 or not pos.is_flat:
            return
        if factor.sentiment < float(self.params["min_sentiment"]):
            return
        if factor.confidence < float(self.params["min_confidence"]):
            return
        if bool(self.params["require_news"]) and factor.event_count <= 0:
            return
        if max_policy < 1.0 and factor.policy_risk > max_policy:
            return
        self.buy(
            bar.symbol,
            percent=float(self.params["position_pct"]),
            tag="golden_cross_news",
        )


__all__ = ["NewsDualMaStrategy", "build_spec"]
