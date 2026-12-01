"""因子引擎与有效性分析：截面计算、IC、分层、换手。

因子代码的错误有两类，这里各锁几道：

1. **算错**——动量窗口差一位、波动率忘了年化、财务累计值没年化。
   用构造数据精确断言数值。
2. **看未来**——``fund_wide`` 向后填充把未来的报表带回过去、``forward_returns``
   被策略误用。用"构造一个完美信号，IC 必须接近 1"来反向确认对齐是对的：
   如果对齐错了，完美信号会变成噪声，IC 立刻塌下来。

合成数据比真实数据更适合做这件事：真实数据的 IC 是 0.03 还是 0.05 取决于
市场，断言它等于自欺；而"这个信号应该 IC=1"是数学事实。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quant.factors.analysis import (
    ic_series,
    long_short,
    quantile_returns,
    quantile_turnover,
    summarize_ic,
)
from quant.factors.engine import (
    annualize_factor,
    build_context,
    compute,
    forward_returns,
    prepare_panel,
    rank_normal,
    winsorize,
    zscore,
)


# --------------------------------------------------------------------------- #
# 构造数据
# --------------------------------------------------------------------------- #
def _price_panel(
    n_symbols: int = 30, n_days: int = 120, seed: int = 7, noise: float = 0.0005
) -> pd.DataFrame:
    """构造 ``n_symbols`` 只标的的日线长表。

    每只标的的日收益恒等于 ``0.002 × signal``，signal 在 [-1, 1] 等距分布。
    这样 20 日动量与次日收益**严格单调相关**，任何对齐错误都会让相关消失。

    ``noise`` 控制扰动：默认值足够让相邻标的的排名偶尔翻转（更接近真实数据），
    验证 IC 数值精确性时调小，让信号占绝对主导。
    """
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    signals = np.linspace(-1.0, 1.0, n_symbols)

    rows = []
    for i, sig in enumerate(signals):
        symbol = f"CN:{i:06d}"
        ret = 0.002 * sig + rng.normal(0, noise, n_days)
        close = 10.0 * np.cumprod(1 + ret)
        for dt, px in zip(dates, close, strict=True):
            rows.append(
                {
                    "date": dt,
                    "symbol": symbol,
                    "close": float(px),
                    "amount": float(px * 1e6),
                    "volume": 1e6,
                }
            )
    return pd.DataFrame(rows)


def _fund_panel(dates: pd.DatetimeIndex, n_symbols: int = 30) -> pd.DataFrame:
    """构造 PIT 对齐后的基本面面板（每只标的一条年报 + 一条一季报）。"""
    rows = []
    for i in range(n_symbols):
        symbol = f"CN:{i:06d}"
        rows.append(
            {
                "date": dates[0],
                "symbol": symbol,
                "report_date": pd.Timestamp("2023-12-31"),
                "announce_date": pd.Timestamp("2024-03-20"),
                "eps": 0.5 + 0.05 * i,
                "bps": 5.0 + 0.3 * i,
                "roe": 0.08 + 0.002 * i,
                "gross_margin": 0.3,
                "ocfps": 0.6 + 0.05 * i,
                "revenue_yoy": 0.1,
                "net_profit_yoy": 0.1,
            }
        )
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# 上下文构造
# --------------------------------------------------------------------------- #
def test_build_context_ffills_price_but_zeros_volume():
    """停牌：价格沿用前收盘，成交归零。

    价格不 ffill 会在停牌边界产生 NaN/-100%，把波动率因子带偏；
    成交不归零会把停牌当天当成有成交，让流动性因子虚高。
    """
    df = _price_panel(n_symbols=2, n_days=5)
    # 先取出日期序列：``unique()`` 的顺序依赖行的物理顺序，
    # 删行之后再取会得到不同的下标（这一点本身就值得一个注释）
    dates = pd.DatetimeIndex(df["date"].unique()).sort_values()
    sym = "CN:000000"
    # 删掉第 3 天该标的的全部记录，模拟停牌
    df = df[~((df["symbol"] == sym) & (df["date"] == dates[2]))]
    ctx = build_context(df)

    sticky_day = dates[2]
    assert not np.isnan(ctx.close.loc[sticky_day, sym])
    assert ctx.close.loc[sticky_day, sym] == ctx.close.loc[dates[1], sym]
    assert ctx.amount.loc[sticky_day, sym] == 0.0


def test_annualize_factor_by_report_month():
    """累计值年化：一季报 ×4、半年报 ×2、三季报 ×4/3、年报 ×1。

    不年化的话，一季度公司的 EP 只有实际值的四分之一，整个截面会按
    「披露进度」而不是「估值」排序。
    """
    months = pd.Series(pd.to_datetime(["2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31"]))
    coef = annualize_factor(months).tolist()
    assert coef[0] == pytest.approx(4.0)
    assert coef[1] == pytest.approx(2.0)
    assert coef[2] == pytest.approx(4.0 / 3.0)
    assert coef[3] == pytest.approx(1.0)


# --------------------------------------------------------------------------- #
# 因子计算
# --------------------------------------------------------------------------- #
def test_mom_20_matches_manual_computation():
    ctx = build_context(_price_panel(n_symbols=5, n_days=60))
    out = compute(ctx, ["mom_20"])
    assert out.attrs["skipped"] == []

    sym = "CN:000002"
    dt = ctx.close.index[40]
    got = out[(out["symbol"] == sym) & (out["date"] == dt)]["value"].iloc[0]
    expected = ctx.close.loc[dt, sym] / ctx.close.loc[ctx.close.index[20], sym] - 1
    assert got == pytest.approx(expected, rel=1e-5)


def test_vol_factor_is_annualized():
    """20 日波动率必须年化：不乘 sqrt(252) 会小一个数量级，和别的因子没法比。"""
    ctx = build_context(_price_panel(n_symbols=3, n_days=60))
    out = compute(ctx, ["vol_20"])
    daily_std = ctx.ret["CN:000001"].rolling(20, min_periods=15).std().iloc[-1]
    got = out[(out["symbol"] == "CN:000001") & (out["date"] == ctx.close.index[-1])]["value"].iloc[0]
    assert got == pytest.approx(daily_std * np.sqrt(252), rel=1e-5)


def test_missing_factor_reported_not_silently_dropped():
    """未知因子直接报错；单因子计算异常记录在 attrs 里，不静默丢列。"""
    ctx = build_context(_price_panel(n_symbols=3, n_days=30))
    with pytest.raises(KeyError):
        compute(ctx, ["not_a_factor"])


def test_fundamental_factor_requires_panel():
    """没有基本面面板时，估值因子产出空结果但被标记 skipped，而不是抛异常。"""
    ctx = build_context(_price_panel(n_symbols=3, n_days=30))
    out = compute(ctx, ["ep"])
    assert len(out) == 0
    assert [s["factor"] for s in out.attrs["skipped"]] == ["ep"]


def test_ep_uses_annualized_eps():
    """EP = 年化 EPS / 收盘价。年报系数为 1，所以就是 eps/close。"""
    prices = _price_panel(n_symbols=5, n_days=30)
    fund = _fund_panel(pd.DatetimeIndex(sorted(prices["date"].unique())))
    ctx = build_context(prices, fund)
    out = compute(ctx, ["ep"])

    sym = "CN:000003"
    last = ctx.close.index[-1]
    got = out[(out["symbol"] == sym) & (out["date"] == last)]["value"].iloc[0]
    assert got == pytest.approx(0.65 / ctx.close.loc[last, sym], rel=1e-5)


def test_fund_wide_does_not_backfill_future_reports():
    """基本面矩阵只允许向前填充：未来的报表绝不能出现在过去的日期上。"""
    prices = _price_panel(n_symbols=3, n_days=40)
    dates = pd.DatetimeIndex(sorted(prices["date"].unique()))
    fund = _fund_panel(dates, n_symbols=3)
    ctx = build_context(prices, fund)

    early = dates[0] - pd.Timedelta(days=30)
    wide = ctx.fund_wide("eps")
    assert early not in wide.index  # 面板外的日期根本不在矩阵里
    # 面板内第一天之后可以 ffill，但第一次出现必须在 fund 的首个日期
    first_valid = wide["CN:000000"].first_valid_index()
    assert first_valid is None or first_valid >= dates[0]


# --------------------------------------------------------------------------- #
# IC 与分层
# --------------------------------------------------------------------------- #
def _perfect_signal_case(n_symbols: int = 60, n_days: int = 80):
    """构造「信号几乎完美」的场景。

    标的数取 60 而不是 30：``quantile_returns`` 默认要求 ``min_obs=50``，
    样本不足时所有日期都会被跳过——那会让测试在"没有数据"的情况下通过。
    """
    prices = _price_panel(n_symbols=n_symbols, n_days=n_days, noise=0.00005)
    ctx = build_context(prices)
    factors = compute(ctx, ["mom_20"])
    wide = prepare_panel(factors, method="rank")["mom_20"]
    fwd = forward_returns(ctx.close, horizon=1)
    return wide, fwd


def test_ic_detects_perfect_signal():
    """构造的信号与次日收益严格单调，RankIC 必须接近 1。

    如果因子与收益的对齐错了一天，这个值会掉到 0 附近——这是最有用的回归测试。
    """
    wide, fwd = _perfect_signal_case()
    ic = ic_series(wide, fwd, method="rank")
    assert len(ic) > 20
    assert ic.mean() > 0.95


def test_summarize_ic_fields():
    wide, fwd = _perfect_signal_case()
    stats = summarize_ic(ic_series(wide, fwd))
    for key in ("n", "ic_mean", "ic_std", "icir", "t_stat", "positive_ratio"):
        assert key in stats
    assert stats["n"] > 0
    assert stats["positive_ratio"] > 0.9


def test_quantile_returns_are_monotonic_for_perfect_signal():
    wide, fwd = _perfect_signal_case()
    q = quantile_returns(wide, fwd, n_groups=5)
    means = [q[f"Q{i}"].mean() for i in range(1, 6)]
    assert means == sorted(means)  # Q1 最低、Q5 最高
    assert means[-1] > means[0]


def test_long_short_is_top_minus_bottom():
    wide, fwd = _perfect_signal_case()
    q = quantile_returns(wide, fwd, n_groups=5)
    ls = long_short(wide, fwd, n_groups=5)
    assert np.allclose(ls.dropna(), (q["Q5"] - q["Q1"]).reindex(ls.index).dropna())


def test_quantile_turnover_is_bounded():
    """换手率必须在 [0,1]：完美信号下排名稳定，换手应该很低。"""
    wide, fwd = _perfect_signal_case()
    turnover = quantile_turnover(wide, n_groups=5)
    for value in turnover.values():
        assert value is None or 0.0 <= value <= 1.0
    assert turnover["Q5"] is not None and turnover["Q5"] < 0.2


def test_ic_ignores_days_with_too_few_observations():
    """有效标的不足的日期跳过，而不是用 2 只股票算出一个"相关系数"。"""
    wide, fwd = _perfect_signal_case(n_symbols=5)
    ic = ic_series(wide, fwd, min_obs=50)
    assert len(ic) == 0


# --------------------------------------------------------------------------- #
# 截面处理
# --------------------------------------------------------------------------- #
def test_zscore_centers_each_day():
    frame = pd.DataFrame(
        {"a": [1.0, 2.0], "b": [3.0, 4.0], "c": [5.0, 6.0]},
        index=pd.to_datetime(["2024-01-02", "2024-01-03"]),
    )
    z = zscore(frame)
    assert np.allclose(z.mean(axis=1), 0.0, atol=1e-12)
    assert np.allclose(z.std(axis=1), 1.0, atol=1e-9)


def test_rank_normal_is_bounded_and_uniform():
    """10 个标的的分位落在 -0.4 ~ 0.5（``rank(pct) - 0.5``），不越界。"""
    frame = pd.DataFrame(np.arange(10.0).reshape(1, -1), index=pd.to_datetime(["2024-01-02"]))
    r = rank_normal(frame)
    assert r.min(axis=1).iloc[0] == pytest.approx(-0.4)
    assert r.max(axis=1).iloc[0] == pytest.approx(0.5)


def test_winsorize_clips_extreme_without_flattening_normal_values():
    """MAD 去极值只压极端值，中间的正常值必须原样保留。"""
    frame = pd.DataFrame(
        [[1.0, 2.0, 3.0, 4.0, 1000.0]],
        index=pd.to_datetime(["2024-01-02"]),
    )
    w = winsorize(frame, n_mad=5.0)
    assert w.iloc[0, 4] < 1000.0
    assert w.iloc[0, 0] == 1.0


def test_winsorize_keeps_column_when_mad_is_zero():
    """半数以上取值相同（MAD=0）时不裁剪，否则整列会被压成常数。"""
    frame = pd.DataFrame(
        [[1.0, 1.0, 1.0, 1.0, 500.0]],
        index=pd.to_datetime(["2024-01-02"]),
    )
    w = winsorize(frame)
    assert w.iloc[0, 4] == 500.0


def test_forward_returns_shift_is_strictly_future():
    """``forward_returns`` 的最后一个有效值必须是 ``close[t+h]/close[t]-1``。"""
    close = pd.DataFrame(
        {"a": [10.0, 11.0, 12.1]},
        index=pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
    )
    fwd = forward_returns(close, horizon=1)
    assert fwd.iloc[0, 0] == pytest.approx(0.1)
    assert fwd.iloc[1, 0] == pytest.approx(0.1)
    assert pd.isna(fwd.iloc[2, 0])


# --------------------------------------------------------------------------- #
# 成交额缺失的降级
# --------------------------------------------------------------------------- #
def test_amount_is_estimated_when_source_gives_zero_turnover():
    """腾讯/新浪日线没有成交额时，用 成交量×收盘价×100 兜底并打标记。

    不兜底的话 Amihud、平均成交额两个因子全是 NaN，流动性维度直接消失；
    兜底但不标记的话，报告里会把估算值当成真实成交额引用。
    """
    prices = _price_panel(n_symbols=3, n_days=30)
    prices["amount"] = 0.0  # 模拟只给成交量的数据源
    ctx = build_context(prices)

    assert ctx.amount_estimated is True
    last = ctx.close.index[-1]
    assert ctx.amount.loc[last, "CN:000001"] == pytest.approx(
        ctx.volume.loc[last, "CN:000001"] * ctx.close.loc[last, "CN:000001"] * 100
    )


def test_real_amount_not_overwritten():
    """真实成交额存在时不能被动过——降级只在整列为 0 时触发。"""
    prices = _price_panel(n_symbols=3, n_days=30)
    ctx = build_context(prices)
    assert ctx.amount_estimated is False
    last = ctx.close.index[-1]
    expected = prices[(prices["date"] == last) & (prices["symbol"] == "CN:000001")]["amount"].iloc[0]
    assert ctx.amount.loc[last, "CN:000001"] == pytest.approx(expected)


def test_compute_restricts_output_to_requested_dates():
    """``dates`` 参数必须真的裁剪——否则 5000 只 × 19 因子的长表会撑爆内存。"""
    prices = _price_panel(n_symbols=10, n_days=60)
    ctx = build_context(prices)
    picked = list(ctx.close.index[40:45])

    full = compute(ctx, ["mom_20"])
    trimmed = compute(ctx, ["mom_20"], dates=picked)

    assert set(trimmed["date"].unique()) == set(pd.DatetimeIndex(picked))
    assert len(trimmed) < len(full)
    # 裁剪只影响行数，同一日期同一标的的因子值必须完全一致
    merged = trimmed.merge(full, on=["date", "symbol", "factor"], suffixes=("_t", "_f"))
    assert np.allclose(merged["value_t"], merged["value_f"])
