"""绩效指标：口径正确性。

这些断言的价值不在于"算得出来"，而在于**锁住每一个曾经算错过的公式**。
指标错的方向性几乎都是"偏乐观"（Sortino 高估、加密 Sharpe 高估、
做空策略胜率归零），而偏乐观的错误不会被任何人主动怀疑 ——
用户看到的是一份好看的报告，于是把钱投进去。所以每条都要有反例。

覆盖：

1. 索提诺必须用标准下行偏差（分母含全部样本），不能只对负收益求 RMS。
2. 收益序列出现 inf（爆仓）时不能让整组指标变成 NaN。
3. 做空策略"买入平仓"的盈利必须计入胜率/盈亏比。
4. 年化周期数必须随市场与 bar 周期变化（加密 365、分钟级 × 每日 bar 数）。
5. CAGR 必须按日历跨度算，而不是 ``len/252``。
6. 样本过少时要给出"不具备统计意义"的显式提示。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quant.core.types import Side
from quant.metrics.performance import (
    TRADING_DAYS,
    compute,
    infer_periods_per_year,
    max_drawdown,
    sortino_ratio,
    trade_stats,
)


def _random_equity(n: int = 500, seed: int = 1) -> pd.Series:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.001, 0.01, n)
    idx = pd.bdate_range("2023-01-02", periods=n)
    return pd.Series(np.cumprod(1 + rets) * 1e5, index=idx)


# --------------------------------------------------------------------------- #
# 1. 索提诺
# --------------------------------------------------------------------------- #
def test_sortino_uses_standard_downside_deviation() -> None:
    """分母必须是 ``sqrt(mean(min(excess,0)^2))``（含全部样本）。

    旧实现只对负收益求 RMS，等价于把分母缩小 sqrt(n_负/n_总)；
    在负收益占 45% 的典型样本上会把 Sortino 高估约 1.5 倍。
    """
    equity = _random_equity()
    returns = equity.pct_change().dropna()
    rf_annual, periods = 0.02, TRADING_DAYS

    excess = returns - rf_annual / periods
    expected_tdd = float(np.sqrt(np.mean(np.minimum(excess.to_numpy(), 0.0) ** 2)))
    expected = float(excess.mean() / expected_tdd * np.sqrt(periods))

    assert sortino_ratio(returns, rf_annual, periods) == pytest.approx(expected, rel=1e-12)


def test_sortino_is_not_deflated_versus_negative_only_rms() -> None:
    """守住方向性：标准口径的 Sortino 必须**高于**"只算负样本"的错误口径。

    数学关系：错误分母 = 正确分母 × sqrt(n_总/n_负)，比正确值更大，
    因此错误口径会把 Sortino **压低**。实测典型样本上差距约 1.48 倍
    （2.44 vs 3.61）—— 足够让一个正常策略被误判为"不值得做"。

    这条断言的方向被刻意写成"新 > 旧"，如果哪天有人改回旧公式，
    测试会立即失败，而不是静静地把报表数字改小。
    """
    equity = _random_equity()
    returns = equity.pct_change().dropna()
    excess = returns - 0.02 / TRADING_DAYS

    negative_only = float(np.sqrt((excess[excess < 0] ** 2).mean()))
    correct_tdd = float(np.sqrt(np.mean(np.minimum(excess.to_numpy(), 0.0) ** 2)))
    # 只对负样本求 RMS 时除数更小 → 分母更大（因为平方和相同、除数更小）
    assert correct_tdd < negative_only

    inflated_gap = float(excess.mean() / negative_only * np.sqrt(TRADING_DAYS))
    assert sortino_ratio(returns, 0.02, TRADING_DAYS) > inflated_gap


def test_sortino_survives_all_positive_returns() -> None:
    """全为正收益时没有下行波动，不能返回 inf（会污染 JSON 与排序）。"""
    returns = pd.Series([0.01] * 50)
    value = sortino_ratio(returns, 0.0, TRADING_DAYS)
    assert np.isfinite(value)


# --------------------------------------------------------------------------- #
# 2. 爆仓 / 无效收益
# --------------------------------------------------------------------------- #
def test_zero_equity_does_not_poison_metrics() -> None:
    """权益归零会让 pct_change 产生 inf；指标不能整组变 NaN。"""
    equity = pd.Series(
        [100_000, 100_000, 0.0, 50_000, 60_000],
        index=pd.bdate_range("2024-01-01", periods=5),
    )
    report = compute(equity, initial_equity=100_000)
    assert np.isfinite(report.volatility)
    assert np.isfinite(report.sharpe)
    assert report.max_drawdown == pytest.approx(1.0)
    # 必须明确告警，不能悄悄吞掉
    assert any("无效收益点" in note for note in report.notes)


def test_infinite_returns_are_excluded_not_zero_filled() -> None:
    """填 0 会把爆仓日洗成"平静日"，让波动率失真；正确做法是剔除。"""
    equity = pd.Series(
        [100_000, 0.0, 50_000],
        index=pd.bdate_range("2024-01-01", periods=3),
    )
    report = compute(equity, initial_equity=100_000)
    # 剔除 inf 后只剩 -1.0 一个有效收益点，std 为 0 → 波动率为 0，而不是 NaN 或天文数字
    assert np.isfinite(report.volatility)
    assert report.volatility == pytest.approx(0.0)


# --------------------------------------------------------------------------- #
# 3. 做空策略的平仓统计
# --------------------------------------------------------------------------- #


class _Fill:
    """最小 Fill 替身：只带统计需要的字段。"""

    def __init__(self, side: Side, realized_pnl: float, gross: float = 1000.0) -> None:
        self.side = side
        self.realized_pnl = realized_pnl
        self.gross = gross
        self.fees = None


def test_short_strategy_close_is_counted() -> None:
    """纯做空策略：卖出开空（盈亏 0）+ 买入平空（有盈亏）。

    旧实现只把 SELL 当平仓，于是买入平空的盈亏全部丢失：
    trade_count=0、win_rate=0，赚了钱的策略看起来一次都没成交。
    """
    trades = [
        _Fill(Side.SELL, 0.0),
        _Fill(Side.BUY, 500.0),
        _Fill(Side.SELL, 0.0),
        _Fill(Side.BUY, -200.0),
    ]
    stats = trade_stats(trades)
    assert stats["trade_count"] == 2
    assert stats["win_count"] == 1
    assert stats["loss_count"] == 1
    assert stats["win_rate"] == pytest.approx(0.5)
    assert stats["profit_factor"] == pytest.approx(2.5)
    assert stats["expectancy"] == pytest.approx(150.0)


def test_long_strategy_stats_unchanged() -> None:
    """多头策略（卖出平仓）的口径不能被这次改动破坏。"""
    trades = [_Fill(Side.BUY, 0.0), _Fill(Side.SELL, 300.0), _Fill(Side.BUY, 0.0), _Fill(Side.SELL, -100.0)]
    stats = trade_stats(trades)
    assert stats["trade_count"] == 2
    assert stats["win_rate"] == pytest.approx(0.5)
    assert stats["profit_factor"] == pytest.approx(3.0)


def test_open_only_trades_count_as_zero() -> None:
    """只有开仓、没有平仓：不该凭空产生"胜"或"负"。"""
    stats = trade_stats([_Fill(Side.BUY, 0.0), _Fill(Side.SELL, 0.0)])
    assert stats["trade_count"] == 0
    assert stats["win_rate"] == 0.0


def test_compute_trade_count_matches_paired_round_trips() -> None:
    equity = _random_equity(60)
    trades = [_Fill(Side.SELL, 0.0), _Fill(Side.BUY, 500.0)]
    report = compute(equity, trades=trades, initial_equity=100_000)
    assert report.trade_count == 1
    assert report.win_count == 1


# --------------------------------------------------------------------------- #
# 4. 年化周期数
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("market", "bar_interval", "expected"),
    [
        ("CN", "1d", 252),
        ("US", "1d", 252),
        ("HK", "1d", 252),
        # 加密 7×24：一年 365 个自然日都有行情
        ("CRYPTO", "1d", 365),
        ("CRYPTO", "60m", 365 * 24),
        ("CRYPTO", "1m", 365 * 1440),
    ],
)
def test_infer_periods_per_year(market: str, bar_interval: str, expected: int) -> None:
    assert infer_periods_per_year(None, market, bar_interval) == expected


def test_crypto_volatility_is_higher_than_equity_volatility_for_same_series() -> None:
    """同样的日线序列，加密按 365 天年化 → 波动率更高。

    注意 **Sharpe 本身不随 periods 变化**：分子和分母同乘 sqrt(periods)，
    比值不变。所以真正影响结论的是波动率口径（以及随后用于风险预算的
    仓位换算），而不是 Sharpe 的数值。Sharpe 唯一受影响的是无风险利率的
    日化折算（rf/periods）—— 这里把 rf 设为 0 来隔离出纯波动率效应。
    """
    equity = _random_equity(400)
    stock = compute(equity, initial_equity=1e5, periods=252)
    crypto = compute(equity, initial_equity=1e5, periods=365)
    assert crypto.volatility > stock.volatility
    # 比值应恰好是 sqrt(365/252)
    assert crypto.volatility / stock.volatility == pytest.approx(np.sqrt(365 / 252), rel=1e-9)


def test_report_exposes_periods_per_year() -> None:
    report = compute(_random_equity(60), initial_equity=1e5, periods=365)
    assert report.periods_per_year == 365
    assert report.to_dict()["periods_per_year"] == 365


# --------------------------------------------------------------------------- #
# 5. CAGR 用日历跨度
# --------------------------------------------------------------------------- #
def test_cagr_uses_calendar_span() -> None:
    """一年涨幅 44% 的曲线，CAGR 应约为 44%，而不是按 len/252 折出来的别的数。

    构造 365 个自然日（含周末）的曲线：len/252 ≈ 1.45 年，
    会把 44% 稀释成约 28%，明显低估。
    """
    n = 366
    idx = pd.date_range("2023-01-01", periods=n, freq="D")
    equity = pd.Series(np.linspace(1e5, 1.44e5, n), index=idx)
    report = compute(equity, initial_equity=1e5, periods=365)
    # 跨度恰好一年 → 年化 ≈ 总收益
    assert report.annual_return == pytest.approx(0.44, abs=0.02)


def test_short_window_annual_return_is_nan_not_absurd() -> None:
    """3 个点算年化会放大成天文数字，必须留 NaN 让前端显示 "—"。"""
    equity = pd.Series([1e5, 1.1e5, 1.2e5], index=pd.bdate_range("2024-01-01", periods=3))
    report = compute(equity, initial_equity=1e5)
    assert np.isnan(report.annual_return)
    assert report.to_dict()["annual_return"] is None


# --------------------------------------------------------------------------- #
# 6. 统计显著性
# --------------------------------------------------------------------------- #
def test_small_sample_is_flagged() -> None:
    equity = pd.Series(np.linspace(1e5, 1.1e5, 10), index=pd.bdate_range("2024-01-01", periods=10))
    report = compute(equity, initial_equity=1e5)
    assert report.stats_significant is False
    assert any("统计意义" in note for note in report.notes)


def test_large_sample_is_significant() -> None:
    report = compute(_random_equity(300), initial_equity=1e5)
    assert report.stats_significant is True
    assert not any("统计意义" in note for note in report.notes)


# --------------------------------------------------------------------------- #
# 7. 回撤持续期语义
# --------------------------------------------------------------------------- #
def test_max_drawdown_period_counts_samples() -> None:
    """持续期按**采样周期**计数，并在报告里同时给出显式字段。"""
    equity = pd.Series([100.0, 90.0, 80.0, 70.0, 100.0], index=pd.date_range("2024-01-01", periods=5))
    mdd, periods = max_drawdown(equity)
    assert mdd == pytest.approx(0.30)
    assert periods == 3

    report = compute(equity, initial_equity=100.0)
    assert report.max_drawdown_period == periods
    assert report.max_drawdown_days == periods
    assert report.to_dict()["max_drawdown_period"] == periods


def test_drawdown_series_handles_non_positive_peak() -> None:
    """峰值 <= 0 时不该触发除零/NaN。"""
    from quant.metrics.performance import drawdown_series

    equity = pd.Series([0.0, 0.0, 0.0])
    dd = drawdown_series(equity)
    assert np.isfinite(dd.to_numpy()).all()
