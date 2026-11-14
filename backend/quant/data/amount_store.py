"""成交额真值表：``(date, symbol) -> amount``。

为什么单独一张表，而不是写回 5000 个行情文件
---------------------------------------------
1. **成交额是"补充列"，不是行情本身**。行情缓存（``data/store/*.parquet``）的
   权威来源是腾讯/新浪，它们的 close/volume/涨跌停价都在里面；成交额只是其中一个
   全 0 的列。为了补一列去重写 5000 个文件，任何一个文件写坏都会毁掉那段行情。
2. **一张表能整体替换、能增量、能校验**。``sync`` 按标的分批落盘，重复跑只补
   缺的标的；覆盖度一条 SQL 就能查。
3. **消费端只读一次**。因子面板是长表，成交额按 ``(date, symbol)`` 对齐成
   wide 矩阵后一次性铺进去，比 5000 次 IO 快两个数量级。

单位
----
``amount`` 是元，与行情缓存里 ``amount`` 同单位（搜狐给万元，已在 provider 层
换算）；``turnover`` 是换手率（百分数），仅作校验用。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

COLUMNS = ["date", "symbol", "amount", "turnover"]


class AmountStore:
    """成交额真值的落盘与对齐。

    :param root: 存储根目录（相对路径以 ``backend/`` 为基准）
    :param provider: 默认 :class:`SohuProvider`（一次请求给全历史、不限流），
        只需实现 ``kline(symbol, start, end) -> DataFrame[date, amount, turnover]``；
        雪球 :class:`XueqiuProvider` 是备选（字段更全但限流严重）
    """

    def __init__(self, root: str | Path = "data/amount", provider=None) -> None:
        base = Path(__file__).resolve().parents[2]
        path = Path(root)
        self.root = path if path.is_absolute() else base / path
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "cn_amount.parquet"
        self.provider = provider
        self._lock = threading.RLock()
        self._cache: pd.DataFrame | None = None

    # ------------------------------------------------------------------ #
    def _provide(self):
        if self.provider is None:
            from .providers.sohu_provider import SohuProvider  # noqa: PLC0415 - 惰性导入

            self.provider = SohuProvider()
        return self.provider

    # ------------------------------------------------------------------ #
    # 读写
    # ------------------------------------------------------------------ #
    def load(self, *, refresh: bool = False) -> pd.DataFrame:
        with self._lock:
            if self._cache is not None and not refresh:
                return self._cache
            if not self.path.exists():
                self._cache = pd.DataFrame(columns=COLUMNS)
                return self._cache
            frame = pd.read_parquet(self.path)
            frame["date"] = pd.to_datetime(frame["date"])
            self._cache = frame
            return frame

    def save(self, frame: pd.DataFrame) -> None:
        """整表落盘（临时文件 + rename，中断不会留下半张表）。"""
        with self._lock:
            if frame is None or len(frame) == 0:
                return
            out = frame.drop_duplicates(subset=["date", "symbol"], keep="last")
            out = out.sort_values(["symbol", "date"]).reset_index(drop=True)
            out["symbol"] = out["symbol"].astype("category")
            out["amount"] = out["amount"].astype("float64")
            out["turnover"] = out["turnover"].astype("float64")
            tmp = self.path.with_suffix(".parquet.tmp")
            out.to_parquet(tmp, index=False)
            tmp.replace(self.path)
            self._cache = out

    def existing_symbols(self) -> set[str]:
        frame = self.load()
        if len(frame) == 0:
            return set()
        # 别写 ``frame["symbol"].astype(str)``：600 万行的 arrow 字符串列转 object
        # 会立刻申请几百 MB 并可能直接 std::bad_alloc。分类列取 categories 就行。
        if isinstance(frame["symbol"].dtype, pd.CategoricalDtype):
            return {str(c) for c in frame["symbol"].cat.categories}
        return {str(c) for c in frame["symbol"].unique()}

    # ------------------------------------------------------------------ #
    # 同步
    # ------------------------------------------------------------------ #
    def sync(
        self,
        symbols: Iterable[str],
        start: date | pd.Timestamp,
        end: date | pd.Timestamp,
        *,
        workers: int = 5,
        force: bool = False,
        chunk: int = 300,
        progress: bool = True,
    ) -> dict:
        """并发拉取成交额并落盘。

        :param chunk: 每处理多少个标的分批落盘一次。内存里攒 5000 只 × 1200 行
            约 100 MB，中途落盘既控制峰值，也让中断后能接着跑（下次跳过已有标的）。
        :returns: ``{requested, ok, skipped, failed, rows, failures}``

        单只失败不抛异常：停牌、退市、代码变更都会失败，这不该让 5000 只的任务
        整体作废；失败明细随返回值交给调用方。
        """
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

        prov = self._provide()
        start_ts, end_ts = pd.Timestamp(start), pd.Timestamp(end)
        todo = [s for s in dict.fromkeys(symbols) if s]
        have = set() if force else self.existing_symbols()
        pending = [s for s in todo if s not in have]
        skipped = len(todo) - len(pending)

        buffer: list[pd.DataFrame] = []
        rows, failed = 0, []
        ok = 0

        def one(symbol: str) -> tuple[str, pd.DataFrame | None, str]:
            try:
                frame = prov.kline(symbol, start_ts.date(), end_ts.date())
            except Exception as exc:  # noqa: BLE001 - 单只失败不影响整批
                return symbol, None, str(exc)[:200]
            if frame is None or len(frame) == 0:
                return symbol, None, "空表"
            sub = frame[["date", "amount", "turnover"]].copy()
            sub = sub[(sub["date"] >= start_ts) & (sub["date"] <= end_ts)]
            sub = sub[sub["amount"].notna() & (sub["amount"] > 0)]
            if len(sub) == 0:
                return symbol, None, "无有效成交额"
            sub["symbol"] = symbol
            return symbol, sub[COLUMNS], ""

        def flush() -> None:
            nonlocal rows
            if not buffer:
                return
            merged = pd.concat([self.load(), *buffer], ignore_index=True)
            self.save(merged)
            rows = len(self.load())
            buffer.clear()

        for offset in range(0, len(pending), max(chunk, 1)):
            part = pending[offset : offset + chunk]
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                for symbol, frame, error in pool.map(one, part):
                    if frame is None:
                        failed.append({"symbol": symbol, "error": error or "空表"})
                        continue
                    buffer.append(frame)
                    ok += 1
            flush()
            if progress:
                log.info(
                    "成交额同步 %d/%d（成功 %d，失败 %d，累计 %d 行）",
                    min(offset + chunk, len(pending)),
                    len(pending),
                    ok,
                    len(failed),
                    rows,
                )

        return {
            "requested": len(todo),
            "ok": ok,
            "skipped": skipped,
            "failed": len(failed),
            "rows": rows,
            "failures": failed[:50],
        }

    # ------------------------------------------------------------------ #
    # 消费
    # ------------------------------------------------------------------ #
    def wide(self, *, start=None, end=None) -> pd.DataFrame:
        """``index=日期, columns=标的`` 的成交额矩阵（float32）。"""
        frame = self.load()
        if len(frame) == 0:
            return pd.DataFrame()
        if start is not None:
            frame = frame[frame["date"] >= pd.Timestamp(start)]
        if end is not None:
            frame = frame[frame["date"] <= pd.Timestamp(end)]
        if len(frame) == 0:
            return pd.DataFrame()
        # **不能用 pivot**：600 万行 + 分类索引的 pivot 会走 unstack → 压缩
        # group index 的 C 路径，在 4GB 地址空间下实测直接段错误（不是异常）。
        # 与因子引擎 ``_matrix`` 同一套做法：numpy 花式索引一次铺满。
        dates = pd.DatetimeIndex(pd.to_datetime(frame["date"]).unique()).sort_values()
        if isinstance(frame["symbol"].dtype, pd.CategoricalDtype):
            symbols = pd.Index([str(c) for c in frame["symbol"].cat.categories])
            col_codes = frame["symbol"].cat.codes.to_numpy()
        else:
            symbols = pd.Index(sorted(frame["symbol"].unique()))
            col_codes = symbols.get_indexer(frame["symbol"].to_numpy())
        row_codes = dates.get_indexer(pd.to_datetime(frame["date"]))
        matrix = np.full((len(dates), len(symbols)), np.nan, dtype="float32")
        matrix[row_codes, col_codes] = frame["amount"].to_numpy(dtype="float32")
        return pd.DataFrame(matrix, index=dates, columns=symbols)

    def fill(self, prices: pd.DataFrame, *, column: str = "amount") -> pd.DataFrame:
        """把真值铺回长表，返回新表（不修改入参）。

        用 numpy 花式索引而不是 ``merge``：500 万行的 merge 会先复制一份
        带两列键的中间表（几百 MB），而这里只需要两个 int32 索引数组。
        """
        frame = self.load()
        if len(frame) == 0 or len(prices) == 0:
            return prices
        matrix = self.wide()
        if matrix.shape[0] == 0:
            return prices

        row_idx = matrix.index.get_indexer(pd.DatetimeIndex(prices["date"]))
        # 列号映射同样避开 astype(str)：拿分类列的 codes（6M 个 int8/16）去索引
        # 一个 5000 长的位置表，峰值只有几 MB。
        if not isinstance(prices["symbol"].dtype, pd.CategoricalDtype):
            prices = prices.assign(symbol=prices["symbol"].astype("category"))
        cat = prices["symbol"].cat
        pos = pd.Index(matrix.columns).get_indexer([str(c) for c in cat.categories])
        raw_codes = cat.codes.to_numpy()
        codes = np.where(raw_codes >= 0, pos[np.maximum(raw_codes, 0)], -1)
        values = np.full(len(prices), np.nan, dtype="float32")
        valid = (row_idx >= 0) & (codes >= 0)
        if not valid.any():
            return prices
        values[valid] = matrix.to_numpy()[row_idx[valid], codes[valid]]

        out = prices.copy()
        current = out[column].to_numpy(dtype="float64", copy=True)
        real = values.astype("float64")
        mask = np.isfinite(real) & (real > 0)
        current[mask] = real[mask]
        out[column] = current
        return out

    # ------------------------------------------------------------------ #
    def coverage(self) -> dict:
        frame = self.load()
        if len(frame) == 0:
            return {"rows": 0, "symbols": 0, "dates": 0}
        dates = pd.to_datetime(frame["date"])
        per_symbol = frame.groupby("symbol", observed=True).size()
        return {
            "rows": int(len(frame)),
            "symbols": int(frame["symbol"].nunique()),
            "dates": int(dates.nunique()),
            "start": dates.min().date().isoformat(),
            "end": dates.max().date().isoformat(),
            "rows_per_symbol_median": float(per_symbol.median()),
            "amount_sum_yi": round(float(frame["amount"].sum()) / 1e8, 1),
        }


def default_store() -> AmountStore:
    return AmountStore()


__all__ = ["AmountStore", "COLUMNS", "default_store"]
