"""估值/股本存储：每个调仓日的全市场股本、市值与估值倍数。

为什么按「月度快照」而不是每天
------------------------------
总股本只在增发、送转、回购、解禁时变，一年最多几次。每天存一份全市场
（5300 行 × 1200 天 = 640 万行）既浪费空间又浪费请求；一个月存一份
（7 万行）后，中间的日子用 **as-of 前向填充** 拿最近一期股本，再用当天的
收盘价乘出市值——市值天然是日频的，因为价格是日频的。

代价是"一个月内发生的股本变化会晚最多 20 天生效"。相对于总股本的年换手率，
这个误差远小于"完全没有市值数据"，且方向确定（只会晚、不会早），不会造成前视。

落盘::

    data/valuation/cn_valuation.parquet

一行 = 一只标的在一个快照日：``date / symbol / close / total_shares /
free_shares / total_mcap / free_mcap / pe_ttm / pe_lyr / pb / ps_ttm / pcf_ttm``。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import date
from pathlib import Path

import pandas as pd

from .fundamental import pit_panel

log = logging.getLogger(__name__)

VALUATION_COLUMNS = [
    "date",
    "symbol",
    "code",
    "name",
    "industry",
    "board",
    "close",
    "total_shares",
    "free_shares",
    "total_mcap",
    "free_mcap",
    "pe_ttm",
    "pe_lyr",
    "pb",
    "ps_ttm",
    "pcf_ttm",
]

#: 市值/股本相关列（因子层会整块取用）
SIZE_COLUMNS = ["total_shares", "free_shares", "total_mcap", "free_mcap"]
MULTIPLE_COLUMNS = ["pe_ttm", "pe_lyr", "pb", "ps_ttm", "pcf_ttm"]


class ValuationStore:
    """估值/股本快照的落盘与 as-of 面板。"""

    def __init__(self, root: str | Path = "data/valuation", provider=None) -> None:
        base = Path(__file__).resolve().parents[2]
        path = Path(root)
        self.root = path if path.is_absolute() else base / path
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "cn_valuation.parquet"
        if provider is None:
            from .providers.em_datacenter import EastmoneyDatacenter  # noqa: PLC0415

            provider = EastmoneyDatacenter()
        self.provider = provider
        self._cache: pd.DataFrame | None = None

    # ------------------------------------------------------------------ #
    def load(self, *, refresh: bool = False) -> pd.DataFrame:
        if self._cache is not None and not refresh:
            return self._cache
        if not self.path.exists():
            self._cache = pd.DataFrame(columns=VALUATION_COLUMNS)
            return self._cache
        frame = pd.read_parquet(self.path)
        frame["date"] = pd.to_datetime(frame["date"])
        self._cache = frame
        return frame

    def save(self, frame: pd.DataFrame) -> None:
        if frame is None or len(frame) == 0:
            return
        out = frame.drop_duplicates(subset=["date", "symbol"], keep="last")
        out = out.sort_values(["date", "symbol"]).reset_index(drop=True)
        out["symbol"] = out["symbol"].astype("category")
        tmp = self.path.with_suffix(".parquet.tmp")
        out.to_parquet(tmp, index=False)
        tmp.replace(self.path)
        self._cache = out

    def existing_dates(self) -> set[pd.Timestamp]:
        frame = self.load()
        if len(frame) == 0:
            return set()
        return set(pd.to_datetime(frame["date"]).unique())

    # ------------------------------------------------------------------ #
    def sync(
        self,
        dates: Sequence[date | str | pd.Timestamp],
        *,
        force: bool = False,
        progress: bool = True,
    ) -> dict:
        """按给定交易日逐个拉全市场截面。

        :returns: ``{requested, fetched, skipped, rows_added, rows_total, failures}``

        单日失败不阻断：某天接口抽风只影响那一天，剩下的照样入库，下次补。
        """
        have = set() if force else self.existing_dates()
        fetched, skipped, failures = 0, 0, []
        frames: list[pd.DataFrame] = []
        before = len(self.load())

        for raw in dates:
            ts = pd.Timestamp(raw).normalize()
            if ts in have:
                skipped += 1
                continue
            try:
                frame = self.provider.valuation(ts.date())
            except Exception as exc:  # noqa: BLE001 - 单日失败不阻断
                failures.append({"date": ts.date().isoformat(), "error": str(exc)[:200]})
                continue
            if frame is None or len(frame) == 0:
                failures.append({"date": ts.date().isoformat(), "error": "空表（非交易日？）"})
                continue
            frames.append(frame[VALUATION_COLUMNS])
            fetched += 1
            if progress and fetched % 10 == 0:
                log.info("估值同步 %d 期（最新 %s，%d 行）", fetched, ts.date(), len(frame))

        if frames:
            self.save(pd.concat([self.load(), *frames], ignore_index=True))
        total = len(self.load())
        return {
            "requested": len(dates),
            "fetched": fetched,
            "skipped": skipped,
            "rows_added": max(total - before, 0),
            "rows_total": total,
            "failures": failures,
        }

    # ------------------------------------------------------------------ #
    def panel(
        self,
        dates: Sequence[date | str | pd.Timestamp],
        *,
        symbols: Iterable[str] | None = None,
        columns: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """``(date, symbol)`` 面板，股本/市值按 as-of 前向填充。

        估值是**当日收盘即知**的公开数据，所以 ``available_at`` 就是快照日
        本身，不需要公告滞后；快照之间的日子拿最近一期，绝不向后填。
        """
        base = self.load()
        if len(base) == 0:
            return pd.DataFrame(columns=["date", "symbol", "report_date"])
        work = base[["date", "symbol", *[c for c in (columns or []) if c in base.columns]]].copy()
        work = work.rename(columns={"date": "report_date"})
        work["available_at"] = work["report_date"]
        work["pit_source"] = "market"
        # pit_panel 用 report_date 排序取最新，这里 report_date 就是快照日
        return pit_panel(work, dates, symbols=symbols, columns=columns, keep_meta=False)

    def shares_wide(
        self,
        dates: Sequence[date | str | pd.Timestamp],
        *,
        column: str = "total_shares",
    ) -> pd.DataFrame:
        """股本矩阵（index=日期, columns=标的, float32）。

        因子层拿它乘收盘价得到日频市值，或除以成交量得到真实换手率。
        """
        panel = self.panel(dates, columns=[column])
        if len(panel) == 0:
            return pd.DataFrame()
        wide = panel.pivot_table(index="date", columns="symbol", values=column, aggfunc="last")
        return wide.astype("float32")

    # ------------------------------------------------------------------ #
    def coverage(self) -> dict:
        frame = self.load()
        if len(frame) == 0:
            return {"rows": 0, "dates": 0, "symbols": 0}
        return {
            "rows": int(len(frame)),
            "dates": int(frame["date"].nunique()),
            "symbols": int(frame["symbol"].nunique()),
            "start": frame["date"].min().date().isoformat(),
            "end": frame["date"].max().date().isoformat(),
            "rows_per_date_median": int(frame.groupby("date").size().median()),
            "shares_null_ratio": round(float(frame["total_shares"].isna().mean()), 4),
        }


def default_store() -> ValuationStore:
    return ValuationStore()


def period_ends(days: Iterable[pd.Timestamp], freq: str = "monthly") -> list[pd.Timestamp]:
    """从交易日序列里取每个周期**最后一个**交易日。

    :param freq: ``monthly`` / ``weekly`` / ``quarterly`` / ``daily``

    月末快照是股本类数据的常见口径（财报、指数调整都按月看），周频适合
    检验"股本变化是否被及时捕捉"，日频只在诊断时用（一天一次全市场请求，
    1200 天要跑好几小时）。
    """
    idx = pd.DatetimeIndex(sorted(pd.to_datetime(list(days))))
    if len(idx) == 0:
        return []
    if freq == "daily":
        return list(idx)
    alias = {"monthly": "M", "weekly": "W", "quarterly": "Q"}.get(freq)
    if alias is None:
        raise ValueError(f"不支持的频率 {freq!r}（可选 monthly/weekly/quarterly/daily）")
    series = pd.Series(idx, index=idx.to_period(alias))
    return [pd.Timestamp(v) for v in series.groupby(level=0).max().tolist()]


__all__ = [
    "MULTIPLE_COLUMNS",
    "SIZE_COLUMNS",
    "VALUATION_COLUMNS",
    "ValuationStore",
    "default_store",
    "period_ends",
]
