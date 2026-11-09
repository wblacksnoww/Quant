"""两个成本/风控口径缺陷的回归测试。

1. **陈旧价**：``Account.last_price()`` 曾优先返回 ``Position.last_price``，
   而 ``mark_price()`` 只在持仓非空时更新它。于是「持仓 → 平仓」之后，
   该标的的最新价永久冻结在平仓前那一刻，所有按「价 × 数量」估敞口的
   逻辑（风控名义市值、买入资金校验）都在用过期价格。
   实测后果：BTC 从 88,348 跌到 68,117 时，一次 93% 权益的开仓被算成
   120.8% 而遭 ``max_position_pct`` 拒绝，同一标的后续金叉信号全部误杀，
   RSI 策略的误拒率高达 61%~75%——"成交量怎么这么少"的直接原因。

2. **滑点重复计费**：撮合层既把滑点写进成交价，又在 ``FeeBreakdown`` 里
   再记一笔，而落账是 ``gross + fees.total``，同一笔滑点被扣两次
   （1% 滑点实测扣 2%）。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from quant.core.portfolio import Account
from quant.core.types import Bar, Fill, Order, OrderType, Side
from quant.execution.cost import CostModel
from quant.execution.matching import MatchingEngine
from quant.risk.base import RiskManager


def make_bar(**overrides) -> Bar:
    defaults = {
        "symbol": "US:SPY",
        "dt": datetime(2026, 1, 5),
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
        "volume": 1_000_000,
    }
    defaults.update(overrides)
    return Bar(**defaults)


def slippage_only_cost(bps: float = 100.0) -> CostModel:
    """只有滑点的成本模型，便于把滑点从佣金/税费里隔离出来。"""
    return CostModel(
        commission_rate=0.0,
        min_commission=0.0,
        stamp_tax_rate=0.0,
        transfer_fee_rate=0.0,
        slippage_bps=bps,
    )


# --------------------------------------------------------------------------- #
# 1. 陈旧价
# --------------------------------------------------------------------------- #
def test_last_price_follows_mark_after_position_is_closed():
    """平仓后仍要能读到最新盯市价，而不是平仓前的冻结价。"""
    account = Account(100_000.0)
    pos = account.get_position("US:SPY")
    pos.quantity = 100.0
    pos.avg_cost = 80.0
    account.mark_price("US:SPY", 88.35)  # 持仓期间的最后一个收盘价

    assert account.last_price("US:SPY") == pytest.approx(88.35)

    pos.quantity = 0.0  # 平仓：mark_price 从此不再更新 pos.last_price
    pos.avg_cost = 0.0
    account.mark_price("US:SPY", 68.12)  # 之后每天继续盯市

    assert account.last_price("US:SPY") == pytest.approx(68.12)


def test_position_limit_uses_latest_mark_not_stale_position_price():
    """风控必须按最新价算敞口，否则合规仓位会被误判超限。"""
    account = Account(100_000.0)
    pos = account.get_position("US:SPY")
    pos.quantity = 100.0
    pos.avg_cost = 80.0
    account.mark_price("US:SPY", 88.35)  # 平仓前的旧价，远高于现价
    pos.quantity = 0.0
    pos.avg_cost = 0.0
    account.mark_price("US:SPY", 68.12)  # 最新价

    manager = RiskManager.from_config([{"id": "max_position_pct", "limit": 0.98}])
    # 930 股 × 68.12 ≈ 63,352，占权益 63%：远低于 98% 上限。
    # 若用陈旧价 88.35 计算，会得到 82% —— 这里还不至于拒单，
    # 所以再叠加一个「旧价是现价两倍」的场景锁定误拒。
    order = Order("US:SPY", Side.BUY, 930)
    assert manager.pre_trade(order, account, now=datetime(2026, 3, 6, tzinfo=UTC)).allowed

    account2 = Account(100_000.0)
    pos2 = account2.get_position("US:SPY")
    pos2.quantity = 100.0
    pos2.avg_cost = 80.0
    account2.mark_price("US:SPY", 200.0)  # 平仓前的旧价是现价的两倍
    pos2.quantity = 0.0
    pos2.avg_cost = 0.0
    account2.mark_price("US:SPY", 68.12)

    # 1300 股 × 68.12 ≈ 88,556 = 88.6% 权益，合规；
    # 用旧价 200 会算成 260% 而拒单。
    order2 = Order("US:SPY", Side.BUY, 1300)
    decision = manager.pre_trade(order2, account2, now=datetime(2026, 3, 6, tzinfo=UTC))
    assert decision.allowed, decision.reason


# --------------------------------------------------------------------------- #
# 2. 滑点只收一次
# --------------------------------------------------------------------------- #
def test_fill_price_does_not_carry_slippage():
    """成交价必须等于基准价：滑点走费用，不藏在价格里。"""
    engine = MatchingEngine(cost_model=slippage_only_cost(100.0))
    order = Order("US:SPY", Side.BUY, 100, OrderType.MARKET)

    outcome = engine.match(order, make_bar(open=100.0), available_cash=100_000.0)

    assert outcome.filled
    assert outcome.fill_price == pytest.approx(100.0)
    fees = engine.fees(order, outcome.fill_price, outcome.quantity, 100.0)
    assert fees.slippage == pytest.approx(100.0)  # 1% × 100 股 × 100 元


def test_slippage_is_charged_exactly_once_on_cash():
    """现金减少额 = 成交额 + 一次滑点，不能是两次。"""
    engine = MatchingEngine(cost_model=slippage_only_cost(100.0))
    account = Account(100_000.0)
    order = Order("US:SPY", Side.BUY, 100, OrderType.MARKET)

    outcome = engine.match(order, make_bar(open=100.0), available_cash=account.available_cash)
    fees = engine.fees(order, outcome.fill_price, outcome.quantity, 100.0)
    account.apply_fill(
        Fill(
            order_id=order.id,
            symbol=order.symbol,
            side=Side.BUY,
            quantity=outcome.quantity,
            price=outcome.fill_price,
            dt=datetime(2026, 1, 5),
            fees=fees,
        )
    )

    # 10,000 成交额 + 100 滑点 = 实付 10,100；曾因成交价也含滑点而扣成 10,200
    assert account.cash == pytest.approx(89_900.0)


def test_sell_proceeds_deduct_slippage_once():
    """卖出侧同理：回款 = 成交额 - 一次滑点。"""
    engine = MatchingEngine(cost_model=slippage_only_cost(100.0))
    account = Account(1_000.0)
    pos = account.get_position("US:SPY")
    pos.quantity = 100.0
    pos.avg_cost = 90.0
    account.mark_price("US:SPY", 100.0)

    order = Order("US:SPY", Side.SELL, 100, OrderType.MARKET)
    outcome = engine.match(order, make_bar(open=100.0), available_cash=account.available_cash)
    fees = engine.fees(order, outcome.fill_price, outcome.quantity, 100.0)
    account.apply_fill(
        Fill(
            order_id=order.id,
            symbol=order.symbol,
            side=Side.SELL,
            quantity=outcome.quantity,
            price=outcome.fill_price,
            dt=datetime(2026, 1, 5),
            fees=fees,
        )
    )

    # 期初 1,000 + 回款 9,900（10,000 成交额 - 100 滑点）
    assert account.cash == pytest.approx(10_900.0)


def test_buy_cost_estimate_includes_slippage():
    """资金估算与实扣口径一致，否则「刚好买满」会在落账时现金不足。"""
    cost = slippage_only_cost(100.0)
    assert cost.estimate_buy_cost(100.0, 100) == pytest.approx(10_100.0)
    assert cost.estimate_sell_proceeds(100.0, 100) == pytest.approx(9_900.0)
