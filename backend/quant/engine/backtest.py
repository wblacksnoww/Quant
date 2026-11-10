"""回测引擎：历史数据逐日推进。

数据组织方式：先把每个标的的完整历史读进内存（日线级别通常几万行，完全放得下），
再按**交易日并集**逐日推进。停牌日某个标的没有 bar，自然不会触发该标的的撮合，
与真实情况一致。
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from ..core.clock import SimClock
from ..core.events import EventBus, EventRecorder, EventType
from ..core.market_calendar import (
    StampSemantics,
    bar_timestamp,
    bars_per_session_day,
    market_of,
)
from ..core.markets import Market
from ..core.portfolio import Account
from ..core.types import Bar
from ..data.store import MarketDataService
from ..execution.broker import SimBroker
from ..execution.cost import CostModel
from ..execution.matching import MatchingEngine
from ..metrics.performance import average_exposure, compute, infer_periods_per_year
from ..risk.base import DEFAULT_RULES, RiskManager
from ..strategy.base import Strategy
from ..strategy.custom_fields import NEWS_FIELDS
from ..strategy.registry import get_strategy
from .base import BaseEngine, EngineConfig, EngineResult
from .session import TradingSession, bar_from_frame

# 指标周期类参数名（各策略的 ParamSpec 用同一套命名，见 dual_ma / rsi_reversion）
_PERIOD_PARAM_KEYS = ("fast", "slow", "period", "window", "lookback", "n")
# 日线里一根 bar ≈ 1.5 个自然日（周末占掉 2/7）；再留 5 天兜住长假
_WARMUP_DAY_FACTOR = 1.7
_WARMUP_MIN_DAYS = 5


def _walk_spec_nodes(spec: dict[str, Any]):
    """遍历 spec（v1 的 entry/exit 条件、v2 的 nodes 图）里的所有 dict 节点。"""
    stack: list[Any] = [spec]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def _uses_news_field(operand: object) -> bool:
    """该操作数是否引用了新闻因子字段。"""
    if not isinstance(operand, dict):
        return False
    field = operand.get("field")
    if isinstance(field, str) and field.startswith("news_"):
        return True
    # v2 蓝图里新闻节点直接用 type 表示
    kind = operand.get("type")
    return isinstance(kind, str) and kind.startswith("news_")


def _strip_news_conditions(spec: dict[str, Any]) -> dict[str, Any]:
    """剥掉 spec 里所有引用新闻字段的入场条件。

    只在「本次运行没有新闻数据源」时调用。缺列会让 C++ 侧读到 NaN，
    而 NaN 参与比较恒为 false —— 结果就是零成交，且没有任何报错。
    剥掉之后策略退化为纯技术信号，"新闻过滤没生效"这件事由告警负责说明。

    出场条件不剥：出场被剥会导致该清仓时不清仓，比不进场危险得多。
    """
    entry = spec.get("entry")
    if not isinstance(entry, list):
        return spec
    kept = [
        cond
        for cond in entry
        if not (_uses_news_field(cond.get("left")) or _uses_news_field(cond.get("right")))
    ]
    # 全被剥光时保留一条恒真条件，避免 C++ 侧拿到空 entry 数组报错
    if not kept:
        kept = [
            {
                "type": "gt",
                "left": {"kind": "field", "field": "close"},
                "right": {"kind": "const", "value": 0.0},
            }
        ]
    out = dict(spec)
    out["entry"] = kept
    return out


def _align_benchmark(
    symbol: str | None,
    frames: dict[str, pd.DataFrame],
    index: pd.Index,
) -> pd.Series | None:
    """把基准标的收盘价对齐到权益曲线时间轴（前向填充）。

    benchmark **不参与回测循环**：它只是另一只标的的价格序列，用来算 Beta/Alpha/
    跟踪误差。所以它既不需要进 C++，也不构成"降级回 Python"的理由 —— 之前
    ``native_ready()`` 遇到 benchmark 就返回 False 是历史遗留的判断，
    现在两条路径都能算基准，C++ 主循环不必感知它的存在。
    """
    if not symbol or symbol not in frames:
        return None
    frame = frames[symbol]
    if "close" not in frame.columns or "date" not in frame.columns or not len(frame):
        return None
    prices = pd.Series(
        pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype="float64"),
        index=pd.to_datetime(frame["date"]),
    )
    return prices.reindex(index, method="ffill").dropna()


log = logging.getLogger(__name__)


class BacktestEngine(BaseEngine):
    """事件驱动回测。

    :param data: 行情门面（自带缓存与多源降级）
    :param recorder: 可选的运行记录器（Web 端用来落库 + 实时推送进度）
    """

    def __init__(
        self,
        config: EngineConfig,
        data: MarketDataService,
        *,
        recorder: Any = None,
        bus: EventBus | None = None,
        news: Any = None,
        frames: dict[str, pd.DataFrame] | None = None,
        stamp_semantics: StampSemantics = StampSemantics.SESSION_CLOSE,
        events: Any = None,
    ) -> None:
        super().__init__(config)
        self.data = data
        self.recorder = recorder
        self.news = news
        self._stamp_semantics = stamp_semantics
        # 事件日历（可选）：已知风险窗口内缩放目标仓位，
        # 类型为 quant.strategy.event_calendar.EventCalendar。
        self.events = events
        self.bus = bus or EventBus(f"backtest:{config.run_id}")
        self.engine_bus = self.bus
        self._recorder_events = EventRecorder(self.bus, limit=2000)
        self._session: TradingSession | None = None
        self._result: EngineResult | None = None
        # 预置行情数据：参数寻优要跑几十上百次相同区间的回测，
        # 每次重新加载数据会让寻优 90% 的时间花在 IO 上。
        self._frames = frames
        # 指标预热区间 (加载起点, 交易起点, 所需 bar 数)；未启用时为 None
        self._warmup_note: tuple[date, date, int] | None = None

    # ------------------------------------------------------------------ #
    def run(self) -> EngineResult:
        cfg = self.config
        started = time.monotonic()
        result = EngineResult(
            run_id=cfg.run_id,
            strategy_id=cfg.strategy_id,
            config=self._config_dict(),
            started_at=datetime.now(),
        )
        self._result = result

        try:
            self._report(0.02, "加载行情数据")
            frames = self._frames if self._frames is not None else self._load_frames()
            if not frames:
                raise RuntimeError("没有可用的行情数据，请先检查数据源或日期区间")

            from .. import core_native

            if core_native.native_ready(cfg.strategy_id, benchmark=cfg.benchmark):
                return self._run_native(frames, result)

            self._report(0.12, "准备策略与账户")
            # Python 路径同样要把成本假设落进日志，否则用户换个策略
            # 走的是另一条引擎、却少了这条提醒
            self._report_cost_assumptions(result, cfg)
            session = self._build_session(frames)
            self._session = session
            session.begin()

            minute = cfg.bar_interval != "1d"
            if minute:
                # 分钟级：按时间戳逐 bar 推进（对齐所有标的的时间戳）
                stamps = sorted(set().union(*[set(frame["date"].tolist()) for frame in frames.values()]))
                total = max(1, len(stamps))
                index_map = {
                    symbol: {ts: i for i, ts in enumerate(frame["date"].tolist())}
                    for symbol, frame in frames.items()
                }
                self._report(0.15, f"开始分钟级回测，共 {total} 根 {cfg.bar_interval} bar")
                for step, ts in enumerate(stamps, start=1):
                    if self.cancelled:
                        result.status = "cancelled"
                        break
                    bars: dict[str, Bar] = {}
                    indexes: dict[str, int] = {}
                    for symbol, imap in index_map.items():
                        i = imap.get(ts)
                        if i is None:
                            continue
                        # 分钟回测必须带 freq：StrategyContext 与 custom_rule
                        # 靠它判断时间戳该按日线收盘还是分钟原样解释。
                        bars[symbol] = bar_from_frame(
                            frames[symbol], i, symbol, freq=cfg.bar_interval
                        )
                        indexes[symbol] = i
                    if not bars:
                        continue
                    session.step(pd.Timestamp(ts).to_pydatetime(), bars, indexes)
                    if step % max(1, total // 100) == 0:
                        self._report(0.15 + 0.80 * step / total, f"{ts} ({step}/{total})")
            else:
                dates = self._trading_dates(frames)
                warmup_dates = [day for day in dates if day < cfg.start]
                trade_dates = [day for day in dates if day >= cfg.start]
                total = max(1, len(trade_dates))
                index_map = {
                    symbol: {d: i for i, d in enumerate(frame["date"].dt.date)}
                    for symbol, frame in frames.items()
                }

                def step_day(day: date) -> None:
                    bars: dict[str, Bar] = {}
                    indexes: dict[str, int] = {}
                    for symbol, frame in frames.items():
                        i = index_map[symbol].get(day)
                        if i is None:
                            continue
                        bars[symbol] = bar_from_frame(frame, i, symbol)
                        indexes[symbol] = i
                    if not bars:
                        return
                    session.step(datetime.combine(day, datetime.min.time()), bars, indexes)

                # 预热段：先把指标算热，但不允许下单。
                # 不推 bar 的话，区间起点恰好落在指标 NaN 段，信号会被整段吞掉。
                if warmup_dates:
                    session.warm_up(lambda: [step_day(day) for day in warmup_dates])
                    log.info("已用 %d 个交易日预热指标", len(warmup_dates))

                self._report(0.15, f"开始回测，共 {total} 个交易日")
                for step, day in enumerate(trade_dates, start=1):
                    if self.cancelled:
                        result.status = "cancelled"
                        break

                    step_day(day)

                    if step % max(1, total // 100) == 0:
                        self._report(0.15 + 0.80 * step / total, f"{day} ({step}/{total})")

            session.finish()
            self._report(0.97, "计算绩效指标")
            result.status = result.status if result.status == "cancelled" else "finished"
            self._finalize(result, session, frames)
            self._report(1.0, "完成")

        except Exception as exc:  # noqa: BLE001 - 引擎异常要落进结果里，API 才能展示原因
            log.exception("回测失败 %s", cfg.run_id)
            result.status = "failed"
            result.error = f"{type(exc).__name__}: {exc}"
            self.bus.emit_status("failed", result.error)
            # 成功路径靠 _finalize / _run_native 末尾落库，异常路径必须自己补一次，
            # 否则 runs 表停在 running：前端轮询永远转圈，错误信息一条也看不到。
            if self.recorder is not None:
                try:
                    self.recorder.finalize(result)
                except Exception:  # noqa: BLE001
                    log.exception("回测失败状态落库失败 %s", cfg.run_id)
        finally:
            result.finished_at = datetime.now()
            result.elapsed_seconds = time.monotonic() - started
            self._recorder_events.close()
        return result

    # ------------------------------------------------------------------ #
    def _cost_echo(self) -> dict[str, Any]:
        """回显**实际生效**的成本口径，而不是请求里的原始字典。

        请求可能只填了佣金，其余由市场预设补齐——回显原始字典会让用户
        以为"我没开持仓费"，而引擎其实按预设收了。加密尤其要标清
        ``carry_mode``：现货做多不收费、永续才收资金费率，两者结果差 11%/年。
        """
        try:
            model = self.config.cost_model()
        except Exception:  # noqa: BLE001 - 回显失败不该影响回测
            return dict(self.config.cost or {})
        to_config = getattr(model, "to_config_dict", None)
        if to_config is None:
            return dict(self.config.cost or {})
        return {
            **to_config(),
            "carry_mode": getattr(model, "carry_mode", "none"),
            "carry_label": getattr(model, "carry_label", ""),
        }

    def _config_dict(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "strategy_id": cfg.strategy_id,
            "symbols": cfg.symbols,
            "start": cfg.start.isoformat(),
            "end": cfg.end.isoformat(),
            "initial_cash": cfg.initial_cash,
            "params": cfg.params,
            "cost": self._cost_echo(),
            "risk": cfg.risk,
            "benchmark": cfg.benchmark,
            "adjust": cfg.adjust,
            "volume_limit_pct": cfg.volume_limit_pct,
            "bar_interval": cfg.bar_interval,
        }

    def _run_native(self, frames: dict[str, pd.DataFrame], result: EngineResult) -> EngineResult:
        """C++ 快速路径：数据列化后交给 quant._core，结果结构与 Python 路径一致。"""
        import numpy as np

        from .. import core_native
        from ..strategy.custom import validate_spec

        # 拼装策略：C++ 编译前先过 Python 白名单校验（错误文案与 Python 路径一致）
        if self.config.strategy_id == "custom_rule":
            try:
                validate_spec(self.config.params.get("spec"))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"拼装策略 spec 无效：{exc}") from exc

        cfg = self.config
        symbols = [s for s in cfg.symbols if s in frames and len(frames[s])]
        trade_start_ns = int(pd.Timestamp(datetime.combine(cfg.start, datetime.min.time())).value)
        end_dt = pd.Timestamp(datetime.combine(cfg.end, datetime.max.time()))
        end_ns = int(end_dt.value)
        # frames 里可能含预热段（早于 cfg.start）。告诉 C++ 数据从哪开始，
        # 它会在 data_start_ns ~ trade_start_ns 之间只加热指标、不下单、不记快照。
        data_start_ns = trade_start_ns
        if self._warmup_note is not None:
            earliest = min(
                (frame["date"].iloc[0] for frame in frames.values() if len(frame)),
                default=None,
            )
            if earliest is not None:
                stamp = pd.Timestamp(earliest)
                if stamp.tz is not None:
                    stamp = stamp.tz_localize(None)
                data_start_ns = min(int(stamp.value), trade_start_ns)

        def cols_of(frame: pd.DataFrame) -> dict[str, np.ndarray]:
            def f(name: str) -> np.ndarray:
                if name in frame.columns:
                    values = pd.to_numeric(frame[name], errors="coerce").to_numpy(dtype="float64")
                else:
                    values = np.full(len(frame), np.nan)
                return values

            dates = pd.to_datetime(frame["date"])
            if dates.dt.tz is not None:
                dates = dates.dt.tz_localize(None)
            ns = dates.astype("datetime64[ns]").astype("int64").to_numpy()
            return {
                "dates": ns,
                "open": f("open"),
                "high": f("high"),
                "low": f("low"),
                "close": f("close"),
                "volume": f("volume"),
                "amount": f("amount"),
                "prev_close": f("prev_close"),
                "limit_up": f("limit_up"),
                "limit_down": f("limit_down"),
            }

        arrays = [cols_of(frames[s]) for s in symbols]
        extras: list[dict[str, np.ndarray]] = []
        # 需要 spec 的策略（custom_rule / news_dual_ma）统一走这里生成
        spec = core_native.spec_for_strategy(cfg.strategy_id, dict(cfg.params))
        if spec is not None:
            news_fields = sorted(
                {
                    str(item.get("field"))
                    for cond in spec.get("entry", []) + spec.get("exit", [])
                    for item in (cond.get("left"), cond.get("right"))
                    if isinstance(item, dict) and str(item.get("field", "")).startswith("news_")
                }
            )
            if spec.get("version") == 2:
                news_fields = sorted(
                    {
                        str(n.get("type"))
                        for n in spec.get("nodes", [])
                        if str(n.get("type", "")).startswith("news_")
                    }
                )
            if news_fields and self.news is not None:
                covered_bars = 0
                total_bars = 0
                for s in symbols:
                    frame = frames[s]
                    extra, covered, total = self._news_extras(s, frame, news_fields)
                    extras.append(extra)
                    covered_bars += covered
                    total_bars += total
                self._report_news_coverage(result, news_fields, covered_bars, total_bars)
            elif news_fields:
                # spec 引用了新闻字段但这次运行没有新闻数据源。
                #
                # 不能就这么把 spec 交给 C++：缺列时 Columns::at() 返回 NaN，
                # 而 NaN 参与任何比较都是 false —— 新闻条件恒不成立，回测
                # "跑通但零成交"，看起来像策略失效，实际是数据缺失。
                # （neutral 因子是 sentiment=0/confidence=0，与缺列不是一回事。）
                #
                # 正确做法：显式剥掉新闻条件，让策略退化成纯技术信号，
                # 并把"新闻过滤未生效"这个事实明确告警出来。
                before = len(spec.get("entry", []))
                spec = _strip_news_conditions(spec)
                removed = before - len(spec.get("entry", []))
                message = (
                    f"回测引用了新闻字段 {news_fields}，但本次运行没有新闻数据源；"
                    f"已剥掉 {removed} 条新闻入场条件，策略退化为纯技术信号。"
                    f"如需新闻过滤，请在「新闻」页录入数据，或传入 news=NewsFactorProvider。"
                )
                log.warning(message)
                # 只写 log 是不够的：日志文件用户看不到，结果里也没有痕迹，
                # 于是"新闻过滤没生效"这件事对使用者完全不可见。必须同时
                # 落进 result.logs（进 API 响应与前端运行日志面板）。
                result.logs.append(
                    {
                        "ts": datetime.now().isoformat(),
                        "level": "warning",
                        "message": message,
                    }
                )
        # --- Python 算子列（研究通道）------------------------------------- #
        #
        # 算子用 Python 写、全序列预计算、作为 extras 列喂给 C++。C++ 主循环
        # 不需要任何改动：它从 Columns::at() 按列名取值，取不到返回 NaN。
        # 这样"试一个新指标"不必改 C++、重编译、重启 —— 研究阶段最频繁的动作
        # 从几分钟降到秒级。代价是只有 Python 通道能算，进生产要重写成 C++。
        if spec is not None:
            from ..strategy.operators import (
                compute_operator,
                operator_fields_in_spec,
                registered,
                resolve_operator,
            )

            op_fields = operator_fields_in_spec(spec)
            if op_fields:
                # 先整体体检，再统一告警。逐个算的时候各自打 log 用户看不到，
                # 结果是"策略不成交但不知道为什么"。
                problems = {f: resolve_operator(f) for f in op_fields}
                problems = {f: why for f, why in problems.items() if why}

                for s_idx, s in enumerate(symbols):
                    while len(extras) <= s_idx:
                        extras.append({})
                    for field_name in op_fields:
                        if field_name in problems:
                            # 问题算子留空列（等价于全 NaN），不阻断其它算子
                            continue
                        extras[s_idx][field_name] = compute_operator(frames[s], field_name)

                if problems:
                    detail = "；".join(f"{f} → {why}" for f, why in problems.items())
                    message = (
                        f"spec 引用了 {len(problems)} 个不可用的 Python 算子字段：{detail}。"
                        f"这些字段全为 NaN，相关条件恒不成立，回测可能零成交。"
                        f"可用算子：{sorted(registered())}。"
                    )
                    log.warning(message)
                    result.logs.append(
                        {"ts": datetime.now().isoformat(), "level": "error", "message": message}
                    )

                usable = [f for f in op_fields if f not in problems]
                if usable:
                    result.logs.append(
                        {
                            "ts": datetime.now().isoformat(),
                            "level": "info",
                            "message": (
                                f"使用 {len(usable)} 个 Python 算子字段：{usable}。"
                                f"研究通道产物 —— 进生产需在 C++ 重写并过等价性测试。"
                            ),
                        }
                    )

        while len(extras) < len(symbols):
            extras.append({})

        # 成本假设必须写进结果日志：回测最常见的误读就是"策略年化 40%"
        # 而其实用了零滑点 + 零佣金。用户看的是报表不是代码，只能靠这里提示。
        self._report_cost_assumptions(result, cfg)

        progress = self._make_progress_cb()
        cost_model = (
            cfg.cost_model() if hasattr(cfg, "cost_model") else CostModel.for_market(cfg.market, cfg.cost)
        )
        raw_result = core_native._native.run_backtest(
            symbols,
            cfg.bar_interval,
            trade_start_ns,
            end_ns,
            cfg.initial_cash,
            cfg.risk_free_rate,
            cost_model.to_dict(),
            bool(cost_model.stamp_both_sides),
            cfg.volume_limit_pct,
            cfg.risk if cfg.risk is not None else DEFAULT_RULES,
            cfg.strategy_id,
            {
                **cfg.params,
                **({"spec": spec} if spec is not None else {}),
                # 交易日 → bar 数的换算只在 Python 侧做（时间语义单一真源），
                # C++ 引擎只把 rebalance_days 乘上这个数，不复制日历逻辑。
                "bars_per_day": bars_per_session_day(cfg.market, cfg.bar_interval),
            },
            [arr["dates"] for arr in arrays],
            [arr["open"] for arr in arrays],
            [arr["high"] for arr in arrays],
            [arr["low"] for arr in arrays],
            [arr["close"] for arr in arrays],
            [arr["volume"] for arr in arrays],
            [arr["amount"] for arr in arrays],
            [arr["prev_close"] for arr in arrays],
            [arr["limit_up"] for arr in arrays],
            [arr["limit_down"] for arr in arrays],
            extras,
            progress,
            int(cfg.max_order_age_days),
            cfg.direction,
            data_start_ns,
            # 事件窗口缩放：逐标的、与各自 dates 等长；无事件日历则传空
            [
                s if (s := self._position_scales(sym, frames[sym])) is not None else np.empty(0)
                for sym in symbols
            ],
        )

        result.status = raw_result.get("status", "finished")
        result.equity_curve = raw_result.get("equity_curve", [])
        result.trades = raw_result.get("trades", [])
        result.orders = raw_result.get("orders", [])
        result.positions = raw_result.get("positions", [])
        # C++ 引擎的日志之外，还要保留 Python 侧在调用前记的告警
        # （例如"新闻字段被剥掉"）—— 否则这些提示会被整体覆盖掉，
        # 用户在运行日志里看不到"策略已退化"这件事。
        result.logs = list(raw_result.get("logs", [])) + list(result.logs)

        # 预热段已在 C++ 侧处理（trade_start_ns 拦截下单 + 不记快照），
        # 这里无需再裁剪；只补一条说明让用户知道数据多加载过。
        if self._warmup_note is not None:
            load_start, trade_start, bars_needed = self._warmup_note
            result.logs.append(
                {
                    "ts": datetime.now().isoformat(),
                    "level": "info",
                    "message": (
                        f"指标预热：从 {load_start.isoformat()} 起多加载行情"
                        f"（{bars_needed} 根所需），仅用于加热指标；"
                        f"实际交易区间从 {trade_start.isoformat()} 开始。"
                    ),
                }
            )

        # metrics 仍由 Python 计算（与 Python 路径同一实现）
        curve = pd.DataFrame(result.equity_curve)
        if len(curve):
            equity = pd.Series(curve["total_equity"].to_numpy(), index=pd.to_datetime(curve["dt"]))
            from ..engine.paper import PaperEngine as _PE  # 复用成交重建，保证口径一致

            fills = [_PE._fill_from_record(t) for t in result.trades]
            result.metrics = compute(
                equity,
                trades=fills,
                initial_equity=cfg.initial_cash,
                rf_annual=cfg.risk_free_rate,
                benchmark=_align_benchmark(cfg.benchmark, frames, equity.index),
                exposure=average_exposure(curve),
                periods=infer_periods_per_year(equity, cfg.market, cfg.bar_interval),
            )
        if self.recorder is not None:
            self.recorder.finalize(result)
            for fill in result.trades:
                self.recorder.record_fill(fill)
            for order in result.orders:
                self.recorder.record_order(order)
        self._report(1.0, "完成")
        return result

    def _make_progress_cb(self):
        recorder = self.recorder

        def cb(progress: float, message: str) -> None:
            if recorder is not None:
                recorder.update_progress(progress, message)

        return cb

    def _report_cost_assumptions(self, result: EngineResult, cfg: EngineConfig) -> None:
        """把成本假设落进运行日志，避免用户误读一个乐观的回测结果。

        零滑点/零佣金的回测不是"错"，但它回答的是"在完美世界里这个信号赚不赚钱"，
        而不是"我实盘能赚多少"。这两者的差距在小资金、高换手策略上可以是
        全部收益。必须让用户在结果页一眼看到。
        """
        try:
            cost = cfg.cost_model()
        except Exception:  # noqa: BLE001 - 取不到成本模型不影响回测本身
            return
        if getattr(cost, "is_zero_cost", False):
            level = "error"
            message = (
                "本次回测未计任何交易成本（佣金/印花税/滑点均为 0）。"
                "这是完美世界假设，实盘收益会显著低于此结果，请勿直接作为预期收益。"
            )
        elif getattr(cost, "is_zero_slippage", False):
            level = "warning"
            message = (
                "本次回测滑点为 0，成交价按理论价计算。高换手策略的实际收益会明显低于此结果；"
                "建议在成本设置里给 3~10bp 滑点后重跑对比。"
            )
        else:
            return
        log.warning(message)
        result.logs.append({"ts": datetime.now().isoformat(), "level": level, "message": message})

    def _bar_moment(self, stamp: object, market: Market) -> datetime:
        """把一根 bar 的时间戳翻译成 PIT 时刻（引擎内唯一入口）。

        分钟级 bar 自带精确时刻，必须保真 —— 若统一展开成"当天收盘"，7×24
        的加密行情一天 1440 根 bar 会压成同一时刻，新闻 PIT 与事件窗口全废。
        ``bar_interval`` 是权威信号，不靠"有无时分秒"猜（加密的 00:00 bar
        与日线时间戳完全相同）。
        """
        return bar_timestamp(
            pd.Timestamp(stamp).to_pydatetime(),
            market,
            semantics=self._stamp_semantics,
            intraday=self.config.bar_interval != "1d",
        )

    def _news_moments(self, symbol: str, stamps: pd.Series) -> list[datetime]:
        """把 bar 时间戳序列翻译成新闻因子的 PIT 时刻。

        这一步是时区正确性的唯一入口。`frame["date"]` 是**交易所当地日期**
        的 naive 时间戳（恒为 00:00），而新闻的 `published_at` 是 **UTC**。
        直接拿 bar 的 00:00 去比，等于把 UTC 与当地日历混用：

        * 美股 2026-11-05 的 bar 若按 00:00 解释，当天 09:30 开盘后才发布的
          新闻全部“看不见”，且 UTC 16:00~23:59 的新闻会落到次日凌晨，
          造成一整天的归日错位。
        * 实测崩盘日附近一天有 41 条新闻被归错日。

        改用 :func:`quant.core.market_calendar.bar_timestamp` 后，日线 bar 被翻译成
        「该市场当天收盘时刻」（美股=美东 16:00 → UTC 21:00），当天全天新闻
        可见，信号在收盘后产生、次一交易日开盘执行 —— 既无未来函数，也
        不会白丢一天。分钟级 bar 则保留其自带时刻。
        """
        market = market_of(symbol)
        return [self._bar_moment(row, market) for row in stamps]

    def _position_scales(self, symbol: str, frame: pd.DataFrame) -> np.ndarray | None:
        """按 bar 计算事件窗口的仓位缩放因子（无事件日历时返回 None）。

        与 :meth:`_news_moments` 共用同一套时刻语义 —— 这是刻意的：新闻可见性
        与事件窗口判定若用不同口径，会出现「新闻还没触发减仓，减仓窗口却已经
        打开/关闭」的错位。

        C++ 路径靠这张表做 O(1) 查表，Python 路径（纸盘/实盘）走
        :meth:`EventCalendar.scale_at`，两边取同一个决策函数，避免回测与实盘漂移。
        """
        if not self.events or not len(frame):
            return None
        market = market_of(symbol)
        values = [self.events.scale_at(self._bar_moment(ts, market), market).scale for ts in frame["date"]]
        return np.asarray(values, dtype="float64")

    def _news_extras(
        self,
        symbol: str,
        frame: pd.DataFrame,
        news_fields: list[str],
    ) -> tuple[dict[str, np.ndarray], int, int]:
        """按 bar 生成新闻列，并返回（列, 有新闻的 bar 数, 总 bar 数）。

        同一根 bar 上多个新闻字段共用一次 ``factor()`` 调用 —— provider 内部
        按 ``(symbol, as_of, window)`` 缓存，重复调用不会重算，但拿到同一个
        对象能让"这根 bar 有没有新闻"只判断一次。
        """
        stamps = pd.to_datetime(frame["date"])
        # NewsFactorProvider 的接口是 factor()；早期这里误写成
        # news_factor_at()（那是 Strategy 基类的方法），导致拼装策略一旦
        # 用到新闻字段、走 C++ 路径就 AttributeError。
        moments = self._news_moments(symbol, stamps)
        by_window: dict[str, list] = {}
        for field in news_fields:
            _, window = NEWS_FIELDS[field]
            if window not in by_window:
                by_window[window] = [self.news.factor(symbol, as_of=at, window=window) for at in moments]
        extra: dict[str, np.ndarray] = {}
        for field in news_fields:
            metric, window = NEWS_FIELDS[field]
            extra[field] = np.array([getattr(f, metric) for f in by_window[window]], dtype="float64")
        # 覆盖率按首个字段所用窗口统计：绝大多数 spec 只用一个窗口，
        # 混用（1h + 1d）时以第一条为准，足以反映"新闻到底有没有进来"。
        first_window = NEWS_FIELDS[news_fields[0]][1]
        covered = sum(1 for f in by_window[first_window] if getattr(f, "event_count", 0))
        return extra, covered, len(stamps)

    def _report_news_coverage(
        self,
        result: EngineResult,
        news_fields: list[str],
        covered: int,
        total: int,
    ) -> None:
        """把"新闻因子覆盖了多少根 bar"写进运行日志。

        不写会怎样：新闻源接上了、因子全是中性值，C++ 照常求值，条件恒被
        满足或被拒绝，最终结果与"没有新闻"一模一样，而用户看到的只是一份
        正常的回测报告。这种"看起来成功"的失效必须留下痕迹。
        """
        windows = sorted({NEWS_FIELDS[f][1] for f in news_fields})
        ratio = (covered / total) if total else 0.0
        message = (
            f"新闻因子覆盖 {covered}/{total} 根 bar（{ratio:.0%}），窗口 {','.join(windows)}；"
            f"其余 bar 按中性因子（情绪 0 / 置信度 0）参与计算。"
        )
        level = "info"
        if covered == 0:
            level = "warning"
            message += (
                "本区间没有任何新闻落入窗口，新闻条件实际不起作用，"
                "策略等价于纯技术信号。请检查新闻数据的时间范围是否覆盖回测区间。"
            )
        elif ratio < 0.05:
            message += "覆盖率低于 5%，新闻过滤对结果的影响可以忽略。"
        log.log(logging.WARNING if level == "warning" else logging.INFO, message)
        result.logs.append({"ts": datetime.now().isoformat(), "level": level, "message": message})
        # 日线 + 1h 窗口是典型的"永远看不到新闻"组合：日线 bar 的时间戳是
        # 交易日 00:00，1h 窗口只能看到前一天 23:00~00:00 的新闻。
        if self.config.bar_interval == "1d" and "1h" in windows and covered == 0:
            hint = (
                "日线回测配 1h 新闻窗口时，每根 bar 只能看到前一日 23:00~00:00 的新闻；"
                "如需新闻真正参与，请把 news_window 设为 1d。"
            )
            log.warning(hint)
            result.logs.append({"ts": datetime.now().isoformat(), "level": "warning", "message": hint})

    def _warmup_bars(self) -> int:
        """指标预热所需的额外 bar 数。

        指标用 ``rolling(period, min_periods=period)``：前 ``period-1`` 根没有值。
        若从 ``start`` 才开始取数，最长的那个周期在区间前段全为 NaN，
        这段里的金叉/死叉**根本检测不到** —— 表现为"同样的策略和参数，
        只是把起始日期改晚一周，一笔都不成交"。

        例：3/8 双均线，start=2026-10-20 时 10-28 的金叉被吃掉（0 成交）；
        把 start 提前到 10-06 就在 10-29 正常买入。

        实盘侧本来就有 ``warmup_days=120``（``engine/live.py``），
        回测缺这一层等于"实盘能触发的信号、回测里消失"，两边对不上。
        """
        periods: list[int] = []
        for key in _PERIOD_PARAM_KEYS:
            value = self.config.params.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                periods.append(int(value))
        spec = self.config.params.get("spec")
        if isinstance(spec, dict):
            # 拼装策略：指标周期写在 spec 的 indicator 节点里
            for node in _walk_spec_nodes(spec):
                params = node.get("params")
                if isinstance(params, dict):
                    for key in _PERIOD_PARAM_KEYS:
                        value = params.get(key)
                        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                            periods.append(int(value))
        if not periods:
            return 0
        return max(periods)

    def _load_frames(self) -> dict[str, pd.DataFrame]:
        frames: dict[str, pd.DataFrame] = {}
        minute = self.config.bar_interval != "1d"
        # 多取一段用于指标预热，但交易只从 config.start 开始（见 _trading_dates / index_map）
        warmup = self._warmup_bars()
        if warmup:
            pad = timedelta(days=int(warmup * _WARMUP_DAY_FACTOR) + _WARMUP_MIN_DAYS)
            load_start = self.config.start - pad
            log.info("指标预热：多加载 %d 天（%d 根所需 bar）", pad.days, warmup)
            self._warmup_note = (load_start, self.config.start, warmup)
        else:
            load_start = self.config.start
        for symbol in self.config.symbols:
            if minute:
                start_dt = datetime.combine(load_start, datetime.min.time())
                end_dt = datetime.combine(self.config.end, datetime.max.time())
                frame = self.data.minute_bars(symbol, start_dt, end_dt, freq=self.config.bar_interval)
            else:
                frame = self.data.bars(symbol, load_start, self.config.end)
            if frame is None or len(frame) == 0:
                log.warning("标的 %s 无数据，已跳过", symbol)
                continue
            frames[symbol] = frame.reset_index(drop=True)
        return frames

    @staticmethod
    def _trading_dates(frames: dict[str, pd.DataFrame]) -> list[date]:
        dates: set[date] = set()
        for frame in frames.values():
            dates.update(frame["date"].dt.date.tolist())
        return sorted(dates)

    def _build_session(self, frames: dict[str, pd.DataFrame]) -> TradingSession:
        cfg = self.config
        cost = cfg.cost_model() if hasattr(cfg, "cost_model") else CostModel.for_market(cfg.market, cfg.cost)
        account = Account(cfg.initial_cash, name=cfg.run_id)
        matching = MatchingEngine(cost, volume_limit_pct=cfg.volume_limit_pct, impact_coef=cfg.impact_coef)

        # 用首日前的收盘价初始化重估价格，避免第一天空仓时净值为 0
        for symbol, frame in frames.items():
            account.mark_price(symbol, float(frame["close"].iloc[0]))

        broker = SimBroker(
            account,
            self.bus,
            matching=matching,
            match_on_submit=False,
            name=f"backtest:{cfg.run_id}",
            max_order_age_days=cfg.max_order_age_days,
        )
        risk = RiskManager.from_config(cfg.risk, bus=self.bus)
        strategy_cls: type[Strategy] = get_strategy(cfg.strategy_id)

        session = TradingSession(
            strategy_cls=strategy_cls,
            strategy_params=cfg.params,
            account=account,
            broker=broker,
            risk=risk,
            clock=SimClock(cfg.start),
            bus=self.bus,
            frames=frames,
            strategy_name=cfg.strategy_id,
            recorder=self.recorder,
            news=self.news,
            direction=cfg.direction,
            event_calendar=self.events,
            bar_interval=cfg.bar_interval,
        )

        # 把订单/成交也转给记录器（若提供）
        if self.recorder is not None:
            self.bus.subscribe(EventType.ORDER, lambda e: self.recorder.record_order_event(e.payload))
            self.bus.subscribe(EventType.FILL, lambda e: self.recorder.record_fill_event(e.payload))
            self.bus.subscribe(EventType.LOG, lambda e: self.recorder.record_log_event(e.payload))
        return session

    # ------------------------------------------------------------------ #
    def _finalize(
        self, result: EngineResult, session: TradingSession, frames: dict[str, pd.DataFrame]
    ) -> None:
        cfg = self.config
        curve = pd.DataFrame(session.equity_curve)
        equity = pd.Series(curve["total_equity"].to_numpy(), index=pd.to_datetime(curve["dt"]))
        trades = session.fills

        benchmark_curve = _align_benchmark(cfg.benchmark, frames, equity.index)

        result.metrics = compute(
            equity,
            trades=trades,
            initial_equity=cfg.initial_cash,
            rf_annual=cfg.risk_free_rate,
            benchmark=benchmark_curve,
            exposure=average_exposure(curve),
            periods=infer_periods_per_year(equity, cfg.market, cfg.bar_interval),
        )
        result.equity_curve = session.equity_curve
        result.trades = [t.to_dict() for t in trades]
        result.orders = [o.to_dict() for o in session.orders]
        result.positions = [p.to_dict() for p in session.account.positions.values() if not p.is_flat]
        result.logs = [
            {"ts": e.ts.isoformat(), **e.payload}
            for e in self._recorder_events.events
            if e.type is EventType.LOG
        ]

        if self.recorder is not None:
            self.recorder.finalize(result)

    def stop(self) -> None:
        self.cancel()

    # ------------------------------------------------------------------ #
    @property
    def session(self) -> TradingSession | None:
        return self._session


__all__ = ["BacktestEngine"]
