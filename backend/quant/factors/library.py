"""因子定义表。

设计约束（决定了这里的因子数量而不是"能算的都算"）
--------------------------------------------------
每个因子都必须能用**已入库且有明确口径**的数据精确算出来，不允许"近似凑数"：

* 价格类只用 ``close`` / ``amount`` / ``volume``——复权后的日线，可靠；
* 估值类优先用估值快照里交易所口径的 ``PE/PB/PS/PCF``（``RPT_VALUEANALYSIS_DET``），
  次选业绩报表的每股口径（``eps`` / ``bps``）除以收盘价；
* 规模类必须用**真实总股本**。曾经因为拿不到股本而不做市值因子——用
  ``net_profit / eps`` 反推股本在 EPS 趋零或为负时会给出天文数字，一个错误的
  规模因子比没有更糟。现在估值快照直接给 ``TOTAL_SHARES`` / ``FREE_SHARES_A``，
  这条限制解除了；
* 同一个概念有两条口径时（如 EP 的业绩报表法与 PE 倒数法），**两个都保留**，
  让 IC 检验去回答哪个更有效，而不是先验地删掉一个。

方向 ``direction``：``1`` 表示因子值越大预期收益越高，``-1`` 反之。
它是回测展示用的先验（比如「低估值好」→ EP 的 direction=1、BP 的 direction=1），
**不参与** IC 计算——IC 的符号本身就是要检验的东西，先验写在配置文件里
等于自己骗自己。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    import pandas as pd


@dataclass(frozen=True, slots=True)
class FactorSpec:
    """一个因子的元信息与计算入口。

    :param name: 唯一标识（小写下划线）
    :param category: 类别，用于分组展示与中性化策略
    :param description: 一句话说明（会出现在 CLI 输出与报告里）
    :param direction: 先验方向，见模块 docstring
    :param lookback: 需要的行情窗口（交易日）。0 表示纯基本面因子
    :param needs_fundamental: 是否依赖基本面/深度财务面板
    :param needs_valuation: 是否依赖估值快照（股本、市值、估值倍数）
    :param func: ``ctx -> pd.Series``，索引为 ``(date, symbol)``
    """

    name: str
    category: str
    description: str
    direction: int
    lookback: int = 0
    needs_fundamental: bool = False
    needs_valuation: bool = False
    func: Callable[[object], pd.Series] | None = field(default=None, repr=False)


_REGISTRY: dict[str, FactorSpec] = {}


def register(
    name: str,
    category: str,
    description: str,
    *,
    direction: int = 1,
    lookback: int = 0,
    needs_fundamental: bool = False,
    needs_valuation: bool = False,
) -> Callable[[Callable], Callable]:
    """把计算函数注册成因子。"""

    def deco(fn: Callable) -> Callable:
        if name in _REGISTRY:
            raise ValueError(f"因子 {name!r} 重复注册")
        _REGISTRY[name] = FactorSpec(
            name=name,
            category=category,
            description=description,
            direction=direction,
            lookback=lookback,
            needs_fundamental=needs_fundamental,
            needs_valuation=needs_valuation,
            func=fn,
        )
        return fn

    return deco


def get(name: str) -> FactorSpec:
    if name not in _REGISTRY:
        raise KeyError(f"未知因子 {name!r}，可用：{sorted(_REGISTRY)}")
    return _REGISTRY[name]


def all_factors() -> list[FactorSpec]:
    return [_REGISTRY[k] for k in sorted(_REGISTRY)]


def by_category(category: str | None = None) -> list[FactorSpec]:
    items = all_factors()
    return [f for f in items if f.category == category] if category else items


# --------------------------------------------------------------------------- #
# 价格类因子
# --------------------------------------------------------------------------- #
# ctx.close / ctx.amount / ctx.ret 都是 wide 矩阵（index=日期, columns=标的），
# 计算完由引擎统一 stack 成长表。因子函数只管"矩阵进、矩阵出"，不碰索引细节。


@register("mom_20", "动量", "20 日收益率（约一个月）", lookback=21)
def _mom_20(ctx):
    return ctx.close.pct_change(20)


@register("mom_60", "动量", "60 日收益率（约一个季度）", lookback=61)
def _mom_60(ctx):
    return ctx.close.pct_change(60)


@register("mom_120", "动量", "120 日收益率（约半年）", lookback=121)
def _mom_120(ctx):
    return ctx.close.pct_change(120)


@register("mom_12_1", "动量", "12 个月动量，跳过最近 1 个月（避开短期反转）", lookback=252)
def _mom_12_1(ctx):
    return ctx.close.shift(21) / ctx.close.shift(252) - 1.0


@register("rev_5", "反转", "5 日收益率取负（短期反转）", lookback=6)
def _rev_5(ctx):
    return -ctx.close.pct_change(5)


@register("vol_20", "波动", "20 日年化波动率", direction=-1, lookback=21)
def _vol_20(ctx):
    return ctx.ret.rolling(20, min_periods=15).std() * (252**0.5)


@register("vol_60", "波动", "60 日年化波动率", direction=-1, lookback=61)
def _vol_60(ctx):
    return ctx.ret.rolling(60, min_periods=40).std() * (252**0.5)


@register("max_ret_20", "波动", "20 日最大单日涨幅（彩票偏好代理）", direction=-1, lookback=21)
def _max_ret_20(ctx):
    return ctx.ret.rolling(20, min_periods=15).max()


@register("skew_60", "波动", "60 日收益偏度", direction=-1, lookback=61)
def _skew_60(ctx):
    return ctx.ret.rolling(60, min_periods=40).skew()


@register(
    "amihud_20", "流动性", "20 日 Amihud 非流动性（|收益|/成交额，越大越不流动）", direction=-1, lookback=21
)
def _amihud_20(ctx):
    # 成交额单位是元，直接除会得到 1e-10 量级；乘 1e8 只是让数值可读，不影响排序
    illiq = (ctx.ret.abs() / ctx.amount.replace(0, float("nan"))) * 1e8
    return illiq.rolling(20, min_periods=15).mean()


@register("amount_20", "流动性", "20 日平均成交额（对数，流动性/关注度代理）", lookback=21)
def _amount_20(ctx):
    import numpy as np  # noqa: PLC0415

    return np.log1p(ctx.amount.rolling(20, min_periods=15).mean())


# --------------------------------------------------------------------------- #
# 基本面类因子
# --------------------------------------------------------------------------- #
# 这些因子从 ctx.fund（long 表，含 date/symbol + 指标列）出发，
# 引擎已按 PIT 对齐到每个调仓日，所以这里直接算比值即可。


@register("ep", "估值", "盈利收益率 EP = 年化 EPS / 收盘价", direction=1, needs_fundamental=True)
def _ep(ctx):
    return ctx.fund_wide("eps_ann") / ctx.close


@register("bp", "估值", "账面市值比 BP = 每股净资产 / 收盘价", direction=1, needs_fundamental=True)
def _bp(ctx):
    return ctx.fund_wide("bps") / ctx.close


@register("roe", "质量", "净资产收益率（累计值，未年化）", direction=1, needs_fundamental=True)
def _roe(ctx):
    return ctx.fund_wide("roe")


@register("gross_margin", "质量", "销售毛利率", direction=1, needs_fundamental=True)
def _gross_margin(ctx):
    return ctx.fund_wide("gross_margin")


@register(
    "ocf_ratio",
    "质量",
    "经营现金流 / EPS（利润含金量，>1 说明利润有现金支撑）",
    direction=1,
    needs_fundamental=True,
)
def _ocf_ratio(ctx):
    eps = ctx.fund_wide("eps_ann")
    ocf = ctx.fund_wide("ocfps_ann")
    # EPS 为负时比值没有经济含义（亏损公司现金流为负反而是好事），置空
    return (ocf / eps).where(eps > 0)


@register(
    "accrual",
    "质量",
    "应计利润 (EPS - 每股经营现金流) / |EPS|，越低越好",
    direction=-1,
    needs_fundamental=True,
)
def _accrual(ctx):
    eps = ctx.fund_wide("eps_ann")
    ocf = ctx.fund_wide("ocfps_ann")
    return ((eps - ocf) / eps.abs()).where(eps.abs() > 0.01)


@register("revenue_yoy", "成长", "营业收入同比增速", direction=1, needs_fundamental=True)
def _revenue_yoy(ctx):
    return ctx.fund_wide("revenue_yoy")


@register("profit_yoy", "成长", "净利润同比增速", direction=1, needs_fundamental=True)
def _profit_yoy(ctx):
    return ctx.fund_wide("net_profit_yoy")


# --------------------------------------------------------------------------- #
# 规模 / 估值倍数（依赖估值快照：总股本、流通股本、PE/PB/PS/PCF）
# --------------------------------------------------------------------------- #
# 这一组以前做不了：业绩报表只给每股口径，没有总股本。用 ``net_profit / eps``
# 反推股本，在 EPS 趋零或为负时会给出天文数字。现在估值表直接给 ``TOTAL_SHARES``，
# 市值/规模类因子才有精确口径。


@register(
    "ln_mcap", "规模", "对数总市值（小市值效应，A 股历史上显著为负）", direction=-1, needs_valuation=True
)
def _ln_mcap(ctx):
    import numpy as np  # noqa: PLC0415

    # 市值 = 当日收盘 × 最近一期总股本。股本按 as-of 前向填充，价格用当日，
    # 所以这个市值是"日频"的，而不是快照日的。
    mcap = ctx.close * ctx.val_wide("total_shares")
    return np.log(mcap.where(mcap > 0))


@register(
    "ln_float_mcap",
    "规模",
    "对数流通市值（剔除限售股，更能代表可交易规模）",
    direction=-1,
    needs_valuation=True,
)
def _ln_float_mcap(ctx):
    import numpy as np  # noqa: PLC0415

    mcap = ctx.close * ctx.val_wide("free_shares")
    return np.log(mcap.where(mcap > 0))


@register("ep_ttm", "估值", "盈利收益率 EP = 1 / PE(TTM)，只用正 PE", direction=1, needs_valuation=True)
def _ep_ttm(ctx):
    pe = ctx.val_wide("pe_ttm")
    return (1.0 / pe).where(pe > 0)


@register("bp_pb", "估值", "账面市值比 BP = 1 / PB(MRQ)", direction=1, needs_valuation=True)
def _bp_pb(ctx):
    pb = ctx.val_wide("pb")
    return (1.0 / pb).where(pb > 0)


@register("sp_ttm", "估值", "市销率倒数 SP = 1 / PS(TTM)", direction=1, needs_valuation=True)
def _sp_ttm(ctx):
    ps = ctx.val_wide("ps_ttm")
    return (1.0 / ps).where(ps > 0)


@register("cfp", "估值", "现金流收益率 CFP = 1 / PCF(经营现金流, TTM)", direction=1, needs_valuation=True)
def _cfp(ctx):
    pcf = ctx.val_wide("pcf_ttm")
    # PCF 为负说明经营现金流为负，倒数没有经济含义
    return (1.0 / pcf).where(pcf > 0)


@register(
    "turnover_real_20",
    "流动性",
    "20 日平均真实换手率 = 成交量(股) / 流通股本（不是估算值）",
    direction=-1,
    lookback=21,
    needs_valuation=True,
)
def _turnover_real_20(ctx):
    shares = ctx.val_wide("free_shares")
    # 行情缓存里 A 股成交量是"手"，换手率要用股数
    lots = 100.0
    turn = ctx.volume * lots / shares.where(shares > 0)
    return turn.rolling(20, min_periods=15).mean()


# --------------------------------------------------------------------------- #
# 深度财务（依赖三张报表算出的比率，见 quant.data.financial_deep）
# --------------------------------------------------------------------------- #
# 与上面基于业绩报表的质量因子互补：那边只有 ROE 和毛利率两个粗指标，
# 这里有资产端的 ROA、杠杆、周转、现金流质量，信息维度不同。


@register("roa_deep", "质量", "总资产收益率 ROA（年化）", direction=1, needs_fundamental=True)
def _roa_deep(ctx):
    return ctx.fund_wide("roa_ann")


@register(
    "roe_deep", "质量", "净资产收益率 ROE（净利/所有者权益，年化）", direction=1, needs_fundamental=True
)
def _roe_deep(ctx):
    return ctx.fund_wide("roe_deep_ann")


@register("net_margin_deep", "质量", "销售净利率（净利/营业总收入）", direction=1, needs_fundamental=True)
def _net_margin_deep(ctx):
    return ctx.fund_wide("net_margin")


@register(
    "debt_ratio", "质量", "资产负债率（越低越稳，高杠杆在收缩期是风险）", direction=-1, needs_fundamental=True
)
def _debt_ratio(ctx):
    return ctx.fund_wide("debt_ratio")


@register("asset_turnover", "质量", "总资产周转率（营收/总资产）", direction=1, needs_fundamental=True)
def _asset_turnover(ctx):
    return ctx.fund_wide("asset_turnover")


@register(
    "ocf_to_profit",
    "质量",
    "经营现金流 / 净利润（利润含金量，>1 说明利润有现金支撑）",
    direction=1,
    needs_fundamental=True,
)
def _ocf_to_profit(ctx):
    return ctx.fund_wide("ocf_to_profit")


@register(
    "accrual_deep",
    "质量",
    "应计利润 (净利-经营现金流)/总资产，越低越好",
    direction=-1,
    needs_fundamental=True,
)
def _accrual_deep(ctx):
    return ctx.fund_wide("accrual_deep")


@register(
    "rev_yoy_deep", "成长", "营业总收入同比（累计口径，同比去年同期）", direction=1, needs_fundamental=True
)
def _rev_yoy_deep(ctx):
    return ctx.fund_wide("rev_yoy")


@register("profit_yoy_deep", "成长", "归母净利润同比（累计口径）", direction=1, needs_fundamental=True)
def _profit_yoy_deep(ctx):
    return ctx.fund_wide("profit_yoy")


@register(
    "equity_growth", "成长", "净资产同比增速（留存收益驱动的内生增长）", direction=1, needs_fundamental=True
)
def _equity_growth(ctx):
    return ctx.fund_wide("equity_growth")


__all__ = [
    "FactorSpec",
    "all_factors",
    "by_category",
    "get",
    "register",
]
