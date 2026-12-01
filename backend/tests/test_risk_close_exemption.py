"""风控：减仓单不受「单笔委托金额上限」约束。

这条规则守的是一个会让仓位彻底锁死的事故模式。

``max_order_value_pct`` 的本意是「防手滑梭哈」，约束的是**开仓规模**。
但早期实现用同一把尺子量所有委托（``px * quantity / equity``），于是：

- 做空浮亏 → 空头名义市值 > 权益（杠杆效应）→ 平仓买单金额超限 → 拒单
- 做多浮盈 → 持仓市值 > 权益 → 减仓卖单金额超限 → 拒单

结果不是「少赚」，而是「平不掉」：策略想止损却永远发不出成交，
一路硬扛到回测结束。实测 SPY 做空双均线在 2025-11~2026-11 被拒 84 次，
空单一笔 sell 后再没平掉过。

反手单必须继续受约束：持多 100 卖 300 会净开空 200，敞口是变大的。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

from quant.core.portfolio import Account
from quant.core.types import FeeBreakdown, Fill, Side
from quant.core.types import Order as CoreOrder
from quant.engine import BacktestEngine, EngineConfig
from quant.risk.base import RiskManager

SYMBOL = "US:SPY"


def _account_with_short(quantity: float, price: float) -> Account:
    """建一笔空头持仓：卖出所得入现金，持仓记为负。"""
    account = Account(100_000.0)
    account.mark_price(SYMBOL, price)
    account.apply_fill(
        Fill(
            order_id="seed-short",
            symbol=SYMBOL,
            side=Side.SELL,
            quantity=quantity,
            price=price,
            dt=datetime(2025, 1, 2, tzinfo=UTC),
            fees=FeeBreakdown.zero(),
        )
    )
    return account


def _account_with_long(quantity: float, price: float) -> Account:
    account = Account(100_000.0)
    account.mark_price(SYMBOL, price)
    account.apply_fill(
        Fill(
            order_id="seed-long",
            symbol=SYMBOL,
            side=Side.BUY,
            quantity=quantity,
            price=price,
            dt=datetime(2025, 1, 2, tzinfo=UTC),
            fees=FeeBreakdown.zero(),
        )
    )
    return account


def _manager(limit: float = 0.98) -> RiskManager:
    return RiskManager.from_config([{"id": "max_order_value_pct", "limit": limit}])


def test_short_loss_close_is_allowed() -> None:
    """做空浮亏：空头市值超过权益，平仓买单必须放行。"""
    # 空 950 股 @100（名义 9.5 万），价格涨到 150 → 空头市值 -14.25 万
    account = _account_with_short(950, 100.0)
    account.mark_price(SYMBOL, 150.0)
    assert account.get_position(SYMBOL).quantity == pytest.approx(-950)

    # 平仓单名义金额 150*950=14.25 万，远超权益的 98%
    order = CoreOrder(SYMBOL, Side.BUY, 950)
    decision = _manager().pre_trade(order, account, now=datetime(2025, 6, 2))
    assert decision.allowed, f"平空单被风控拦截：{decision.reason}"


def test_partial_short_loss_close_is_allowed() -> None:
    """部分平空同样放行：它也在降低敞口。"""
    account = _account_with_short(950, 100.0)
    account.mark_price(SYMBOL, 150.0)
    order = CoreOrder(SYMBOL, Side.BUY, 500)
    assert _manager().pre_trade(order, account, now=datetime(2025, 6, 2)).allowed


def test_long_profit_reduce_is_allowed() -> None:
    """做多浮盈：持仓市值超过权益，减仓卖单必须放行。"""
    account = _account_with_long(950, 100.0)
    account.mark_price(SYMBOL, 160.0)  # 市值 15.2 万 > 权益
    order = CoreOrder(SYMBOL, Side.SELL, 950)
    decision = _manager().pre_trade(order, account, now=datetime(2025, 6, 2))
    assert decision.allowed, f"减仓卖单被风控拦截：{decision.reason}"


def test_reversal_increasing_exposure_is_still_blocked() -> None:
    """反手单敞口变大，仍然要拦 —— 豁免不能变成后门。"""
    account = _account_with_long(100, 100.0)
    account.mark_price(SYMBOL, 100.0)
    # 持多 100 卖 1_500：净空 1_400（绝对值变大），且名义金额 15 万 = 权益 150%
    order = CoreOrder(SYMBOL, Side.SELL, 1_500)
    decision = _manager().pre_trade(order, account, now=datetime(2025, 6, 2))
    assert not decision.allowed
    assert decision.rule == "max_order_value_pct"


def test_plain_opening_oversize_still_blocked() -> None:
    """纯开仓超过上限仍然拒绝：规则本意不能被稀释。"""
    account = Account(100_000.0)
    account.mark_price(SYMBOL, 100.0)
    order = CoreOrder(SYMBOL, Side.BUY, 1_500)  # 15 万 / 10 万 = 150%
    decision = _manager().pre_trade(order, account, now=datetime(2025, 6, 2))
    assert not decision.allowed
    assert decision.rule == "max_order_value_pct"


def _frame(prices: list[float]) -> pd.DataFrame:
    n = len(prices)
    dates = pd.bdate_range("2025-01-02", periods=n, freq="B")
    return pd.DataFrame(
        {
            "date": dates,
            "open": prices,
            "high": [p * 1.001 for p in prices],
            "low": [p * 0.999 for p in prices],
            "close": prices,
            "volume": [1_000_000.0] * n,
            "amount": [p * 1_000_000.0 for p in prices],
            "prev_close": [prices[0]] + prices[:-1],
            "limit_up": None,
            "limit_down": None,
        }
    )


class _FrameData:
    """一标的一帧的数据服务替身，走与生产相同的 ``engine.data.bars()`` 路径。"""

    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self._frames = frames

    def bars(self, symbol, start, end, *, refresh=False):
        return self._frames[symbol]

    def minute_bars(self, symbol, start, end, *, freq="1m", refresh=False):
        return self._frames[symbol]

    def history(self, symbol, start, end, *, interval="1d"):
        return self._frames[symbol]


@pytest.mark.skipif(
    __import__("quant.core_native", fromlist=["HAS_NATIVE"]).HAS_NATIVE is False,
    reason="C++ 扩展未构建",
)
@pytest.mark.parametrize("use_native", [True, False])
def test_short_position_can_close_after_loss(use_native: bool) -> None:
    """端到端：做空浮亏后必须能平仓，不能卡在空头里。

    行情走「先涨 50% 再跌回」，做空必然浮亏到市值超过权益，然后在死叉时平仓。
    修复前这条平仓单会被 max_order_value_pct 拒掉，最终持仓非零。
    """
    import quant.core_native as core_native

    original = core_native.HAS_NATIVE
    core_native.HAS_NATIVE = use_native
    try:
        # 前面先给 60 根横盘，供指标预热（引擎会从 start 向前多加载 slow 根）。
        # start 直接落在数据首行会让预热段为空，信号算不出来。
        prices = (
            [100.0] * 60
            + [100.0 + i * 0.9 for i in range(60)]  # 涨到 ~153，空单深亏
            + [153.0 - i * 1.6 for i in range(50)]  # 跌回 ~74，触发平空
            + [74.0] * 40
        )
        frame = _frame(prices)
        cfg = EngineConfig(
            strategy_id="dual_ma",
            symbols=[SYMBOL],
            start=frame["date"].iloc[60].date(),
            end=frame["date"].iloc[-1].date(),
            initial_cash=100_000.0,
            direction="short",
            params={"fast": 5, "slow": 20},
            run_id=f"close_exempt_{use_native}",
        )
        result = BacktestEngine(cfg, _FrameData({SYMBOL: frame})).run()
    finally:
        core_native.HAS_NATIVE = original

    assert result.status == "finished", result.error
    blocked = [
        o
        for o in result.orders
        if o["status"] == "rejected" and "max_order_value_pct" in str(o.get("reason") or "")
    ]
    assert not blocked, f"平仓单被金额上限拦截：{blocked[:2]}"

    sells = [t for t in result.trades if t["side"] == "sell"]
    buys = [t for t in result.trades if t["side"] == "buy"]
    assert sells, "应当先开空"
    assert buys, "浮亏后必须能买回平空，否则仓位被锁死"


# --------------------------------------------------------------------------- #
# 回撤熔断同样要放过减仓单
# --------------------------------------------------------------------------- #
def _drawdown_manager(limit: float = 0.30) -> RiskManager:
    return RiskManager.from_config([{"id": "max_drawdown", "limit": limit}])


def _seed_peak(manager: RiskManager, account: Account) -> None:
    """先跑一次 build_state，把当前权益记为峰值。"""
    manager.pre_trade(CoreOrder(SYMBOL, Side.BUY, 1), account, now=datetime(2025, 6, 2))


def test_drawdown_breaker_allows_short_close() -> None:
    """回撤熔断期间，买回平空必须放行，否则空单永久锁死。"""
    account = _account_with_short(950, 100.0)  # 权益 10 万
    manager = _drawdown_manager(0.30)
    _seed_peak(manager, account)

    account.mark_price(SYMBOL, 150.0)  # 空头亏 4.75 万 → 权益 5.25 万，回撤 47.5%
    assert account.equity() < 60_000

    order = CoreOrder(SYMBOL, Side.BUY, 950)
    decision = manager.pre_trade(order, account, now=datetime(2025, 7, 2))
    assert decision.allowed, f"熔断把平空单也拦了：{decision.reason}"


def test_drawdown_breaker_allows_long_reduce() -> None:
    """回撤熔断期间，减仓卖出同样放行。"""
    account = _account_with_long(950, 100.0)
    manager = _drawdown_manager(0.30)
    _seed_peak(manager, account)

    account.mark_price(SYMBOL, 60.0)  # 多头亏 3.8 万 → 回撤 38%
    order = CoreOrder(SYMBOL, Side.SELL, 500)
    assert manager.pre_trade(order, account, now=datetime(2025, 7, 2)).allowed


def test_drawdown_breaker_still_blocks_opening() -> None:
    """熔断本意不能丢：回撤超限时开仓依旧拒绝。"""
    account = Account(100_000.0)
    account.mark_price(SYMBOL, 100.0)
    manager = _drawdown_manager(0.30)
    manager.peak_equity = 200_000.0  # 权益 10 万 / 峰值 20 万 = 回撤 50%

    decision = manager.pre_trade(CoreOrder(SYMBOL, Side.BUY, 100), account, now=datetime(2025, 7, 2))
    assert not decision.allowed
    assert decision.rule == "max_drawdown"
