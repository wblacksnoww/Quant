"""内置数据源。导入本包即完成注册（``@register_provider`` 的副作用）。

``FundamentalProvider`` 是唯一的例外：它不返回 OHLCV，不实现
:class:`quant.data.base.DataProvider`，也**不注册**进 Provider 表——
否则 ``create_provider("akshare_fundamental")`` 会把它当成行情源混进
降级链，让 ``daily()`` 抛 ``AttributeError``。
"""

from .akshare_provider import AkShareProvider
from .crypto_provider import CryptoProvider
from .csv_provider import CsvProvider
from .fund_provider import FundProvider
from .fundamental_provider import FundamentalProvider
from .synthetic import SyntheticProvider, VolatileSyntheticProvider

__all__ = [
    "AkShareProvider",
    "CryptoProvider",
    "CsvProvider",
    "FundProvider",
    "FundamentalProvider",
    "SyntheticProvider",
    "VolatileSyntheticProvider",
]
