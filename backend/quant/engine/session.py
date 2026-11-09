"""交易会话：回测与纸盘**共用的那一段代码**。

一次 ``step`` 的完整顺序（顺序本身就是防止未来函数的关键）::

    1. 新交易日？→ T+1 解冻
    2. 撮合上一交易日收盘后下达的订单（用当日 bar 的开盘/区间）
    3. 按收盘价重估持仓 → 记录权益快照
    4. 风控下单前检查（在 StrategyContext.submit 内部）
    5. 调用策略 on_bars，产生下一交易日的订单
    6. 日终：未成交的 DAY 单过期

**策略在第 5 步看到的是当日收盘数据，它下的单最早在第 2 步（次日开盘）成交。**
这条纪律比任何参数优化都重要。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

import pandas as pd

from ..core.clock import Clock
from ..core.events import EventBus
from ..core.portfolio import Account
from ..core.types import AccountSnapshot, Bar, Fill, Order, Side
from ..execution.broker import Broker
from ..risk.base import RiskManager
from ..strategy.base import Strategy, StrategyContext


@runtime_checkable
class RunRecorderProtocol(Protocol):
    """运行记录器接口（由存储层实现，引擎只依赖抽象，便于单测替换）。"""

    def record_equity(self, snapshot: AccountSnapshot) -> None: ...

    def record_fill(self, fill: Fill) -> None: ...

    def record_order(self, order: Order) -> None: ...

    def record_log(self, message: str, level: str = "info") -> None: ...


log = logging.getLogger(__name__)


def bar_from_frame(frame: pd.DataFrame, index: int, symbol: str, *, freq: str = "1d") -> Bar:
    """从标准化 DataFrame 的第 ``index`` 行构造 Bar。

    ``freq`` 必须由调用方按实际周期传入，它不是装饰性字段：
    :mod:`quant.strategy.custom` 的 ``_bar_moment()`` 靠它判断时间戳该按
    「日线收盘」还是「分钟原样」解释，新闻 PIT 与事件窗口都依赖这个判断。
    早前这里固定不传，分钟级 bar 被当成日线，新闻因子的 ``as_of`` 会整体
    漂移到当天 00:00 —— 静默错，不报错，只是策略再也看不见当天的新闻。
    """
    row = frame.iloc[index]
    prev_close = row.get("prev_close")
    limit_up = row.get("limit_up")
    limit_down = row.get("limit_down")
    return Bar(
        symbol=symbol,
        dt=pd.Timestamp(row["date"]).to_pydatetime(),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        close=float(row["close"]),
        volume=float(row.get("volume", 0) or 0),
        amount=float(row.get("amount", 0) or 0),
        prev_close=_opt(prev_close),
        limit_up=_opt(limit_up),
        limit_down=_opt(limit_down),
        freq=freq,
    )


def _opt(value: Any) -> float | None:
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class SessionStats:
    steps: int = 0
    refreshes: int = 0
    orders: int = 0
    rejected: int = 0
    fills: int = 0
    carry_charged: float = 0.0  # 累计持仓费（正 = 净支出）
    started_at: datetime | None = None
    finished_at: datetime | None = None


class TradingSession:
    """持有账户、券商、风控、策略，并驱动它们按统一的时序运行。"""

    def __init__(
        self,
        *,
        strategy_cls: type[Strategy],
        strategy_params: Mapping[str, Any] | None,
        account: Account,
        broker: Broker,
        risk: RiskManager | None,
        clock: Clock,
        bus: EventBus,
        frames: Mapping[str, pd.DataFrame],
        strategy_name: str = "",
        recorder: RunRecorderProtocol | None = None,
        auto_end_of_day: bool = True,
        news: Any = None,
        direction: str = "long",
        event_calendar: Any = None,
        bar_interval: str = "1d",
        equity_sample_seconds: float = 60.0,
    ) -> None:
        self.account = account
        self.broker = broker
        self.risk = risk
        self.clock = clock
        self.bus = bus
        self.frames = dict(frames)
        self.recorder = recorder
        self.auto_end_of_day = auto_end_of_day
        self.stats = SessionStats()

        self.ctx = StrategyContext(
            account=account,
            broker=broker,
            clock=clock,
            frames=self.frames,
            bus=bus,
            strategy_name=strategy_name or strategy_cls.strategy_id,
            risk=risk,
            news=news,
            direction=direction,
            event_calendar=event_calendar,
            bar_interval=bar_interval,
        )
        # 构造期 StrategyContext 会把 frames 再拷一次，两份 dict 就此分家。
        # 显式建立共享引用：会话与策略读同一份行情，任一侧原地追加新 bar
        # 另一侧立刻可见。若各自赋值两份 dict，策略的 history() 会读到旧
        # 数据（动量轮动 rebalance 停滞、双均线 history(n) 越界返回空）。
        self.ctx.set_frames(self.frames)
        self.strategy = strategy_cls(self.ctx, strategy_params)
        self.equity_curve: list[dict[str, Any]] = []
        self._last_session_date = None
        self._order_states: dict[str, str] = {}
        self._warmup_snapshot: tuple[int, dict[str, str]] | None = None
        self._pending_switch: tuple[type[Strategy], dict[str, Any], bool] | None = None
        # 权益曲线采样间隔（秒）：refresh 是秒级的，若每次都 append，跑一天就有
        # 几万个点，绩效口径与年化周期数会被彻底带偏。0 表示每次刷新都采样。
        self.equity_sample_seconds = max(0.0, float(equity_sample_seconds))
        self._last_equity_sample_at: datetime | None = None
        # 持仓费按「实际经过的时间 × 当时名义价值」计提，因此需要记住上一次
        # 计提的时刻；拿不到成本模型（自定义 Broker）就整体关闭这项。
        self._carry_model = getattr(broker, "cost_model", None)
        self._last_carry_at: datetime | None = None

    # ------------------------------------------------------------------ #
    def set_frames(self, frames: Mapping[str, pd.DataFrame]) -> None:
        """整体替换行情映射并**原子同步**到策略上下文。

        纸盘/实盘逐 bar 追加数据时统一走这里，不要手写两行赋值::

            session.frames = live_frames
            session.ctx._frames = live_frames   # 漏掉这行 = 策略读旧行情

        替换后 ``session.frames is session.ctx._frames`` 恒为 True，之后即便
        调用方只做 ``session.frames[sym] = df`` 原地修改，策略侧也能立即看到。
        """
        live = dict(frames)
        self.frames = live
        self.ctx.set_frames(live)

    def begin(self) -> None:
        self.stats.started_at = datetime.now()
        self.bus.emit_status("running", "行情开始", source=self.strategy.strategy_id)
        self.strategy.on_start()

    def warm_up(self, drive: Callable[[], None]) -> None:
        """执行指标预热段：推进行情但不允许成交、不记录权益。

        ``drive`` 负责把预热区间的 bar 逐个喂给 ``step``。这里把 ctx 的
        ``warmup`` 打开，``StrategyContext.submit`` 会拒掉这段时间的所有委托；
        同时清掉预热产生的权益曲线与统计，让回测结果只剩真实交易区间。

        为什么要这样做：指标（SMA/RSI 等）用 ``min_periods=period``，
        区间起点前 ``period-1`` 根是 NaN，金叉/死叉检测不到。若不预热，
        "同参数同策略、只把起始日改晚一周"就会一笔都不成交 —— 用户会以为
        策略失效。实盘侧本来就有 warmup_days，回测缺这层两边对不上。
        """
        self.ctx.warmup = True
        self._warmup_snapshot = (len(self.equity_curve), dict(self._order_states))
        try:
            drive()
        finally:
            self.ctx.warmup = False
        # 丢掉预热段产生的曲线点与订单状态记录，避免混进绩效
        keep = self._warmup_snapshot[0]
        del self.equity_curve[keep:]
        self._order_states = self._warmup_snapshot[1]
        self.stats.steps = 0
        self._warmup_snapshot = None
        # 预热结束时账户可能已有仓位（不应发生，防御性清掉）
        for order in list(self.broker.all_orders):
            if order.status in ("new", "submitted", "partial"):
                self.broker.cancel(order.id)

    @property
    def current_strategy_id(self) -> str:
        return self.strategy.strategy_id

    def request_switch(
        self,
        strategy_cls: type[Strategy],
        params: Mapping[str, Any] | None = None,
        *,
        cancel_orders: bool = True,
    ) -> None:
        """请求在**下一轮 step 开始时**切换策略。

        只做一次属性赋值，HTTP 线程可以安全调用；真正的替换发生在引擎线程，
        避免与 ``on_bars`` 并发修改策略实例。
        """
        self._pending_switch = (strategy_cls, dict(params or {}), bool(cancel_orders))

    def _apply_pending_switch(self) -> None:
        pending = self._pending_switch
        if pending is None:
            return
        self._pending_switch = None
        strategy_cls, params, cancel_orders = pending
        old = self.strategy
        old_id = old.strategy_id
        try:
            old.on_stop()
        except Exception:  # noqa: BLE001 - 旧策略清理失败不应阻断切换
            log.exception("旧策略 on_stop 异常 %s", old_id)

        cancelled = 0
        if cancel_orders:
            for order in list(self.broker.open_orders):
                if order.strategy == old_id and self.broker.cancel(order.id):
                    cancelled += 1

        new_strategy = strategy_cls(self.ctx, params)
        self.ctx.strategy_name = new_strategy.strategy_id
        self.strategy = new_strategy
        try:
            new_strategy.on_start()
        except Exception:  # noqa: BLE001
            log.exception("新策略 on_start 异常 %s", new_strategy.strategy_id)

        suffix = f"（已撤销旧挂单 {cancelled} 笔）" if cancelled else ""
        self.bus.emit_log(f"策略切换：{old_id} → {new_strategy.strategy_id}{suffix}", source="session")
        self.bus.emit_status(
            "running", f"策略已切换为 {new_strategy.strategy_id}", source=new_strategy.strategy_id
        )

    def step(
        self,
        moment: datetime,
        bars: Mapping[str, Bar],
        indexes: Mapping[str, int] | None = None,
    ) -> AccountSnapshot:
        """推进一个时间步。``bars`` 可以只有一个标的（纸盘），也可以是多标的（回测）。"""
        self.stats.steps += 1
        self._apply_pending_switch()
        setter = getattr(self.clock, "set", None)
        if callable(setter):
            setter(moment)

        today = moment.date()
        if self._last_session_date != today:
            self._last_session_date = today
            self.account.on_new_session()  # T+1 解冻

        # 1) 撮合昨日订单（实盘由交易所回报驱动，on_bar 只交付已同步到的成交）
        for bar in bars.values():
            fills = self.broker.on_bar(bar) or []
            for fill in fills:
                self.strategy.on_fill(fill)
            self.bus.emit_bar(bar, source=self.strategy.strategy_id)
        self._notify_orders()

        # 2) 收盘重估 + 权益快照
        for bar in bars.values():
            self.account.mark_price(bar.symbol, bar.close)
        # bar 收线后以收盘价作为最新报价：refresh 期间写入的临时报价到此失效，
        # 避免下一轮刷新之前 price() 还停在上一个 tick 上。
        self.ctx.set_quotes({bar.symbol: bar.close for bar in bars.values()}, moment)
        # 持仓费：加密永续的资金费率 / 借币费。必须在重估之后、快照之前，
        # 否则权益曲线里看不到这笔成本。
        self._accrue_carry(moment)
        snapshot = self.account.snapshot(moment)
        self._last_equity_sample_at = moment
        self.equity_curve.append(snapshot.to_dict())
        self.bus.emit_account(snapshot, source=self.strategy.strategy_id)

        # 3) 策略决策
        if indexes:
            self.ctx.seek_all(indexes, moment)
        self.strategy.on_bars(bars)

        # 4) 日终清理（实时模式由引擎在真正跨日时调用，避免每轮轮询撤掉当日挂单）
        if self.auto_end_of_day:
            # 传行情时刻：回测几秒内跑完几年，用墙钟会让 GTC 寿命判断完全失真
            eod = getattr(self.broker, "end_of_day", None)
            if callable(eod):
                try:
                    eod(moment)
                except TypeError:  # 兼容不接受参数的实现（如 LiveBroker）
                    eod()
        self._notify_orders()
        self._sync_stats()
        if self.recorder is not None:
            self.recorder.record_equity(snapshot)
        return snapshot

    def refresh(
        self,
        moment: datetime,
        bars: Mapping[str, Bar],
        indexes: Mapping[str, int] | None = None,
    ) -> AccountSnapshot | None:
        """高频刷新：让策略看到"此刻"，但不产生新的撮合。

        与 :meth:`step` 的分工，就是「刷新很快 ≠ 每次都要成交」的实现：

        * :meth:`step` —— bar 收线时调用一次：撮合已挂单、记权益、跑完整决策、日终清理；
        * ``refresh`` —— 两根 bar 之间可按秒调用任意次：只更新报价与指标视图，
          触发策略的 :meth:`~quant.strategy.base.Strategy.on_refresh`。

        刻意**不做**三件事，它们正是"每刷一次就成交一次"的来源：

        1. 不调 ``broker.on_bar()`` —— 否则同一根活 bar 被反复撮合；而且活 bar 的
           high/low 还在随刷新扩张，限价单会在"之后才出现"的价格上成交；
        2. 不无条件 ``append`` 权益曲线（按 ``equity_sample_seconds`` 节流）——
           否则 1 秒一个点，跑一天就是几万个点，年化周期数完全失真；
        3. 不做日终清理、不全表扫订单 —— 那些是 O(订单数) 的活，只该在 bar 边界做。

        刷新中策略**仍然可以下单**：市价单按此刻报价立即成交（纸盘
        ``match_on_submit=True``），这是真实时序；此刻挂出的限价单要等下一个
        bar 收线才可能成交。
        """
        # 预热阶段不刷新：指标还没热，刷出来的信号没有意义，还白耗 CPU
        if self.ctx.warmup:
            return None
        self.stats.refreshes += 1
        self._apply_pending_switch()
        setter = getattr(self.clock, "set", None)
        if callable(setter):
            setter(moment)
        # 不传 indexes 时只推进时间、不动游标：策略仍在最后一根 bar 上算指标
        self.ctx.seek_all(indexes or {}, moment)

        updater = getattr(self.broker, "update_bar", None)
        for bar in bars.values():
            if callable(updater):
                updater(bar)
            else:
                self.account.mark_price(bar.symbol, bar.close)
            self.ctx.set_quote(bar.symbol, bar.close, moment)

        self.strategy.on_refresh(bars)

        if not self._equity_sample_due(moment):
            return None
        snapshot = self.account.snapshot(moment)
        self.equity_curve.append(snapshot.to_dict())
        self.bus.emit_account(snapshot, source=self.strategy.strategy_id)
        if self.recorder is not None:
            self.recorder.record_equity(snapshot)
        return snapshot

    def _accrue_carry(self, moment: datetime) -> float:
        """按经过的时间计提持仓费，返回本次计提金额（正 = 净支出）。

        三条纪律，缺一条就会算错：

        1. **按时间而不是按 bar**。资金费率是"每 8 小时"结算的，用 bar 数折算
           会让 1m 回测把一整年的费用压成 1/1440；按秒计提则日线与分钟线同口径。
        2. **只在 ``step`` 里计提，``refresh`` 绝不碰**。refresh 是秒级的，
           同一段时间会被计提上千次，成本凭空放大三个数量级。
        3. **第一步只记时刻不计提**。第一根 bar 没有"之前"，凭空按一根 bar
           计费等于开跑就收一笔无来由的钱。

        持仓费是零和的：多头付的正是空头收的，符号由
        :meth:`~quant.execution.cost.CostModel.carry_cost` 决定。
        """
        model = self._carry_model
        last = self._last_carry_at
        self._last_carry_at = moment
        if model is None or last is None:
            return 0.0
        seconds = (moment - last).total_seconds()
        if seconds <= 0:  # 时间倒流（replay 重置/时区抖动）：只更新基准
            return 0.0
        # 数据有长达数月的空洞时，按空洞计费是对的（钱确实一直被占用），
        # 但要挡住畸形时间戳带来的天文数字。
        seconds = min(seconds, 366 * 86_400.0)

        total = 0.0
        for pos in self.account.positions.values():
            if pos.is_flat:
                continue
            notional = abs(pos.market_value)
            if notional <= 0:
                continue
            side = Side.BUY if pos.quantity > 0 else Side.SELL
            total += model.carry_cost(side, notional, seconds)
        if total:
            self.account.charge_carry(total)
            self.stats.carry_charged += total
        return total

    def _equity_sample_due(self, moment: datetime) -> bool:
        """refresh 的权益采样是否到期（避免秒级刷新把曲线撑爆）。"""
        if self.equity_sample_seconds <= 0:
            self._last_equity_sample_at = moment
            return True
        last = self._last_equity_sample_at
        if last is None or (moment - last).total_seconds() >= self.equity_sample_seconds:
            self._last_equity_sample_at = moment
            return True
        return False

    def finish(self) -> None:
        self.stats.finished_at = datetime.now()
        self.strategy.on_stop()
        self.broker.cancel_all("回测结束")
        self.bus.emit_status("finished", "运行结束", source=self.strategy.strategy_id)

    # ------------------------------------------------------------------ #
    def _sync_stats(self) -> None:
        orders = self.broker.all_orders
        self.stats.orders = len(orders)
        self.stats.rejected = sum(1 for o in orders if o.status.value == "rejected")
        self.stats.fills = len(self.broker.fills)

    def _notify_orders(self) -> None:
        """订单状态变化回调策略 ``on_order``（同一个状态只通知一次）。"""
        for order in self.broker.all_orders:
            status = order.status.value
            if self._order_states.get(order.id) == status:
                continue
            self._order_states[order.id] = status
            try:
                self.strategy.on_order(order)
            except Exception:  # noqa: BLE001 - 策略回调异常不应打断引擎
                log.exception("策略 on_order 回调异常 %s", order.id)

    @property
    def fills(self) -> list[Fill]:
        return list(self.broker.fills)

    @property
    def orders(self) -> list[Order]:
        return list(self.broker.all_orders)


__all__ = ["SessionStats", "TradingSession", "bar_from_frame"]
