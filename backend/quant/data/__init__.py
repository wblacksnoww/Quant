"""数据层：Provider 抽象、缓存、交易日历、PIT 基本面、股票池。

导入本包会触发内置 Provider 的注册。

三条数据线各有各的存储形态，别混用：

* 行情（:class:`DataStore`）——按标的落盘，单标的时序查询；
* 基本面（:class:`FundamentalStore`）——单表全市场，横截面查询，带 PIT 口径；
* 股票池（:mod:`quant.data.universe`）——批量同步行情、并发读缓存。
"""

from .base import (
    ALL_COLUMNS,
    DataProvider,
    SymbolInfo,
    available_providers,
    bars_to_frame,
    create_provider,
    frame_to_bars,
    normalize_frame,
    register_provider,
    to_date,
)
from .calendar import (
    is_market_open,
    is_trading_day,
    next_trading_day,
    prev_trading_day,
    trading_days,
)
from .fundamental import (
    FUNDAMENTAL_COLUMNS,
    PITError,
    as_of_frame,
    available_at,
    board_of,
    period_label,
    statutory_deadline,
)
from .fundamental_store import FundamentalStore

# 触发内置数据源注册（副作用导入）
from .providers import (  # noqa: F401,E402
    AkShareProvider,
    CryptoProvider,
    CsvProvider,
    FundamentalProvider,
    FundProvider,
    SyntheticProvider,
)
from .store import DataStore, MarketDataService

__all__ = [
    "ALL_COLUMNS",
    "AkShareProvider",
    "CryptoProvider",
    "CsvProvider",
    "DataProvider",
    "DataStore",
    "FUNDAMENTAL_COLUMNS",
    "FundProvider",
    "FundamentalProvider",
    "FundamentalStore",
    "MarketDataService",
    "PITError",
    "SymbolInfo",
    "SyntheticProvider",
    "as_of_frame",
    "available_at",
    "available_providers",
    "bars_to_frame",
    "board_of",
    "create_provider",
    "frame_to_bars",
    "is_market_open",
    "is_trading_day",
    "next_trading_day",
    "normalize_frame",
    "period_label",
    "prev_trading_day",
    "register_provider",
    "statutory_deadline",
    "to_date",
    "trading_days",
]
