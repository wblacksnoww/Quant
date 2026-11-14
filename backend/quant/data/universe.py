"""股票池：批量同步行情、并发读本地缓存、构造因子面板的输入。

为什么单独一个模块
------------------
单标的回测只需要 ``DataStore.get('CN:600519')``，一次 IO。因子研究正好相反：
一次要 5000 只。把「5000 只」的循环写进 CLI 或 notebook，会导致同一段
并发逻辑被复制三遍，且每处都忘记限速。

这个模块只做两件事：

* :func:`sync_prices`——并发**拉网络**并落盘。限速、失败重试、进度都在这里；
* :func:`load_prices`——并发**读本地**，返回因子引擎要的长表。

两者都不修改 :class:`DataStore` 的语义，只是把它的串行循环换成并发。
``DataStore.get`` 整个方法包在 ``RLock`` 里（保证同一进程内不会两个线程
同时写同一文件），直接并发调它等于串行。所以这里绕过 ``get``：并发调
``provider.daily``，然后**串行**落盘。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import numpy as np
import pandas as pd

from ..core.markets import parse_instrument
from .store import DataStore

log = logging.getLogger(__name__)

#: 并发上限。数据源对高频请求敏感（腾讯/东财会临时断连），8 是实测比较稳的值：
#: 5000 只约 4 分钟，再往上提高并发收益很小但失败率明显上升。
DEFAULT_WORKERS = 8


def cached_symbols(store: DataStore) -> list[str]:
    """本地已有行情缓存的标的列表。"""
    return sorted(store.cached_symbols())


def universe_from_fundamental(fund_store, *, board: Sequence[str] | None = None) -> list[str]:
    """从基本面库推导股票池。

    :param board: 只保留指定板块（如 ``["沪市主板", "深市主板"]``）；``None`` 表示全部

    用基本面库而不是行情缓存做池子来源，是因为前者带 ``board`` 和 PIT 名单，
    能直接排除新三板与非当期标的；行情缓存只反映"你以前拉过谁"。
    """
    frame = fund_store.load()
    if frame is None or len(frame) == 0:
        return []
    if board:
        frame = frame[frame["board"].isin(set(board))]
    return sorted(frame["symbol"].dropna().unique().tolist())


def sync_prices(
    store: DataStore,
    symbols: Iterable[str],
    start: date,
    end: date,
    *,
    workers: int = DEFAULT_WORKERS,
    skip_existing: bool = True,
    progress: bool = True,
    fetcher=None,
) -> dict:
    """并发拉取并落盘日线。

    :param skip_existing: 已有缓存且覆盖区间时跳过（增量同步）
    :param fetcher: ``(symbol, start, end) -> DataFrame``。默认走 ``store.provider``
        的完整降级链，但那条链路在某个源不可用时会先重试 3 次再回退——
        批量同步几千只时，这些注定失败的重试会占掉八成时间。A 股批量同步
        可以直接传快源（如腾讯 K 线），把重试留给单只诊断。
    :returns: ``{ok, failed, skipped, rows, failures}``

    失败不抛异常：一只票拉不到（停牌、退市、接口抖动）不该让 5000 只的
    同步任务整体失败。失败明细回传给调用方，由它决定是否重试。
    """
    todo = [s for s in dict.fromkeys(symbols) if s]
    ok, failed, skipped, rows = 0, 0, 0, 0
    failures: list[dict] = []

    if skip_existing:
        keep: list[str] = []
        for symbol in todo:
            try:
                inst = parse_instrument(symbol)
            except Exception:  # noqa: BLE001 - 非法代码直接算失败
                failed += 1
                failures.append({"symbol": symbol, "error": "无法解析标的"})
                continue
            cached = store._load(inst)  # noqa: SLF001 - 同模块族的内部读
            if cached is not None and store._covers(cached, start, end):  # noqa: SLF001
                skipped += 1
                continue
            keep.append(symbol)
        todo = keep

    def one(symbol: str) -> tuple[str, pd.DataFrame | None, str]:
        try:
            inst = parse_instrument(symbol)
            if fetcher is not None:
                frame = fetcher(inst.id, start, end)
            else:
                frame = store.provider.daily(inst.id, start, end, adjust=store.adjust)
            return inst.id, frame, ""
        except Exception as exc:  # noqa: BLE001 - 单只失败不影响其他
            return symbol, None, str(exc)[:200]

    # 分批提交：一次性把 5000 个 future 挂上去，进程的虚拟地址空间（容器里
    # 常被 `ulimit -v` 限到 4GB）会在跑到一半时耗尽，报 `can't start new thread`。
    # 分批后每批结束时线程池销毁、内存能回收。
    batch_size = max(workers * 8, 64)
    done = 0
    for offset in range(0, len(todo), batch_size):
        chunk = todo[offset : offset + batch_size]
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for symbol, frame, error in pool.map(one, chunk):
                done += 1
                if frame is not None and len(frame) > 0:
                    try:
                        store._save(parse_instrument(symbol), frame)  # noqa: SLF001 - 串行落盘
                        ok += 1
                        rows += len(frame)
                    except Exception as exc:  # noqa: BLE001
                        failed += 1
                        failures.append({"symbol": symbol, "error": f"落盘失败: {exc}"[:200]})
                else:
                    failed += 1
                    failures.append({"symbol": symbol, "error": error or "空表"})
                if progress and done % 200 == 0:
                    log.info("行情同步进度 %d/%d（成功 %d，失败 %d）", done, len(todo), ok, failed)

    return {"ok": ok, "failed": failed, "skipped": skipped, "rows": rows, "failures": failures}


def load_prices(
    store: DataStore,
    symbols: Iterable[str],
    start: date | pd.Timestamp,
    end: date | pd.Timestamp,
    *,
    workers: int = 6,
    min_rows: int = 60,
) -> tuple[pd.DataFrame, dict]:
    """并发读本地缓存，返回因子引擎要的长表。

    :param min_rows: 有效行数下限，低于此值的标的剔除（次新股、长期停牌）
    :param workers: 并发数。默认 6 而不是 16——pyarrow 读 parquet 自己还会
        起线程池，容器里 `ulimit -v`/pid 上限不宽裕时，16 路并发会撞上
        `Failed to launch worker thread: Resource temporarily unavailable`，
        表现为"缓存损坏"，实际是读不进来。
    :returns: ``(长表, 统计)``，长表列为 ``date/symbol/close/amount/volume``

    只读本地，**不联网**：研究流程的第一步应该是"看看手里有什么"，
    缺数据自己用 :func:`sync_prices` 补。混在一起会让一次因子回测
    在背后悄悄跑半小时网络请求。

    线程里**只做 parquet 读取**，切片、加列全在主线程完成。原因是
    pandas 3 的字符串列默认是 pyarrow backing，其索引在多线程里做
    ``__setitem__`` 会触发 ``StringArray.to_numpy`` 的竞态，实测会直接
    segfault（不是异常，是进程退出）。IO 是真正的瓶颈，读出来之后的
    纯内存操作本来也不慢。
    """
    codes = [s for s in dict.fromkeys(symbols) if s]
    start_ts, end_ts = pd.Timestamp(start), pd.Timestamp(end)
    frames: list[pd.DataFrame] = []
    missing: list[str] = []
    thin: list[str] = []

    def one(symbol: str) -> tuple[str, pd.DataFrame | None]:
        try:
            inst = parse_instrument(symbol)
            return symbol, store._load(inst)  # noqa: SLF001 - 只读，不碰共享状态
        except Exception as exc:  # noqa: BLE001
            log.debug("读取 %s 失败: %s", symbol, exc)
            return symbol, None

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for symbol, cached in pool.map(one, codes):
            if cached is None:
                missing.append(symbol)
                continue
            dates = pd.to_datetime(cached["date"])
            mask = ((dates >= start_ts) & (dates <= end_ts)).to_numpy()
            n = int(mask.sum())
            if n == 0:
                missing.append(symbol)
                continue
            if n < min_rows:
                thin.append(symbol)
                continue
            # 用 numpy 数组直接建表，绕开 arrow 字符串索引的 setitem 路径。
            # 数值列一律 float32：520 万行 × 3 列，float64 要 125 MB、float32 只要 62 MB，
            # 而价格/成交额的有效位数远低于 7 位，float32 对因子排序没有影响。
            frames.append(
                pd.DataFrame(
                    {
                        "date": dates.to_numpy()[mask],
                        "close": cached["close"].to_numpy(dtype=np.float32)[mask],
                        "amount": cached["amount"].to_numpy(dtype=np.float32)[mask],
                        "volume": cached["volume"].to_numpy(dtype=np.float32)[mask],
                        "symbol": np.full(n, symbol, dtype=object),
                    }
                )
            )

    if not frames:
        return pd.DataFrame(columns=["date", "symbol", "close", "amount", "volume"]), {
            "symbols": len(codes),
            "loaded": 0,
            "missing": len(missing),
            "thin": len(thin),
            "missing_sample": missing[:10],
            "thin_sample": thin[:10],
        }

    out = pd.concat(frames, ignore_index=True)
    out["date"] = pd.to_datetime(out["date"])
    # symbol 转 category：520 万行 × 字符串对象要 200 MB+，category 只要 4 MB。
    # 下游矩阵构造会把它变成列名，语义不变。
    out["symbol"] = out["symbol"].astype("category")
    return out, {
        "symbols": len(codes),
        "loaded": len(frames),
        "missing": len(missing),
        "thin": len(thin),
        "missing_sample": missing[:10],
        "thin_sample": thin[:10],
    }


__all__ = [
    "DEFAULT_WORKERS",
    "cached_symbols",
    "load_prices",
    "sync_prices",
    "universe_from_fundamental",
]
