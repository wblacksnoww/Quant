"""``rebalance_days`` 的单位是「交易日」，不能拿它直接和 bar 序号做差。

修复前：Python ``momentum.py`` 与 C++ ``engine.cpp`` 都写
``day_index - last < rebalance_days``，而 ``day_index`` 是 **bar 序号**。
日线下 1 bar = 1 交易日，恰好没错；1m 加密下 1 交易日 = 1440 根 bar，
于是 ``rebalance_days=5`` 实际变成「每 5 分钟调仓」，与字面差 1440 倍。

修复：Python 侧按 ``market + bar_interval`` 算出 ``bars_per_day``（时间语义
单一真源），策略与 C++ 引擎都把 ``rebalance_days`` 乘上它。日线恒为 1，
既有回测基线不动；只修正分钟级。

实测（1600 根 1m、3 标的轮动、rebalance_days=1）：
修复后 2 笔成交，旧语义 518 笔。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import pytest

from quant.core.clock import SimClock
from quant.core.events import EventBus
from quant.core.market_calendar import bars_per_session_day
from quant.core.markets import Market
from quant.core.portfolio import Account
from quant.engine import BacktestEngine, EngineConfig
from quant.engine.session import TradingSession, bar_from_frame
from quant.execution.broker import SimBroker
from quant.execution.matching import MatchingEngine
from quant.strategy.registry import get_strategy

SYMBOL = "CRYPTO:BTC/USDT"
SYMBOLS = ["CRYPTO:A/USDT", "CRYPTO:B/USDT", "CRYPTO:C/USDT"]
INITIAL = 100_000.0
BASE = datetime(2026, 11, 1, 0, 0)
PARAMS = {
    "lookback": 5,
    "top_k": 1,
    "rebalance_days": 1,
    "position_pct": 0.95,
    "min_momentum": -99.0,
}


def _frame(n: int, *, step: float = 1.0, start_price: float = 76_000.0) -> pd.DataFrame:
    rows = []
    for i in range(n):
        p = start_price + step * i
        rows.append(
            {
                "date": BASE + timedelta(minutes=i),
                "open": p,
                "high": p + 2.0,
                "low": p - 2.0,
                "close": p,
                "volume": 100.0,
                "amount": p * 100.0,
            }
        )
    return pd.DataFrame(rows)


def _multi_frames(n: int) -> dict[str, pd.DataFrame]:
    """3 个标的轮流领涨，每 8 根 bar 换一次最强者 —— 逼出真实换仓。"""
    out: dict[str, pd.DataFrame] = {}
    for j, sym in enumerate(SYMBOLS):
        p = 100.0 + j * 10.0
        rows = []
        for i in range(n):
            if i:
                leader = (i // 8) % 3
                p *= 1.02 if leader == j else 0.995
            rows.append(
                {
                    "date": BASE + timedelta(minutes=i),
                    "open": p,
                    "high": p * 1.001,
                    "low": p * 0.999,
                    "close": p,
                    "volume": 100.0,
                    "amount": p * 100.0,
                }
            )
        out[sym] = pd.DataFrame(rows)
    return out


def _drive_python(bar_interval: str, n: int = 40) -> TradingSession:
    """走 Python 策略路径（TradingSession），逐 bar 增量推进。"""
    frame = _frame(n)
    account = Account(INITIAL, name="rebalance_test")
    bus = EventBus("rebalance_test")
    broker = SimBroker(account, bus, matching=MatchingEngine())
    session = TradingSession(
        strategy_cls=get_strategy("momentum_rotation"),
        strategy_params=dict(PARAMS),
        account=account,
        broker=broker,
        risk=None,
        clock=SimClock(BASE.date()),
        bus=bus,
        frames={SYMBOL: frame},
        bar_interval=bar_interval,
    )
    session.begin()
    for i in range(n):
        session.step(
            BASE + timedelta(minutes=i),
            {SYMBOL: bar_from_frame(frame, i, SYMBOL)},
            {SYMBOL: i},
        )
    return session


def _run_native(frame: pd.DataFrame, *, bar_interval: str, symbols=None, frames=None):
    fr = frames if frames is not None else {SYMBOL: frame}
    syms = symbols or [SYMBOL]
    cfg = EngineConfig(
        strategy_id="momentum_rotation",
        symbols=syms,
        start=fr[syms[0]]["date"].iloc[0].date(),
        end=fr[syms[0]]["date"].iloc[-1].date(),
        initial_cash=INITIAL,
        bar_interval=bar_interval,
        market="CRYPTO",
        params=dict(PARAMS),
    )
    return BacktestEngine(cfg, data=None, frames=fr).run()


def _run_native_multi(n: int = 1600):
    return _run_native(None, bar_interval="1m", symbols=SYMBOLS, frames=_multi_frames(n))


# -- 换算函数 ------------------------------------------------------------ #
@pytest.mark.parametrize(
    "market,interval,expected",
    [
        ("CRYPTO", "1d", 1),
        (Market.CN, "1d", 1),
        ("CN", "1d", 1),
        ("CRYPTO", "1m", 1440),
        ("CN", "1m", 240),
        ("US", "1m", 390),
        ("HK", "1m", 330),
        ("CRYPTO", "5m", 288),
        ("CRYPTO", "15m", 96),
        ("CRYPTO", "1h", 24),
        ("CRYPTO", "mystery", 1),
        (None, "1m", 240),
        ("", "1d", 1),
    ],
)
def test_bars_per_session_day(market, interval, expected):
    assert bars_per_session_day(market, interval) == expected


def test_day_interval_is_always_one_regardless_of_market():
    """日线恒为 1 —— 这是「既有回测基线不动」的保证。"""
    for market in ("CRYPTO", "CN", "US", "HK", None):
        assert bars_per_session_day(market, "1d") == 1


# -- Python 策略路径 ------------------------------------------------------ #
def test_ctx_market_is_inferred_from_normalized_symbol():
    session = _drive_python("1m", n=8)
    assert session.ctx.market == "CRYPTO"


def test_python_1m_throttles_by_trading_days():
    """1m 加密：interval = 1 * 1440 bar，40 根 bar 内只应调仓一次。"""
    session = _drive_python("1m", n=40)
    # lookback=5 → 第一次能评估在 i=5；之后差 1440 才允许下一次
    assert session.strategy._last_rebalance_day == 5


def test_python_1d_behavior_unchanged():
    """日线：interval = 1 bar，逐 bar 调仓 —— 与修复前完全一致。"""
    session = _drive_python("1d", n=40)
    assert session.strategy._last_rebalance_day == 39


def test_python_old_semantics_would_rebalance_every_bar(monkeypatch):
    """反向对照：把换算打回 1，1m 下就退化成逐 bar 调仓（39 而非 5）。"""
    import quant.strategy.builtin.momentum as mom

    monkeypatch.setattr(mom, "bars_per_session_day", lambda *a, **k: 1)
    session = _drive_python("1m", n=40)
    assert session.strategy._last_rebalance_day == 39


# -- Python → C++ 参数契约 ------------------------------------------------ #
@pytest.mark.parametrize("interval,expected", [("1m", 1440), ("1d", 1)])
def test_native_receives_bars_per_day(monkeypatch, interval, expected):
    """时间语义只在 Python 侧算，C++ 收到的必须是换算后的每日 bar 数。"""
    import quant.core_native as cn

    captured: dict = {}
    orig = cn._native.run_backtest

    def spy(*args, **kwargs):
        captured["params"] = dict(args[11])  # params 是第 12 个位置参数
        return orig(*args, **kwargs)

    monkeypatch.setattr(cn._native, "run_backtest", spy)
    _run_native(_frame(60), bar_interval=interval)
    assert captured["params"]["bars_per_day"] == expected


# -- C++ 原生路径（端到端） ----------------------------------------------- #
def test_native_1m_throttles_rebalancing():
    """1600 根 1m、3 标的轮动、rebalance_days=1 → 最多两次调仓，成交极少。"""
    r = _run_native_multi()
    assert r.status == "finished"
    assert len(r.trades) <= 10, (
        f"1m 下不该逐 bar 调仓，实际成交 {len(r.trades)} 笔 —— "
        "C++ 侧 bars_per_day 换算可能没生效"
    )


def test_native_day_baseline_unchanged():
    """日线回测仍走原语义，且能正常完成、有成交。"""
    r = _run_native(_frame(120), bar_interval="1d")
    assert r.status == "finished"
    assert len(r.trades) > 0


def test_native_old_semantics_would_overtrade(monkeypatch):
    """反向对照：bars_per_day 打回 1（旧行为），同一份数据狂换手。

    修复后 2 笔，旧语义实测 518 笔 —— 差距即本次修复的效果。
    """
    import quant.engine.backtest as bt

    monkeypatch.setattr(bt, "bars_per_session_day", lambda *a, **k: 1)
    r = _run_native_multi()
    assert len(r.trades) > 100, (
        f"模拟旧语义应产生大量换手，实际只有 {len(r.trades)} 笔"
    )
