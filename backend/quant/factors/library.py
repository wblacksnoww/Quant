"""因子定义表。

设计约束（决定了这里只有 16 个因子而不是 100 个）
------------------------------------------------
每个因子都必须能用**当前已入库的数据**精确算出来，不允许"近似凑数"：

* 价格类只用 ``close`` / ``amount`` / ``volume``——这些是复权后的日线，可靠；
* 估值类只用 ``eps`` / ``bps``——业绩报表直接给每股口径，除以收盘价即得
  EP、BP，不需要总股本；
* 反例：市销率（SP）和市值因子需要**总股本**，业绩报表没有。用
  ``net_profit / eps`` 反推股本在 EPS 接近 0 或为负时会给出天文数字，
  污染整个截面。所以这两个因子宁可不做——一个错误的规模因子比没有更糟。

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
    :param needs_fundamental: 是否依赖基本面面板
    :param func: ``ctx -> pd.Series``，索引为 ``(date, symbol)``
    """

    name: str
    category: str
    description: str
    direction: int
    lookback: int = 0
    needs_fundamental: bool = False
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


@register("amihud_20", "流动性", "20 日 Amihud 非流动性（|收益|/成交额，越大越不流动）", direction=-1, lookback=21)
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


@register("ocf_ratio", "质量", "经营现金流 / EPS（利润含金量，>1 说明利润有现金支撑）", direction=1, needs_fundamental=True)
def _ocf_ratio(ctx):
    eps = ctx.fund_wide("eps_ann")
    ocf = ctx.fund_wide("ocfps_ann")
    # EPS 为负时比值没有经济含义（亏损公司现金流为负反而是好事），置空
    return (ocf / eps).where(eps > 0)


@register("accrual", "质量", "应计利润 (EPS - 每股经营现金流) / |EPS|，越低越好", direction=-1, needs_fundamental=True)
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


__all__ = [
    "FactorSpec",
    "all_factors",
    "by_category",
    "get",
    "register",
]
