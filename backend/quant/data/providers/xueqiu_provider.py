"""雪球 K 线：A 股**成交额真值**的唯一可得来源。

为什么需要它
------------
腾讯 K 线只有成交量、没有成交额（代码里一直是 ``amount = 0``），新浪的
``scale=240`` 日线同样只有 ``volume``。没有成交额，流动性因子只能拿
``成交量 × 收盘价 × 100`` 估算——量级对，但日内价格波动会让单日误差有
5~15%，Amihud 非流动性的绝对值就没法用。

雪球 ``/v5/stock/chart/kline.json`` 返回的列里有 ``amount``（元，未复权，
即真实成交金额）、``turnoverrate``（换手率，%）和 ``market_capital``（总市值），
一个接口同时补齐三样。

实现要点
--------
* **分页**：``count`` 上限 1000。用 ``begin=<最早一根的毫秒时间戳>`` 往回翻，
  直到覆盖 ``start``。5 年日线 = 2 页。
* **先种 cookie**：直接打 API 会 400/401，必须先 ``GET https://xueqiu.com/``
  拿 ``xq_a_token``。
* **只取 amount / turnover / mcap**：雪球的 ``close`` 是前复权，基准日和本地
  缓存未必一致（本地是腾讯/新浪的 qfq），混用会让价格跳变，所以价格一律不覆盖。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date

import numpy as np
import pandas as pd
import requests

from ...core.errors import DataNotFound, DataProviderUnavailable
from ...core.markets import Market, parse_instrument

log = logging.getLogger(__name__)

XQ_URL = "https://stock.xueqiu.com/v5/stock/chart/kline.json"
XQ_HOME = "https://xueqiu.com/"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

#: 单次请求上限（接口硬限制）
MAX_BARS = 1000

#: 关心的列。``indicator`` 只声明需要的指标，返回的 ``column`` 里据此排布，
#: 所以下面按名字取，不按位置。
_INDICATOR = "kline,pe,pb,ps,pcf,market_capital"

_OUT_COLUMNS = ["date", "amount", "turnover", "mcap", "volume", "close", "open", "high", "low", "chg"]


def _f(item: list, idx: dict, name: str) -> float:
    """按列名取值，缺列/空值给 NaN。"""
    pos = idx.get(name)
    if pos is None or pos >= len(item) or item[pos] is None:
        return float("nan")
    return float(item[pos])


def _bar_date(ms: int) -> pd.Timestamp:
    """毫秒时间戳 → 交易日（naive datetime）。

    **不能**直接 ``pd.Timestamp(ms, unit='ms').normalize()``：雪球的时间戳在
    不同区间上的时区基准并不一致（近期是 UTC 零点、早期是北京时间零点）。
    直接取 UTC 日期会让 2022 年以前的 K 线整体前移一天，回填成交额时按日期
    对齐就只对得上 79% 的行——这种错是静默的，只有做覆盖率校验才发现。
    统一按 UTC 解析再折算到东八区取日期，两种基准都能落到正确的交易日。
    """
    return pd.Timestamp(ms, unit="ms", tz="UTC").tz_convert("Asia/Shanghai").normalize().tz_localize(None)


def xq_symbol(symbol: str) -> str:
    """``CN:600519`` → ``SH600519``（雪球代码）。"""
    inst = parse_instrument(symbol)
    if inst.market is not Market.CN:
        raise DataNotFound(f"雪球 K 线只实现了 A 股: {symbol}")
    prefix = (
        "SH" if inst.code.startswith(("6", "9")) else ("BJ" if inst.code.startswith(("4", "8")) else "SZ")
    )
    return f"{prefix}{inst.code}"


class XueqiuProvider:
    """雪球日线（成交额/换手/市值）。

    :param pause: 请求间隔。雪球对高频访问会返回 429，实测 0.15s 稳定。
    :param shared_session: 复用一个 :class:`requests.Session`；多线程时每个线程
        各自建 session（``requests.Session`` 的连接池不是线程安全的）。
    """

    name = "xueqiu"
    market = "CN"

    def __init__(self, *, pause: float = 0.25, retries: int = 3, timeout: float = 15.0) -> None:
        self.pause = pause
        self.retries = retries
        self.timeout = timeout
        self._local = threading.local()
        # 全局节流：雪球按 IP 限流，多线程各自 pause 是没用的——三个线程同时
        # 打 0.15s 间隔，对端看到的仍是 20 req/s。这里用一把锁把"上一次请求
        # 时刻"做成进程级闸门。
        self._gate = threading.Lock()
        self._last_call = 0.0

    # ------------------------------------------------------------------ #
    def _throttle(self) -> None:
        if self.pause <= 0:
            return
        with self._gate:
            wait = self.pause - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def _reset_session(self) -> None:
        """丢掉当前线程的 session（cookie 失效 / 被限流时重建）。"""
        self._local.session = None

    # ------------------------------------------------------------------ #
    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is not None:
            return sess
        sess = requests.Session()
        sess.headers.update({"User-Agent": _UA, "Referer": XQ_HOME})
        try:
            sess.get(XQ_HOME, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - 拿不到 cookie 也能试，失败了再报
            log.debug("雪球首页不可达，直接请求 API: %s", exc)
        self._local.session = sess
        return sess

    # ------------------------------------------------------------------ #
    def kline(self, symbol: str, start: date | str, end: date | str | None = None) -> pd.DataFrame:
        """``[start, end]`` 区间的日线，按日期升序。

        :returns: 列 ``date/amount/turnover/mcap/volume/close``
        :raises DataNotFound: 区间内没有数据（停牌、退市、代码不存在）

        只翻页翻到 ``start`` 为止：5 年区间 2 页，10 年 3 页，不会为了拿
        远古数据把整段拉一遍。
        """
        code = xq_symbol(symbol)
        start_ts = pd.Timestamp(start).normalize()
        end_ts = pd.Timestamp(end).normalize() if end is not None else pd.Timestamp.today().normalize()
        begin_ms = int(pd.Timestamp(end_ts, tz="Asia/Shanghai").timestamp() * 1000) + 86_400_000

        chunks: list[pd.DataFrame] = []
        cursor: pd.Timestamp | None = None
        for _ in range(20):  # 20 页 = 2 万根日线，够任何 A 股的历史
            frame = self._page(code, begin_ms)
            if len(frame) == 0:
                break
            chunks.append(frame)
            oldest = frame["date"].min()
            if oldest <= start_ts or (cursor is not None and oldest >= cursor):
                break
            cursor = oldest
            begin_ms = int(oldest.tz_localize("Asia/Shanghai").timestamp() * 1000)
        if not chunks:
            raise DataNotFound(f"雪球 {symbol} 无数据")

        out = pd.concat(chunks, ignore_index=True).drop_duplicates(subset=["date"], keep="last")
        out = out[(out["date"] >= start_ts) & (out["date"] <= end_ts)]
        if len(out) == 0:
            raise DataNotFound(f"雪球 {symbol} 区间 {start_ts.date()}~{end_ts.date()} 无数据")
        return out.sort_values("date").reset_index(drop=True)

    # ------------------------------------------------------------------ #
    def _page(self, code: str, begin_ms: int) -> pd.DataFrame:
        sess = self._session()
        params = {
            "symbol": code,
            "begin": begin_ms,
            "period": "day",
            "type": "before",
            "count": -MAX_BARS,
            "indicator": _INDICATOR,
        }
        last: Exception | None = None
        for attempt in range(self.retries):
            self._throttle()
            try:
                resp = sess.get(XQ_URL, params=params, timeout=self.timeout)
                if resp.status_code in (400, 401, 429):
                    # 400 的实际内容是 "遇到错误，请刷新页面或者重新登录帐号后再试"，
                    # 也就是 cookie 失效或被限流。重建 session 立刻能恢复（实测），
                    # 所以这里不抛错，换个新 cookie 接着试。
                    self._reset_session()
                    sess = self._session()
                    raise DataProviderUnavailable(f"雪球 {resp.status_code}，重建会话后重试")
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("error_code"):
                    raise DataNotFound(f"雪球 {code}: {payload.get('error_description')}")
                data = payload.get("data") or {}
                items = data.get("item") or []
                if not items:
                    return pd.DataFrame(columns=_OUT_COLUMNS)
                columns = data.get("column") or []
                idx = {name: i for i, name in enumerate(columns)}
                rows = []
                for item in items:
                    rows.append(
                        {
                            "date": _bar_date(item[idx["timestamp"]]),
                            "amount": _f(item, idx, "amount"),
                            "turnover": _f(item, idx, "turnoverrate"),
                            "mcap": _f(item, idx, "market_capital"),
                            "volume": _f(item, idx, "volume"),
                            "close": _f(item, idx, "close"),
                            "open": _f(item, idx, "open"),
                            "high": _f(item, idx, "high"),
                            "low": _f(item, idx, "low"),
                            "chg": _f(item, idx, "chg"),
                        }
                    )
                return pd.DataFrame(rows, columns=_OUT_COLUMNS)
            except DataNotFound:
                raise
            except Exception as exc:  # noqa: BLE001 - 网络/限流统一重试
                last = exc
                if attempt < self.retries - 1:
                    # 退避要够长：雪球是"窗口内请求数超限"，睡 0.5s 起来还是超限。
                    time.sleep(min(2.0 * (attempt + 1), 8.0))
        raise DataProviderUnavailable(f"雪球 {code} 请求失败（重试 {self.retries} 次）: {last}") from last

    # ------------------------------------------------------------------ #
    def daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """与 :class:`DataProvider` 一致的入口（只返回成交额相关列）。"""
        return self.kline(symbol, start, end)

    def daily_ohlc(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """行情缓存重建用：返回 store 的完整日线 schema。

        列 ``date/open/high/low/close/volume/amount/prev_close/limit_up/limit_down``。

        口径说明
        --------
        - **雪球 kline 不传 adjust_type，返回的是它自家口径的复权价**（与
          腾讯减法 qfq 数值不同，近期锚点一致、历史段不同）。单次重建全部
          文件时是**同源同口径**的自洽序列——这是因子/回测真正需要的性质。
          实测农行除权日的单日收益是平滑的（无 -4.5% 的机械假跌）。
        - ``volume`` 换算成**手**（雪球原生是股，除以 100），与 store 的
          A 股约定一致；``amount`` 是元（真值，比「量×价」估算可靠）。
        - ``prev_close`` 用雪球自带的 ``chg``（close - 昨收）反推，第一根
          也有；涨跌停按前收推算并在疑似除权日置 NaN（复用
          ``_fill_price_limits`` 的规则）。
        """
        raw = self.kline(symbol, start, end)
        out = raw[["date", "open", "high", "low", "close", "volume", "amount", "chg"]].copy()
        out["volume"] = out["volume"] / 100.0
        # chg = close - prev_close（雪球按真实昨算，含除权口径），反推昨收
        out["prev_close"] = out["close"] - out["chg"]
        out["limit_up"] = np.nan
        out["limit_down"] = np.nan
        from ...execution.rules import price_limits
        from .akshare_provider import _fill_price_limits

        out = _fill_price_limits(out, symbol, price_limits)
        return out.drop(columns=["chg"])


__all__ = ["MAX_BARS", "XueqiuProvider", "xq_symbol"]
