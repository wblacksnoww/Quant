"""回归：刷新（refresh）与撮合（step）必须解耦。

用户要的"几乎实时"不是"每一轮都成交"，而是：

* 策略按秒重算 —— 看到**此刻**的价、**此刻**可见的新闻；
* 撮合只在 bar 收线那一刻发生一次。

早期实现把每个轮询轮都走 ``TradingSession.step()``，后果有三个：

1. 同一根活 bar 被反复撮合（``60 / poll_interval`` 次）；
2. 活 bar 的 high/low 随刷新不断扩张，限价单会在"之后才出现"的价格上成交
   —— 这是隐性未来函数；
3. 权益曲线按轮询频率膨胀，年化周期数完全失真。

本文件锁死修复后的契约：``refresh`` 只刷新视图，``step`` 才撮合。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import pytest

from quant.core.clock import SimClock
from quant.core.events import EventBus
from quant.core.portfolio import Account
from quant.core.types import Bar, Order, OrderType, Side
from quant.engine.live_frames import upsert_bucket_row
from quant.engine.session import TradingSession, bar_from_frame
from quant.execution.broker import SimBroker
from quant.execution.matching import MatchingEngine
from quant.news.factors import NewsFactor
from quant.strategy.base import Strategy, StrategyContext

SYMBOL = "CRYPTO:BTC/USDT"
INITIAL = 100_000.0
BASE = datetime(2026, 11, 9, 9, 0)


# --------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------- #
def _frame(n: int = 30, start: float = 76_000.0, step: float = 10.0) -> pd.DataFrame:
    rows = []
    for i in range(n):
        p = start + step * i
        rows.append(
            {
                "date": BASE + timedelta(minutes=i),
                "open": p,
                "high": p + 5.0,
                "low": p - 5.0,
                "close": p,
                "volume": 100.0,
                "amount": p * 100.0,
            }
        )
    return pd.DataFrame(rows)


def _bar(price: float, moment: datetime | None = None) -> Bar:
    # volume 必须给：撮合器带量能约束，volume=0 会被判成"无流动性"而拒绝成交，
    # 那是实时活 bar 的已知问题（正式数据由 pull_minute_window 补齐），
    # 与本文件要验证的"刷新不撮合"无关，这里显式给足量。
    return Bar(
        symbol=SYMBOL,
        dt=moment or BASE,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=1_000.0,
        amount=price * 1_000.0,
        freq="1m",
    )


def _account() -> Account:
    return Account(INITIAL, name="refresh_test")


def _broker(account: Account, *, match_on_submit: bool = False) -> SimBroker:
    return SimBroker(
        account,
        EventBus("refresh_test"),
        matching=MatchingEngine(),
        match_on_submit=match_on_submit,
    )


class _RecordingStrategy(Strategy):
    """只记录调用次数、从不下单：用来把"刷新"这一个变量隔离出来。"""

    strategy_id = "test_recording"
    display_name = "记录型测试策略"

    def __init__(self, ctx, params=None):
        super().__init__(ctx, params)
        self.bars_calls = 0
        self.refresh_calls = 0
        self.refresh_forwarded = 0

    def on_bars(self, bars) -> None:
        self.bars_calls += 1

    def on_refresh(self, bars) -> None:
        self.refresh_calls += 1
        # 显式调用基类：验证默认实现会把刷新转发给 on_bars（现有策略无需改动
        # 就能在秒级刷新下重新计算指标与止损）
        super().on_refresh(bars)


def _session(n: int = 30, *, equity_sample_seconds: float = 60.0):
    account = _account()
    bus = EventBus("refresh_test")
    broker = _broker(account)
    frame = _frame(n)
    session = TradingSession(
        strategy_cls=_RecordingStrategy,
        strategy_params={},
        account=account,
        broker=broker,
        risk=None,
        clock=SimClock(BASE.date()),
        bus=bus,
        frames={SYMBOL: frame},
        bar_interval="1m",
        equity_sample_seconds=equity_sample_seconds,
    )
    return session, frame


def _ctx(*, news=None, frames: dict | None = None) -> StrategyContext:
    account = _account()
    return StrategyContext(
        account=account,
        broker=_broker(account),
        clock=SimClock(BASE.date()),
        frames=frames or {SYMBOL: _frame()},
        bus=EventBus("refresh_test"),
        strategy_name="t",
        news=news,
        bar_interval="1m",
    )


# --------------------------------------------------------------------- #
# 撮合与刷新解耦
# --------------------------------------------------------------------- #
def test_pending_limit_order_only_fills_on_step_not_refresh():
    """刷新时价格即使已穿越限价，也不得成交；只有 bar 收线才撮合一次。

    这是"不是每次都要成交"最硬的契约。修复前每轮 ``session.step`` 都会调
    ``broker.on_bar``，一根活 bar 被撮合几十次，限价单在第一次触及时就成交了。
    """
    account = _account()
    broker = _broker(account)
    broker.update_bar(_bar(76_000))

    order = Order(
        symbol=SYMBOL,
        side=Side.BUY,
        quantity=0.1,
        order_type=OrderType.LIMIT,
        limit_price=75_000.0,
    )
    broker.submit(order)
    assert order.is_open, "限价 75000 低于市价 76000，不应立即成交"

    # 刷新 10 次，价格已经跌破限价 —— 但刷新不是撮合时机
    for _ in range(10):
        broker.update_bar(_bar(74_900))
    assert broker.fills == [], "refresh 期间不得产生任何成交"
    assert order.is_open

    # 收线：这一刻才是撮合时机
    fills = broker.on_bar(_bar(74_800))
    assert len(fills) == 1
    assert not order.is_open


def test_refresh_does_not_step_or_create_fills():
    session, frame = _session()
    session.begin()
    session.step(BASE, {SYMBOL: bar_from_frame(frame, 0, SYMBOL, freq="1m")}, {SYMBOL: 0})

    steps_before = session.stats.steps
    fills_before = len(session.broker.fills)
    bars_before = session.strategy.bars_calls

    for k in range(1, 6):
        moment = BASE + timedelta(seconds=k)
        session.refresh(
            moment,
            {SYMBOL: bar_from_frame(frame, 0, SYMBOL, freq="1m")},
            {SYMBOL: 0},
        )

    assert session.stats.refreshes == 5
    assert session.stats.steps == steps_before, "refresh 不得偷偷推进 step"
    assert len(session.broker.fills) == fills_before
    assert session.strategy.refresh_calls == 5
    assert session.strategy.bars_calls == bars_before + 5, "默认 on_refresh 应转发给 on_bars"


def test_equity_curve_is_throttled_between_steps():
    """秒级刷新不能把权益曲线撑爆：采样按 equity_sample_seconds 节流。"""
    session, frame = _session(equity_sample_seconds=60.0)
    session.begin()
    session.step(BASE, {SYMBOL: bar_from_frame(frame, 0, SYMBOL, freq="1m")}, {SYMBOL: 0})
    curve_before = len(session.equity_curve)

    for k in range(1, 6):
        session.refresh(
            BASE + timedelta(seconds=k),
            {SYMBOL: bar_from_frame(frame, 0, SYMBOL, freq="1m")},
            {SYMBOL: 0},
        )
    assert len(session.equity_curve) == curve_before, "5 秒内不应新增权益点"

    # 越过采样间隔后必须补一个点，否则长时间刷新期间权益曲线会断
    session.refresh(
        BASE + timedelta(seconds=61),
        {SYMBOL: bar_from_frame(frame, 0, SYMBOL, freq="1m")},
        {SYMBOL: 0},
    )
    assert len(session.equity_curve) == curve_before + 1


def test_market_order_placed_during_refresh_fills_at_live_quote():
    """刷新中策略仍可下单：市价单按**此刻**报价成交，这是实时能力的正向面。"""
    account = _account()
    broker = _broker(account, match_on_submit=True)
    broker.update_bar(_bar(70_000))

    order = Order(symbol=SYMBOL, side=Side.BUY, quantity=0.1, order_type=OrderType.MARKET)
    broker.submit(order)

    assert len(broker.fills) == 1
    assert broker.fills[0].price == pytest.approx(70_000, rel=0.01)


# --------------------------------------------------------------------- #
# 实时报价视图
# --------------------------------------------------------------------- #
def test_price_prefers_live_quote_over_bar_close():
    ctx = _ctx()
    # 显式给时刻：SimClock 的 now 可能是 aware，与 naive 报价相减会走 type 兜底
    ctx.seek(SYMBOL, 0, BASE)
    bar_close = float(_frame()["close"].iloc[0])

    assert ctx.price(SYMBOL) == bar_close

    ctx.set_quote(SYMBOL, 88_888.0, BASE + timedelta(seconds=3))
    assert ctx.price(SYMBOL) == 88_888.0, "有实时报价时，price() 必须用它而不是 bar.close"
    assert ctx.quote_age(SYMBOL) is not None


def test_invalid_quote_does_not_overwrite_good_price():
    ctx = _ctx()
    ctx.set_quote(SYMBOL, 80_000.0)
    ctx.set_quote(SYMBOL, 0.0)  # 数据源占位值
    assert ctx.price(SYMBOL) == 80_000.0


# --------------------------------------------------------------------- #
# 新闻 + 当时的价格
# --------------------------------------------------------------------- #
class _FakeNews:
    """只回一个固定情绪，并记录 as_of —— 用来验证 PIT 用的是"此刻"。"""

    def __init__(self, sentiment: float = 0.42) -> None:
        self.sentiment = sentiment
        self.calls: list[datetime] = []

    def factor(self, symbol, *, as_of, window="1h", half_life_hours=24.0):
        self.calls.append(as_of)
        return NewsFactor(
            symbol=symbol,
            as_of=as_of,
            window=window,
            sentiment=self.sentiment,
            confidence=0.8,
            policy_risk=0.1,
            event_count=2,
        )


def test_decision_snapshot_binds_news_to_the_price_of_that_moment():
    fake = _FakeNews(0.42)
    ctx = _ctx(news=fake)
    ctx.seek(SYMBOL, 0, BASE)
    ctx.set_quote(SYMBOL, 77_777.0, BASE)

    snap = ctx.decision_snapshot(SYMBOL, window="1h")

    assert snap["price"] == 77_777.0, "快照必须记当时的价格，不是收盘价"
    assert snap["news_sentiment"] == pytest.approx(0.42)
    assert snap["news_event_count"] == 2
    assert snap["ts"] == ctx.now.isoformat()
    assert fake.calls == [ctx.now], "新闻必须按 as_of=此刻 取 PIT 因子"


# --------------------------------------------------------------------- #
# 帧与频率语义
# --------------------------------------------------------------------- #
def test_upsert_bucket_row_updates_in_place_within_one_bucket():
    """同一分钟桶反复刷新：行数不变，只更新 close/high/low。"""
    bucket = pd.Timestamp("2026-11-09 09:00:00")
    frame = upsert_bucket_row(_frame(5), bucket, 76_000.0)
    assert len(frame) == 6

    for price in (76_500.0, 75_500.0, 76_200.0):
        frame = upsert_bucket_row(frame, bucket, price)

    assert len(frame) == 6, "同一桶刷新不得新增行"
    assert float(frame["close"].iloc[-1]) == 76_200.0
    assert float(frame["high"].iloc[-1]) == 76_500.0
    assert float(frame["low"].iloc[-1]) == 75_500.0

    nxt = bucket + pd.Timedelta(minutes=1)
    frame = upsert_bucket_row(frame, nxt, 76_300.0)
    assert len(frame) == 7, "跨到新桶才追加一行"


def test_bar_from_frame_carries_frequency():
    frame = _frame(2)
    assert bar_from_frame(frame, 0, SYMBOL, freq="1m").freq == "1m"
    assert bar_from_frame(frame, 0, SYMBOL).freq == "1d", "默认保持日线，不影响既有回测"


# --------------------------------------------------------------------- #
# 新闻策略的 Python 腿
# --------------------------------------------------------------------- #
def test_news_dual_ma_python_leg_places_order_instead_of_raising():
    """纸盘/实盘走 Python 链路；早期实现在这里直接抛 NotImplementedError。

    构造一段"横盘后跳涨"的行情，确保出现金叉，验证它真的会下单。
    """
    from quant.strategy.builtin.news_dual_ma import NewsDualMaStrategy

    closes = [100.0] * 6 + [110.0]
    rows = [
        {
            "date": BASE + timedelta(minutes=i),
            "open": p,
            "high": p,
            "low": p,
            "close": p,
            "volume": 1.0,
            "amount": p,
        }
        for i, p in enumerate(closes)
    ]
    frame = pd.DataFrame(rows)

    account = _account()
    broker = _broker(account)
    ctx = StrategyContext(
        account=account,
        broker=broker,
        clock=SimClock(BASE.date()),
        frames={SYMBOL: frame},
        bus=EventBus("refresh_test"),
        strategy_name="news_dual_ma",
        bar_interval="1m",
    )
    strat = NewsDualMaStrategy(
        ctx,
        {"fast": 2, "slow": 4, "position_pct": 0.5, "stop_loss": 0.0, "take_profit": 0.0},
    )
    ctx.seek(SYMBOL, len(frame) - 1)

    strat.on_bar(bar_from_frame(frame, len(frame) - 1, SYMBOL, freq="1m"))

    assert len(broker.all_orders) == 1, "金叉应产生一笔委托，而不是抛异常"
    assert broker.all_orders[0].side is Side.BUY
