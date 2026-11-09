"""回归：``volume == 0`` 在不同链路里语义不同，不能一律判成停牌。

## 事故模式

实时行情源（Gate/OKX/券商快照）只推**最新价**，没有完整 OHLCV。纸盘与实盘
的活 bar 是用快照拼出来的，``live_frames.upsert_bucket_row`` 里 ``volume``
只能填 0（交易所的分钟线要等这一分钟收线后才拿得到）。

而 ``MatchingEngine.match()`` 早前第一行就是::

    if bar.volume is not None and bar.volume <= 0:
        return MatchOutcome(False, reason=BlockReason.SUSPENDED, ...)

于是实时链路里**每一张单都被判"停牌"**：``_try_match`` 返回 None，订单保持
SUBMITTED 直到 ``end_of_day`` 把它置为 ``expired``。用户看到的现象是

* 策略信号明明触发了，但持仓永远不变；
* 订单列表里全是 ``expired 当日未成交``，没有一条 ``rejected``；
* ``live_frames`` 的注释还写着"实时模式关闭量能约束即可" —— 这句话是错的，
  ``volume_limit_pct=0`` 只跳过成交量**上限**，绕不过这条停牌判断。

加密 7×24 更没有停牌概念，所以 ``volume=0`` 只有一个含义：**成交量未知**。

## 修复

``MatchingEngine`` 增加 ``zero_volume_is_suspended``：

* 默认 ``True`` —— 回测语义不变，A 股当日零成交必须拒撮合；
* 纸盘/实盘显式传 ``False`` —— 未知成交量不阻止撮合。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from quant.core.events import EventBus
from quant.core.portfolio import Account
from quant.core.types import Bar, Order, OrderType, Side
from quant.execution.broker import SimBroker
from quant.execution.cost import CostModel
from quant.execution.matching import BlockReason, MatchingEngine

SYMBOL = "CRYPTO:BTC/USDT"
BASE = datetime(2026, 11, 9, 9, 0)


def _live_bar(price: float = 76_000.0, *, volume: float = 0.0) -> Bar:
    """模拟实时活 bar：只有价格，成交量还没累计出来。"""
    return Bar(
        symbol=SYMBOL,
        dt=BASE,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=volume,
        amount=price * volume,
        freq="1m",
    )


def _broker(matching: MatchingEngine, account: Account | None = None) -> SimBroker:
    return SimBroker(
        account or Account(100_000.0, name="zero_volume_test"),
        EventBus("zero_volume_test"),
        matching=matching,
        match_on_submit=True,
    )


# --------------------------------------------------------------------- #
# 语义开关本身
# --------------------------------------------------------------------- #
def test_default_still_treats_zero_volume_as_suspended():
    """默认行为不能变：A 股当日零成交就是停牌，回测基线依赖它。"""
    engine = MatchingEngine(CostModel.for_market("CRYPTO"))
    order = Order(symbol=SYMBOL, side=Side.BUY, quantity=0.1, order_type=OrderType.MARKET)

    outcome = engine.match(order, _live_bar(volume=0.0))

    assert not outcome.filled
    assert outcome.reason is BlockReason.SUSPENDED


def test_zero_volume_limit_does_not_bypass_suspension():
    """``volume_limit_pct=0`` 只关掉量能上限，**不能**绕过停牌判定。

    这条测试专门锁住那个误导性的旧注释：以为"纸盘不做量能约束"就够了，
    实际上订单依然一张都成不了交。
    """
    engine = MatchingEngine(
        CostModel.for_market("CRYPTO"),
        volume_limit_pct=0.0,
        zero_volume_is_suspended=True,
    )
    order = Order(symbol=SYMBOL, side=Side.BUY, quantity=0.1, order_type=OrderType.MARKET)

    outcome = engine.match(order, _live_bar(volume=0.0))
    assert not outcome.filled
    assert outcome.reason is BlockReason.SUSPENDED


def test_unknown_volume_allows_match_when_disabled():
    engine = MatchingEngine(
        CostModel.for_market("CRYPTO"),
        volume_limit_pct=0.0,
        zero_volume_is_suspended=False,
    )
    order = Order(symbol=SYMBOL, side=Side.BUY, quantity=0.1, order_type=OrderType.MARKET)

    outcome = engine.match(order, _live_bar(76_000.0, volume=0.0))

    assert outcome.filled, "成交量未知不应阻止撮合"
    assert outcome.fill_price == pytest.approx(76_000.0, rel=0.01)


# --------------------------------------------------------------------- #
# 端到端：纸盘配置下市价单必须真的成交
# --------------------------------------------------------------------- #
def test_paper_like_broker_fills_market_order_on_zero_volume_bar():
    """纸盘/实盘的组合配置：match_on_submit + 不做量能约束 + 未知量不算停牌。"""
    broker = _broker(
        MatchingEngine(
            CostModel.for_market("CRYPTO"),
            volume_limit_pct=0.0,
            zero_volume_is_suspended=False,
        )
    )
    broker.update_bar(_live_bar(76_000.0))

    order = Order(symbol=SYMBOL, side=Side.BUY, quantity=0.1, order_type=OrderType.MARKET)
    broker.submit(order)

    assert len(broker.fills) == 1, "纸盘市价单必须立即成交，而不是挂着等日终过期"
    assert order.status.value == "filled"
    assert broker.account.get_position(SYMBOL).quantity == pytest.approx(0.1)


def test_zero_volume_bar_would_expire_with_default_engine():
    """默认引擎下的同一笔单：不成交，并在日终过期 —— 复现事故现场。

    与上一条用例成对出现：同样的订单、同样的 bar，只有语义开关不同，
    结果一个 filled、一个 expired。这就是那次"策略永远不成交"的根因。
    """
    broker = _broker(MatchingEngine(CostModel.for_market("CRYPTO"), volume_limit_pct=0.0))
    broker.update_bar(_live_bar(76_000.0))

    order = Order(symbol=SYMBOL, side=Side.BUY, quantity=0.1, order_type=OrderType.MARKET)
    broker.submit(order)

    assert broker.fills == []
    assert order.is_open

    broker.end_of_day(BASE + timedelta(days=1))
    assert order.status.value == "expired"
