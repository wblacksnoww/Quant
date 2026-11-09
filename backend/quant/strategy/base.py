"""策略基类与运行上下文。

策略作者只需要关心三件事：**看到的数据、下的单、拿到的成交**。
账户、撮合、风控、费用、持久化全部由框架处理。

写一个策略::

    @register_strategy
    class MyStrategy(Strategy):
        strategy_id = "my"
        display_name = "我的策略"
        param_specs = (ParamSpec("lookback", "int", 20, 2, 250, description="回看天数"),)

        def on_bar(self, bar):
            hist = self.history(bar.symbol, self.params["lookback"])
            if len(hist) < self.params["lookback"]:
                return
            if hist["close"].iloc[-1] > hist["close"].mean() and self.position(bar.symbol).is_flat:
                self.buy(bar.symbol, percent=0.9)

把类放进 ``quant.strategy.builtin`` 包内（或调用 :func:`register_strategy`），
API 与前端会自动发现它，**不需要改任何注册表或路由代码**。
"""

from __future__ import annotations

import json
import logging
from abc import ABC
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd

from ..core.clock import Clock
from ..core.events import EventBus, EventType
from ..core.portfolio import Account
from ..core.types import Bar, Fill, Order, OrderType, Position, Side
from ..execution.broker import Broker
from ..execution.rules import round_down_lot
from ..news.factors import NewsFactor
from .exits import ExitDecision, ExitReason, pick_exit

log = logging.getLogger(__name__)

# 没有显式声明 short_note 的策略用这句兜底：它是框架的真实行为，不是免责声明
DEFAULT_SHORT_NOTE = "做空时买卖信号整体反向执行（框架统一翻转）：策略的买入信号变成开空、卖出信号变成平空。"

# order_target_percent 的「噪音门槛」：目标市值与当前市值差不到这个金额就跳过，
# 免得为了几块钱的差额反复下单、白付手续费。
#
# 必须是一个与标的价格无关的绝对金额。曾经写成 price * 100（= 100 个标的），
# 结果高价标的上门槛会超过账户总资产：BTC 76000 时门槛 760 万，
# 10 万本金每次调仓都被跳过，动量轮动恒零成交。
REBALANCE_MIN_AMOUNT = 100.0


# --------------------------------------------------------------------------- #
# 参数描述
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ParamSpec:
    """一个可调参数。前端据此自动渲染表单并做校验。"""

    name: str
    type: str = "float"  # int | float | bool | str | choice | json
    default: Any = 0.0
    min: float | None = None
    max: float | None = None
    step: float | None = None
    choices: tuple[Any, ...] = ()
    description: str = ""

    def coerce(self, value: Any) -> Any:
        """把前端传来的字符串/数字转成正确类型，越界则夹紧。"""
        if self.type == "int":
            out = int(float(value))
        elif self.type == "float":
            out = float(value)
        elif self.type == "bool":
            out = bool(value) if not isinstance(value, str) else value.lower() in ("1", "true", "yes", "on")
        elif self.type == "choice":
            out = value
            if self.choices and out not in self.choices:
                return self.default
        elif self.type == "json":
            # 结构化参数（如条件拼装 spec）：dict/list 原样通过，字符串按 JSON 解析
            if isinstance(value, str):
                return json.loads(value)
            return value
        else:
            out = str(value)
        if self.type in ("int", "float"):
            if self.min is not None:
                out = max(self.min, out)
            if self.max is not None:
                out = min(self.max, out)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "default": self.default,
            "min": self.min,
            "max": self.max,
            "step": self.step,
            "choices": list(self.choices),
            "description": self.description,
        }


# --------------------------------------------------------------------------- #
# 运行上下文
# --------------------------------------------------------------------------- #


class StrategyContext:
    """策略与框架之间的唯一接口。

    引擎在推进每一根 bar 之前调用 :meth:`seek`，把内部游标移到当前 bar，
    因此 :meth:`history` 天然不可能看到未来数据。
    """

    def __init__(
        self,
        account: Account,
        broker: Broker,
        clock: Clock,
        frames: Mapping[str, pd.DataFrame],
        bus: EventBus,
        strategy_name: str = "",
        risk: Any = None,
        news: Any = None,
        direction: str = "long",
        event_calendar: Any = None,
        bar_interval: str = "1d",
    ) -> None:
        self.account = account
        self.broker = broker
        self.clock = clock
        self.bus = bus
        self.strategy_name = strategy_name
        self.risk = risk
        # bar 周期。决定 bar 时间戳的翻译方式：日线要展开成"当天收盘"，
        # 分钟级必须保留自带时刻（7×24 的加密行情一天 1440 根 bar，
        # 压成同一时刻会让新闻 PIT 与事件窗口全部失真）。
        self.bar_interval = bar_interval or "1d"
        # 事件日历（可选）：非空时策略可在已知风险窗口（选举、FOMC）内
        # 缩放目标仓位。类型为 quant.strategy.event_calendar.EventCalendar。
        self.event_calendar = event_calendar
        self._frames: dict[str, pd.DataFrame] = dict(frames)
        self._index: dict[str, int] = {}
        self._current_dt: datetime | None = None
        # 实时报价（刷新链路写入）：symbol -> (price, 报价时刻)。
        # price() 优先读它，见该方法注释。
        self._quotes: dict[str, tuple[float, datetime]] = {}
        self._news = news
        # "short" 时 submit 会把订单方向翻转（买变卖、卖变买），
        # 策略代码完全无感 —— 同一套双均线逻辑，direction 一换就是做空策略。
        # 翻转发生在风控之前，风控与券商看到的都是真实订单。
        self.direction = direction if direction in ("long", "short") else "long"
        # 指标预热阶段：回测会多加载一段行情只用来把指标算热，
        # 这段时间的委托一律拒掉（见 submit），避免污染权益曲线。
        self.warmup = False
        self.state: dict[str, Any] = {}  # 策略可自由使用的持久化黑盒

    # -- 时间 -------------------------------------------------------------- #
    @property
    def now(self) -> datetime:
        return self._current_dt or self.clock.now

    @property
    def today(self) -> date:
        return self.now.date()

    # -- 游标 -------------------------------------------------------------- #
    def seek(self, symbol: str, index: int, dt: datetime | None = None) -> None:
        self._index[symbol] = index
        if dt is not None:
            self._current_dt = dt

    def seek_all(self, indexes: Mapping[str, int], dt: datetime | None = None) -> None:
        self._index.update(indexes)
        if dt is not None:
            self._current_dt = dt

    # -- 行情 -------------------------------------------------------------- #
    def set_frames(self, frames: Mapping[str, pd.DataFrame]) -> None:
        """替换行情数据映射（增量实盘逐 bar 追加时调用）。

        这里**不拷贝**：传入的 dict 直接成为 ``_frames``，让
        :class:`~quant.engine.session.TradingSession` 与策略上下文共享同一份
        引用，避免「会话更新了行情、策略仍读旧数据」这类隐式分叉。

        刻意**不重置** :meth:`seek` 游标：逐 bar 推进时游标必须延续，否则
        策略会退回从第 0 根 bar 重新读数。构造期仍由 ``__init__`` 拷贝一次，
        保持既有语义不变。
        """
        self._frames = frames if isinstance(frames, dict) else dict(frames)

    def frame(self, symbol: str) -> pd.DataFrame | None:
        return self._frames.get(symbol)

    def cursor(self, symbol: str) -> int:
        return self._index.get(symbol, -1)

    def history(self, symbol: str, n: int | None = None) -> pd.DataFrame:
        """截至**当前 bar（含）**的历史，最多 ``n`` 行。"""
        frame = self._frames.get(symbol)
        if frame is None:
            return pd.DataFrame()
        i = self._index.get(symbol, -1)
        if i < 0:
            return frame.iloc[0:0]
        lo = 0 if n is None else max(0, i - n + 1)
        return frame.iloc[lo : i + 1]

    def history_bars(self, symbol: str, n: int) -> list[Bar]:
        from ..data.base import frame_to_bars

        return frame_to_bars(self.history(symbol, n), symbol)

    def bar(self, symbol: str) -> Bar | None:
        frame = self._frames.get(symbol)
        i = self._index.get(symbol, -1)
        if frame is None or i < 0 or i >= len(frame):
            return None
        row = frame.iloc[i]
        return Bar(
            symbol=symbol,
            dt=pd.Timestamp(row["date"]).to_pydatetime(),
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row.get("volume", 0) or 0),
            amount=float(row.get("amount", 0) or 0),
            prev_close=_opt_float(row.get("prev_close")),
            limit_up=_opt_float(row.get("limit_up")),
            limit_down=_opt_float(row.get("limit_down")),
        )

    def price(self, symbol: str) -> float:
        """当前价：优先实时报价，其次当根 bar 收盘，最后用账户最后一次已知价。

        刷新链路（``TradingSession.refresh``）会把最新 tick 写进 ``_quotes``。
        此时 ``history()`` 最后一根还是**未定型**的活 bar，它的 close 可能比
        真实报价旧；策略估值、下单、止损判断都应该用"此刻的价"，
        而不是"上一根 bar 的价"。
        """
        hit = self._quotes.get(symbol)
        if hit is not None and hit[0] > 0:
            return hit[0]
        bar = self.bar(symbol)
        if bar is not None and bar.close > 0:
            return bar.close
        return self.account.last_price(symbol)

    def set_quote(self, symbol: str, price: float, moment: datetime | None = None) -> None:
        """记录一次实时报价。非正数（数据源占位）直接忽略，不覆盖有效价。"""
        if price and price > 0:
            self._quotes[symbol] = (float(price), moment or self.now)

    def set_quotes(self, prices: Mapping[str, float], moment: datetime | None = None) -> None:
        for symbol, price in prices.items():
            self.set_quote(symbol, price, moment)

    def latest_quote(self, symbol: str) -> tuple[float, datetime] | None:
        """最新报价及其时刻；没有实时报价时返回 None（回测常态）。"""
        return self._quotes.get(symbol)

    def quote_age(self, symbol: str) -> float | None:
        """报价距现在多少秒。策略可据此判断行情是否卡死、要不要暂停决策。"""
        hit = self._quotes.get(symbol)
        if hit is None:
            return None
        try:
            return max(0.0, (self.now - hit[1]).total_seconds())
        except TypeError:  # aware / naive 混用时不猜，交给调用方
            return None

    def symbols(self) -> list[str]:
        return list(self._frames)

    @property
    def market(self) -> str:
        """从规范化标的 id（如 ``CRYPTO:BTC/USDT``）推断市场。

        内部一律使用规范 id，故第一个标的的前缀就是市场；无前缀时按 A 股兜底。
        供「交易日 → bar 数」换算使用，不必在构造期再传一份 market。
        """
        syms = self.symbols()
        if syms and ":" in syms[0]:
            return syms[0].split(":", 1)[0].upper()
        return "CN"

    def news_factor_at(
        self,
        symbol: str,
        *,
        as_of: datetime,
        window: str = "1h",
        half_life_hours: float = 24.0,
    ) -> NewsFactor:
        """指定时点可见的新闻/政策因子（PIT，无新闻返回中性值）。"""
        if self._news is None:
            return NewsFactor.neutral(symbol, as_of, window)
        return self._news.factor(
            symbol,
            as_of=as_of,
            window=window,
            half_life_hours=half_life_hours,
        )

    def news_factor(self, symbol: str, window: str = "1h", half_life_hours: float = 24.0) -> NewsFactor:
        """当前 bar 时点可见的新闻/政策因子（PIT，无新闻返回中性值）。"""
        return self.news_factor_at(
            symbol,
            as_of=self.now,
            window=window,
            half_life_hours=half_life_hours,
        )

    def decision_snapshot(
        self,
        symbol: str,
        *,
        window: str = "1h",
        half_life_hours: float = 24.0,
    ) -> dict[str, Any]:
        """把「此刻的价 + 此刻可见的新闻」绑定成一份可审计快照。

        这是"对新闻还要当时的价格"的落地形式：新闻按 PIT 只取 ``as_of=self.now``
        之前已公开的部分，价格取同一时刻的实时报价，两者共用同一个 ``ts``。
        事后可以回答"当时到底看到了什么、按什么价做的决定"，而不是拿收盘价
        去反推——那正是未来函数最常发生的地方。

        策略可把它写进日志或随订单 tag 落库；刷新频率很高时建议只在
        **产生动作**的那一刻调用，避免日志爆炸。
        """
        factor = self.news_factor(symbol, window, half_life_hours)
        age = self.quote_age(symbol)
        return {
            "ts": self.now.isoformat(),
            "symbol": symbol,
            "price": self.price(symbol),
            "quote_age_seconds": None if age is None else round(age, 3),
            "news_window": window,
            "news_sentiment": round(factor.sentiment, 6),
            "news_confidence": round(factor.confidence, 6),
            "news_policy_risk": round(factor.policy_risk, 6),
            "news_event_count": factor.event_count,
        }

    # -- 账户 -------------------------------------------------------------- #
    @property
    def equity(self) -> float:
        return self.account.equity()

    @property
    def cash(self) -> float:
        return self.account.available_cash

    def position(self, symbol: str) -> Position:
        return self.account.get_position(symbol)

    def positions(self) -> list[Position]:
        return list(self.account.holdings())

    def exposure(self) -> float:
        if self.equity <= 0:
            return 0.0
        return self.account.market_value() / self.equity

    # -- 下单 -------------------------------------------------------------- #
    def submit(self, order: Order) -> Order:
        """提交订单：先过风控，再进券商。风控拒绝的订单不会冻结资金。

        ``direction=short`` 时订单方向在此翻转（买变卖、卖变买），
        策略零改动获得做空能力；翻转后走的与普通订单完全相同的
        风控/校验/撮合/结算链路。

        ``warmup`` 阶段（回测按区间起点前多加载的指标预热段）一律拒单：
        这段只为把指标算热，任何成交都会污染权益曲线和绩效统计。
        策略本身不需要知道自己在预热 —— 否则每个策略都要自己判断。
        """
        if self.warmup:
            order.reject("指标预热阶段，不参与交易")
            return order

        order.strategy = self.strategy_name
        if self.direction == "short":
            order.side = order.side.opposite
            order.meta["direction"] = "short"

        if self.risk is not None:
            decision = self.risk.pre_trade(
                order,
                self.account,
                now=self.now,
                open_orders=len(self.broker.open_orders),
            )
            if not decision.allowed:
                order.reject(f"[风控:{decision.rule}] {decision.reason}")
                self.broker.record(order)
                self.bus.emit_order(order, source=self.strategy_name)
                return order

        result = self.broker.submit(order)
        self.bus.emit(
            EventType.SIGNAL,
            {
                "symbol": order.symbol,
                "side": order.side.value,
                "quantity": order.quantity,
                "status": result.status.value,
                "reason": result.reason,
            },
            source=self.strategy_name,
        )
        return result

    def cancel(self, order_id: str) -> bool:
        return self.broker.cancel(order_id)

    def cancel_all(self) -> int:
        return self.broker.cancel_all("策略撤单")

    @property
    def open_orders(self) -> list[Order]:
        return self.broker.open_orders

    # -- 日志 -------------------------------------------------------------- #
    def log(self, message: str, level: str = "info") -> None:
        self.bus.emit_log(f"[{self.strategy_name}] {message}", level=level, source=self.strategy_name)
        getattr(log, level, log.info)("%s", message)


def _opt_float(value: Any) -> float | None:
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# 策略基类
# --------------------------------------------------------------------------- #


class Strategy(ABC):
    """所有策略的基类。

    子类通过类属性声明元信息与参数，框架据此在 Web 端生成表单，
    无需为每个策略单独写接口。
    """

    strategy_id: str = ""
    display_name: str = ""
    description: str = ""
    category: str = "trend"  # trend | mean_reversion | momentum | benchmark
    # 方向语义。做多做空不是两个策略，而是同一个策略在 direction 参数下的两种行为：
    # submit() 统一翻转买卖方向，所以每个策略都"能"做空，但翻转后的含义各不相同
    # （趋势策略翻成逆势、轮动策略翻成做空领涨），必须逐个讲清楚。
    long_note: str = ""  # 做多时的信号含义；留空回落到 description
    short_note: str = ""  # direction=short 时的实际行为；留空用 DEFAULT_SHORT_NOTE
    param_specs: tuple[ParamSpec, ...] = ()

    def __init__(self, ctx: StrategyContext, params: Mapping[str, Any] | None = None) -> None:
        self.ctx = ctx
        self.params: dict[str, Any] = self.resolve_params(params)

    # -- 参数 -------------------------------------------------------------- #
    @classmethod
    def resolve_params(cls, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
        values = {spec.name: spec.default for spec in cls.param_specs}
        for spec in cls.param_specs:
            if overrides and spec.name in overrides and overrides[spec.name] is not None:
                values[spec.name] = spec.coerce(overrides[spec.name])
        return values

    @classmethod
    def schema(cls) -> dict[str, Any]:
        return {
            "id": cls.strategy_id,
            "name": cls.display_name or cls.strategy_id,
            "description": cls.description,
            "category": cls.category,
            "long_note": cls.long_note or cls.description,
            "short_note": cls.short_note or DEFAULT_SHORT_NOTE,
            "params": [spec.to_dict() for spec in cls.param_specs],
        }

    # -- 生命周期（子类按需覆盖） ------------------------------------------ #
    def on_start(self) -> None:  # noqa: B027 - 可选钩子
        """回测/纸盘开始时调用一次。"""

    def on_bar(self, bar: Bar) -> None:  # noqa: B027
        """每根 bar 调用。``bar`` 是当前标的当根 bar。"""

    def on_bars(self, bars: Mapping[str, Bar]) -> None:
        """可选：一次拿到当天全部标的的 bar（多标的策略用这个更自然）。"""
        for bar in bars.values():
            self.on_bar(bar)

    def on_refresh(self, bars: Mapping[str, Bar]) -> None:
        """两根 bar 之间的高频刷新（实盘/纸盘专用，回测不走这里）。

        默认转调 :meth:`on_bars`：现有策略无需任何改动，就能在秒级刷新下
        重新计算指标与止损，而不必等到 bar 收线才反应。

        **刷新不会因此多成交**：撮合只发生在 :meth:`TradingSession.step`
        （bar 收线）那一刻，刷新只是让策略"更早看到、更早决策"。要精细控制
        的策略（比如只在新闻变化时才动作）可以覆盖本方法，用
        ``ctx.decision_snapshot()`` 判断新闻是否真的变了。

        回测没有 bar 内刷新的概念，所以同参数的实盘可能比回测**更早**止损或
        更早入场 —— 这是实时能力的必然代价，不是不一致 bug。
        """
        self.on_bars(bars)

    def on_order(self, order: Order) -> None:  # noqa: B027
        """订单状态变化（含被拒）。"""

    def on_fill(self, fill: Fill) -> None:  # noqa: B027
        """成交回报。"""

    def on_stop(self) -> None:  # noqa: B027
        """结束时调用一次（可用于清理状态）。"""

    # -- 便捷访问 ---------------------------------------------------------- #
    def history(self, symbol: str, n: int | None = None) -> pd.DataFrame:
        return self.ctx.history(symbol, n)

    def price(self, symbol: str) -> float:
        return self.ctx.price(symbol)

    def position(self, symbol: str) -> Position:
        return self.ctx.position(symbol)

    def positions(self) -> list[Position]:
        return self.ctx.positions()

    @property
    def equity(self) -> float:
        return self.ctx.equity

    @property
    def cash(self) -> float:
        return self.ctx.cash

    def log(self, message: str, level: str = "info") -> None:
        self.ctx.log(message, level)

    def news(self, symbol: str, window: str = "1h", half_life_hours: float = 24.0) -> NewsFactor:
        return self.ctx.news_factor(symbol, window, half_life_hours)

    def has_open_order(self, symbol: str | None = None) -> bool:
        """是否已有在途委托（避免同一根 bar 重复下单）。"""
        orders = self.ctx.open_orders
        if symbol is None:
            return bool(orders)
        return any(o.symbol == symbol for o in orders)

    # -- 下单助手 ---------------------------------------------------------- #
    def buy(
        self,
        symbol: str,
        *,
        quantity: float | None = None,
        amount: float | None = None,
        percent: float | None = None,
        limit_price: float | None = None,
        tag: str = "",
        reason: ExitReason | str | None = None,
    ) -> Order | None:
        """买入。``quantity`` / ``amount`` / ``percent`` 三选一，按优先级取。"""
        qty = self._size(symbol, Side.BUY, quantity, amount, percent)
        if qty <= 0:
            return None
        return self._order(symbol, Side.BUY, qty, limit_price, self._tag(tag, reason))

    def sell(
        self,
        symbol: str,
        *,
        quantity: float | None = None,
        amount: float | None = None,
        percent: float | None = None,
        limit_price: float | None = None,
        close_only: bool = True,
        tag: str = "",
        reason: ExitReason | str | None = None,
    ) -> Order | None:
        """卖出。默认不裸卖空（A 股融券需单独适配器）。"""
        pos = self.ctx.position(symbol)
        qty = self._size(symbol, Side.SELL, quantity, amount, percent)
        if close_only:
            # 用 closable 而不是 available：空头的 available 是负数，
            # min(qty, available) 会直接得到负数量，卖出单永远发不出去。
            qty = min(qty, pos.closable)
        if qty <= 0:
            return None
        return self._order(symbol, Side.SELL, qty, limit_price, self._tag(tag, reason))

    def close(
        self,
        symbol: str,
        *,
        tag: str = "清仓",
        fraction: float = 1.0,
        reason: ExitReason | str | None = None,
    ) -> Order | None:
        """清仓或按 ``fraction`` 部分退出（0~1）。"""
        pos = self.ctx.position(symbol)
        # closable 恒非负，多头=可卖、空头=可买回；不能用 available（空头为负）。
        closable = pos.closable
        if closable <= 0:
            return None
        ratio = min(1.0, max(0.0, float(fraction)))
        qty = closable if ratio >= 1.0 else round_down_lot(closable * ratio, symbol)
        if qty <= 0:
            return None
        return self._order(symbol, Side.SELL, qty, None, self._tag(tag, reason))

    def apply_exit(self, symbol: str, decisions: list[ExitDecision | None]) -> Order | None:
        """把多条退出规则收敛成唯一动作并执行。"""
        decision = pick_exit(decisions)
        if decision is None or self.has_open_order(symbol):
            return None
        if decision.action == "close":
            return self.close(symbol, reason=decision.reason)
        pos = self.position(symbol)
        ratio = min(1.0, max(0.0, decision.fraction))
        qty = round_down_lot(pos.closable * ratio, symbol)
        if qty <= 0:
            return None
        return self.sell(symbol, quantity=qty, reason=decision.reason)

    @staticmethod
    def _tag(tag: str, reason: ExitReason | str | None) -> str:
        if reason is None:
            return tag
        return reason.value if isinstance(reason, ExitReason) else str(reason)

    def order_target_percent(self, symbol: str, target: float, *, tag: str = "") -> Order | None:
        """调仓到目标权重（占当前权益）。正数买入、0 清仓。"""
        price = self.ctx.price(symbol)
        if price <= 0:
            return None
        target_value = self.equity * target
        pos = self.ctx.position(symbol)
        diff_value = target_value - pos.market_value
        # 噪音门槛是**金额**，不能写成 price * 100。
        #
        # 原写法「abs(diff) < price * 100」把阈值绑到了「100 个标的」上：标的越贵，
        # 门槛越高，而且涨得比仓位目标还快。BTC 单价 76000 时门槛是 760 万，
        # 而 10 万本金的目标持仓才 9.5 万 —— 每一次调仓都被这个门槛吞掉，
        # 动量轮动因此恒零成交。茅台 1600 同理（门槛 16 万）。
        #
        # 门槛的本来意图只是「别为几块钱的差额反复下单、白付手续费」，
        # 所以它应该是一个与价格无关的绝对金额下限。
        if abs(diff_value) < REBALANCE_MIN_AMOUNT:
            return None
        if diff_value > 0:
            return self.buy(symbol, amount=diff_value, tag=tag)
        return self.sell(
            symbol, quantity=min(round_down_lot(abs(diff_value) / price, symbol), pos.closable), tag=tag
        )

    # -- 内部 -------------------------------------------------------------- #
    def _size(
        self,
        symbol: str,
        side: Side,
        quantity: float | None,
        amount: float | None,
        percent: float | None,
    ) -> float:
        if quantity is not None:
            return float(quantity)
        price = self.ctx.price(symbol)
        if price <= 0:
            return 0.0
        if amount is not None:
            return round_down_lot(max(0.0, amount) / price, symbol)
        if percent is not None:
            budget = self.equity * max(0.0, min(1.0, percent))
            if side is Side.BUY:
                # 市价买入按开盘价 + 2% 缓冲冻结资金，这里先预留出来，避免"算得刚好却下不进去"
                budget = min(budget, self.cash) / 1.02
            return round_down_lot(budget / price, symbol)
        return 0.0

    def _order(
        self,
        symbol: str,
        side: Side,
        quantity: float,
        limit_price: float | None,
        tag: str,
    ) -> Order:
        order = Order(
            symbol=symbol,
            side=side,
            quantity=float(quantity),
            order_type=OrderType.LIMIT if limit_price else OrderType.MARKET,
            limit_price=float(limit_price) if limit_price else None,
            tag=tag,
            strategy=self.ctx.strategy_name,
        )
        return self.ctx.submit(order)


def _finite(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


__all__ = ["DEFAULT_SHORT_NOTE", "ParamSpec", "Strategy", "StrategyContext"]
