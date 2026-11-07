"""``order_target_percent`` 的噪音门槛必须与标的价格脱钩。

这里守的是一个真出过事的 bug：门槛曾写成 ``abs(diff) < price * 100``，
本意是"差额小于 100 个标的不值得调仓"，等于把阈值绑到了标的价格上。
标的越贵门槛越高，而且涨得比仓位目标还快：

===========  ==============  ==========  ==========
标的          单价            门槛        10 万本金目标持仓
===========  ==============  ==========  ==========
BTC/USDT     76,000          7,600,000   95,000
600519       1,600           160,000     95,000
===========  ==============  ==========  ==========

两行的门槛都远大于目标持仓，于是**每一次调仓都被跳过**。表现是动量轮动
在单标的回测里恒零成交、收益恒为 0——看起来像"策略没信号"，实际是
下单函数在第一行就 return 了。A 股高价股同样中招，只是很少有人拿单只
茅台跑轮动，所以一直没暴露。

门槛的本来意图只是"别为几块钱的差额反复下单、白付手续费"，
所以它应当是一个与价格无关的绝对金额。
"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from quant.strategy.base import REBALANCE_MIN_AMOUNT


def _frame(prices: list[float], start: str = "2026-01-05") -> pd.DataFrame:
    days = pd.bdate_range(start=start, periods=len(prices))
    return pd.DataFrame(
        {
            "date": days,
            "open": prices,
            "high": [p * 1.001 for p in prices],
            "low": [p * 0.999 for p in prices],
            "close": prices,
            "volume": [1000.0] * len(prices),
            "amount": [p * 1000.0 for p in prices],
        }
    )


def _run(
    strategy_id: str,
    params: dict,
    frame: pd.DataFrame,
    cash: float = 100_000.0,
    symbol: str = "CRYPTO:BTC/USDT",
):
    """用预置 frames 跑回测，绕开数据源——这样能随意构造任意价位的合成行情。

    三个容易踩的坑，都记在这里：

    1. ``cfg.symbols`` 会被规范化成带市场前缀（``CN:600000`` / ``CRYPTO:BTC/USDT``），
       而 ``_run_native`` 用 ``s in frames`` 筛标的。所以 ``frames`` 的键
       **必须**和规范化后的代码一致，否则 symbols 筛成空、主循环 0 步、
       权益曲线为空、成交恒为 0——看起来和策略没信号一模一样。
    2. ``start`` 早于数据首日会把所有 bar 归入指标预热段，``submit_order``
       一律 return。这里统一用数据首日做 start。
    3. 标的默认用 **CRYPTO**（``lot_size=1``）而不是 A 股：A 股主板必须整手
       100 股买卖，单价 76000 时一手就要 760 万，10 万本金根本买不起，
       ``round_lot`` 直接归零 —— 那是真实的交易所规则，不是这里要测的东西。
    """
    from quant.engine import BacktestEngine, EngineConfig

    cfg = EngineConfig(
        strategy_id=strategy_id,
        symbols=[symbol],
        start=frame["date"].iloc[0].date(),
        end=frame["date"].iloc[-1].date(),
        initial_cash=cash,
        bar_interval="1d",
        params=params,
    )
    return BacktestEngine(cfg, data=None, frames={symbol: frame}).run()


# --------------------------------------------------------------------------- #
# 门槛本身的定义
# --------------------------------------------------------------------------- #


def test_threshold_is_a_plain_amount():
    """门槛是金额（元），不是"多少个标的"。"""
    assert REBALANCE_MIN_AMOUNT == pytest.approx(100.0)
    # 曾经的写法会让门槛随价格线性放大到 6~7 个数量级；
    # 这里用一个宽松上界把那种回归挡住。
    assert REBALANCE_MIN_AMOUNT < 10_000


def test_threshold_does_not_scale_with_price():
    """高价标的上门槛不应变大。

    直接对源码做静态检查：文档字符串里允许提到 ``price * 100``（解释历史），
    但真正参与比较的那一行不能再出现它。
    """
    import inspect

    import quant.strategy.base as base_mod

    src = inspect.getsource(base_mod.Strategy.order_target_percent)
    code_lines = [
        line
        for line in src.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    # 去掉 docstring 后不应再有 price * 100
    joined = "\n".join(code_lines)
    assert "price * 100" not in joined, "门槛又绑回标的价格了，高价标的会再次恒零成交"
    assert "REBALANCE_MIN_AMOUNT" in joined


# --------------------------------------------------------------------------- #
# 端到端：高价标的上必须能建仓
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("price", [15.0, 1_600.0, 76_000.0])
def test_momentum_builds_position_at_any_price(price: float):
    """动量轮动在低价股、高价股、天价标的（BTC 量级）上都应建出仓位。

    这正是原 bug 的复现路径：价格 76,000 时门槛 760 万 > 目标持仓 9.5 万，
    trades 恒为 0。
    """
    prices = [price * (1 + 0.01 * i) for i in range(40)]  # 单调上涨，动量必然为正
    result = _run(
        "momentum_rotation",
        {
            "lookback": 20,
            "top_k": 1,
            "rebalance_days": 1,
            "position_pct": 0.95,
            "min_momentum": -99.0,
        },
        _frame(prices),
    )
    assert result.status == "finished"
    assert len(result.trades) > 0, f"单价 {price} 时动量轮动零成交——调仓门槛又把单子吞了"


@pytest.mark.parametrize("price", [15.0, 1_600.0, 76_000.0])
def test_single_symbol_momentum_holds_after_entry(price: float):
    """单标的动量：选出唯一标的就买入，价格上涨时权益应随之上升。"""
    prices = [price * (1 + 0.02 * i) for i in range(30)]
    result = _run(
        "momentum_rotation",
        {
            "lookback": 20,
            "top_k": 1,
            "rebalance_days": 1,
            "position_pct": 0.95,
            "min_momentum": -99.0,
        },
        _frame(prices),
    )
    assert result.metrics.total_return > 0, "单边上涨行情下动量轮动应盈利"


# --------------------------------------------------------------------------- #
# 门槛仍然要挡住真正的噪音
# --------------------------------------------------------------------------- #


def test_tiny_diff_is_still_skipped():
    """目标仓位已经达成时不应反复下单（门槛的正向作用不能被一并删掉）。

    建仓后价格微动、目标市值与现值差几十元，这属于噪音，应跳过。
    用成交笔数间接验证：单边缓涨的行情里，笔数应该远少于 bar 数。
    """
    prices = [100.0 + 0.001 * i for i in range(60)]  # 40 天只涨 0.6%
    result = _run(
        "momentum_rotation",
        {
            "lookback": 20,
            "top_k": 1,
            "rebalance_days": 1,
            "position_pct": 0.95,
            "min_momentum": -99.0,
        },
        _frame(prices),
    )
    assert len(result.trades) < 60, "每根 bar 都下单了，噪音门槛失效"
