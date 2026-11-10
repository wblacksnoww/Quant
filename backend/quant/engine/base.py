"""引擎抽象与运行结果。

引擎只负责"怎么推进时间"，交易逻辑全部在 :class:`~quant.engine.session.TradingSession`。
这也是回测与纸盘能共用一套策略/风控/撮合的架构基础。
"""

from __future__ import annotations

import abc
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import pandas as pd

from ..metrics.performance import PerformanceReport

# 引擎决策循环的最快间隔（秒）。``refresh_interval=0`` 表示"尽可能快"，
# 实际按此值限速：再快也拿不到新报价，只会把 CPU 空转掉。
#
# 注意这里限的是**决策频率**，不是**行情拉取频率**。行情有各自的限流
# （见 ``MarketDataService.fastest_quote_ttl``），两者必须分开看：决策可以
# 每 50ms 重算一次指标，但网络请求仍按数据源能承受的节奏走。把这两件事混成
# 一个数字，要么被限流封掉，要么刷新名快实慢 —— 拿到的是缓存里的旧价。
FASTEST_REFRESH_SECONDS = 0.05


class RefreshPacer:
    """刷新节奏控制：默认最快，价格没变时自动退避。

    "最快刷新"不等于"固定 50ms 死转"。行情价格没变化时，重算指标、重跑策略
    得到的结论必然和上一轮一样，继续以最高频率空转只会占满一个 CPU 核。这里
    用有界指数退避：连续 N 轮价格不变就放慢，一旦价格变动立刻回到最快。

    退避上限默认 1 秒：即便行情完全停滞，策略也不会因此错过时间驱动的逻辑
    （超时离场、按时再平衡等）。
    """

    def __init__(self, *, base: float, backoff_max: float = 1.0, enabled: bool = True) -> None:
        self.base = max(FASTEST_REFRESH_SECONDS, float(base))
        self.backoff_max = max(self.base, float(backoff_max))
        self.enabled = bool(enabled)
        self._idle = 0

    @property
    def current(self) -> float:
        if not self.enabled or self._idle <= 0:
            return self.base
        return min(self.backoff_max, self.base * (2 ** min(self._idle, 8)))

    def sleep_for(self, changed: bool) -> float:
        """记录本轮价格是否有变化，返回下一轮应休眠的秒数。"""
        if changed:
            self._idle = 0
        elif self.enabled:
            self._idle = min(8, self._idle + 1)
        return self.current


@dataclass
class EngineConfig:
    """一次回测/纸盘运行的完整参数。"""

    strategy_id: str
    symbols: list[str]
    start: date
    end: date
    initial_cash: float = 100_000.0
    params: dict[str, Any] = field(default_factory=dict)
    cost: dict[str, Any] = field(default_factory=dict)
    risk: list[dict[str, Any]] | None = None
    benchmark: str | None = None
    adjust: str = "qfq"
    volume_limit_pct: float = 0.10
    # GTC 挂单寿命（自然日）：超期自动撤销并解冻资金，0 表示不限期
    max_order_age_days: int = 30
    # 量价冲击系数：price *= (1 ± coef*sqrt(成交占比))，0 表示不建模
    impact_coef: float = 0.0
    risk_free_rate: float = 0.0
    market: str = "CN"  # 由 symbols 推断（同一运行不允许混市场）
    run_id: str = field(default_factory=lambda: f"run_{uuid.uuid4().hex[:16]}")
    user_id: int | None = None
    # bar 周期：1d（默认，日线）或 1m/5m/15m/30m/60m（分钟级，仅虚拟货币支持历史回测）
    bar_interval: str = "1d"
    # 持仓方向：long（默认，策略信号照原样执行）或 short（信号翻转：买变卖、卖变买，
    # 用于在允许做空的市场上用同一套策略逻辑做空）。资格由市场能力表
    # （markets.market_rules().can_short）判定：虚拟货币 / 美股 / 港股可空，A 股不可。
    direction: str = "long"

    def cost_model(self) -> object:
        """按市场取成本模型，并把默认滑点注入（用户未显式指定时）。

        优先级：请求里显式给的 ``cost`` > 环境变量 ``QUANT_DEFAULT_SLIPPAGE_BPS``
        > 市场默认（:data:`quant.execution.cost.DEFAULT_SLIPPAGE_BPS`）。

        用市场默认兜底的理由：零滑点意味着"策略永远按理论价成交"，是最乐观的
        假设；而绝大多数用户不会主动去改它。默认给一个保守值（A 股 5bp），
        让回测结论天然偏保守一点。要与历史结果逐点对比时可显式传 0。

        **实现纪律：预设铺底 + 用户字段覆盖**，而不是"用户给了字典就整包替换"。
        后者会制造两类静默错误：用户只改滑点 → 加密佣金回落成 A 股口径；
        用户只改佣金 → 持仓费字段落成 0，"我要不计持仓费"和"我没填"
        再也分不开。整套费率同一份预设，只让用户改动过的字段取胜。
        """
        from ..execution.cost import DEFAULT_SLIPPAGE_BPS, CostModel

        raw = {k: v for k, v in (self.cost or {}).items() if v is not None}
        # 工具类型（现货/永续）不是费率，单独取出，不参与数值合并
        instrument = str(raw.pop("instrument", "") or "").strip().lower()
        explicit = set(raw)

        market = (self.market or "CN").upper()
        preset = CostModel.for_market(market, instrument=instrument)
        merged: dict[str, object] = {**preset.to_dict(), **raw}
        # 工具类型随预设走：加密默认 spot，用户选 perp 时 preset 已是 perp。
        # 丢掉这个字段，回显与日志就看不出这一跑到底按哪个口径收费。
        if preset.instrument:
            merged["instrument"] = preset.instrument

        if "slippage_bps" not in explicit:
            configured: float | None = None
            try:
                from ..config import get_settings

                env_value = get_settings().default_slippage_bps
                # 配置默认值是 0，但 0 在这里是"没配"与"显式关闭"的歧义值。
                # 约定：环境变量 > 0 视为显式配置；否则用市场默认值。
                configured = float(env_value) if env_value and float(env_value) > 0 else None
            except Exception:  # noqa: BLE001 - 配置不可用时用市场默认
                configured = None
            if configured is None:
                configured = DEFAULT_SLIPPAGE_BPS.get(market, 5.0)
            merged["slippage_bps"] = configured

        if instrument:
            # 用户换口径（现货↔永续）但没重填 carry 字段时，必须整组换成
            # 该口径的默认值：只换 instrument 不换 financing，等于拿永续的
            # 资金费率去算现货，或者反过来让永续变成零持仓费。
            carry = ("funding_rate_8h", "funding_hours", "short_borrow_rate_annual")
            if not (explicit & set(carry)):
                merged.update({k: getattr(preset, k) for k in carry})
            merged["instrument"] = instrument

        return CostModel.from_dict(merged)

    def validate(self) -> None:
        if not self.symbols:
            raise ValueError("至少需要一个标的")
        if self.start > self.end:
            raise ValueError("开始日期不能晚于结束日期")
        if self.initial_cash <= 0:
            raise ValueError("初始资金必须为正")
        if not self.strategy_id:
            raise ValueError("必须指定策略")
        # 标的规范化 + 单一市场校验（不同货币无法统一记账）
        from ..core.markets import parse_instrument, single_market

        instruments = [parse_instrument(s) for s in self.symbols]
        self.symbols = [inst.id for inst in instruments]
        self.market = single_market(self.symbols).value
        if self.bar_interval != "1d" and self.bar_interval not in ("1m", "5m", "15m", "30m", "60m"):
            raise ValueError(f"bar_interval 只支持 1d/1m/5m/15m/30m/60m，当前 {self.bar_interval!r}")
        if self.bar_interval != "1d" and self.market != "CRYPTO":
            raise ValueError("分钟级 bar_interval 目前仅支持虚拟货币市场")
        if self.direction not in ("long", "short"):
            raise ValueError(f"direction 只支持 long/short，当前 {self.direction!r}")
        if self.direction == "short":
            from ..core.markets import market_rules

            market_rule = market_rules(self.market)
            if not market_rule.can_short:
                raise ValueError(f"{self.market} 市场不支持做空（direction=short）：{market_rule.short_note}")


@dataclass
class EngineResult:
    """运行结果。可直接序列化为 API 响应。"""

    run_id: str
    strategy_id: str
    status: str = "finished"
    config: dict[str, Any] = field(default_factory=dict)
    metrics: PerformanceReport = field(default_factory=PerformanceReport)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    trades: list[dict[str, Any]] = field(default_factory=list)
    orders: list[dict[str, Any]] = field(default_factory=list)
    positions: list[dict[str, Any]] = field(default_factory=list)
    logs: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    elapsed_seconds: float = 0.0

    def to_dict(self, *, max_points: int = 3000) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "strategy_id": self.strategy_id,
            "status": self.status,
            "config": self.config,
            "metrics": self.metrics.to_dict(),
            "equity_curve": _downsample(self.equity_curve, max_points),
            "trades": self.trades,
            "orders": self.orders,
            "positions": self.positions,
            "logs": self.logs[-500:],
            "error": self.error,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }


def _downsample(points: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """等间隔抽稀，保留首尾。前端画图不需要每一个点。"""
    n = len(points)
    if n <= limit:
        return points
    step = n / limit
    sampled = [points[int(i * step)] for i in range(limit)]
    if sampled[-1] is not points[-1]:
        sampled[-1] = points[-1]
    return sampled


# --------------------------------------------------------------------------- #
# 引擎基类
# --------------------------------------------------------------------------- #


class BaseEngine(abc.ABC):
    """所有引擎的公共接口。"""

    def __init__(self, config: EngineConfig) -> None:
        self.config = config
        config.validate()
        self.bus = None  # 子类初始化
        self._cancel = threading.Event()
        self.progress: float = 0.0
        self._progress_cb: Callable[[float, str], None] | None = None

    # ------------------------------------------------------------------ #
    def cancel(self) -> None:
        """请求停止（线程安全）。"""
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def on_progress(self, callback: Callable[[float, str], None]) -> None:
        self._progress_cb = callback

    def _report(self, pct: float, message: str = "") -> None:
        self.progress = max(0.0, min(1.0, pct))
        if self._progress_cb is not None:
            try:
                self._progress_cb(self.progress, message)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ #
    @abc.abstractmethod
    def run(self) -> EngineResult:
        """同步运行到结束。"""

    @abc.abstractmethod
    def stop(self) -> None:
        """请求停止并等待资源释放。"""


def build_benchmark_curve(bench: pd.Series, equity_dates: pd.Series, initial: float) -> pd.Series:
    """把基准价格序列换算成与权益曲线同日期、同起点的净值曲线。"""
    if bench is None or len(bench) == 0:
        return pd.Series(dtype=float)
    series = pd.Series(bench.to_numpy(), index=pd.to_datetime(equity_dates)).sort_index()
    base = float(series.iloc[0]) or 1.0
    return series / base * initial


__all__ = [
    "BaseEngine",
    "EngineConfig",
    "EngineResult",
    "build_benchmark_curve",
]
