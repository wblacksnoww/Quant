"""因子有效性分析：IC、分层收益、多空组合、换手率。

判断一个因子有没有用，只看「多空收益高不高」是不够的——那可能只是
一个板块押注或一次风格切换。四组指标要一起看：

============================  ==============================================
指标                           回答什么问题
============================  ==============================================
IC / RankIC                   因子值和未来收益有没有单调相关？方向对不对？
ICIR                          这个相关是稳定的，还是几年里只有某几个月有效？
分层单调性                     头尾两组拉得开，还是只有中间某组特别？
换手率                         按它调仓，成本吃得掉多少收益？
============================  ==============================================

经验门槛（A 股月频、全市场）：``|IC| > 0.03``、``ICIR > 0.3``、分层收益
近似单调、年换手 < 1000%，四条同时满足才值得进入组合。单条达标基本是噪声。

关于 t 统计量
-------------
这里用 ``mean/std × sqrt(n)`` 的朴素算法。IC 序列存在自相关（动量因子的
IC 会连着几个月同号），朴素 t 值会偏大。要严谨需要 Newey-West 调整，
当前版本没有做，所以 **t 值只能用来粗筛，不能用来做显著性结论**。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)


@dataclass
class ICResult:
    """单因子的 IC 分析结果。"""

    factor: str
    method: str
    ic: pd.Series
    summary: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"factor": self.factor, "method": self.method, **self.summary}


def ic_series(
    factor: pd.DataFrame,
    forward: pd.DataFrame,
    *,
    method: str = "rank",
    min_obs: int = 20,
) -> pd.Series:
    """逐日计算截面相关系数。

    :param factor: 因子 wide 矩阵（index=日期, columns=标的）
    :param forward: 前瞻收益 wide 矩阵
    :param method: ``rank``（Spearman，默认）或 ``pearson``
    :param min_obs: 当日最少有效标的数，不足则该日不计

    默认用 rank：A 股截面里总有几只极端值（重组、次新），Pearson 会被
    它们主导；Spearman 只看排序，跟实际选股（按排名取前 N）一致。
    """
    common_dates = factor.index.intersection(forward.index)
    common_cols = factor.columns.intersection(forward.columns)
    if len(common_dates) == 0 or len(common_cols) == 0:
        return pd.Series(dtype=float)

    f = factor.loc[common_dates, common_cols]
    r = forward.loc[common_dates, common_cols]

    out: dict[pd.Timestamp, float] = {}
    for dt in common_dates:
        a = f.loc[dt]
        b = r.loc[dt]
        mask = a.notna() & b.notna()
        if int(mask.sum()) < min_obs:
            continue
        aa, bb = a[mask], b[mask]
        if aa.nunique() < 3 or bb.nunique() < 3:
            continue  # 常数截面（全部停牌/全部同一值）没有相关性可言
        # Spearman 等价于「先取秩再算 Pearson」。这里手动做而不是
        # ``corr(method="spearman")``：后者依赖 scipy，而 scipy 不在本项目
        # 的必需依赖里——为一个相关系数拖进一整个科学计算栈不值得。
        corr = aa.rank().corr(bb.rank()) if method == "rank" else aa.corr(bb)
        if corr is not None and np.isfinite(corr):
            out[dt] = float(corr)

    return pd.Series(out, dtype=float).sort_index()


def summarize_ic(ic: pd.Series) -> dict:
    """IC 序列 → 统计量。"""
    clean = ic.dropna()
    n = int(len(clean))
    if n == 0:
        return {"n": 0, "ic_mean": None, "ic_std": None, "icir": None, "t_stat": None, "positive_ratio": None}
    mean = float(clean.mean())
    std = float(clean.std(ddof=1)) if n > 1 else 0.0
    icir = mean / std if std > 0 else None
    return {
        "n": n,
        "ic_mean": round(mean, 5),
        "ic_std": round(std, 5),
        "icir": round(icir, 4) if icir is not None else None,
        "t_stat": round(icir * np.sqrt(n), 3) if icir is not None else None,
        "positive_ratio": round(float((clean > 0).mean()), 4),
    }


def quantile_returns(
    factor: pd.DataFrame,
    forward: pd.DataFrame,
    *,
    n_groups: int = 5,
    min_obs: int = 50,
) -> pd.DataFrame:
    """按因子值分组，返回各组等权前瞻收益。

    ``Q1`` 是因子值最小的一组，``Qn`` 是最大的一组。**不做方向翻转**——
    因子该给正向还是反向收益，看图自己判断。方向写在代码里等于预先宣告
    结论，会让 IC 检验失去意义。

    分组用 ``rank(pct=True)`` 再切，而不是 ``qcut``：后者的分位边界会被
    极端值拉伸，常常出现空组。
    """
    common_dates = factor.index.intersection(forward.index)
    common_cols = factor.columns.intersection(forward.columns)
    rows: dict[pd.Timestamp, dict[str, float]] = {}

    for dt in common_dates:
        a = factor.loc[dt, common_cols]
        b = forward.loc[dt, common_cols]
        mask = a.notna() & b.notna()
        if int(mask.sum()) < min_obs:
            continue
        aa, bb = a[mask], b[mask]
        pct = aa.rank(pct=True)
        # 分位 → 组号 1..n（右闭右开，保证最大的一组包含 1.0）
        groups = np.ceil(pct * n_groups).clip(1, n_groups).astype(int)
        row = {}
        for g in range(1, n_groups + 1):
            sel = bb[groups == g]
            row[f"Q{g}"] = float(sel.mean()) if len(sel) else float("nan")
        row["count"] = float(len(bb))
        rows[dt] = row

    if not rows:
        return pd.DataFrame(columns=[f"Q{i}" for i in range(1, n_groups + 1)])
    out = pd.DataFrame.from_dict(rows, orient="index").sort_index()
    return out.astype(float)


def long_short(
    factor: pd.DataFrame,
    forward: pd.DataFrame,
    *,
    n_groups: int = 5,
    min_obs: int = 50,
) -> pd.Series:
    """多空组合收益：做多因子值最高的一组、做空最低的一组（等权）。"""
    q = quantile_returns(factor, forward, n_groups=n_groups, min_obs=min_obs)
    if len(q) == 0:
        return pd.Series(dtype=float)
    return (q[f"Q{n_groups}"] - q["Q1"]).rename("long_short")


def quantile_turnover(factor: pd.DataFrame, *, n_groups: int = 5) -> dict:
    """各分组的持仓换手率（每次调仓的成员变化比例）。

    换手直接决定成本：年化换手 2000% 的因子，即使多空收益 10%，
    扣掉双边千三也所剩无几。这里返回头尾两组的平均单边换手，
    乘以调仓频率就是年换手。
    """
    common_cols = factor.columns
    prev: dict[int, set] = {}
    changes: dict[int, list[float]] = {g: [] for g in range(1, n_groups + 1)}

    for dt in factor.index:
        a = factor.loc[dt, common_cols].dropna()
        if len(a) < n_groups * 2:
            continue
        pct = a.rank(pct=True)
        groups = np.ceil(pct * n_groups).clip(1, n_groups).astype(int)
        for g in range(1, n_groups + 1):
            members = set(a.index[groups == g])
            if g in prev and prev[g]:
                union = prev[g] | members
                if union:
                    changes[g].append(1.0 - len(prev[g] & members) / len(union))
            prev[g] = members

    out = {}
    for g, series in changes.items():
        out[f"Q{g}"] = round(float(np.mean(series)), 4) if series else None
    return out


def factor_report(
    factor_wide: dict[str, pd.DataFrame],
    forward: pd.DataFrame,
    *,
    n_groups: int = 5,
    method: str = "rank",
) -> dict:
    """批量评估多个因子，返回可直接序列化为 JSON 的结构。

    :param factor_wide: ``{因子名: wide 矩阵}``，来自
        :func:`quant.factors.engine.prepare_panel`
    """
    items = []
    for name, wide in factor_wide.items():
        ic = ic_series(wide, forward, method=method)
        stats = summarize_ic(ic)
        q = quantile_returns(wide, forward, n_groups=n_groups)
        ls = long_short(wide, forward, n_groups=n_groups)
        turnover = quantile_turnover(wide, n_groups=n_groups)

        spread = None
        monotonic = None
        annual = None
        sharpe = None
        if len(q):
            top, bottom = q[f"Q{n_groups}"].mean(), q["Q1"].mean()
            spread = round(float(top - bottom), 6)
            means = pd.Series([q[f"Q{i}"].mean() for i in range(1, n_groups + 1)], dtype=float).dropna()
            # 分层单调性：组号与组均值的秩相关。用 rank+pearson 避免 scipy 依赖
            monotonic = (
                round(float(means.index.to_series().rank().corr(means.rank())), 3) if len(means) > 2 else None
            )

        if len(ls.dropna()) >= 2:
            # 年化必须按**日历跨度**折算，不能按"期数"。
            # 每个 ls 值是 horizon 日（默认 5 日）的收益，198 期覆盖约 4 年；
            # 若按 ``252/198`` 折算，等于把 5 日收益当成日收益，年化会被放大
            # 约 5 倍（"多空年化 200%"这种数字基本都是这么来的）。
            series = ls.fillna(0.0)
            span_days = (series.index[-1] - series.index[0]).days
            years = max(span_days / 365.25, 1e-6)
            total = float((1.0 + series).prod())
            annual = round(total ** (1.0 / years) - 1.0, 4) if total > 0 else -1.0
            periods_per_year = len(series) / years
            std = float(series.std())
            sharpe = round(float(series.mean()) / std * np.sqrt(periods_per_year), 3) if std > 0 else None

        items.append(
            {
                "factor": name,
                **stats,
                "quantile_spread": spread,
                "quantile_monotonicity": monotonic,
                "long_short_annual": annual,
                "long_short_sharpe": sharpe,
                "turnover_top": turnover.get(f"Q{n_groups}"),
                "turnover_bottom": turnover.get("Q1"),
                "quantiles": {k: round(float(v), 6) for k, v in q.mean().items()} if len(q) else {},
            }
        )

    items.sort(key=lambda x: abs(x.get("ic_mean") or 0), reverse=True)
    return {"method": method, "n_groups": n_groups, "factors": items}


__all__ = [
    "ICResult",
    "factor_report",
    "ic_series",
    "long_short",
    "quantile_returns",
    "quantile_turnover",
    "summarize_ic",
]
