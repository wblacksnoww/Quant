"""行情缓存：Parquet 落盘 + 增量刷新 + 多源降级。

两个设计决定值得说明：

1. **前复权数据不做增量合并**。分红送股会让历史价格整体平移，
   只追加新数据会得到"新旧口径拼接"的假历史。因此一旦缓存覆盖不到
   ``end``，就整段重拉，宁可慢一点也不能错。
2. **降级链**：主数据源失败 → 备用源 → 本地缓存 → 明确报错。
   绝不"静默返回空表"，否则回测会得出零交易的假结论。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from ..core.errors import DataError, DataNotFound
from ..core.markets import Instrument, Market, parse_instrument, try_parse
from .base import DataProvider, SymbolInfo, create_provider
from .realtime import RealtimeQuote

log = logging.getLogger(__name__)

_MARKET_PREFIXES = tuple(m.value for m in Market)


def _encode_code(code: str) -> str:
    """代码 → 文件名安全形式（虚拟货币代码含 ``/``，不能直接当文件名）。"""
    return code.replace("/", "~")


def _decode_code(text: str) -> str:
    return text.replace("~", "/")


class DataStore:
    """按标的缓存日线数据。

    :param root: Parquet 缓存根目录
    :param provider: 主数据源
    :param fallbacks: 备用数据源（按顺序尝试）
    :param legacy_dirs: 兼容旧版 CSV 目录，缓存缺失时作为种子导入
    """

    def __init__(
        self,
        root: str | Path = "data/store",
        provider: DataProvider | None = None,
        fallbacks: Sequence[DataProvider] = (),
        legacy_dirs: Sequence[str | Path] = (),
        adjust: str = "qfq",
    ) -> None:
        base = Path(__file__).resolve().parents[2]
        path = Path(root)
        self.root = path if path.is_absolute() else (base / path)
        self.root.mkdir(parents=True, exist_ok=True)
        self.provider = provider or create_provider("akshare")
        self.fallbacks = tuple(fallbacks)
        self.adjust = adjust
        self.legacy_dirs = [Path(d) if Path(d).is_absolute() else base / d for d in legacy_dirs]
        self._lock = threading.RLock()
        self._migrate_cache_names()

    # ------------------------------------------------------------------ #
    def _parse_cache_name(self, path: Path) -> Instrument | None:
        """``CN_600519_qfq.parquet`` → ``Instrument(CN, 600519)``。"""
        parts = path.stem.split("_")
        if len(parts) >= 2 and parts[0] in _MARKET_PREFIXES:
            try:
                return Instrument(Market(parts[0]), _decode_code(parts[1]))
            except ValueError:  # pragma: no cover - 防御
                return None
        return None

    def _migrate_cache_names(self) -> None:
        """旧格式（``600519_qfq.parquet``，无市场前缀，默认 A 股）一次性改名。"""
        for path in sorted(self.root.glob("*.parquet")):
            if self._parse_cache_name(path) is not None:
                continue
            code, _, adjust = path.stem.partition("_")
            if not (code.isdigit() and 1 <= len(code) <= 6):
                continue
            target = self.root / f"CN_{code.zfill(6)}_{adjust or self.adjust or 'raw'}.parquet"
            if target.exists():
                continue
            try:
                path.rename(target)
                log.info("缓存改名（旧格式 → 市场前缀）: %s → %s", path.name, target.name)
            except OSError as exc:  # pragma: no cover
                log.warning("缓存改名失败 %s: %s", path, exc)

    def path_for(self, symbol: str) -> Path:
        inst = parse_instrument(symbol)
        return self.root / f"{inst.market.value}_{_encode_code(inst.code)}_{self.adjust or 'raw'}.parquet"

    def has_cache(self, symbol: str) -> bool:
        return self.path_for(symbol).exists()

    def cached_symbols(self) -> list[str]:
        out = []
        for path in self.root.glob("*.parquet"):
            inst = self._parse_cache_name(path)
            if inst is not None:
                out.append(inst.id)
        return sorted(set(out))

    # ------------------------------------------------------------------ #
    def get(
        self,
        symbol: str,
        start: date | None = None,
        end: date | None = None,
        *,
        refresh: bool = False,
    ) -> pd.DataFrame:
        """取 ``[start, end]`` 日线；缓存命中则不联网。"""
        inst = parse_instrument(symbol)
        start = start or date(2015, 1, 1)
        end = end or date.today()
        if start > end:
            raise ValueError(f"start({start}) 晚于 end({end})")

        with self._lock:
            cached = None if refresh else self._load(inst)
            if cached is not None and self._covers(cached, start, end):
                return self._slice(cached, start, end)

            frame = self._fetch_with_fallback(inst, start, end)
            if frame is None:
                if cached is not None:
                    log.warning("%s 刷新失败，使用过期缓存（截止 %s）", inst.id, cached["date"].max())
                    return self._slice(cached, start, end)
                frame = self._seed_from_legacy(inst)
                if frame is None:
                    raise DataError(f"无法获取 {inst.id} 的行情数据，且本地无缓存")

            self._save(inst, frame)
            return self._slice(frame, start, end)

    # ------------------------------------------------------------------ #
    def _load(self, inst: Instrument) -> pd.DataFrame | None:
        path = self.path_for(inst.id)
        if not path.exists():
            return None
        try:
            frame = pd.read_parquet(path)
        except Exception as exc:  # noqa: BLE001
            log.warning("缓存损坏，忽略 %s: %s", path, exc)
            return None
        if "date" not in frame.columns:
            return None
        frame["date"] = pd.to_datetime(frame["date"])
        return frame

    def _save(self, inst: Instrument, frame: pd.DataFrame) -> None:
        path = self.path_for(inst.id)
        tmp = path.with_suffix(".tmp.parquet")
        frame.to_parquet(tmp, index=False)
        tmp.replace(path)

    @staticmethod
    def _covers(frame: pd.DataFrame, start: date, end: date) -> bool:
        if len(frame) == 0:
            return False
        lo = frame["date"].min().date()
        hi = frame["date"].max().date()
        # 缓存最后一天可能因为当天还没收盘而不含今日，留 3 天缓冲
        return lo <= start and hi >= (end - timedelta(days=3))

    @staticmethod
    def _slice(frame: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
        mask = (frame["date"].dt.date >= start) & (frame["date"].dt.date <= end)
        out = frame.loc[mask].reset_index(drop=True)
        if len(out) == 0:
            raise DataNotFound(f"区间 {start}~{end} 无行情数据")
        return out

    def _fetch_with_fallback(self, inst: Instrument, start: date, end: date) -> pd.DataFrame | None:
        sources: list[DataProvider] = self._ordered_sources(inst.market.value)
        errors: list[str] = []
        for source in sources:
            try:
                frame = source.daily(inst.id, start, end, adjust=self.adjust)
                if frame is not None and len(frame) > 0:
                    log.debug("%s 数据来自 %s（%d 行）", inst.id, source.name, len(frame))
                    return frame
            except Exception as exc:  # noqa: BLE001 - 降级链继续
                errors.append(f"{source.name}: {exc}")
                log.warning("数据源 %s 获取 %s 失败: %s", source.name, inst.id, exc)
        if errors:
            log.error("所有数据源均失败（%s）：%s", inst.id, " | ".join(errors))
        return None

    def _ordered_sources(self, market: str) -> list[DataProvider]:
        """按市场排序数据源：声明覆盖该市场的排最前，通用源次之，其余最后。

        ``CRYPTO:`` 标的必须由 crypto Provider 处理——若直接交给股票数据源
        （akshare 会把非 CN 标的当港股），轻则失败，重则拿到错误数据。
        """
        key = (market or "").strip().upper()

        def rank(provider: DataProvider) -> int:
            markets = tuple(getattr(provider, "markets", ()) or ())
            if key and key in markets:
                return 0
            if not markets:
                return 1
            return 2

        return sorted([self.provider, *self.fallbacks], key=rank)

    def _seed_from_legacy(self, inst: Instrument) -> pd.DataFrame | None:
        """从旧版 CSV 目录导入一次，避免升级后重复下载全量历史（仅 A 股）。"""
        if inst.market is not Market.CN:
            return None
        for directory in self.legacy_dirs:
            candidate = directory / f"{inst.code}.csv"
            if not candidate.exists():
                continue
            try:
                from .base import normalize_frame

                frame = normalize_frame(pd.read_csv(candidate), symbol=inst.id)
                log.info("从旧缓存导入 %s（%d 行）", candidate, len(frame))
                return frame
            except Exception as exc:  # noqa: BLE001
                log.warning("导入旧缓存失败 %s: %s", candidate, exc)
        return None

    # ------------------------------------------------------------------ #
    def refresh_many(self, symbols: Iterable[str], start: date, end: date) -> dict[str, int]:
        """批量刷新（供后台任务/CLI 使用），返回每个标的的行数。"""
        result: dict[str, int] = {}
        for symbol in symbols:
            try:
                inst = parse_instrument(symbol)
                frame = self.get(inst.id, start, end, refresh=True)
                result[inst.id] = len(frame)
            except Exception as exc:  # noqa: BLE001
                log.error("刷新 %s 失败: %s", symbol, exc)
                result[str(symbol)] = 0
        return result

    def stats(self) -> list[dict]:
        """缓存概览，前端"数据管理"页用。"""
        out = []
        for path in sorted(self.root.glob("*.parquet")):
            inst = self._parse_cache_name(path)
            if inst is None:
                continue
            try:
                frame = pd.read_parquet(path, columns=["date"])
                out.append(
                    {
                        "symbol": inst.id,
                        "code": inst.code,
                        "market": inst.market.value,
                        "file": path.name,
                        "rows": len(frame),
                        "start": frame["date"].min().date().isoformat() if len(frame) else None,
                        "end": frame["date"].max().date().isoformat() if len(frame) else None,
                        "size_kb": round(path.stat().st_size / 1024, 1),
                    }
                )
            except Exception:  # noqa: BLE001
                continue
        return out

    def minute_bars(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        *,
        freq: str = "1m",
        refresh: bool = False,
    ) -> pd.DataFrame:
        """分钟 K 线：按 (标的, freq) 缓存到 Parquet，命中区间则不联网。

        缓存文件如 ``CRYPTO_BTC_USDT_1m.parquet``；每次只增量补齐缺失区间。
        """
        inst = parse_instrument(symbol)
        if freq not in ("1m", "5m", "15m", "30m", "60m"):
            raise ValueError(f"不支持的分钟周期: {freq}")
        if start >= end:
            raise ValueError(f"start({start}) 晚于 end({end})")
        safe = inst.id.replace("/", "-").replace(":", "_")
        path = self.root / f"{safe}_{freq}.parquet"
        providers = [self.provider, *self.fallbacks]
        provider = next(
            (item for item in providers if hasattr(item, "intraday_range")),
            None,
        )
        if provider is None:
            raise DataError("没有支持分钟历史的数据源")

        with self._lock:
            cached: pd.DataFrame | None = None
            if not refresh and path.exists():
                try:
                    cached = pd.read_parquet(path)
                except Exception as exc:  # noqa: BLE001
                    log.warning("分钟缓存损坏，忽略 %s: %s", path, exc)

            if cached is not None and len(cached):
                cached_start = pd.Timestamp(cached["date"].min())
                cached_end = pd.Timestamp(cached["date"].max())
                wanted = pd.Timestamp(start)
                if wanted >= cached_start and pd.Timestamp(end) <= cached_end + self._freq_delta(freq):
                    out = cached[
                        (cached["date"] >= pd.Timestamp(start)) & (cached["date"] < pd.Timestamp(end))
                    ]
                    return out.reset_index(drop=True)

                # 增量补齐：只拉缓存缺口
                frames = [cached]
                if wanted < cached_start:
                    gap_end = min(cached_start, pd.Timestamp(end))
                    frames.insert(
                        0, provider.intraday_range(inst.id, start, gap_end.to_pydatetime(), freq=freq)
                    )
                if pd.Timestamp(end) > cached_end + self._freq_delta(freq):
                    gap_start = max(cached_end, pd.Timestamp(start))
                    frames.append(
                        provider.intraday_range(
                            inst.id,
                            gap_start.to_pydatetime(),
                            end,
                            freq=freq,
                        )
                    )
                merged = (
                    pd.concat(frames, ignore_index=True).drop_duplicates(subset="date").sort_values("date")
                )
                merged.to_parquet(path, index=False)
                out = merged[(merged["date"] >= pd.Timestamp(start)) & (merged["date"] < pd.Timestamp(end))]
                if out.empty:
                    raise DataNotFound(f"{inst.id} 区间 {start}~{end} 无 {freq} 数据")
                return out.reset_index(drop=True)

            frame = provider.intraday_range(inst.id, start, end, freq=freq)
            frame.to_parquet(path, index=False)
            return frame.reset_index(drop=True)

    @staticmethod
    def _freq_delta(freq: str) -> pd.Timedelta:
        minutes = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}[freq]
        return pd.Timedelta(minutes=minutes)


class MarketDataService:
    """数据层门面：引擎与 API 都通过它取数，屏蔽缓存/降级细节。"""

    # 各市场实时行情源能承受的最快拉取间隔（秒）。
    #
    # 这不是"性能参数"，而是**数据源的真实上限**：比它更快地请求，要么命中同一份
    # 缓存（拿到的是旧价，刷新名快实慢），要么被接口限流/封禁。
    #
    # * CRYPTO：交易所 REST 限流宽松（Gate 约 10~30 次/秒），0.2s 稳定；
    # * A 股 / 港股 / 美股：腾讯、新浪、东财都是公开免费接口，1s 已经是它们
    #   能长期承受的节奏，再快会开始返回空数据。
    FASTEST_QUOTE_TTL: dict[str, float] = {
        "CRYPTO": 0.2,
        "CN": 1.0,
        "HK": 1.0,
        "US": 1.0,
    }

    def __init__(
        self,
        store: DataStore,
        provider: DataProvider | None = None,
        *,
        quote_ttl: float = 3.0,
    ) -> None:
        self.store = store
        self.provider = provider or store.provider
        self.quote_ttl = max(0.0, float(quote_ttl))
        self._info_cache: dict[str, SymbolInfo] = {}
        # 实时快照：短 TTL 抵挡轮询风暴；数据源全挂时回退最近一次成功值
        self._snap_lock = threading.Lock()
        self._snap: dict[str, RealtimeQuote] = {}
        self._snap_ts = 0.0
        self._snap_note = ""
        self._last_good: dict[str, RealtimeQuote] = {}
        # 排行榜缓存：(市场, 排序, 方向, 周期) → (时间戳, 榜单, 空榜原因)
        self._rank_cache: dict[tuple[str, str, str, str], tuple[float, list[RealtimeQuote], str]] = {}
        self._rank_lock = threading.Lock()
        self._index_cache: tuple[float, list[dict]] | None = None

    def bars(self, symbol: str, start: date, end: date, *, refresh: bool = False) -> pd.DataFrame:
        return self.store.get(symbol, start, end, refresh=refresh)

    def provider_for_market(self, market: str) -> DataProvider:
        """该市场实际使用的数据源（用于响应里的 source 标注）。"""
        return self._provider_for(market)

    def minute_bars(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        *,
        freq: str = "1m",
        refresh: bool = False,
    ) -> pd.DataFrame:
        """分钟 K 线（带缓存），按市场分派；引擎分钟级模式用。"""
        inst = parse_instrument(symbol)
        provider = self._provider_for(inst.market.value)
        if not hasattr(provider, "intraday_range"):
            raise DataError(f"{provider.name} 不支持分钟历史数据")
        return self.store.minute_bars(symbol, start, end, freq=freq, refresh=refresh)

    def intraday(self, symbol: str, *, freq: str = "5m", limit: int = 240) -> pd.DataFrame:
        """分钟 K 线（今日/本周视图），按市场分派到对应数据源。"""
        inst = parse_instrument(symbol)
        provider = self._provider_for(inst.market.value)
        return provider.intraday(inst.id, freq=freq, limit=limit)

    # ------------------------------------------------------------------ #
    # 按市场路由到对应数据源
    # ------------------------------------------------------------------ #
    def _all_providers(self) -> list[DataProvider]:
        if self.store is None:  # 单测里可以直接构造只有单个数据源的门面
            return [self.provider]
        return [self.store.provider, *self.store.fallbacks]

    def _provider_for(self, market: str | None) -> DataProvider:
        """选取覆盖该市场的数据源；未声明/未知市场退回主数据源。"""
        key = (market or "").strip().upper()
        if key:
            for provider in self._all_providers():
                if key in tuple(getattr(provider, "markets", ()) or ()):
                    return provider
        return self.provider

    def snapshot(
        self, symbols: Iterable[str], *, ttl: float | None = None
    ) -> tuple[dict[str, RealtimeQuote], str]:
        """实时富快照（含名称/涨跌/量额），按市场分派到对应数据源。

        返回 ``(quotes, note)``：``ttl`` 秒内复用上一次结果（缺省取
        ``quote_ttl``，可配置）；数据源失败时回退最近一次成功值并标记 ``stale``。
        """
        ttl = self.quote_ttl if ttl is None else ttl
        ids: list[str] = []
        markets: dict[str, str] = {}
        for s in symbols:
            text = str(s).strip()
            if not text:
                continue
            inst = try_parse(text)
            if inst is not None and inst.id not in ids:
                ids.append(inst.id)
                markets[inst.id] = inst.market.value
        if not ids:
            return {}, ""
        now = time.monotonic()
        with self._snap_lock:
            if self._snap and (now - self._snap_ts) < ttl:
                hit = {code: self._snap[code] for code in ids if code in self._snap}
                if hit:
                    return hit, self._snap_note

        groups: dict[str, list[str]] = {}
        for code in ids:
            groups.setdefault(markets.get(code, ""), []).append(code)

        quotes: dict[str, RealtimeQuote] = {}
        notes: list[str] = []
        for market, codes in groups.items():
            provider = self._provider_for(market)
            try:
                quotes.update(provider.snapshot(codes))
            except NotImplementedError:
                notes.append(f"{market or '未知'} 市场数据源不支持实时行情")
            except Exception as exc:  # noqa: BLE001 - 单市场失败不影响其他市场
                log.warning("实时行情获取失败（%s）: %s", market or "未知", exc)
                notes.append(f"{market or '未知'} 市场实时行情暂不可用")

        with self._snap_lock:
            if quotes:
                self._snap = quotes
                self._snap_ts = now
                self._last_good.update(quotes)
            missing = [code for code in ids if code not in quotes]
            stale_used = False
            if missing:
                fallback = {
                    code: replace(self._last_good[code], stale=True)
                    for code in missing
                    if code in self._last_good
                }
                stale_used = bool(fallback)
                quotes.update(fallback)
            if stale_used:
                self._snap_note = "实时源暂时不可用，展示最近一次成功的快照"
            elif notes:
                self._snap_note = "；".join(notes)
            elif missing:
                self._snap_note = f"{len(missing)} 个标的未返回行情"
            else:
                self._snap_note = ""
            return quotes, self._snap_note

    def realtime(self, symbols: Iterable[str], *, ttl: float | None = None) -> dict[str, float]:
        """仅现价（引擎 live 模式用），共享同一份 TTL 快照。

        ``ttl`` 显式传入时用它代替默认的 ``quote_ttl``：引擎需要"最快刷新"
        时传本市场的 :attr:`FASTEST_QUOTE_TTL`，而不是全局的宽松值 ——
        否则决策循环跑到 50ms，读到的还是 3 秒前缓存下来的价格。
        """
        quotes, _ = self.snapshot(symbols, ttl=ttl)
        return {code: quote.price for code, quote in quotes.items() if quote.price > 0}

    def fastest_quote_ttl(self, market: str | None) -> float:
        """该市场数据源能承受的最快拉取间隔（秒）。

        返回 ``0`` 表示不做缓存（每次真请求），只应在已知数据源很强时使用。
        """
        key = (market or "").strip().upper()
        return float(self.FASTEST_QUOTE_TTL.get(key, 1.0))

    def search(self, keyword: str = "", limit: int = 50, *, market: str | None = None) -> list[SymbolInfo]:
        wanted = (market or "").strip().upper()
        if wanted:
            provider = self._provider_for(wanted)
            try:
                return provider.search(keyword, limit, market=market)
            except NotImplementedError:
                return self._cached_search(keyword, limit, market)
            except Exception as exc:  # noqa: BLE001
                log.warning("标的检索失败: %s", exc)
                return self._cached_search(keyword, limit, market)

        # 不限市场（ALL）：主源 + 各市场专用源一起查。
        # 之前只查主源（akshare），导致 BTC/ETH 等虚拟货币标的不出现在搜索结果里。
        out: list[SymbolInfo] = []
        seen: set[str] = set()
        providers = [self.provider]
        providers.extend(item for item in self._all_providers() if item.markets and item is not self.provider)
        for provider in providers:
            try:
                items = provider.search(keyword, limit, market=None)
            except NotImplementedError:
                continue
            except Exception as exc:  # noqa: BLE001 - 单个市场失败不影响其他市场
                log.warning("数据源 %s 检索失败: %s", provider.name, exc)
                continue
            for item in items:
                if item.symbol in seen:
                    continue
                seen.add(item.symbol)
                out.append(item)
                if len(out) >= limit:
                    return out
        if out:
            return out
        return self._cached_search(keyword, limit, market)

    def klines(self, symbol: str, *, interval: str = "1d", limit: int = 240) -> pd.DataFrame:
        """任意周期 K 线：分钟 / 日线 / 周线 / 月线（后两者由日线聚合）。"""
        from .aggregate import resample_ohlcv

        inst = parse_instrument(symbol)
        if interval in ("1m", "5m", "15m", "30m", "60m"):
            provider = self._provider_for(inst.market.value)
            return provider.intraday(inst.id, freq=interval, limit=limit)
        if interval == "1d":
            end = date.today()
            start = end - timedelta(days=max(30, int(limit * 1.8)))
            return self.bars(inst.id, start, end)
        if interval in ("1w", "1M"):
            end = date.today()
            span = int(limit * (9 if interval == "1w" else 34))
            start = end - timedelta(days=max(120, span))
            daily = self.bars(inst.id, start, end)
            aggregated = resample_ohlcv(daily, interval)
            return aggregated.tail(limit).reset_index(drop=True)
        raise ValueError(f"不支持的 K 线周期: {interval}")

    def indices(self, ttl: float = 5.0) -> list[dict]:
        """指数快照（5 秒缓存）；数据源失败时返回上一次结果，不清空卡片。"""
        now = time.monotonic()
        with self._rank_lock:
            hit = self._index_cache
            if hit and now - hit[0] < ttl:
                return hit[1]
        try:
            from .indices import fetch_indices

            items = [quote.to_dict() for quote in fetch_indices()]
        except Exception as exc:  # noqa: BLE001
            log.warning("指数行情获取失败: %s", exc)
            return self._index_cache[1] if self._index_cache else []
        if items:
            with self._rank_lock:
                self._index_cache = (now, items)
        return items

    def ranking(
        self,
        market: str = "CN",
        *,
        sort: str = "change_pct",
        order: str = "desc",
        limit: int = 20,
        period: str = "day",
        ttl: float | None = None,
    ) -> list[RealtimeQuote]:
        """市场排行榜（今日/本周/本月，按涨幅或成交额）。

        今日榜直接取数据源的实时排行；本周/本月榜对「当日成交额前 40 只」
        并发拉日线计算窗口涨幅（免费源没有全市场周/月涨幅字段）。
        数据源不支持时返回空列表；需要知道**为什么**是空的请用 ``ranking_ex``。
        """
        items, _note = self.ranking_ex(market, sort=sort, order=order, limit=limit, period=period, ttl=ttl)
        return items

    def ranking_ex(
        self,
        market: str = "CN",
        *,
        sort: str = "change_pct",
        order: str = "desc",
        limit: int = 20,
        period: str = "day",
        ttl: float | None = None,
    ) -> tuple[list[RealtimeQuote], str]:
        """排行榜 + 空榜原因。

        返回 ``(items, note)``。``note`` 只在拿不到数据时非空，并把三种原因分开：
        「数据源不支持」（配置问题，改 ``QUANT_DATA_PROVIDER`` 即可）、
        「数据源报错」（网络/限流，会自动重试）、「源返回空」（休市或源无数据）。

        此前三种情况都退化成同一句「数据源可能限流或休市」，导致把数据源配错
        伪装成休市——排查时看不到任何异常，只能靠读代码猜。
        """
        period = (period or "day").strip().lower()
        key = (str(market).strip().upper(), sort, order, period)
        default_ttl = {"day": 5.0, "week": 120.0, "month": 120.0}.get(period, 60.0)
        ttl = default_ttl if ttl is None else ttl
        now = time.monotonic()
        with self._rank_lock:
            hit = self._rank_cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1][:limit], hit[2]

        provider = self._provider_for(key[0])
        source = getattr(provider, "name", "未知数据源")
        try:
            if period == "day":
                items = provider.ranking(key[0], sort=sort, order=order, limit=max(limit, 50))
            else:
                items = self._window_ranking(key[0], sort, order, limit, period)
        except NotImplementedError:
            items = []
            note = f"{key[0]} 排行榜：当前数据源（{source}）不支持，请检查 QUANT_DATA_PROVIDER 配置"
            log.warning("排行榜数据源不支持（%s，provider=%s）", key[0], source)
        except Exception as exc:  # noqa: BLE001 - 排行榜是增强功能，失败不阻断行情页
            log.warning("排行榜获取失败（%s/%s）: %s", key[0], period, exc)
            items = []
            note = f"{key[0]} 排行榜获取失败（{type(exc).__name__}），稍后自动重试"
        else:
            note = "" if items else f"{key[0]} 数据源（{source}）未返回榜单，可能休市或限流"

        with self._rank_lock:
            self._rank_cache[key] = (now, items, note)
        return items[:limit], note

    def _window_ranking(
        self, market: str, sort: str, order: str, limit: int, period: str
    ) -> list[RealtimeQuote]:
        """本周/本月榜：候选集取「成交额前 30 + 涨幅前 15 + 跌幅前 15」的并集。

        免费源没有全市场周/月涨幅字段，逐只拉全市场日线不现实；用当日榜单的
        并集扩大覆盖（周/月大涨的票通常在某个时点出现在当日两端），
        接口 note 会说明样本口径。
        """
        from .ranking_windows import window_changes

        provider = self._provider_for(market)
        if market == "CRYPTO":
            # 交易所 REST 有限流（经代理单次约 1s），候选收窄到成交额前 8 只
            candidates = provider.ranking(market, sort="amount", order="desc", limit=8)
        else:
            merged: dict[str, RealtimeQuote] = {}
            for sort_key, direction, size in (
                ("amount", "desc", 30),
                ("change_pct", "desc", 15),
                ("change_pct", "asc", 15),
            ):
                try:
                    for quote in provider.ranking(market, sort=sort_key, order=direction, limit=size):
                        merged.setdefault(quote.symbol, quote)
                except Exception as exc:  # noqa: BLE001 - 单个榜单失败不影响其他
                    log.debug("候选榜单 %s/%s 失败: %s", sort_key, direction, exc)
            candidates = list(merged.values())
        if not candidates:
            return []

        if market == "CRYPTO":
            fetch = lambda symbol, start, end: provider.daily(symbol, start, end)  # noqa: E731
        else:
            from .providers.akshare_provider import sina_daily_cn, tencent_daily

            def fetch(symbol: str, start, end):  # type: ignore[misc]
                # 腾讯 A 股 fqkline 在容器内可能被风控（501），回退新浪
                try:
                    return tencent_daily(symbol, start, end)
                except Exception:  # noqa: BLE001
                    return sina_daily_cn(symbol, start, end)

        changes = window_changes([q.symbol for q in candidates], period, fetch, max_workers=6)
        for quote in candidates:
            pct = changes.get(quote.symbol)
            quote.change_pct = pct * 100.0 if pct is not None else None

        items = [q for q in candidates if q.change_pct is not None]
        if sort == "amount":
            items.sort(key=lambda q: q.amount or 0.0, reverse=order != "asc")
        elif sort == "change":
            items.sort(key=lambda q: q.change or 0.0, reverse=order != "asc")
        else:
            items.sort(key=lambda q: q.change_pct or 0.0, reverse=order != "asc")
        return items[: max(limit, 50)]

    def _cached_search(self, keyword: str, limit: int, market: str | None) -> list[SymbolInfo]:
        wanted = (market or "").strip().upper() or None
        out: list[SymbolInfo] = []
        for symbol in self.store.cached_symbols():
            inst = try_parse(symbol)
            if inst is None:
                continue
            if wanted and wanted not in ("ALL", "全部") and inst.market.value != wanted:
                continue
            if keyword and keyword.upper() not in inst.id.upper() and keyword.upper() not in inst.code:
                continue
            out.append(SymbolInfo(symbol=inst.id, market=inst.market.value))
            if len(out) >= limit:
                break
        return out

    def info(self, symbol: str) -> SymbolInfo:
        inst = parse_instrument(symbol)
        key = inst.id
        if key not in self._info_cache:
            provider = self._provider_for(inst.market.value)
            try:
                items = [
                    i
                    for i in provider.search(inst.code, limit=5, market=inst.market.value)
                    if i.symbol == key
                ]
                self._info_cache[key] = (
                    items[0] if items else SymbolInfo(symbol=key, market=inst.market.value)
                )
            except Exception:  # noqa: BLE001
                self._info_cache[key] = SymbolInfo(symbol=key, market=inst.market.value)
        return self._info_cache[key]


__all__ = ["DataStore", "MarketDataService"]
