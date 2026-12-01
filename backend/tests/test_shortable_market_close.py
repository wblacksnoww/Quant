"""可做空市场（CRYPTO / US / HK）下「全额平仓单被误判为裸卖空」的回归。

背景
----
``Broker.submit`` 在第一行就把订单登记进 ``_orders``（状态 PENDING，
``is_open=True``）。计算开空部分时若调用 ``_sellable(symbol)`` 而不传
``exclude_id=order.id``，``_sellable`` 会把**正在提交的这笔卖单自己**算进
「在途卖单」，于是全额平仓单得到 ``sellable == 0``，被当成全额裸卖空去
冻结保证金；做多账户现金不够就 ``reject``，策略再也平不掉仓。

该缺陷只在 ``can_short=True`` 的市场暴露：A 股日线 ``can_short=False``，
所以既有 ``test_native_equivalence.py`` 全过也发现不了。C++ ``core.cpp`` 的
``Broker::submit`` 一直写的是 ``sellable(sym, order.id)``，本身是对的；
本轮把 Python 的 ``SimBroker`` / ``LiveBroker`` 两处补成同一口径。

后果（1m 加密实测）：修复前 Python 路径 222 笔委托里 159 笔被拒，双均线
10/30 只有 63 笔成交、收益 -2.23%；C++ 路径 320 笔、-13.53%。修复后两条
路径逐笔成交与逐点权益完全一致。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import pytest

from quant import core_native
from quant.core.events import EventBus
from quant.core.portfolio import Account
from quant.core.types import FeeBreakdown, Fill, Order, OrderStatus, OrderType, Side
from quant.engine import BacktestEngine, EngineConfig
from quant.execution.adapters.base import AdapterBalance, BrokerAdapter
from quant.execution.broker import SimBroker
from quant.execution.cost import CostModel
from quant.execution.live_broker import LiveBroker
from quant.execution.matching import MatchingEngine

SYMBOL = "CRYPTO:BTC/USDT"
PRICE = 100.0
CASH = 100_000.0


def _seed_position(account: Account) -> None:
    """直接记一笔买入成交建仓，避开成交量限制等与本用例无关的行为。"""
    account.mark_price(SYMBOL, PRICE)
    account.apply_fill(
        Fill(
            order_id="seed",
            symbol=SYMBOL,
            side=Side.BUY,
            quantity=950.0,
            price=PRICE,
            dt=datetime(2026, 1, 1),
            fees=FeeBreakdown.zero(),
        )
    )


def _make_broker(account: Account, bus: EventBus) -> SimBroker:
    return SimBroker(
        account,
        bus,
        matching=MatchingEngine(cost_model=CostModel.for_market("CRYPTO")),
    )


class _FakeAdapter(BrokerAdapter):
    """只覆盖 submit 需要的最小接口；不检查连接状态。"""

    name = "fake"
    supports_sandbox = True

    def connect(self) -> None:
        return None

    def close(self) -> None:
        return None

    def place_order(self, order: Order) -> str:
        return "EXT-1"

    def cancel_order(self, external_id: str, symbol: str) -> bool:
        return True

    def fetch_balance(self) -> AdapterBalance:
        return AdapterBalance(cash=CASH, equity=CASH, currency="USDT")

    def fetch_positions(self, symbols):
        return {}

    def sync(self):
        return []


def _close_order(quantity: float) -> Order:
    return Order(symbol=SYMBOL, side=Side.SELL, quantity=quantity, order_type=OrderType.MARKET)


# --------------------------------------------------------------------------- #
# 1) 模拟券商：全额平仓不得被当成开空
# --------------------------------------------------------------------------- #
def test_sim_full_close_is_not_mistaken_for_short_open() -> None:
    account = Account(CASH, name="sim-close")
    bus = EventBus("sim-close")
    _seed_position(account)
    broker = _make_broker(account, bus)
    pos = account.get_position(SYMBOL)
    assert pos.available == pytest.approx(950.0), "加密 T+0，买入后应全额可卖"
    assert account.frozen_cash == pytest.approx(0.0)

    res = broker.submit(_close_order(pos.available))

    assert res.status is not OrderStatus.REJECTED, f"平仓单被拒：{res.reason}"
    assert account.frozen_cash == pytest.approx(0.0), "平仓不该冻结开空保证金"
    assert not res.reason


def test_sim_sellable_excludes_the_order_being_submitted() -> None:
    """_sellable 的 exclude_id 契约：本单已登记进订单簿，不能算进 pending。"""
    account = Account(CASH, name="sim-sellable")
    bus = EventBus("sim-sellable")
    _seed_position(account)
    broker = _make_broker(account, bus)
    pos = account.get_position(SYMBOL)
    order = _close_order(pos.available)
    broker.record(order)  # 模拟 submit 第一步登记

    assert broker._sellable(SYMBOL) == pytest.approx(0.0), "漏排除本单时平仓量被扣成 0"
    assert broker._sellable(SYMBOL, exclude_id=order.id) == pytest.approx(pos.available)


# --------------------------------------------------------------------------- #
# 2) 实盘券商：同一口径
# --------------------------------------------------------------------------- #
def test_live_full_close_is_not_mistaken_for_short_open() -> None:
    account = Account(CASH, name="live-close")
    bus = EventBus("live-close")
    _seed_position(account)
    pos = account.get_position(SYMBOL)
    live = LiveBroker(
        account,
        _FakeAdapter(),
        bus,
        cost_model=CostModel.for_market("CRYPTO"),
    )

    res = live.submit(_close_order(pos.available))

    assert res.status is not OrderStatus.REJECTED, f"实盘平仓单被拒：{res.reason}"
    assert account.frozen_cash == pytest.approx(0.0), "实盘平仓不该冻结开空保证金"


# --------------------------------------------------------------------------- #
# 3) 端到端：1m + CRYPTO 下 C++ 回测路径与 Python 增量路径必须等价
# --------------------------------------------------------------------------- #
def _synthetic_frame(n: int = 1200) -> pd.DataFrame:
    """交替涨跌制造多次金叉/死叉，保证两条路径都有买卖成交。"""
    base = datetime(2026, 11, 1, 0, 0)
    price = PRICE
    rows = []
    for i in range(n):
        price *= 1.012 if (i // 28) % 2 == 0 else 0.988
        rows.append(
            {
                "date": base + timedelta(minutes=i),
                "open": price,
                "high": price * 1.001,
                "low": price * 0.999,
                "close": price,
                "volume": 100.0,
                "amount": price * 100.0,
            }
        )
    return pd.DataFrame(rows)


def _config(strategy_id: str, params: dict, frame: pd.DataFrame, run_id: str) -> EngineConfig:
    return EngineConfig(
        strategy_id=strategy_id,
        symbols=[SYMBOL],
        start=frame["date"].iloc[0].date(),
        end=frame["date"].iloc[-1].date(),
        initial_cash=CASH,
        bar_interval="1m",
        market="CRYPTO",
        params=params,
        run_id=run_id,
    )


def _trades(result):
    return [
        (t["symbol"], t["side"], round(float(t["quantity"]), 6), round(float(t["price"]), 6), str(t["dt"]))
        for t in result.trades
    ]


def _curve(result):
    return [
        (str(p["dt"]), round(float(p["cash"]), 4), round(float(p["total_equity"]), 4))
        for p in result.equity_curve
    ]


@pytest.mark.skipif(not core_native.HAS_NATIVE, reason="C++ 扩展未构建")
@pytest.mark.parametrize(
    "strategy_id,params",
    [
        ("buy_hold", {"position_pct": 0.95, "rebalance_days": 0}),
        ("dual_ma", {"fast": 5, "slow": 20}),
        ("rsi_reversion", {"period": 7}),
        ("momentum_rotation", {"lookback": 10, "top_k": 1, "rebalance_days": 1, "position_pct": 0.95}),
    ],
)
def test_native_python_equivalence_on_1m_crypto(strategy_id: str, params: dict) -> None:
    """做空市场 + 分钟级：C++ 与 Python 逐笔成交、逐点权益必须一致。"""
    frame = _synthetic_frame()
    data = None

    original = core_native.HAS_NATIVE
    try:
        core_native.HAS_NATIVE = True
        cpp = BacktestEngine(
            _config(strategy_id, params, frame, "eq_cpp"), data, frames={SYMBOL: frame}
        ).run()
        core_native.HAS_NATIVE = False
        py = BacktestEngine(_config(strategy_id, params, frame, "eq_py"), data, frames={SYMBOL: frame}).run()
    finally:
        core_native.HAS_NATIVE = original

    assert cpp.status == py.status == "finished", (cpp.error, py.error)
    assert cpp.trades, "合成行情应产生成交"
    assert _trades(cpp) == _trades(py), "逐笔成交不一致（平仓单可能被误判为开空而拒单）"
    assert _curve(cpp) == _curve(py), "权益曲线不一致"
    # 精确锁死本 bug：Python 路径不得出现「平仓单被当成裸卖空」这类拒单。
    bad = [
        o for o in py.orders if o["status"] == "rejected" and "开空保证金不足" in str(o.get("reason") or "")
    ]
    assert not bad, f"{len(bad)} 笔平仓单被误判为开空而拒单"
