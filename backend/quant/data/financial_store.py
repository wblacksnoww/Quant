"""深度财务存储：三张报表 → 比率指标 → PIT 面板。

与 :class:`FundamentalStore` 的分工
-----------------------------------
``FundamentalStore`` 存的是**业绩报表**（EPS / 营收 / 净利 / ROE 这类"每股口径
的摘要"），12 个指标，够算 EP/BP 和粗粒度的质量因子。这里存的是**三张报表**
（资产负债、利润、现金流）算出的**比率**：ROA、净利率、负债率、周转率、
现金流质量、同比增速。两者主键一致（``symbol + report_date``），可以在因子层
拼起来用。

PIT 口径
--------
公告日按「披露日历实际披露日 → 报表自带 NOTICE_DATE → 法定截止日 + 30 天」
三级降级，与基本面表完全一致（见 :func:`quant.data.providers.em_datacenter.attach_announce`）。
``available_at = 公告日 + 1``。

落盘::

    data/financial/cn_financial_deep.parquet
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import date
from pathlib import Path

import pandas as pd

from .financial_deep import FINANCIAL_COLUMNS, compute_derived
from .fundamental import pit_panel, validate_report_date

log = logging.getLogger(__name__)


class FinancialStore:
    """深度财务的落盘、PIT 对齐与查询。

    :param provider: 默认 :class:`EastmoneyDatacenter`
    :param announce_source: 可选的 :class:`FundamentalStore`——用它的
        ``(symbol, report_date) -> announce_date`` 覆盖报表里的 NOTICE_DATE，
        把「最后一次更正」换回「首次披露」
    """

    def __init__(
        self,
        root: str | Path = "data/financial",
        provider=None,
        *,
        announce_source=None,
    ) -> None:
        base = Path(__file__).resolve().parents[2]
        path = Path(root)
        self.root = path if path.is_absolute() else base / path
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "cn_financial_deep.parquet"
        if provider is None:
            from .providers.em_datacenter import EastmoneyDatacenter  # noqa: PLC0415

            provider = EastmoneyDatacenter()
        self.provider = provider
        self.announce_source = announce_source
        self._cache: pd.DataFrame | None = None

    # ------------------------------------------------------------------ #
    def load(self, *, refresh: bool = False) -> pd.DataFrame:
        if self._cache is not None and not refresh:
            return self._cache
        if not self.path.exists():
            self._cache = pd.DataFrame(columns=FINANCIAL_COLUMNS)
            return self._cache
        frame = pd.read_parquet(self.path)
        for col in ("report_date", "notice_date", "announce_date", "available_at"):
            if col in frame.columns:
                frame[col] = pd.to_datetime(frame[col], errors="coerce")
        self._cache = frame
        return frame

    def save(self, frame: pd.DataFrame) -> None:
        if frame is None or len(frame) == 0:
            return
        out = frame.drop_duplicates(subset=["symbol", "report_date"], keep="last")
        out = out.sort_values(["report_date", "symbol"]).reset_index(drop=True)
        for col in FINANCIAL_COLUMNS:
            if col not in out.columns:
                out[col] = pd.NA
        tmp = self.path.with_suffix(".parquet.tmp")
        out[FINANCIAL_COLUMNS].to_parquet(tmp, index=False)
        tmp.replace(self.path)
        self._cache = out

    def existing_periods(self) -> set[pd.Timestamp]:
        frame = self.load()
        if len(frame) == 0:
            return set()
        return set(pd.to_datetime(frame["report_date"]).unique())

    # ------------------------------------------------------------------ #
    def _announce_map(self) -> pd.DataFrame | None:
        if self.announce_source is None:
            return None
        try:
            base = self.announce_source.load()
        except Exception:  # noqa: BLE001 - 披露日历不可用就退回 NOTICE_DATE
            return None
        if base is None or len(base) == 0 or "announce_date" not in base.columns:
            return None
        ref = base[["symbol", "report_date", "announce_date"]].copy()
        ref = ref.dropna(subset=["announce_date"])
        return ref if len(ref) else None

    def sync(
        self,
        start_year: int = 2018,
        end_year: int | None = None,
        *,
        force: bool = False,
        periods: Sequence[date] | None = None,
    ) -> dict:
        """拉取三期报表合并后的深度指标。

        :returns: ``{periods_fetched, periods_skipped, rows_added, rows_total, failures}``
        """
        from .providers.em_datacenter import attach_announce  # noqa: PLC0415

        todo = list(periods) if periods else self.provider.periods(start_year, end_year)
        have = set() if force else self.existing_periods()
        announce = self._announce_map()

        frames: list[pd.DataFrame] = []
        fetched, skipped, failures = 0, 0, []
        for raw in todo:
            ts = pd.Timestamp(validate_report_date(raw))
            if ts in have:
                skipped += 1
                continue
            try:
                frame = self.provider.statements(ts.date())
            except Exception as exc:  # noqa: BLE001 - 单期失败不阻断
                failures.append({"report_date": ts.date().isoformat(), "error": str(exc)[:200]})
                continue
            if frame is None or len(frame) == 0:
                failures.append({"report_date": ts.date().isoformat(), "error": "空表"})
                continue
            frame = attach_announce(frame, announce)
            frames.append(frame)
            fetched += 1
            log.info("深度财务 %s 入库 %d 行", ts.date(), len(frame))

        before = len(self.load())
        if frames:
            # 比率**必须**在合并后的全表上算：同比要用 ``shift(4)`` 取去年同期，
            # 只在这一批（比如单独补一期）上算，shift 拿不到上一年的数据，
            # 所有同比都是 NaN。全表 20 万行重算一次只要几百毫秒。
            merged = compute_derived(pd.concat([self.load(), *frames], ignore_index=True))
            self.save(merged)
        total = len(self.load())
        return {
            "periods_fetched": fetched,
            "periods_skipped": skipped,
            "rows_added": max(total - before, 0),
            "rows_total": total,
            "failures": failures,
        }

    # ------------------------------------------------------------------ #
    def as_of(self, symbol: str, asof: date | str | pd.Timestamp) -> dict:
        frame = self.load()
        if len(frame) == 0:
            return {}
        known = frame[(frame["symbol"] == symbol) & (frame["available_at"] <= pd.Timestamp(asof))]
        if len(known) == 0:
            return {}
        return known.sort_values("report_date").iloc[-1].to_dict()

    def panel(
        self,
        dates: Sequence[date | str | pd.Timestamp],
        *,
        symbols: Iterable[str] | None = None,
        columns: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """PIT 面板：每个调仓日取当时已知的最新一期深度指标。"""
        base = self.load()
        if len(base) == 0:
            return pd.DataFrame(columns=["date", "symbol", "report_date"])
        return pit_panel(base, dates, symbols=symbols, columns=columns, keep_meta=False)

    # ------------------------------------------------------------------ #
    def coverage(self) -> dict:
        frame = self.load()
        if len(frame) == 0:
            return {"rows": 0, "periods": 0, "symbols": 0, "pit_source": {}, "metric_null_ratio": {}}
        metrics = ["roa", "net_margin", "debt_ratio", "ocf", "rev_yoy", "profit_yoy"]
        return {
            "rows": int(len(frame)),
            "periods": int(frame["report_date"].nunique()),
            "symbols": int(frame["symbol"].nunique()),
            "start": frame["report_date"].min().date().isoformat(),
            "end": frame["report_date"].max().date().isoformat(),
            "pit_source": {str(k): int(v) for k, v in frame["pit_source"].value_counts().items()},
            "metric_null_ratio": {
                c: round(float(frame[c].isna().mean()), 4) for c in metrics if c in frame.columns
            },
        }


def default_store(announce_source=None) -> FinancialStore:
    return FinancialStore(announce_source=announce_source)


__all__ = ["FinancialStore", "default_store"]
