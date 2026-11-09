"""绩效指标：把权益曲线与成交记录折算成投资者看得懂的一组数字。

口径说明（**每一条都决定报表是否可信，改动前请先看这里**）：

* 年化收益用 CAGR（复利）。年数优先按**日历日跨度**折算，而不是
  ``len(序列) / 252`` —— 后者在加密（7×24，一年 365 根日线）、分钟级
  （一年 10 万根）和短区间上都会给出错误的年化。只有在权益索引不是
  时间索引（退化情形）时才回退到按周期数折算。
* 波动率与夏普的周期数由调用方按市场/bar 周期给出（``periods``）。
  A 股/美股/港股用 252、港股的交易日略少但差异可忽略；加密 7×24 应为 365；
  分钟级按 ``252 × bars_per_day``。用错周期数会让 Sharpe 系统性偏高一两成。
* 索提诺用**标准下行偏差**（``sqrt(mean(min(excess, 0)^2))``，分母含全部样本）。
  早期实现只对负收益求 RMS，等价于把分母多除一个 ``sqrt(n_总/n_负)``，
  在负收益占 45% 的典型样本上会把 Sortino **低估**约 1.48 倍（实测 2.44 → 3.61）。
* 权益归零（爆仓）会让 ``pct_change`` 产生 inf，直接参与 mean/std 会把整组
  指标变成 NaN。这里先清洗为有限值并记一条 ``notes`` 说明，报表不至于"全 NULL"。
* 最大回撤按**权益曲线**（含持仓市值）计算，不是按已实现盈亏。
* 胜率按"平仓笔"统计：**凡是产生已实现盈亏的成交都算一笔平仓**，
  而不是"只有 SELL 算平仓" —— 后者会让做空策略（买入平空）的盈利全部漏掉。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

# 默认年交易日数（A 股/美股/港股通用量级）。加密应为 365，分钟级应乘 bars_per_day，
# 由调用方通过 ``periods`` 传入，不要在这里写死。
TRADING_DAYS = 252
# 日历日年化用的年长度（含闰年平均）
DAYS_PER_YEAR = 365.25
# 少于该样本数时，年化/夏普/索提诺/卡玛都不具备统计意义（留空由前端显示 "—"）
MIN_STATS_POINTS = 30
# 少于该样本数才允许"回退到周期数折算年"，否则一律要求日历跨度
_MIN_CALENDAR_POINTS = 5


@dataclass
class PerformanceReport:
    total_return: float = 0.0
    annual_return: float = 0.0
    volatility: float = 0.0
    sharpe: float = 0.0
    sortino: float = 0.0
    max_drawdown: float = 0.0
    max_drawdown_days: int = 0
    # 回撤持续期的真实口径：权益序列的**周期数**（日线=交易日，分钟线=bar 数）。
    # 字段名保留 ``max_drawdown_days`` 兼容既有前端/API，但语义按周期记，
    # 由 ``max_drawdown_period`` 显式给出单位，避免前端一律标"交易日"。
    max_drawdown_period: int = 0
    calmar: float = 0.0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    trade_count: int = 0
    win_count: int = 0
    loss_count: int = 0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    expectancy: float = 0.0
    total_fees: float = 0.0
    turnover: float = 0.0
    exposure: float = 0.0
    start: str | None = None
    end: str | None = None
    initial_equity: float = 0.0
    final_equity: float = 0.0
    benchmark_return: float | None = None
    excess_return: float | None = None
    # 基准对比（补全"策略到底靠什么赚钱"这个问题）
    benchmark_annual_return: float | None = None
    annual_excess_return: float | None = None
    beta: float | None = None
    alpha: float | None = None
    information_ratio: float | None = None
    tracking_error: float | None = None
    monthly_returns: dict[str, float] = field(default_factory=dict)
    # 年化所用的周期数（252 / 365 / 252×74 等），随结果一起返回，
    # 让用户能自己核对 Sharpe 是按什么口径年化的。
    periods_per_year: int = TRADING_DAYS
    # 数据质量问题（例如权益归零导致收益序列出现 inf），前端可提示
    notes: list[str] = field(default_factory=list)
    # 是否达到统计显著性门槛（样本数 >= MIN_STATS_POINTS）
    stats_significant: bool = False

    def to_dict(self) -> dict[str, Any]:
        def num(value: float | None, digits: int) -> float | None:
            """NaN/inf 一律转 None（JSON 里就是 null），前端显示 "—" 或 "∞"。"""
            if value is None:
                return None
            value = float(value)
            if not np.isfinite(value):
                return None
            return round(value, digits)

        return {
            "total_return": num(self.total_return, 6),
            "annual_return": num(self.annual_return, 6),
            "volatility": num(self.volatility, 6),
            "sharpe": num(self.sharpe, 4),
            "sortino": num(self.sortino, 4),
            "max_drawdown": num(self.max_drawdown, 6),
            "max_drawdown_days": self.max_drawdown_days,
            "max_drawdown_period": self.max_drawdown_period,
            "calmar": num(self.calmar, 4),
            "win_rate": num(self.win_rate, 6),
            "profit_factor": num(self.profit_factor, 4),
            "trade_count": self.trade_count,
            "win_count": self.win_count,
            "loss_count": self.loss_count,
            "avg_win": num(self.avg_win, 2),
            "avg_loss": num(self.avg_loss, 2),
            "expectancy": num(self.expectancy, 2),
            "total_fees": num(self.total_fees, 2),
            "turnover": num(self.turnover, 2),
            "exposure": num(self.exposure, 6),
            "start": self.start,
            "end": self.end,
            "initial_equity": num(self.initial_equity, 2),
            "final_equity": num(self.final_equity, 2),
            "benchmark_return": num(self.benchmark_return, 6),
            "excess_return": num(self.excess_return, 6),
            "benchmark_annual_return": num(self.benchmark_annual_return, 6),
            "annual_excess_return": num(self.annual_excess_return, 6),
            "beta": num(self.beta, 4),
            "alpha": num(self.alpha, 6),
            "information_ratio": num(self.information_ratio, 4),
            "tracking_error": num(self.tracking_error, 6),
            "monthly_returns": {k: round(v, 6) for k, v in self.monthly_returns.items()},
            "periods_per_year": self.periods_per_year,
            "stats_significant": self.stats_significant,
            "notes": list(self.notes),
        }


# --------------------------------------------------------------------------- #
# 子指标
# --------------------------------------------------------------------------- #


def drawdown_series(equity: pd.Series) -> pd.Series:
    """回撤序列（负数，例如 -0.12 表示回撤 12%）。"""
    if len(equity) == 0:
        return pd.Series(dtype=float)
    peak = equity.cummax()
    # 峰值 <= 0 时（理论上不该出现）除法会爆，用 where 屏蔽
    safe = peak.where(peak > 0)
    return (equity / safe - 1.0).fillna(0.0)


def max_drawdown(equity: pd.Series) -> tuple[float, int]:
    """返回 ``(最大回撤, 最长回撤持续**周期数**)``。

    第二个值按权益序列的**采样周期**计数：日线是交易日、分钟线是 bar、
    月线是月。字段名叫 ``days`` 是历史包袱，真实语义见
    :attr:`PerformanceReport.max_drawdown_period`。
    """
    if len(equity) < 2:
        return 0.0, 0
    dd = drawdown_series(equity)
    mdd = float(-dd.min())
    if not np.isfinite(mdd):
        mdd = 0.0
    # 持续期：从峰值到恢复（水下时长）
    longest = current = 0
    for value, peak in zip(equity.to_numpy(), equity.cummax().to_numpy(), strict=False):
        if value >= peak - 1e-12:
            current = 0
        else:
            current += 1
            longest = max(longest, current)
    return mdd, longest


def sharpe_ratio(returns: pd.Series, rf_annual: float = 0.0, periods: int = TRADING_DAYS) -> float:
    if len(returns) < 2:
        return 0.0
    excess = returns - rf_annual / periods
    std = float(excess.std(ddof=0))
    if not np.isfinite(std) or std == 0:
        return 0.0
    ratio = float(excess.mean() / std * np.sqrt(periods))
    return ratio if np.isfinite(ratio) else 0.0


def sortino_ratio(returns: pd.Series, rf_annual: float = 0.0, periods: int = TRADING_DAYS) -> float:
    """索提诺比率：超额收益 / **下行偏差**。

    下行偏差（target downside deviation）的标准定义是::

        TDD = sqrt( mean( min(excess - target, 0) ** 2 ) )

    **分母是全样本**，不达标的日子贡献 0。早期实现写成
    ``sqrt(mean(excess[excess<0] ** 2))`` —— 只对负值求 RMS，等于把分母
    多除了一个 ``sqrt(n_总/n_负)``（负收益占 45% 时约 1.48 倍），
    Sortino 因此被**系统性低估**（实测 2.44 → 修正后 3.61）。

    方向很重要：低估会让好策略看起来比实际更差，进而被错误淘汰；
    但它同样是个口径错误 —— 只要有人拿它跟券商/三方研报的数字对照，
    就会发现对不上，进而怀疑整个平台的可信度。按标准口径算是唯一解。
    """
    if len(returns) < 2:
        return 0.0
    excess = returns - rf_annual / periods
    shortfall = np.minimum(excess.to_numpy(dtype="float64"), 0.0)
    tdd = float(np.sqrt(np.mean(shortfall**2)))
    if not np.isfinite(tdd):
        return 0.0
    if tdd == 0:
        # 完全没有下行波动：全为正收益时是"无穷好"，但要避免 inf 进报表
        return 0.0
    ratio = float(excess.mean() / tdd * np.sqrt(periods))
    return ratio if np.isfinite(ratio) else 0.0


def monthly_returns(equity: pd.Series) -> dict[str, float]:
    """按自然月统计收益率。"""
    if len(equity) < 2:
        return {}
    monthly = equity.resample("ME").last()
    first = pd.Series([equity.iloc[0]], index=[equity.index[0]])
    combined = pd.concat([first, monthly]).sort_index()
    rets = combined.pct_change().dropna()
    return {idx.strftime("%Y-%m"): float(v) for idx, v in rets.items() if np.isfinite(v)}


def trade_stats(trades: Sequence[Any]) -> dict[str, float]:
    """按成交（Fill）统计胜负。

    **凡是产生已实现盈亏的成交都算一笔"平仓"**，方向不限。
    早期实现取 ``side is SELL`` 当平仓，这在只做多的策略上恰好成立，
    但一旦允许做空（CRYPTO / 美股 / 港股），**买入平空**的盈利就全被漏掉，
    结果是做一个纯做空策略、赚了钱，报表却显示 ``trade_count=0`` / ``win_rate=0``。
    """
    from ..core.types import Side  # noqa: F401 - 保留导入以便未来按方向细分统计

    closed = [t for t in trades if abs(float(getattr(t, "realized_pnl", 0.0) or 0.0)) > 1e-12]
    pnls = [float(getattr(t, "realized_pnl", 0.0)) for t in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "trade_count": len(closed),
        "win_count": len(wins),
        "loss_count": len(losses),
        "win_rate": len(wins) / len(closed) if closed else 0.0,
        "profit_factor": (gross_win / gross_loss)
        if gross_loss > 0
        else (float("inf") if gross_win > 0 else 0.0),
        "avg_win": (gross_win / len(wins)) if wins else 0.0,
        "avg_loss": (-gross_loss / len(losses)) if losses else 0.0,
        "expectancy": (sum(pnls) / len(pnls)) if pnls else 0.0,
    }


def _clean_returns(returns: pd.Series, notes: list[str]) -> pd.Series:
    """剔除收益序列里的 inf/NaN，并把"权益归零"这件事显式说明。

    权益跌到 0 之后再 ``pct_change`` 会得到 ``inf``（0 → 正数）或
    ``-inf``/``-1``（正数 → 0）。inf 参与 mean/std 会让**整组指标变 NaN**，
    报表看起来像"系统出错了"，而真实情况是"这一单爆仓了"。

    处理方式是**剔除**而不是填 0：填 0 会凭空造出一个"当天不涨不跌"的样本，
    把一个爆仓日洗成平静日，波动率与夏普反而更乐观。剔除后样本少一天，
    但留下的都是真实的收益观测。爆仓这件事由 ``max_drawdown``（=100%）和
    ``total_return``（=-100%）如实反映。
    """
    if len(returns) == 0:
        return returns
    values = returns.to_numpy(dtype="float64")
    bad = ~np.isfinite(values)
    if not bad.any():
        return returns
    notes.append(
        f"权益序列出现 {int(bad.sum())} 个无效收益点（通常由权益归零/爆仓引起），"
        "已从波动率与夏普的样本中剔除；最大回撤与总收益仍按原始权益计算。"
    )
    return returns[np.isfinite(values)]


def benchmark_analysis(
    returns: pd.Series,
    bench_returns: pd.Series,
    rf_annual: float = 0.0,
    periods: int = TRADING_DAYS,
) -> dict[str, float | None]:
    """策略相对基准的分解：Beta / Alpha / 超额 / 信息比率 / 跟踪误差。

    只回答一个问题：**这个策略是在赚市场，还是在赚别的？**

    * ``beta > 1`` 且 ``alpha ≈ 0``：本质上就是加杠杆买指数，不是策略。
    * ``alpha`` 显著为正：有真实选股/择时能力。
    * ``information_ratio`` 衡量超额收益的稳定性（越高越不是撞运气）。
    """
    joined = pd.concat([returns, bench_returns], axis=1, join="inner").dropna()
    if len(joined) < 2:
        return {}
    r = joined.iloc[:, 0]
    b = joined.iloc[:, 1]

    var_b = float(b.var(ddof=0))
    beta = float(r.cov(b) / var_b) if var_b > 0 else None

    # 年化 Alpha（Jensen's alpha，按 ``periods`` 口径）
    rf_daily = rf_annual / periods
    if beta is not None:
        alpha_daily = float(r.mean() - rf_daily - beta * (b.mean() - rf_daily))
        alpha = alpha_daily * periods
    else:
        alpha = None

    diff = r - b
    te = float(diff.std(ddof=0) * np.sqrt(periods))
    ir = float(diff.mean() / diff.std(ddof=0) * np.sqrt(periods)) if diff.std(ddof=0) > 0 else None

    return {
        "beta": beta,
        "alpha": alpha,
        "tracking_error": te,
        "information_ratio": ir,
    }


def _years_span(series: pd.Series, periods: int) -> float:
    """收益率序列覆盖的年数。

    优先用**日历跨度**（首末时刻之差），这样加密 7×24、分钟级、非交易日
    都能得到正确年化；索引不是时间索引时回退到 ``len / periods``。
    """
    if isinstance(series.index, pd.DatetimeIndex) and len(series) >= _MIN_CALENDAR_POINTS:
        span_days = (series.index[-1] - series.index[0]) / pd.Timedelta(days=1)
        if span_days > 0:
            return float(span_days) / DAYS_PER_YEAR
    return len(series) / periods if periods > 0 else 0.0


def infer_periods_per_year(equity: pd.Series, market: str | None = None, bar_interval: str = "1d") -> int:
    """按市场与 bar 周期推断一年有多少个采样点。

    * 加密 7×24：日线 365、小时线 365×24、分钟线 365×24×60
    * 其它市场：日线 252，分钟线 252 × 每日 bar 数

    这里的数字**直接进 sqrt()**，错了会让 Sharpe 整体错一个比例，
    所以宁可按最保守的口径（股票 252 / 加密 365）也不要随手写死。
    """
    per_day = {"1m": 240, "5m": 48, "15m": 16, "30m": 8, "60m": 4}.get(bar_interval, 0)
    crypto = (market or "").strip().upper() == "CRYPTO"
    base = 365 if crypto else TRADING_DAYS
    if per_day:
        if crypto:
            # 加密 7×24：每分钟一根，一天 1440 根
            return {"1m": 365 * 1440, "5m": 365 * 288, "15m": 365 * 96, "30m": 365 * 48, "60m": 365 * 24}[
                bar_interval
            ]
        return base * per_day
    return base


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #


def average_exposure(curve: Any) -> float | None:
    """权益曲线上的平均敞口（Σ|持仓市值| / 权益）。

    Python 与 C++ 两条引擎路径写出的曲线都带 ``position_ratio`` 列，字段名一致，
    所以同一份实现可以服务四个调用点（回测 native / 回测 Python / 模拟盘 / 实盘）。
    缺列或全空时返回 ``None``，由调用方保留默认值 —— 宁可显示 0 也不编一个数。
    """
    if curve is None:
        return None
    try:
        frame = curve if isinstance(curve, pd.DataFrame) else pd.DataFrame(curve)
    except Exception:  # noqa: BLE001 - 曲线格式异常不应让整个绩效计算失败
        return None
    if frame.empty or "position_ratio" not in frame.columns:
        return None
    values = pd.to_numeric(frame["position_ratio"], errors="coerce").dropna()
    if values.empty:
        return None
    return float(values.mean())


def compute(
    equity: pd.Series | Iterable[float],
    *,
    trades: Sequence[Any] = (),
    initial_equity: float | None = None,
    rf_annual: float = 0.0,
    benchmark: pd.Series | None = None,
    periods: int = TRADING_DAYS,
    exposure: float | None = None,
) -> PerformanceReport:
    """计算完整绩效报告。

    ``exposure`` 是曲线上的平均敞口（0~1）。它不属于"从净值能反推"的量 ——
    净值只反映盈亏，看不出钱是满仓赚的还是半仓赚的，所以必须由调用方
    从账户快照里算好传进来；不传就留 0，不做无根据的猜测。

    ``periods`` 是**一年的周期数**，直接决定波动率/夏普/Sortino 的年化口径。
    调用方应按市场与 bar 周期取 :func:`infer_periods_per_year` 的结果，
    不要一律用 252（加密 7×24 会低估波动、高估夏普）。
    """
    periods = int(periods) if periods else TRADING_DAYS
    if not isinstance(equity, pd.Series):
        series = pd.Series(list(equity), dtype=float)
    else:
        series = equity.astype(float).dropna()

    report = PerformanceReport(periods_per_year=periods)
    if len(series) == 0:
        return report

    start_equity = float(initial_equity if initial_equity is not None else series.iloc[0])
    final_equity = float(series.iloc[-1])
    if start_equity <= 0:
        start_equity = float(series.iloc[0]) or 1.0

    report.initial_equity = start_equity
    report.final_equity = final_equity
    report.total_return = final_equity / start_equity - 1.0

    if isinstance(series.index, pd.DatetimeIndex) and len(series) > 1:
        report.start = series.index[0].date().isoformat()
        report.end = series.index[-1].date().isoformat()

    returns = series.pct_change().dropna()
    returns = _clean_returns(returns, report.notes)

    report.stats_significant = len(series) >= MIN_STATS_POINTS
    report.volatility = float(returns.std(ddof=0) * np.sqrt(periods)) if len(returns) > 1 else 0.0
    if not np.isfinite(report.volatility):
        report.volatility = 0.0

    years = _years_span(series, periods)
    # 区间过短时年化没有意义：2 个数据点会把 10% 的涨幅放大成 16 万倍年化。
    # 少于 5 个采样点直接留 NaN，由展示层显示"—"而不是一个荒唐的数字。
    if (
        len(series) >= _MIN_CALENDAR_POINTS
        and years > 0
        and start_equity > 0
        and final_equity > 0
    ):
        try:
            ann = float((final_equity / start_equity) ** (1 / years) - 1.0)
        except (OverflowError, ZeroDivisionError):
            ann = float("nan")
        report.annual_return = ann if np.isfinite(ann) else float("nan")
    else:
        report.annual_return = float("nan")

    report.sharpe = sharpe_ratio(returns, rf_annual, periods) if len(returns) > 1 else 0.0
    report.sortino = sortino_ratio(returns, rf_annual, periods) if len(returns) > 1 else 0.0

    report.max_drawdown, report.max_drawdown_period = max_drawdown(series)
    report.max_drawdown_days = report.max_drawdown_period
    # 年化不可得（区间过短）时卡玛无意义
    if report.max_drawdown > 0 and not np.isnan(report.annual_return):
        report.calmar = report.annual_return / report.max_drawdown
    else:
        report.calmar = 0.0

    stats = trade_stats(trades)
    report.trade_count = int(stats["trade_count"])
    report.win_count = int(stats["win_count"])
    report.loss_count = int(stats["loss_count"])
    report.win_rate = stats["win_rate"]
    pf = stats["profit_factor"]
    # 没有亏损笔时盈亏比是无穷大，用 999 会被当成真实值参与排序；
    # 统一返回 NaN，展示层显示 "∞"。
    report.profit_factor = pf if np.isfinite(pf) else float("nan")
    report.avg_win = stats["avg_win"]
    report.avg_loss = stats["avg_loss"]
    report.expectancy = stats["expectancy"]

    report.total_fees = float(
        sum(
            float(getattr(t, "fees", None).total) if getattr(t, "fees", None) else 0.0
            for t in trades
        )
    )
    report.turnover = float(sum(float(getattr(t, "gross", 0.0)) for t in trades))

    if exposure is not None:
        report.exposure = min(1.0, max(0.0, float(exposure)))

    if isinstance(series.index, pd.DatetimeIndex):
        report.monthly_returns = monthly_returns(series)

    if not report.stats_significant:
        report.notes.append(
            f"样本仅 {len(series)} 个周期（< {MIN_STATS_POINTS}），"
            "夏普/索提诺/卡玛的年化折算不具备统计意义，请勿据此判断策略优劣。"
        )

    if benchmark is not None and len(benchmark) > 1:
        bench = benchmark.astype(float).dropna()
        if len(bench) > 1 and bench.iloc[0] > 0:
            report.benchmark_return = float(bench.iloc[-1] / bench.iloc[0] - 1.0)
            # 几何超额：长区间下算术相减会失真（200% vs 100% 真实超额 50%，算术差 100%）
            report.excess_return = (1.0 + report.total_return) / (1.0 + report.benchmark_return) - 1.0

            bench_years = _years_span(bench, periods)
            if bench_years > 0:
                report.benchmark_annual_return = float(
                    (bench.iloc[-1] / bench.iloc[0]) ** (1 / bench_years) - 1.0
                )
                if not np.isnan(report.annual_return):
                    report.annual_excess_return = report.annual_return - report.benchmark_annual_return

            analysis = benchmark_analysis(returns, bench.pct_change(), rf_annual, periods)
            report.beta = analysis.get("beta")
            report.alpha = analysis.get("alpha")
            report.tracking_error = analysis.get("tracking_error")
            report.information_ratio = analysis.get("information_ratio")

    report.annual_return = _finite_or_nan(report.annual_return)
    return report


def _finite_or_nan(value: float) -> float:
    try:
        return float(value) if math.isfinite(float(value)) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


__all__ = [
    "DAYS_PER_YEAR",
    "MIN_STATS_POINTS",
    "PerformanceReport",
    "TRADING_DAYS",
    "average_exposure",
    "compute",
    "drawdown_series",
    "infer_periods_per_year",
    "max_drawdown",
    "monthly_returns",
    "sharpe_ratio",
    "sortino_ratio",
    "trade_stats",
]
