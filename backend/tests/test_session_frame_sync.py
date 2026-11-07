"""回归：TradingSession 与 StrategyContext 的行情帧必须是同一份引用。

背景（2026-11-07 加密实盘排查）：``StrategyContext.__init__`` 会把 frames
再 ``dict(...)`` 拷一次，与 ``TradingSession.frames`` 分家。自定义实盘链路
若只更新 ``session.frames`` 而漏抄 ``session.ctx._frames = ...``，策略的
``history()`` 永远读旧的预热窗口：

  * 动量轮动 ``day_index = len(history)-1`` 停滞 → rebalance 不推进 → 实盘恒 0 单；
  * 双均线 / RSI 的 ``history(sym, n)`` 越界返回空 → 指标全废。

框架自带的 paper.py / live.py 原本靠手写两行赋值规避，任何新链路都容易踩。
修复后统一走 ``TradingSession.set_frames()``，且构造时两份 dict 就共享引用，
「只改 session.frames」也不再是坑。本测试锁死这些契约。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from quant.core.clock import SimClock
from quant.core.events import EventBus
from quant.core.portfolio import Account
from quant.engine.session import TradingSession, bar_from_frame
from quant.execution.broker import SimBroker
from quant.execution.matching import MatchingEngine
from quant.strategy.registry import get_strategy

SYMBOL = "CRYPTO:BTC/USDT"
INITIAL = 100_000.0
BASE = datetime(2026, 11, 7, 9, 0)


def _frame(n: int, start_price: float = 76_000.0, step: float = 10.0) -> pd.DataFrame:
    rows = []
    for i in range(n):
        p = start_price + step * i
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


def _append(frame: pd.DataFrame) -> pd.DataFrame:
    i = len(frame)
    p = float(frame["close"].iloc[-1]) + 10.0
    return pd.concat(
        [
            frame,
            pd.DataFrame(
                [
                    {
                        "date": BASE + timedelta(minutes=i),
                        "open": p,
                        "high": p + 5.0,
                        "low": p - 5.0,
                        "close": p,
                        "volume": 100.0,
                        "amount": p * 100.0,
                    }
                ]
            ),
        ],
        ignore_index=True,
    )


def _session(
    n: int = 20,
    strategy_id: str = "buy_hold",
    params: dict | None = None,
    bar_interval: str = "1d",
):
    frame = _frame(n)
    account = Account(INITIAL, name="frame_sync_test")
    bus = EventBus("frame_sync_test")
    broker = SimBroker(account, bus, matching=MatchingEngine())
    session = TradingSession(
        strategy_cls=get_strategy(strategy_id),
        strategy_params=params or {},
        account=account,
        broker=broker,
        risk=None,
        clock=SimClock(BASE.date()),
        bus=bus,
        frames={SYMBOL: frame},
        bar_interval=bar_interval,
    )
    return session, frame


# --------------------------------------------------------------------- #
def test_session_and_ctx_share_frames_after_init():
    """构造后两份 dict 必须是同一对象（修复前各拷一份，从此分家）。"""
    session, _ = _session()
    assert session.frames is session.ctx._frames
    assert session.ctx.frame(SYMBOL) is session.frames[SYMBOL]


def test_set_frames_keeps_shared_reference_and_updates_ctx():
    """整体替换后仍共享，且策略能立刻读到新数据。"""
    session, _ = _session(20)
    bigger = _frame(30)
    session.set_frames({SYMBOL: bigger})

    assert session.frames is session.ctx._frames
    assert session.ctx.frame(SYMBOL) is bigger
    session.ctx.seek(SYMBOL, 29)
    assert len(session.ctx.history(SYMBOL)) == 30


def test_inplace_update_on_session_frames_is_visible_to_strategy():
    """核心回归：只改 session.frames[sym]（模拟漏抄第二行），策略仍能看到。

    修复前 ctx._frames 仍是旧的 20 行，seek(29) 后 history 最多返回 20 行，
    day_index 停滞 → 动量轮动实盘恒 0 单。
    """
    session, frame = _session(20)
    longer = _append(_append(frame))  # 22 行
    session.frames[SYMBOL] = longer  # 故意不碰 ctx._frames
    session.ctx.seek(SYMBOL, len(longer) - 1)

    assert session.frames is session.ctx._frames
    assert len(session.ctx.history(SYMBOL)) == len(longer) == 22
    assert float(session.ctx.price(SYMBOL)) == float(longer["close"].iloc[-1])


def test_set_frames_does_not_reset_seek_cursor():
    """逐 bar 推进时游标必须延续；替换帧不能把策略打回第 0 根 bar。"""
    session, _ = _session(20)
    session.ctx.seek(SYMBOL, 7, BASE + timedelta(minutes=7))
    assert session.ctx.cursor(SYMBOL) == 7

    session.set_frames({SYMBOL: _frame(25)})
    assert session.ctx.cursor(SYMBOL) == 7
    assert len(session.ctx.history(SYMBOL, 3)) == 3
    assert float(session.ctx.history(SYMBOL, 1)["close"].iloc[-1]) == 76_070.0


def test_momentum_rotation_advances_when_bars_are_appended_incrementally():
    """端到端：增量追加 bar（实盘形态）时 rebalance 计数推进并产生订单。

    这是本轮实盘「动量轮动恒 0 单」的直接回归：只要帧不同步，
    last_rebalance_day 会钉死在预热窗口的最后一根 bar 上。

    刻意用 ``bar_interval="1d"``：日线下 rebalance_days=1 表示「每根 bar
    都允许调仓」，把帧同步隔离成唯一变量。若用 1m，rebalance_days=1
    按新语义是 1440 根 bar，短窗口内本就不该推进，测试会失去效力。
    """
    session, frame = _session(
        20,
        "momentum_rotation",
        {
            "lookback": 5,
            "top_k": 1,
            "rebalance_days": 1,
            "position_pct": 0.95,
            "min_momentum": -99.0,
        },
        bar_interval="1d",
    )
    session.begin()

    # 先按预热窗口逐 bar 推进（不开 warm_up，让策略正常决策）
    for i in range(len(frame)):
        session.step(
            BASE + timedelta(minutes=i),
            {SYMBOL: bar_from_frame(frame, i, SYMBOL)},
            {SYMBOL: i},
        )

    warm_rebalance = session.strategy._last_rebalance_day
    assert warm_rebalance is not None, "预热段结束时动量轮动应至少调仓一次"

    # 实盘形态：每来一根新 bar，追加一行 + set_frames + step 一次
    for _ in range(10):
        frame = _append(frame)
        i = len(frame) - 1
        session.set_frames({SYMBOL: frame})
        session.step(
            BASE + timedelta(minutes=i),
            {SYMBOL: bar_from_frame(frame, i, SYMBOL)},
            {SYMBOL: i},
        )

    assert session.strategy._last_rebalance_day > warm_rebalance, (
        "rebalance 计数没有推进 —— 帧同步又断了"
    )
    assert len(session.broker.all_orders) > 0, "增量推进下应产生委托"
    assert session.ctx.frame(SYMBOL) is frame
