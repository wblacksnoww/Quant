"""实盘引擎：真实时钟 + 交易所回报 + 真实下单。

与纸盘 live 模式的差别只有一个：**订单真的发到交易所**。
策略、风控、账户记账、事件推送仍然复用同一套组件，所以"回测 → 纸盘 → 实盘"
三段行为可以对照着看。

安全设计（三重闸门，缺一不可）：

1. 服务端配置 ``QUANT_ENABLE_LIVE_TRADING=true``（默认关闭）；
2. 适配器默认 ``sandbox=True`` 走测试网；真实资金必须显式关闭测试网；
3. 路由层要求创建时二次确认（``confirm_live``），并写审计。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from ..core.clock import CN_TZ, RealClock
from ..core.events import EventBus, EventRecorder, EventType
from ..core.portfolio import Account
from ..core.types import Bar, EngineStatus
from ..data.calendar import is_market_open
from ..data.store import MarketDataService
from ..execution.adapters.base import AdapterError, BrokerAdapter
from ..execution.cost import CostModel
from ..execution.live_broker import LiveBroker
from ..risk.base import RiskManager
from ..strategy.base import Strategy
from ..strategy.registry import get_strategy
from .base import FASTEST_REFRESH_SECONDS, BaseEngine, EngineConfig, EngineResult, RefreshPacer
from .live_frames import append_today_row, pull_minute_window, update_today_row, upsert_bucket_row
from .session import TradingSession, bar_from_frame

log = logging.getLogger(__name__)


@dataclass
class LiveOptions:
    # 日线轮询秒数。日线一根 bar 只有一个价，调快只会白占 CPU。
    poll_interval: float = 1.0
    # 分钟级同一根 bar 内的刷新间隔（秒）。0 表示"尽可能快"——由
    # FASTEST_REFRESH_SECONDS 限速，行情拉取再受数据源/适配器限流约束。
    refresh_interval: float = 0.0
    warmup_days: int = 120  # 启动时加载的历史 bar（指标预热）
    respect_market_hours: bool = True
    reconcile_interval: float = 300.0  # 对账间隔（秒）
    cancel_on_stop: bool = True
    # 价格没变化时自适应退避（默认开）：没有新信息时高频重算只是空转，
    # 一旦价格变动立即回到最快刷新。
    adaptive_backoff: bool = True
    backoff_max: float = 1.0


class LiveEngine(BaseEngine):
    """实盘交易引擎（阻塞运行，由 :class:`LiveRunner` 放到后台线程）。"""

    def __init__(
        self,
        config: EngineConfig,
        data: MarketDataService,
        adapter: BrokerAdapter,
        *,
        options: LiveOptions | None = None,
        bus: EventBus | None = None,
        recorder: Any = None,
        credential_id: int | None = None,
        news: Any = None,
    ) -> None:
        super().__init__(config)
        self.data = data
        self.adapter = adapter
        self.credential_id = credential_id
        self.news = news
        self._news_refresh_at = 0.0
        self.options = options or LiveOptions()
        self.bus = bus or EventBus(f"live:{config.run_id}")
        self.recorder = recorder
        self._recorder_events = EventRecorder(self.bus, limit=5000)
        self.status = EngineStatus.IDLE
        self.account: Account | None = None
        self.broker: LiveBroker | None = None
        self.session: TradingSession | None = None
        self.last_prices: dict[str, float] = {}
        self.last_error: str | None = None
        self.started_at: datetime | None = None
        self.reconcile_at: str | None = None
        self._last_reconcile = 0.0
        # 暂停：保留会话、持仓与策略进度，只是暂不推进
        self._paused = threading.Event()

    # ------------------------------------------------------------------ #
    def run(self) -> EngineResult:
        self.status = EngineStatus.PREPARING
        self.started_at = datetime.now(CN_TZ)
        started = time.monotonic()
        result = EngineResult(
            run_id=self.config.run_id,
            strategy_id=self.config.strategy_id,
            status="running",
            config=self._config_dict(),
            started_at=datetime.now(),
        )
        try:
            frames = self._load_frames()
            if not frames:
                raise RuntimeError("实盘启动失败：没有可用的历史行情（指标预热失败）")

            self.adapter.connect()
            session = self._build_session(frames)
            self.session = session
            snapshot = self.broker.bind_account(self.config.symbols, self.last_prices) if self.broker else {}
            self.bus.emit_log(
                f"实盘账户已绑定（{'测试网' if self.adapter.sandbox else '真实资金'}）："
                f"现金 {snapshot.get('cash', 0):.2f} {snapshot.get('currency', '')}",
                level="warning" if not self.adapter.sandbox else "info",
                source="live",
            )
            session.begin()
            self.status = EngineStatus.RUNNING
            self.bus.emit_status("running", "实盘已启动", source="live")

            self._run_live(frames, session)

            session.finish()
            self.status = EngineStatus.FINISHED if not self.cancelled else EngineStatus.STOPPED
            result.status = self.status.value
        except Exception as exc:  # noqa: BLE001
            log.exception("实盘运行失败")
            self.status = EngineStatus.FAILED
            self.last_error = f"{type(exc).__name__}: {exc}"
            result.status = "failed"
            result.error = self.last_error
            self.bus.emit_status("failed", self.last_error, source="live")
        finally:
            try:
                self.adapter.close()
            except Exception:  # noqa: BLE001
                log.exception("关闭实盘连接失败")
            result.finished_at = datetime.now()
            result.elapsed_seconds = time.monotonic() - started
            if self.session is not None:
                self._fill_result(result, self.session)
            self._recorder_events.close()
            if self.recorder is not None:
                try:
                    self.recorder.finalize(result)
                except Exception:  # noqa: BLE001
                    log.exception("实盘结果落库失败")
        return result

    # ------------------------------------------------------------------ #
    def _config_dict(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "strategy_id": cfg.strategy_id,
            "symbols": cfg.symbols,
            "initial_cash": cfg.initial_cash,
            "params": cfg.params,
            "cost": cfg.cost,
            "risk": cfg.risk,
            "mode": "live",
            "adapter": self.adapter.name,
            "sandbox": self.adapter.sandbox,
        }

    def _load_frames(self) -> dict[str, pd.DataFrame]:
        cfg = self.config
        frames: dict[str, pd.DataFrame] = {}
        for symbol in cfg.symbols:
            try:
                frame = self.data.bars(symbol, cfg.start, cfg.end)
            except Exception as exc:  # noqa: BLE001
                log.warning("实盘预热 %s 失败: %s", symbol, exc)
                continue
            if frame is not None and len(frame):
                frames[symbol] = frame.reset_index(drop=True)
                self.last_prices[symbol] = float(frame["close"].iloc[-1])
        return frames

    def _build_session(self, frames: dict[str, pd.DataFrame]) -> TradingSession:
        cfg = self.config
        cost = CostModel.for_market(cfg.market, cfg.cost)
        account = Account(cfg.initial_cash, name=cfg.run_id)
        broker = LiveBroker(
            account,
            self.adapter,
            self.bus,
            cost_model=cost,
            name=f"live:{cfg.run_id}",
            # 实盘默认开启意图覆盖：交易所没成交的旧单必须先撤再下新单，
            # 否则秒级刷新产生的过时意图会在交易所侧累积，按旧价格逐个成交。
            coalesce_pending=True,
        )
        risk = RiskManager.from_config(cfg.risk, bus=self.bus)
        strategy_cls: type[Strategy] = get_strategy(cfg.strategy_id)
        self.account = account
        self.broker = broker
        return TradingSession(
            strategy_cls=strategy_cls,
            strategy_params=cfg.params,
            account=account,
            broker=broker,
            risk=risk,
            clock=RealClock(),
            bus=self.bus,
            frames=frames,
            strategy_name=cfg.strategy_id,
            recorder=self.recorder,
            auto_end_of_day=False,  # 跨日才撤 DAY 单
            news=self.news,
            direction=cfg.direction,
            # 必须显式传：StrategyContext 靠它判断 bar 时间戳该按"日线收盘"
            # 还是"分钟原样"解释。漏传会恒为 1d，分钟级新闻 PIT 与事件窗口
            # 全部静默漂移（不报错，只是策略再也看不见当天的新闻）。
            bar_interval=cfg.bar_interval,
        )

    # ------------------------------------------------------------------ #
    def _run_live(self, frames: dict[str, pd.DataFrame], session: TradingSession) -> None:
        symbols = list(frames)
        live_frames = {s: frames[s].copy() for s in symbols}

        # 分钟级走独立循环：新分钟桶收线 → step（撮合一次），桶内 → refresh（只刷新决策）。
        # 早前这里没有分钟分支，bar_interval="1m" 会被静默降级成"一天一根、close
        # 每 poll 一次改写"的日线活 bar —— 策略以为自己在跑 1 分钟，实际每天一根 bar。
        if self.config.bar_interval != "1d":
            self._run_live_minute(symbols, live_frames, session)
            return

        current_day = None
        interval = max(FASTEST_REFRESH_SECONDS, float(self.options.poll_interval or 0.0))
        market = self.config.market

        while not self.cancelled:
            self._wait_if_paused()
            self._refresh_news()
            now = datetime.now(CN_TZ)
            today = now.date()

            if self.options.respect_market_hours and not is_market_open(market, now):
                self.bus.emit_status("idle", "非交易时段，等待开盘", source="live")
                self._sleep(30)
                continue

            # 1) 先同步交易所回报（成交/撤单/拒单），再让策略看到最新账户
            assert self.broker is not None
            self.broker.sync()
            self._maybe_reconcile()

            # 2) 行情：优先适配器报价，其次行情数据源
            prices = self._prices(symbols)
            if not prices:
                self.bus.emit_log("实时行情不可用，等待下一轮", level="warning", source="live")
                self._sleep(interval)
                continue

            # 3) 跨日：昨日 DAY 单撤单，追加今日活 bar
            if current_day != today:
                if current_day is not None:
                    self.broker.end_of_day()
                current_day = today
                for symbol in symbols:
                    live_frames[symbol] = append_today_row(live_frames[symbol], today, prices.get(symbol))
                session.set_frames(live_frames)

            bars: dict[str, Bar] = {}
            indexes: dict[str, int] = {}
            for symbol in symbols:
                price = prices.get(symbol)
                if not price:
                    continue
                live_frames[symbol] = update_today_row(live_frames[symbol], price)
                i = len(live_frames[symbol]) - 1
                bars[symbol] = bar_from_frame(live_frames[symbol], i, symbol)
                indexes[symbol] = i

            if bars:
                session.set_frames(live_frames)
                session.step(now, bars, indexes)
                self.last_prices = {s: b.close for s, b in bars.items()}
                if self.recorder is not None:
                    self.recorder.touch()

            self._sleep(interval)

    def _run_live_minute(
        self,
        symbols: list[str],
        live_frames: dict[str, pd.DataFrame],
        session: TradingSession,
    ) -> None:
        """分钟级实盘主循环。

        时间被切成分钟桶，每个桶只做一次 ``step``：那一刻 bar 已定型，
        撮合、权益快照、日终清理都发生在这一个点上。桶内其余时间走
        ``refresh``，策略照样每秒重算指标与止损，但不会产生新的撮合。

        这就是"刷新很快、但不是每次都要成交"的分工。反过来，如果每轮都
        ``step``，一根活 bar 会被撮合 ``60 / refresh_interval`` 次，而它的
        high/low 还在随刷新扩张 —— 限价单会在"之后才出现"的价格上成交。
        """
        pacer = RefreshPacer(
            base=max(FASTEST_REFRESH_SECONDS, float(self.options.refresh_interval or 0.0)),
            backoff_max=float(self.options.backoff_max),
            enabled=bool(self.options.adaptive_backoff),
        )
        market = self.config.market
        freq = self.config.bar_interval
        last_bucket: pd.Timestamp | None = None
        last_day: date | None = None
        prev_prices: dict[str, float] = {}

        def pace(current: dict[str, float]) -> float:
            """按"本轮价格有没有变"决定下一轮休眠多久，并记住本轮价格。"""
            nonlocal prev_prices
            changed = dict(current) != prev_prices
            prev_prices = dict(current)
            return pacer.sleep_for(changed)

        while not self.cancelled:
            self._wait_if_paused()
            self._refresh_news()
            now = datetime.now(CN_TZ)

            if self.options.respect_market_hours and not is_market_open(market, now):
                self.bus.emit_status("idle", "非交易时段，等待开盘", source="live")
                self._sleep(30)
                continue

            # 1) 先同步交易所回报，策略才能看到最新账户与成交
            assert self.broker is not None
            self.broker.sync()
            self._maybe_reconcile()

            prices = self._prices(symbols)
            if not prices:
                self.bus.emit_log("实时行情不可用，等待下一轮", level="warning", source="live")
                self._sleep(pacer.base)
                continue

            bucket = pd.Timestamp(now.replace(second=0, microsecond=0, tzinfo=None))
            new_bucket = bucket != last_bucket

            if new_bucket:
                last_bucket = bucket
                if last_day != now.date():
                    if last_day is not None:
                        self.broker.end_of_day()
                    last_day = now.date()
                # 把已收线的桶换成交易所正式分钟线（活 bar 的 open/volume 是拼的）
                pull_minute_window(self.data, live_frames, now, freq=freq)

            bars: dict[str, Bar] = {}
            indexes: dict[str, int] = {}
            for symbol in symbols:
                price = prices.get(symbol)
                if not price:
                    continue
                live_frames[symbol] = upsert_bucket_row(live_frames[symbol], bucket, float(price))
                i = len(live_frames[symbol]) - 1
                bars[symbol] = bar_from_frame(live_frames[symbol], i, symbol, freq=freq)
                indexes[symbol] = i

            if not bars:
                self._sleep(pacer.base)
                continue

            session.set_frames(live_frames)
            if new_bucket:
                session.step(now, bars, indexes)
            else:
                session.refresh(now, bars, indexes)

            self.last_prices = {s: b.close for s, b in bars.items()}
            if self.recorder is not None:
                self.recorder.touch()
            self._sleep(pace(prices))

    def _prices(self, symbols: list[str]) -> dict[str, float]:
        try:
            prices = self.adapter.quote(symbols)
        except NotImplementedError:
            prices = {}
        except Exception as exc:  # noqa: BLE001
            log.warning("适配器报价失败，回退行情源: %s", exc)
            prices = {}
        if not prices:
            try:
                # 与纸盘同一口径：按本市场数据源能承受的最快节奏拉取，
                # 而不是沿用 3 秒的全局快照缓存（否则刷新跑得再快也是旧价）。
                prices = self.data.realtime(
                    symbols, ttl=self.data.fastest_quote_ttl(self.config.market)
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("行情源实时价失败: %s", exc)
                prices = {}
        return {k: v for k, v in prices.items() if v and v > 0}

    def _maybe_reconcile(self) -> None:
        assert self.broker is not None
        now = time.monotonic()
        if now - self._last_reconcile < self.options.reconcile_interval:
            return
        self._last_reconcile = now
        try:
            report = self.broker.reconcile()
        except AdapterError as exc:
            self.bus.emit_log(f"对账失败: {exc}", level="warning", source="live")
            return
        self.reconcile_at = datetime.now(CN_TZ).isoformat(timespec="seconds")
        if not report["ok"]:
            log.warning("实盘对账差异 %s", report)

    def _refresh_news(self, interval: float = 60.0) -> None:
        if self.news is None or not hasattr(self.news, "refresh"):
            return
        now = time.monotonic()
        if now - self._news_refresh_at < interval:
            return
        self._news_refresh_at = now
        try:
            self.news.refresh()
        except Exception:  # noqa: BLE001
            log.warning("刷新新闻因子失败", exc_info=True)

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.cancelled or self._paused.is_set():
                return
            time.sleep(min(0.5, end - time.monotonic()))

    def _wait_if_paused(self) -> None:
        while self._paused.is_set() and not self.cancelled:
            time.sleep(0.1)

    # ------------------------------------------------------------------ #
    def _fill_result(self, result: EngineResult, session: TradingSession) -> None:
        from ..metrics.performance import average_exposure, compute, infer_periods_per_year

        curve = pd.DataFrame(session.equity_curve)
        if len(curve):
            equity = pd.Series(curve["total_equity"].to_numpy(), index=pd.to_datetime(curve["dt"]))
            result.metrics = compute(
                equity,
                trades=session.fills,
                initial_equity=self.config.initial_cash,
                rf_annual=self.config.risk_free_rate,
                exposure=average_exposure(curve),
                periods=infer_periods_per_year(equity, self.config.market, self.config.bar_interval),
            )
        result.equity_curve = session.equity_curve
        result.trades = [t.to_dict() for t in session.fills]
        result.orders = [o.to_dict() for o in session.orders]
        result.positions = [p.to_dict() for p in session.account.positions.values() if not p.is_flat]
        result.logs = [
            {"ts": e.ts.isoformat(), **e.payload}
            for e in self._recorder_events.events
            if e.type is EventType.LOG
        ]

    def pause(self) -> bool:
        """暂停推进（不结束会话，持仓/策略/进度保留）。"""
        if self.status is not EngineStatus.RUNNING:
            return False
        self._paused.set()
        self.bus.emit_status("paused", "实盘已暂停", source="live")
        return True

    def resume(self) -> bool:
        if not self._paused.is_set():
            return False
        self._paused.clear()
        self.bus.emit_status("running", "实盘已继续", source="live")
        return True

    def stop(self) -> None:
        self._paused.clear()
        self.cancel()
        self.status = EngineStatus.STOPPING

    def switch_strategy(
        self,
        strategy_id: str,
        params: dict[str, Any] | None = None,
        *,
        cancel_orders: bool = True,
    ) -> dict[str, Any]:
        """请求切换策略（下一轮 step 生效，默认撤销旧策略挂单）。"""
        if self.session is None or self.status is not EngineStatus.RUNNING:
            raise RuntimeError("实盘会话未在运行")
        strategy_cls = get_strategy(strategy_id)
        old_id = self.session.current_strategy_id
        self.session.request_switch(strategy_cls, params, cancel_orders=cancel_orders)
        return {
            "from": old_id,
            "to": strategy_id,
            "cancel_orders": cancel_orders,
            "pending": True,
        }

    def state(self) -> dict[str, Any]:
        account = self.account
        return {
            "run_id": self.config.run_id,
            "strategy_id": self.session.current_strategy_id if self.session else self.config.strategy_id,
            "symbols": self.config.symbols,
            "mode": "live",
            "adapter": self.adapter.name,
            "sandbox": self.adapter.sandbox,
            "credential_id": self.credential_id,
            "status": "paused"
            if self._paused.is_set() and self.status is EngineStatus.RUNNING
            else self.status.value,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "last_prices": self.last_prices,
            "cash": round(account.cash, 2) if account else 0.0,
            "frozen_cash": round(account.frozen_cash, 2) if account else 0.0,
            "equity": round(account.equity(), 2) if account else 0.0,
            "total_return": round(account.equity() / account.initial_cash - 1, 6)
            if account and account.initial_cash
            else 0.0,
            "positions": [p.to_dict() for p in account.holdings()] if account else [],
            "open_orders": [o.to_dict() for o in self.broker.open_orders] if self.broker else [],
            "recent_fills": [f.to_dict() for f in self.broker.fills[-50:]] if self.broker else [],
            "equity_curve": self.session.equity_curve[-500:] if self.session else [],
            "error": self.last_error,
            "steps": self.session.stats.steps if self.session else 0,
            "reconcile_at": self.reconcile_at,
        }


class LiveRunner:
    """在后台线程里跑一个 :class:`LiveEngine`。"""

    def __init__(self) -> None:
        self._engine: LiveEngine | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, engine: LiveEngine) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("已有实盘会话在运行，请先停止")
            self._engine = engine
            self._thread = threading.Thread(
                target=self._wrap, args=(engine,), name="live-engine", daemon=True
            )
            self._thread.start()

    def _wrap(self, engine: LiveEngine) -> None:
        try:
            engine.run()
        except Exception:  # noqa: BLE001
            log.exception("实盘线程异常退出")
        finally:
            with self._lock:
                self._thread = None

    def stop(self, timeout: float = 15.0) -> bool:
        with self._lock:
            engine = self._engine
            thread = self._thread
        if engine is None:
            return False
        engine.stop()
        if thread is not None:
            thread.join(timeout=timeout)
        return not (thread and thread.is_alive())

    @property
    def engine(self) -> LiveEngine | None:
        return self._engine

    def state(self) -> dict[str, Any] | None:
        engine = self._engine
        return engine.state() if engine else None


class LiveManager:
    """按（用户, 券商凭证）隔离的实盘会话池。

    **同一凭证（同一个真实资金账户）同时只允许一个会话**，避免两套策略各自
    从交易所读到同一份余额、重复下单、互相抢资金；同一用户的不同凭证可以并行。
    """

    def __init__(self) -> None:
        self._runners: dict[tuple[int, int], LiveRunner] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    def runner(self, user_id: int, credential_id: int | None = None) -> LiveRunner | None:
        with self._lock:
            if credential_id is not None:
                return self._runners.get((user_id, int(credential_id)))
            for (uid, _cid), runner in self._runners.items():
                if uid == user_id and runner.running:
                    return runner
            return None

    def running(self, user_id: int, credential_id: int | None = None) -> bool:
        if credential_id is not None:
            runner = self.runner(user_id, credential_id)
            return bool(runner and runner.running)
        return any(runner.running for (uid, _cid), runner in self._runners.items() if uid == user_id)

    def active_credentials(self, user_id: int) -> list[int]:
        """该用户当前在跑的凭证 id 列表（停止全部时用来逐个释放会话租约）。"""
        return sorted(
            cid for (uid, cid), runner in self._runners.items() if uid == user_id and runner.running
        )

    def start(self, user_id: int, credential_id: int, engine: LiveEngine) -> None:
        key = (user_id, int(credential_id))
        with self._lock:
            for stale in [k for k, runner in self._runners.items() if not runner.running]:
                self._runners.pop(stale, None)
            existing = self._runners.get(key)
            if existing is not None and existing.running:
                raise RuntimeError("该券商凭证已有实盘会话在运行，请先停止")
            runner = LiveRunner()
            self._runners[key] = runner
        runner.start(engine)

    def stop(self, user_id: int, credential_id: int | None = None, timeout: float = 15.0) -> int:
        """停止指定凭证的会话；不传 ``credential_id`` 时停止该用户全部实盘会话。"""
        with self._lock:
            keys = [
                k
                for k, runner in self._runners.items()
                if k[0] == user_id
                and (credential_id is None or k[1] == int(credential_id))
                and runner.running
            ]
            targets = [(k, self._runners[k]) for k in keys]
        stopped = 0
        for key, runner in targets:
            try:
                if runner.stop(timeout=timeout):
                    stopped += 1
            except Exception:  # noqa: BLE001
                log.exception("停止用户 %s 的实盘会话（凭证 %s）失败", key[0], key[1])
        with self._lock:
            for key, _ in targets:
                self._runners.pop(key, None)
        return stopped

    def engine(self, user_id: int, credential_id: int | None = None) -> LiveEngine | None:
        runner = self.runner(user_id, credential_id)
        return runner.engine if runner is not None else None

    def state(self, user_id: int, credential_id: int | None = None) -> dict[str, Any] | None:
        runner = self.runner(user_id, credential_id)
        return runner.state() if runner is not None else None

    def pause(self, user_id: int, credential_id: int | None = None) -> bool:
        engine = self.engine(user_id, credential_id)
        return bool(engine and engine.pause())

    def resume(self, user_id: int, credential_id: int | None = None) -> bool:
        engine = self.engine(user_id, credential_id)
        return bool(engine and engine.resume())

    def all_sessions(self) -> list[tuple[int, int, str, LiveRunner]]:
        """本实例持有的全部实盘会话（协调器心跳用）。"""
        with self._lock:
            items = list(self._runners.items())
        out: list[tuple[int, int, str, LiveRunner]] = []
        for (user_id, credential_id), runner in items:
            engine = runner.engine
            if engine is None:
                continue
            out.append((user_id, credential_id, engine.config.run_id, runner))
        return out

    def sessions(self, user_id: int) -> list[dict[str, Any]]:
        """运行中的实盘会话列表（每个凭证最多一个）。"""
        out: list[dict[str, Any]] = []
        with self._lock:
            items = [
                runner for (uid, _cid), runner in self._runners.items() if uid == user_id and runner.running
            ]
        for runner in items:
            state = runner.state()
            if state:
                out.append(state)
        return out

    @property
    def active_users(self) -> list[int]:
        with self._lock:
            return sorted({uid for (uid, _cid), runner in self._runners.items() if runner.running})

    def stop_all(self, timeout: float = 15.0) -> None:
        with self._lock:
            users = sorted({uid for (uid, _cid) in self._runners})
        for user_id in users:
            try:
                self.stop(user_id, timeout=timeout)
            except Exception:  # noqa: BLE001
                log.exception("停止用户 %s 的实盘会话失败", user_id)


__all__ = ["LiveEngine", "LiveManager", "LiveOptions", "LiveRunner"]
