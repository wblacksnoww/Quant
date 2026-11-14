"""深度财务指标：把三张报表的口径换成因子能用的比率。

口径约定（决定了所有因子的可比性）
----------------------------------
1. **累计值，不年化**。东财给的是「年初至报告期末」累计数：一季报是 1~3 月、
   年报是全年。比率类指标（ROA、净利率、负债率）用累计值算**没有量纲问题**，
   因为分子分母同一口径；只有需要跨期比较的"增速"要做同比，见下。
2. **同比用「本期累计 / 去年同期累计 - 1」**，不是环比。A 股有强季节性
   （一季度普遍低、四季度冲量），环比增速会把季节性当成信号。
3. **分母为 0 或负值时置空**，不做"美化"。亏损公司的 PE 无意义、资不抵债的
   公司 ROE 无意义，这类值留在截面里会污染排序（负 PE 的公司排序会跑到
   "最便宜"那一端）。
4. **金融股单独一套**。银行没有存货和营业成本，``inventory``/``operate_cost``
   全空，毛利率、存货周转天然为空——这不是缺失，是口径不适用。

因子层只消费这里算好的列，不重复推导，避免两处口径不一致。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

#: 由三表原始科目推导出的比率（列名即因子可直接用的字段）
DERIVED_COLUMNS = [
    "roa",
    "roe_deep",
    "gross_margin",
    "net_margin",
    "debt_ratio",
    "current_ratio_d",
    "asset_turnover",
    "rece_turnover",
    "inv_turnover",
    "ocf_to_profit",
    "accrual_deep",
    "cash_ratio",
    "rev_yoy",
    "profit_yoy",
    "equity_growth",
]

#: 落盘时的完整列顺序（身份列 + 原始科目 + 推导比率）
FINANCIAL_COLUMNS = [
    "symbol",
    "code",
    "name",
    "board",
    "report_date",
    "notice_date",
    "announce_date",
    "available_at",
    "pit_source",
    "total_assets",
    "total_liab",
    "total_equity",
    "revenue",
    "operate_cost",
    "net_profit",
    "deduct_net_profit",
    "operate_profit",
    "ocf",
    "icf",
    "fcf",
    "cash",
    "accounts_rece",
    "inventory",
    "fixed_asset",
    *DERIVED_COLUMNS,
]


def _safe_div(num: pd.Series, den: pd.Series, *, positive_den: bool = True) -> pd.Series:
    """``num / den``，分母为 0/空时给 NaN。

    :param positive_den: 只在分母 > 0 时计算。ROE 用 ``total_equity``、
        PE 类用净利润，负分母算出来的比率符号是反的，必须置空。
    """
    den = pd.to_numeric(den, errors="coerce")
    num = pd.to_numeric(num, errors="coerce")
    ok = den.notna() & (den > 0) if positive_den else den.notna() & (den != 0)
    return (num / den.where(ok)).replace([np.inf, -np.inf], np.nan)


def compute_derived(frame: pd.DataFrame) -> pd.DataFrame:
    """在已按 ``(symbol, report_date)`` 排好的长表上计算比率与同比。

    同比用 ``groupby(symbol).shift(4)``：报告期是按季度排的，往前 4 期正好是
    去年同期。**必须先排序再 shift**，否则拿到的是上一只股票的期次。
    """
    if frame is None or len(frame) == 0:
        return frame

    out = frame.copy()
    out = out.sort_values(["symbol", "report_date"]).reset_index(drop=True)

    out["roa"] = _safe_div(out["net_profit"], out["total_assets"])
    out["roe_deep"] = _safe_div(out["net_profit"], out["total_equity"])
    out["gross_margin"] = _safe_div(out["revenue"] - out["operate_cost"], out["revenue"])
    out["net_margin"] = _safe_div(out["net_profit"], out["revenue"])
    out["debt_ratio"] = _safe_div(out["total_liab"], out["total_assets"])
    out["current_ratio_d"] = out.get("current_ratio", np.nan)
    out["asset_turnover"] = _safe_div(out["revenue"], out["total_assets"])
    out["rece_turnover"] = _safe_div(out["revenue"], out["accounts_rece"])
    out["inv_turnover"] = _safe_div(out["operate_cost"], out["inventory"])

    # 现金流质量：亏损公司的 ocf/net_profit 符号会乱（双负得正），置空更诚实
    out["ocf_to_profit"] = _safe_div(out["ocf"], out["net_profit"])
    out["accrual_deep"] = _safe_div(out["net_profit"] - out["ocf"], out["total_assets"])
    out["cash_ratio"] = _safe_div(out["cash"], out["total_assets"])

    grouped = out.groupby("symbol", sort=False)
    rev_prev = grouped["revenue"].shift(4)
    profit_prev = grouped["net_profit"].shift(4)
    equity_prev = grouped["total_equity"].shift(4)
    out["rev_yoy"] = _safe_div(out["revenue"] - rev_prev, rev_prev)
    out["profit_yoy"] = _safe_div(out["net_profit"] - profit_prev, profit_prev)
    out["equity_growth"] = _safe_div(out["total_equity"] - equity_prev, equity_prev)

    for col in DERIVED_COLUMNS:
        if col not in out.columns:
            out[col] = np.nan
        out[col] = pd.to_numeric(out[col], errors="coerce").astype("float64")

    return out


def annualize(column: pd.Series, report_date: pd.Series) -> pd.Series:
    """累计值 → 年化值（与因子引擎里 ``eps_ann`` 同一套系数）。

    ROA/净利率这类"同一期间内取比值"的指标不需要年化；需要年化的是
    **本身是金额或含金额量纲**的指标（如 ROE 的分子、经营现金流），
    否则一季度和年报的数值天然差 4 倍。
    """
    month = pd.to_datetime(report_date).dt.month
    factor = month.map({3: 4.0, 6: 2.0, 9: 4.0 / 3.0, 12: 1.0}).astype("float64")
    return column * factor


__all__ = ["DERIVED_COLUMNS", "FINANCIAL_COLUMNS", "annualize", "compute_derived"]
