"""回归：实时链路的"意图覆盖"与"最快刷新"。

用户要求的两件事：

1. **默认最快刷新** —— 所有策略都应该在秒级（乃至更细）地重算决策；
2. **不能实时成交的单进队列，后到的意图冲掉先到的** —— 队列里同一标的只
   保留最新一张未成交单，而不是按到达顺序逐个成交。

第 2 点不是"顺手优化"，而是实时链路能不能用的前提：刷新一旦变快，策略在
两根 bar 之间会反复改主意，若队列只追加不替换，这些**已经过时的意图**会
安静排队，然后在后续 bar 上按旧价格成交 —— 甚至先买后卖两笔互相抵消，还
各付一次手续费。真实交易所的 replace/amend 语义正是"同一标的只留最新一张"。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from quant.core.clock import SimClock
from quant.core.events import EventBus
from quant.core.portfolio import Account
from quant.core.types import Bar, Order, OrderType, Side
from quant.engine.base import FASTEST_REFRESH_SECONDS, RefreshPacer
from quant.engine.live import LiveOptions
from quant.engine.paper import PaperOptions
from quant.engine.session import TradingSession, bar_from_frame
from quant.execution.adapters.base import AdapterBalance, BrokerAdapter
from quant.execution.broker import SimBroker
from quant.execution.live_broker import LiveBroker
from quant.execution.matching import MatchingEngine
from quant.strategy.base import Strategy

SYMBOL = "CRYPTO:BTC/USDT"
OTHER = "CRYPTO:ETH/USDT"
INITIAL = 100_000.0
BASE = datetime(2026, 11, 9, 9, 0)


# --------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------- #
def _account(cash: float = INITIAL) -> Account:
    return Account(cash, name="coalesce_test")


def _limit(symbol: str = SYMBOL, qty: float = 0.1, price: float = 60_000.0) -> Order:
    return Order(
        symbol=symbol,
        side=Side.BUY,
        quantity=qty,
        order_type=OrderType.LIMIT,
        limit_price=price,
    )


def _broker(account: Account, *, coalesce: bool, match_on_submit: bool = False) -> SimBroker:
    broker = SimBroker(
        account,
        EventBus("coalesce_test"),
        matching=MatchingEngine(volume_limit_pct=0.0),
        match_on_submit=match_on_submit,
        coalesce_pending=coalesce,
    )
    # 限价单远低于市价，保证"提交后不成交"，从而进入待撮合队列
    broker.update_bar(_bar(70_000.0))
    return broker


def _bar(price: float, symbol: str = SYMBOL) -> Bar:
    return Bar(
        symbol=symbol,
        dt=BASE,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=1_000.0,
        amount=price * 1_000.0,
        freq="1m",
    )


class _FakeAdapter(BrokerAdapter):
    """只记账的假交易所：记录下单/撤单调用，不做任何网络动作。"""

    name = "fake"

    def __init__(self) -> None:
        self.placed: list[str] = []
        self.cancelled: list[str] = []
        self._seq = 0

    def connect(self) -> None: ...
    def close(self) -> None: ...

    def place_order(self, order: Order) -> str:
        self._seq += 1
        ext = f"ext-{self._seq}"
        self.placed.append(ext)
        return ext

    def cancel_order(self, external_id: str, symbol: str) -> bool:
        self.cancelled.append(external_id)
        return True

    def fetch_balance(self) -> AdapterBalance:
        return AdapterBalance(cash=INITIAL)

    def fetch_positions(self, symbols):
        return {}

    def sync(self):
        return []


# --------------------------------------------------------------------- #
# 意图覆盖
# --------------------------------------------------------------------- #
def test_new_intent_replaces_unfilled_order():
    """同一标的的第二张单必须撤掉第一张未成交单，队列里只留最新意图。"""
    account = _account()
    broker = _broker(account, coalesce=True)

    first = _limit(qty=0.1)
    broker.submit(first)
    assert first.is_open and len(broker.open_orders) == 1

    second = _limit(qty=0.2)
    broker.submit(second)

    assert not first.is_open, "旧意图必须被新意图冲掉"
    assert first.status.value == "cancelled"
    assert [o.id for o in broker.open_orders] == [second.id]
    assert broker.coalesced_orders == 1


def test_coalesce_frees_frozen_cash_for_the_new_order():
    """覆盖必须发生在资金校验之前。

    旧单冻结的钱如果没先释放，新单会因"可用资金不足"被直接拒 —— 而这恰恰是
    实时刷新最常见的路径：仓位目标变了，新单比旧单大。
    """
    # 100 万本金、价 10 万：第一张 9 手占 90 万，剩 10 万；
    # 第二张 9.5 手需要 95 万，若不撤旧单必然拒单。
    account = _account(1_000_000.0)
    broker = SimBroker(
        account,
        EventBus("coalesce_test"),
        matching=MatchingEngine(volume_limit_pct=0.0),
        coalesce_pending=True,
    )
    broker.update_bar(_bar(100_000.0))

    first = _limit(qty=9.0, price=50_000.0)
    broker.submit(first)
    assert first.is_open
    frozen_after_first = account.frozen_cash
    assert frozen_after_first > 0

    second = _limit(qty=9.5, price=50_000.0)
    broker.submit(second)

    assert second.is_open, f"新单不该被拒：{second.reason}"
    assert not first.is_open
    # 冻结额只反映最新一张单（含手续费缓冲，所以不写死数字）
    assert account.frozen_cash == pytest.approx(float(second.meta["frozen_cash"]))
    assert account.frozen_cash < 500_000.0, "旧单的冻结必须已释放"


def test_different_symbols_are_independent():
    account = _account()
    broker = _broker(account, coalesce=True)
    broker.update_bar(_bar(3_000.0, symbol=OTHER))

    btc = _limit(SYMBOL, qty=0.1)
    eth = _limit(OTHER, qty=1.0, price=2_000.0)
    broker.submit(btc)
    broker.submit(eth)

    assert {o.symbol for o in broker.open_orders} == {SYMBOL, OTHER}
    assert broker.coalesced_orders == 0, "跨标的绝不能互相覆盖"


def test_filled_order_is_never_coalesced():
    """已经成交的单是既成事实，不参与覆盖。"""
    account = _account()
    broker = _broker(account, coalesce=True, match_on_submit=True)

    done = Order(symbol=SYMBOL, side=Side.BUY, quantity=0.01, order_type=OrderType.MARKET)
    broker.submit(done)
    assert done.status.value == "filled"

    nxt = _limit(qty=0.1)
    broker.submit(nxt)

    assert done.status.value == "filled"
    assert broker.coalesced_orders == 0


def test_disabled_by_default_keeps_append_semantics():
    """回测默认不覆盖：一根 bar 内挂多张限价单是合法用法。"""
    account = _account()
    broker = _broker(account, coalesce=False)

    a = _limit(qty=0.1)
    b = _limit(qty=0.2)
    broker.submit(a)
    broker.submit(b)

    assert a.is_open and b.is_open
    assert len(broker.open_orders) == 2
    assert broker.coalesced_orders == 0


def test_live_broker_cancels_on_exchange_before_replacing():
    """实盘覆盖必须真的向交易所撤单，而不是只改本地状态。"""
    adapter = _FakeAdapter()
    account = _account()
    broker = LiveBroker(account, adapter, EventBus("coalesce_test"), coalesce_pending=True)
    broker.update_bar(_bar(100_000.0))

    first = _limit(qty=0.1, price=50_000.0)
    broker.submit(first)
    assert first.is_open

    second = _limit(qty=0.2, price=50_000.0)
    broker.submit(second)

    assert first.status.value == "cancelled"
    assert adapter.cancelled == ["ext-1"], "旧单必须在交易所侧真撤掉"
    assert [o.id for o in broker.open_orders] == [second.id]


# --------------------------------------------------------------------- #
# 端到端：刷新很快，但队列不膨胀
# --------------------------------------------------------------------- #
class _EagerStrategy(Strategy):
    """每一轮都重新下同一张限价单：模拟"策略反复改主意"。"""

    strategy_id = "test_eager"
    display_name = "反复下单测试策略"

    def __init__(self, ctx, params=None):
        super().__init__(ctx, params)
        self.submitted = 0

    def on_bars(self, bars) -> None:
        for bar in bars.values():
            self.buy(bar.symbol, quantity=0.01, limit_price=10.0)
            self.submitted += 1


def test_repeated_refresh_keeps_single_open_intent():
    account = _account()
    broker = SimBroker(
        account,
        EventBus("coalesce_test"),
        matching=MatchingEngine(volume_limit_pct=0.0),
        coalesce_pending=True,
    )
    frame_rows = [
        {
            "date": BASE + timedelta(minutes=i),
            "open": 70_000.0,
            "high": 70_000.0,
            "low": 70_000.0,
            "close": 70_000.0,
            "volume": 100.0,
            "amount": 7_000_000.0,
        }
        for i in range(5)
    ]
    import pandas as pd

    frame = pd.DataFrame(frame_rows)
    session = TradingSession(
        strategy_cls=_EagerStrategy,
        strategy_params={},
        account=account,
        broker=broker,
        risk=None,
        clock=SimClock(BASE.date()),
        bus=EventBus("coalesce_test"),
        frames={SYMBOL: frame},
        bar_interval="1m",
    )
    session.begin()
    session.step(BASE, {SYMBOL: bar_from_frame(frame, 0, SYMBOL, freq="1m")}, {SYMBOL: 0})

    for k in range(1, 6):
        session.refresh(
            BASE + timedelta(seconds=k),
            {SYMBOL: bar_from_frame(frame, 0, SYMBOL, freq="1m")},
            {SYMBOL: 0},
        )

    assert session.strategy.submitted == 6, "策略每轮都应被调用（刷新是快的）"
    assert len(broker.open_orders) == 1, "队列里只能留最新一张未成交意图"
    assert broker.coalesced_orders == 5


# --------------------------------------------------------------------- #
# 默认最快刷新
# --------------------------------------------------------------------- #
def test_options_default_to_fastest_refresh():
    assert PaperOptions().refresh_interval == 0.0, "0 表示尽可能快，由 FASTEST_REFRESH_SECONDS 限速"
    assert LiveOptions().refresh_interval == 0.0
    assert PaperOptions().adaptive_backoff is True
    assert LiveOptions().adaptive_backoff is True


def test_pacer_clamps_to_fastest_and_backs_off_when_idle():
    pacer = RefreshPacer(base=0.0, backoff_max=1.0)
    assert pacer.base == FASTEST_REFRESH_SECONDS, "0 不能变成死循环，必须落到最快限速"

    assert pacer.sleep_for(changed=True) == FASTEST_REFRESH_SECONDS
    # 价格连续不变 → 有界指数退避
    sleep = pacer.sleep_for(changed=False)
    assert sleep > FASTEST_REFRESH_SECONDS
    for _ in range(20):
        sleep = pacer.sleep_for(changed=False)
    assert sleep == 1.0, "退避必须收敛到 backoff_max，不能无限放大"

    # 价格一动立刻回到最快
    assert pacer.sleep_for(changed=True) == FASTEST_REFRESH_SECONDS


def test_pacer_respects_explicit_slower_interval():
    pacer = RefreshPacer(base=2.0)
    assert pacer.current == 2.0
