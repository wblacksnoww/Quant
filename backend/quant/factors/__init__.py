"""截面因子库：定义、计算、有效性分析。

三层职责分离：

* :mod:`quant.factors.library`——因子定义（算什么、方向、依赖什么数据）；
* :mod:`quant.factors.engine`——把长表数据变成截面矩阵，做去极值与标准化；
* :mod:`quant.factors.analysis`——IC、分层、多空、换手，回答"这个因子有没有用"。

数据侧的 PIT 保证在 :mod:`quant.data.fundamental`，因子层不再重复处理
公告日——它拿到的 ``fund`` 面板已经是「当天可知」的口径。
"""

from .analysis import (
    ICResult,
    factor_report,
    ic_series,
    long_short,
    quantile_returns,
    quantile_turnover,
    summarize_ic,
)
from .engine import (
    FactorContext,
    annualize_factor,
    build_context,
    compute,
    forward_returns,
    prepare_panel,
    rank_normal,
    winsorize,
    zscore,
)
from .library import FactorSpec, all_factors, by_category, get, register

__all__ = [
    "FactorContext",
    "FactorSpec",
    "ICResult",
    "all_factors",
    "annualize_factor",
    "build_context",
    "by_category",
    "compute",
    "factor_report",
    "forward_returns",
    "get",
    "ic_series",
    "long_short",
    "prepare_panel",
    "quantile_returns",
    "quantile_turnover",
    "rank_normal",
    "register",
    "summarize_ic",
    "winsorize",
    "zscore",
]
