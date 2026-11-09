"""实时 bar 合成：纸盘与实盘共用的"今日活 bar"维护。

实时行情只有最新价，没有完整的 OHLC。两个引擎的做法一致：新交易日追加一根
以首见价为 open 的活 bar，之后每轮只更新 close/high/low。volume 恒为 0，
因此实时模式必须关闭量能约束（否则所有单都会被判"无流动性"）。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

log = logging.getLogger(__name__)


def append_today_row(frame: pd.DataFrame, today: date, price: float | None) -> pd.DataFrame:
    """追加/复用今天的活 bar（不会重复追加）。"""
    price = price or float(frame["close"].iloc[-1])
    if len(frame) and frame["date"].iloc[-1].date() == today:
        return frame
    row = {
        "date": pd.Timestamp(today),
        "open": price,
        "high": price,
        "low": price,
        "close": price,
        "volume": 0.0,
        "amount": 0.0,
        "prev_close": float(frame["close"].iloc[-1]),
        "limit_up": None,
        "limit_down": None,
    }
    return pd.concat([frame, pd.DataFrame([row])], ignore_index=True)


def update_today_row(frame: pd.DataFrame, price: float) -> pd.DataFrame:
    """用最新价更新最后一根 bar 的 close/high/low。"""
    if len(frame) == 0:
        return frame
    idx = frame.index[-1]
    frame = frame.copy()
    frame.loc[idx, "close"] = price
    frame.loc[idx, "high"] = max(float(frame.loc[idx, "high"]), price)
    frame.loc[idx, "low"] = min(float(frame.loc[idx, "low"]), price)
    frame.loc[idx, "amount"] = price * float(frame.loc[idx, "volume"])
    return frame


def upsert_bucket_row(frame: pd.DataFrame, bucket: pd.Timestamp, price: float) -> pd.DataFrame:
    """把报价写进以 ``bucket`` 为键的分钟 bar。

    同一分钟桶内只更新 close/high/low（**不新增行**），跨到新桶才追加一行。
    这是"刷新很快 ≠ 每次都要成交"的数据前提：一根 bar 在收线前始终是同一行，
    刷新 60 次也不会让历史长度变长、更不会让成交量虚增。
    """
    bucket = pd.Timestamp(bucket)
    if len(frame) and pd.Timestamp(frame["date"].iloc[-1]) == bucket:
        idx = frame.index[-1]
        frame = frame.copy()
        frame.loc[idx, "close"] = float(price)
        frame.loc[idx, "high"] = max(float(frame.loc[idx, "high"]), float(price))
        frame.loc[idx, "low"] = min(float(frame.loc[idx, "low"]), float(price))
        return frame

    prev = float(frame["close"].iloc[-1]) if len(frame) else float(price)
    row = {
        "date": bucket,
        "open": float(price),
        "high": float(price),
        "low": float(price),
        "close": float(price),
        "volume": 0.0,
        "amount": 0.0,
        "prev_close": prev,
        "limit_up": None,
        "limit_down": None,
    }
    new = pd.DataFrame([row])
    if len(frame):
        # 与既有列对齐：不同数据源可能多/少若干列，直接 concat 会凭空长出 NaN 列
        new = new.reindex(columns=frame.columns)
    return pd.concat([frame, new], ignore_index=True)


def pull_minute_window(
    data: Any,
    live_frames: dict[str, pd.DataFrame],
    now: datetime,
    *,
    freq: str = "1m",
    minutes: int = 90,
) -> None:
    """用交易所的正式分钟线覆盖本地累计的活 bar（就地更新 ``live_frames``）。

    活 bar 的 OHLC 是我们用快照自己拼的：``open`` 只是这一分钟第一次见到的价，
    不等于交易所开盘价，``volume`` 恒为 0。每分钟拉一次正式数据，能让已收线
    的桶回到真实 OHLC，也能给未收线的桶补上累计成交量。

    拉取失败只记日志、沿用本地累计 —— 行情源抖动不该让交易循环停摆。
    """
    try:
        window_end = now.replace(tzinfo=None)
        window_start = window_end - timedelta(minutes=minutes)
        for symbol in list(live_frames):
            fresh = data.minute_bars(symbol, window_start, window_end, freq=freq, refresh=True)
            if fresh is not None and len(fresh):
                live_frames[symbol] = fresh.reset_index(drop=True)
    except Exception as exc:  # noqa: BLE001 - 补拉失败沿用本地累计
        log.warning("分钟窗口刷新失败（沿用本地累计）: %s", exc)


__all__ = ["append_today_row", "pull_minute_window", "update_today_row", "upsert_bucket_row"]
