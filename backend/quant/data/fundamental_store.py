"""基本面数据存储：单表 Parquet + as-of 面板。

为什么是「一张表」而不是「一只标的一个文件」
--------------------------------------------
行情缓存（:class:`quant.data.store.DataStore`）按标的落盘，因为访问模式是
「给我 600519 的十年日线」——单标的时序。基本面正相反，全部消费场景都是
**横截面**：「2024-06-28 这天，全市场 5000 只的 ROE 是多少、排前 10% 是谁」。
按标的分 5000 个文件，一次截面要开 5000 次 IO；单表 20 万行（5000 只 × 40 期）
只有十几 MB，一次读进内存反而最快。

存储布局::

    data/fundamental/cn_fundamental.parquet

``sync`` 是增量的：已有的 ``(symbol, report_date)`` 默认跳过，只补新期次；
``force=True`` 重拉（数据源会补录延迟披露的公司，季度末跑一次 force 更稳）。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Sequence
from datetime import date
from pathlib import Path

import pandas as pd

from .fundamental import FUNDAMENTAL_COLUMNS, as_of_frame, validate_report_date

log = logging.getLogger(__name__)


class FundamentalStore:
    """基本面数据的落盘与查询。

    :param root: 存储根目录（相对路径以 ``backend/`` 为基准，与 DataStore 一致）
    :param provider: 数据源，默认 :class:`FundamentalProvider`
    """

    def __init__(self, root: str | Path = "data/fundamental", provider=None) -> None:
        base = Path(__file__).resolve().parents[2]
        path = Path(root)
        self.root = path if path.is_absolute() else base / path
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "cn_fundamental.parquet"
        if provider is None:
            from .providers.fundamental_provider import FundamentalProvider  # noqa: PLC0415

            provider = FundamentalProvider()
        self.provider = provider
        self._lock = threading.RLock()
        self._cache: pd.DataFrame | None = None

    # ------------------------------------------------------------------ #
    # 读写
    # ------------------------------------------------------------------ #
    def load(self, *, refresh: bool = False) -> pd.DataFrame:
        """读全表（进程内缓存）。文件不存在时返回空表而不是报错。"""
        with self._lock:
            if self._cache is not None and not refresh:
                return self._cache
            if not self.path.exists():
                self._cache = pd.DataFrame(columns=FUNDAMENTAL_COLUMNS)
                return self._cache
            frame = pd.read_parquet(self.path)
            for col in ("report_date", "announce_date", "available_at"):
                if col in frame.columns:
                    frame[col] = pd.to_datetime(frame[col], errors="coerce")
            self._cache = frame
            return frame

    def save(self, frame: pd.DataFrame) -> None:
        """整表落盘（先写临时文件再 rename，避免中断留下半张表）。"""
        with self._lock:
            if len(frame) == 0:
                return
            out = frame.drop_duplicates(subset=["symbol", "report_date"], keep="last")
            out = out.sort_values(["report_date", "symbol"]).reset_index(drop=True)
            tmp = self.path.with_suffix(".parquet.tmp")
            out.to_parquet(tmp, index=False)
            tmp.replace(self.path)
            self._cache = out

    def existing_periods(self) -> set[pd.Timestamp]:
        """已入库的报告期集合（决定 sync 要跳过哪些期次）。"""
        frame = self.load()
        if len(frame) == 0:
            return set()
        return set(pd.to_datetime(frame["report_date"]).unique())

    # ------------------------------------------------------------------ #
    # 同步
    # ------------------------------------------------------------------ #
    def sync(
        self,
        start_year: int = 2018,
        end_year: int | None = None,
        *,
        force: bool = False,
        periods: Sequence[date] | None = None,
    ) -> dict:
        """拉取并合并基本面数据。

        :param start_year: 起始年份（按报告期）
        :param end_year: 结束年份，默认今年
        :param force: 已存在的期次是否重拉
        :param periods: 直接指定报告期列表（优先于年份区间）
        :returns: ``{periods_fetched, periods_skipped, rows_added, rows_total, failures}``
        """
        todo = list(periods) if periods else self.provider.periods(start_year, end_year)
        have = set() if force else self.existing_periods()

        frames: list[pd.DataFrame] = []
        fetched, skipped, failures = 0, 0, []
        for rd in todo:
            ts = pd.Timestamp(rd)
            if ts in have:
                skipped += 1
                continue
            try:
                frame = self.provider.fetch(rd)
            except Exception as exc:  # noqa: BLE001 - 单期失败不阻断整体
                log.warning("基本面同步 %s 失败: %s", rd, exc)
                failures.append({"report_date": ts.date().isoformat(), "error": str(exc)[:200]})
                continue
            if frame is None or len(frame) == 0:
                failures.append({"report_date": ts.date().isoformat(), "error": "空表"})
                continue
            frames.append(frame)
            fetched += 1

        before = len(self.load())
        if frames:
            merged = pd.concat([self.load(), *frames], ignore_index=True)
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
    # 查询
    # ------------------------------------------------------------------ #
    def as_of(self, symbol: str, asof: date | str | pd.Timestamp) -> dict:
        """某标的在某天「已知」的最新一期基本面；没有则返回空字典。"""
        row = as_of_frame(self.load(), asof, symbol=symbol)
        if len(row) == 0:
            return {}
        return row.iloc[0].to_dict()

    def cross_section(
        self,
        asof: date | str | pd.Timestamp,
        *,
        symbols: Iterable[str] | None = None,
    ) -> pd.DataFrame:
        """某天的全市场截面（每个标的最新一期）。"""
        frame = as_of_frame(self.load(), asof)
        if symbols is not None:
            wanted = set(symbols)
            frame = frame[frame["symbol"].isin(wanted)]
        return frame.reset_index(drop=True)

    def panel(
        self,
        dates: Sequence[date | str | pd.Timestamp],
        *,
        symbols: Iterable[str] | None = None,
        columns: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """``(date, symbol)`` 长表面板——因子计算的输入。

        对每个 ``date`` 取当时已知的最新一期，等价于逐日调 :meth:`cross_section`
        再拼起来，但用一次 ``merge_asof`` 完成，250 个调仓日 × 5000 只
        大约 1 秒（逐日 groupby 要十几秒）。

        返回列：``date`` / ``symbol`` / ``report_date`` / ``available_at`` /
        ``pit_source`` + 指标列。
        """
        base = self.load()
        if len(base) == 0:
            return pd.DataFrame(columns=["date", "symbol", "report_date", *FUNDAMENTAL_COLUMNS])
        if symbols is not None:
            base = base[base["symbol"].isin(set(symbols))]
            if len(base) == 0:
                return pd.DataFrame(columns=["date", "symbol", "report_date"])

        wanted = pd.DatetimeIndex(pd.to_datetime(list(dates))).unique().sort_values()
        right = base.sort_values("available_at")

        # 先定好要哪些列，**在每个快照上就裁掉**，而不是拼完再裁。
        # 全市场面板是 200 个调仓日 × 5000 只，如果每块都带 name/industry/period
        # 这些字符串列，concat 时的临时副本会到几百 MB，容器里 4GB 的
        # 地址空间很容易被打穿（报 "_ArrayMemoryError: Unable to allocate"）。
        keep = ["date", "symbol", "report_date"]
        extra = [c for c in (columns or []) if c in base.columns and c not in keep]
        keep.extend(extra)
        if not columns:
            keep.append("available_at")
            keep.append("pit_source")

        chunks: list[pd.DataFrame] = []
        for ts in wanted:
            snap = as_of_frame(right[right["available_at"] <= ts], ts)
            if len(snap) == 0:
                continue
            snap = snap[[c for c in keep if c in snap.columns]].copy()
            snap.insert(0, "date", ts)
            chunks.append(snap)
        if not chunks:
            return pd.DataFrame(columns=["date", "symbol", "report_date", *FUNDAMENTAL_COLUMNS])

        out = pd.concat(chunks, ignore_index=True)
        return out

    def coverage(self) -> dict:
        """覆盖度概览：期次数、标的数、PIT 口径分布、指标缺失率。"""
        frame = self.load()
        if len(frame) == 0:
            return {"rows": 0, "periods": 0, "symbols": 0, "pit_source": {}, "metric_null_ratio": {}}

        metrics = [
            c for c in ("eps", "revenue", "net_profit", "bps", "roe", "gross_margin") if c in frame.columns
        ]
        return {
            "rows": int(len(frame)),
            "periods": int(frame["report_date"].nunique()),
            "symbols": int(frame["symbol"].nunique()),
            "start": frame["report_date"].min().date().isoformat(),
            "end": frame["report_date"].max().date().isoformat(),
            "pit_source": {str(k): int(v) for k, v in frame["pit_source"].value_counts().items()},
            "metric_null_ratio": {c: round(float(frame[c].isna().mean()), 4) for c in metrics},
        }


def default_store() -> FundamentalStore:
    """按项目配置创建默认真实存储（``data/fundamental``）。"""
    return FundamentalStore()


__all__ = ["FundamentalStore", "default_store", "validate_report_date"]
