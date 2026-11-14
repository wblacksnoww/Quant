"""搜狐历史行情：A 股成交额真值的主源。

为什么是搜狐
------------
腾讯/新浪日线都只给成交量，东财的 ``push2his`` 在本机被代理挡掉，
雪球虽然有成交额但限流极狠（连打几十次就整段 400「请刷新页面」）。
搜狐 ``q.stock.sohu.com/hisHq`` 一次请求返回**全部历史**，字段里直接带
成交额（万元）和换手率，5000 只跑完约 5 分钟，实测没有触发限流。

返回的 ``hq`` 是数组的数组，列位置固定但长度有变化（停牌少的标的 10 列，
个别 11 列），按位置取：

===  ==============  ==========================================
下标  含义            单位
===  ==============  ==========================================
0     日期            YYYY-MM-DD
1     收盘价          元（**不复权**）
2     开盘价          元
3     涨跌额          元
4     涨跌幅          "1.23%"
5     最低价          元
6     最高价          元
7     成交量          手
8     成交额          万元
9     换手率          "0.14%"
===  ==============  ==========================================

我们只用 0 / 7 / 8 / 9——价格一律以本地行情缓存（前复权）为准，混用不复权
价格会让复权基准不同的两段序列接不起来。
"""

from __future__ import annotations

import logging
import time
from datetime import date

import pandas as pd
import requests

from ...core.errors import DataNotFound, DataProviderUnavailable
from ...core.markets import Market, parse_instrument

log = logging.getLogger(__name__)

SOHU_URL = "https://q.stock.sohu.com/hisHq"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_COLUMNS = ["date", "close", "volume", "amount", "turnover"]


def sohu_code(symbol: str) -> str:
    """``CN:600519`` → ``cn_600519``（搜狐代码）。"""
    inst = parse_instrument(symbol)
    if inst.market is not Market.CN:
        raise DataNotFound(f"搜狐日线只实现了 A 股: {symbol}")
    return f"cn_{inst.code}"


def _pct(value: object) -> float:
    """``"0.14%"`` → ``0.14``（保留百分数口径，与雪球 turnover 一致）。"""
    text = str(value).strip().replace("%", "")
    try:
        return float(text)
    except (TypeError, ValueError):
        return float("nan")


class SohuProvider:
    """搜狐历史行情（成交额 / 换手率）。

    :param pause: 请求间隔。实测 0.15s 无副作用；调大只会更慢，不会更稳。
    """

    name = "sohu"
    market = "CN"

    def __init__(self, *, pause: float = 0.12, retries: int = 3, timeout: float = 15.0) -> None:
        self.pause = pause
        self.retries = retries
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": _UA})

    # ------------------------------------------------------------------ #
    def kline(self, symbol: str, start: date | str, end: date | str | None = None) -> pd.DataFrame:
        """``[start, end]`` 的日线，列 ``date/close/volume/amount/turnover``。

        ``amount`` 已从万元换算成元；``volume`` 保持「手」；``turnover`` 是百分数。
        """
        code = sohu_code(symbol)
        start_ts = pd.Timestamp(start).normalize()
        end_ts = pd.Timestamp(end).normalize() if end is not None else pd.Timestamp.today().normalize()
        params = {
            "code": code,
            "start": start_ts.strftime("%Y%m%d"),
            "end": end_ts.strftime("%Y%m%d"),
            "stat": "1",
            "order": "D",
            "period": "d",
            "rt": "json",
        }

        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                resp = self._session.get(SOHU_URL, params=params, timeout=self.timeout)
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, list) or not payload:
                    raise DataNotFound(f"搜狐 {symbol} 返回格式异常")
                block = payload[0] or {}
                rows = block.get("hq") or []
                if not rows:
                    raise DataNotFound(f"搜狐 {symbol} 区间 {start_ts.date()}~{end_ts.date()} 无数据")
                frame = pd.DataFrame(
                    [
                        {
                            "date": pd.Timestamp(row[0]),
                            "close": float(row[1])
                            if len(row) > 1 and row[1] not in ("", None)
                            else float("nan"),
                            "volume": float(row[7])
                            if len(row) > 7 and row[7] not in ("", None)
                            else float("nan"),
                            "amount": float(row[8]) * 1e4
                            if len(row) > 8 and row[8] not in ("", None)
                            else float("nan"),
                            "turnover": _pct(row[9]) if len(row) > 9 else float("nan"),
                        }
                        for row in rows
                        if isinstance(row, (list, tuple)) and row
                    ]
                )
                frame = frame[(frame["date"] >= start_ts) & (frame["date"] <= end_ts)]
                if len(frame) == 0:
                    raise DataNotFound(f"搜狐 {symbol} 区间内无数据")
                if self.pause:
                    time.sleep(self.pause)
                return frame.sort_values("date").reset_index(drop=True)[_COLUMNS]
            except DataNotFound:
                raise
            except Exception as exc:  # noqa: BLE001 - 网络/解析失败统一重试
                last = exc
                if attempt < self.retries - 1:
                    time.sleep(0.5 * (attempt + 1))
        raise DataProviderUnavailable(f"搜狐 {symbol} 请求失败（重试 {self.retries} 次）: {last}") from last

    # ------------------------------------------------------------------ #
    def daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        return self.kline(symbol, start, end)


__all__ = ["SOHU_URL", "SohuProvider", "sohu_code"]
