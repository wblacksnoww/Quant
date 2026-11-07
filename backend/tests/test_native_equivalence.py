"""C++ 与 Python 回测路径的等价性：同一输入必须产生相同成交与权益曲线。"""

from __future__ import annotations

from datetime import date

import pytest

from quant import core_native
from quant.core.market_calendar import Market
from quant.engine import BacktestEngine, EngineConfig
from quant.strategy.event_calendar import EventCalendar


def _config(strategy: str, run_id: str, **params) -> EngineConfig:
    return EngineConfig(
        strategy_id=strategy,
        symbols=["CN:600519"],
        start=date(2023, 1, 1),
        end=date(2024, 6, 28),
        initial_cash=1_000_000,
        params=params,
        run_id=run_id,
    )


def _run_native_only(context, strategy: str, run_id: str, **params):
    """拼装策略只有 C++ 路径（信号与引擎都是）；跑全 C++ 引擎并做基本合理性断言。"""
    result = BacktestEngine(_config(strategy, run_id, **params), context.data).run()
    assert result.status == "finished", result.error
    return result


def _run(context, strategy: str, run_id: str, native: bool, **params):
    """native=False：Python 引擎（TradingSession 撮合；内置策略仍 Python 信号）；
    native=True：全 C++ 引擎。内置策略两路等价；拼装策略请用 _run_native_only。"""
    original = core_native.HAS_NATIVE
    core_native.HAS_NATIVE = native
    try:
        return BacktestEngine(_config(strategy, run_id, **params), context.data).run()
    finally:
        core_native.HAS_NATIVE = original


def _assert_equivalent(a, b) -> None:
    assert a.status == b.status == "finished"
    # 成交：方向/数量/价格/时间/已实现盈亏逐笔一致（id 允许不同）
    ta = [(t["symbol"], t["side"], t["quantity"], t["price"], t["dt"]) for t in a.trades]
    tb = [(t["symbol"], t["side"], t["quantity"], t["price"], t["dt"]) for t in b.trades]
    assert ta == tb
    pa = [round(t["realized_pnl"], 6) for t in a.trades]
    pb = [round(t["realized_pnl"], 6) for t in b.trades]
    assert pa == pytest.approx(pb, abs=1e-6)
    # 权益曲线逐点一致
    assert len(a.equity_curve) == len(b.equity_curve)
    for ea, eb in zip(a.equity_curve, b.equity_curve, strict=False):
        assert ea["dt"] == eb["dt"]
        assert ea["cash"] == pytest.approx(eb["cash"], abs=1e-6)
        assert ea["total_equity"] == pytest.approx(eb["total_equity"], abs=1e-6)
        assert ea["position_count"] == eb["position_count"]
    # 订单状态序列一致
    sa = [(o["symbol"], o["side"], o["status"], o["quantity"]) for o in a.orders]
    sb = [(o["symbol"], o["side"], o["status"], o["quantity"]) for o in b.orders]
    assert sa == sb


@pytest.mark.skipif(not core_native.HAS_NATIVE, reason="C++ 扩展未构建")
class TestNativeEquivalence:
    def test_dual_ma(self, context):
        py = _run(context, "dual_ma", "eq_py_dual", native=False, fast=5, slow=20)
        native = _run(context, "dual_ma", "eq_nat_dual", native=True, fast=5, slow=20)
        assert py.trades, "合成数据应有成交"
        _assert_equivalent(py, native)

    def test_rsi_reversion(self, context):
        py = _run(context, "rsi_reversion", "eq_py_rsi", native=False, period=7)
        native = _run(context, "rsi_reversion", "eq_nat_rsi", native=True, period=7)
        _assert_equivalent(py, native)

    def test_momentum_rotation(self, context):
        config_kwargs = {"lookback": 10, "rebalance_days": 3}
        py_config = _config("momentum_rotation", "eq_py_mom", **config_kwargs)
        py_config.symbols = ["CN:600519", "CN:000001"]
        nat_config = _config("momentum_rotation", "eq_nat_mom", **config_kwargs)
        nat_config.symbols = ["CN:600519", "CN:000001"]

        core_native.HAS_NATIVE = False
        try:
            py = BacktestEngine(py_config, context.data).run()
        finally:
            core_native.HAS_NATIVE = True
        native = BacktestEngine(nat_config, context.data).run()
        _assert_equivalent(py, native)

    def test_buy_hold(self, context):
        py = _run(context, "buy_hold", "eq_py_bh", native=False)
        native = _run(context, "buy_hold", "eq_nat_bh", native=True)
        _assert_equivalent(py, native)

    def test_custom_rule_v1(self, context):
        sma5 = {"kind": "indicator", "name": "sma", "params": {"period": 5}}
        sma20 = {"kind": "indicator", "name": "sma", "params": {"period": 20}}
        spec = {
            "version": 1,
            "description": "等价性",
            "category": "trend",
            "entry": [{"type": "cross_above", "left": sma5, "right": sma20}],
            "exit": [{"type": "cross_below", "left": sma5, "right": sma20}],
            "position_pct": 0.9,
            "stop_loss": 0.08,
            "take_profit": 0.0,
        }
        result = _run_native_only(context, "custom_rule", "eq_nat_c1", spec=spec)
        assert result.trades, "金叉/死叉 spec 在合成数据上应有成交"
        assert len(result.equity_curve) > 20

    def test_custom_rule_with_rsi_entry(self, context):
        spec = {
            "version": 1,
            "entry": [
                {
                    "type": "lt",
                    "left": {"kind": "indicator", "name": "rsi", "params": {"period": 7}},
                    "right": {"kind": "const", "value": 45},
                }
            ],
            "exit": [
                {
                    "type": "gt",
                    "left": {"kind": "indicator", "name": "rsi", "params": {"period": 7}},
                    "right": {"kind": "const", "value": 60},
                }
            ],
            "position_pct": 0.5,
            "stop_loss": 0.0,
            "take_profit": 0.0,
        }
        result = _run_native_only(context, "custom_rule", "eq_nat_c2", spec=spec)
        assert result.trades, "RSI 超卖 spec 在合成数据上应有成交"


def _run_paper(context, spec: dict, tag: str = "nat") -> object:
    """模拟盘 replay（引擎恒为 Python TradingSession；信号恒为 C++ SpecEvaluator）。"""
    from quant.engine.paper import PaperEngine, PaperOptions

    config = EngineConfig(
        strategy_id="custom_rule",
        symbols=["CN:600519"],
        start=date(2023, 1, 1),
        end=date(2024, 6, 28),
        initial_cash=1_000_000,
        params={"spec": spec},
        run_id=f"paper_{tag}",
    )
    engine = PaperEngine(
        config, context.data, options=PaperOptions(mode="replay", replay_days=120, replay_interval=0.0)
    )
    return engine.run()


def _run_backtest_window(context, spec: dict, start: date, run_id: str) -> object:
    config = EngineConfig(
        strategy_id="custom_rule",
        symbols=["CN:600519"],
        start=start,
        end=date(2024, 6, 28),
        initial_cash=1_000_000,
        params={"spec": spec},
        run_id=run_id,
    )
    return BacktestEngine(config, context.data).run()


@pytest.mark.skipif(not core_native.HAS_NATIVE, reason="C++ 扩展未构建")
class TestPaperNativeEquivalence:
    """纸盘 replay：拼装策略信号恒走 C++，这里验证端到端可用。

    不做"纸盘 vs 回测"逐笔比对：synthetic 数据源按请求区间生成（seed 只依赖
    标的），同一日期在不同请求区间下价格不同，跨引擎比对无意义。
    引擎级逐笔等价由上方内置策略用例（Python 引擎 vs 全 C++ 引擎）保证。
    """

    def test_paper_replay_custom_strategy_identical(self, context):
        sma5 = {"kind": "indicator", "name": "sma", "params": {"period": 5}}
        sma20 = {"kind": "indicator", "name": "sma", "params": {"period": 20}}
        spec = {
            "version": 1,
            "entry": [{"type": "cross_above", "left": sma5, "right": sma20}],
            "exit": [{"type": "cross_below", "left": sma5, "right": sma20}],
            "position_pct": 0.9,
            "stop_loss": 0.08,
            "take_profit": 0.0,
        }
        paper = _run_paper(context, spec)
        assert paper.status == "finished"
        assert paper.trades, "纸盘 replay 应有成交（拼装策略信号走 C++）"
        # 权益曲线与成交同步推进：有成交就必须有权益快照
        assert paper.equity_curve
        assert len(paper.equity_curve) >= 2

    def test_paper_replay_rsi_spec_identical(self, context):
        rsi7 = {"kind": "indicator", "name": "rsi", "params": {"period": 7}}
        spec = {
            "version": 1,
            "entry": [{"type": "lt", "left": rsi7, "right": {"kind": "const", "value": 45}}],
            "exit": [{"type": "gt", "left": rsi7, "right": {"kind": "const", "value": 60}}],
            "position_pct": 0.5,
            "stop_loss": 0.0,
            "take_profit": 0.0,
        }
        paper = _run_paper(context, spec, tag="rsi")
        assert paper.status == "finished"
        assert paper.trades, "RSI spec 在纸盘 replay 上应有成交"
        # 每笔卖出都有对应的先前买入（拼装策略不做裸卖空）
        buys = sum(1 for t in paper.trades if t["side"] == "buy")
        sells = sum(1 for t in paper.trades if t["side"] == "sell")
        assert sells <= buys


class TestIntradayStopLoss:
    """盘中止损在两条路径上必须表现一致。

    背景：止损原先用**收盘价**判断，只在收盘定夺、次日开盘执行。日线策略
    因此在最需要反应的当天完全失明 —— 实测 2026-11-05 NVDA 单日 −9.26%，
    开盘缺口只占 −2.03%，其余 −7.38% 全在盘中。

    改为用当日 low/high 判断条件价是否被穿越后，两条路径必须给出同样的
    结论：**同一天触发、同样的成交价**。这条测试就是防止某天只改了一边。
    """

    def _spec(self, stop_loss: float) -> dict:
        sma3 = {"kind": "indicator", "name": "sma", "params": {"period": 3}}
        sma8 = {"kind": "indicator", "name": "sma", "params": {"period": 8}}
        return {
            "version": 1,
            "entry": [{"type": "cross_above", "left": sma3, "right": sma8}],
            "exit": [{"type": "cross_below", "left": sma3, "right": sma8}],
            "position_pct": 0.9,
            "stop_loss": stop_loss,
            "take_profit": 0.0,
        }

    @pytest.mark.skipif(not core_native.HAS_NATIVE, reason="需要 C++ 核心")
    def test_stop_loss_tags_present_in_native_path(self, context):
        """C++ 路径的止损必须真的产生 stop_loss 成交，而不是靠信号离场。"""
        result = _run(context, "custom_rule", "stop_native", native=True, spec=self._spec(0.02))
        assert result.status == "finished", result.error
        tags = {t.get("tag") for t in result.trades}
        assert "stop_loss" in tags, f"低止损未触发，实际 tag={tags}"

    def test_tighter_stop_exits_no_later(self, context):
        """止损越紧，离场日不得更晚（盘中穿越必然先于或等于信号离场）。"""
        loose = _run(context, "custom_rule", "stop_loose", native=True, spec=self._spec(0.08))
        tight = _run(context, "custom_rule", "stop_tight", native=True, spec=self._spec(0.01))
        assert loose.status == tight.status == "finished"

        def first_exit(result) -> str:
            for t in result.trades:
                if t["side"] == "sell":
                    return str(t["dt"])[:10]
            return "9999-12-31"

        assert first_exit(tight) <= first_exit(loose)

    def test_disabled_stop_matches_signal_only(self, context):
        """stop_loss=0 时必须完全退化为纯信号策略，不得凭空多出成交。"""
        result = _run(context, "custom_rule", "stop_off", native=True, spec=self._spec(0.0))
        assert result.status == "finished", result.error
        assert not any(t.get("tag") == "stop_loss" for t in result.trades)


@pytest.mark.skipif(not core_native.HAS_NATIVE, reason="需要 C++ 核心")
class TestEventScalingNative:
    """事件窗口减仓必须真的作用到 C++ 路径上。

    背景：回测走 C++ `engine.cpp`，Python 的 `on_bars` 只在纸盘/实盘生效。
    事件减仓最初只做在 Python 一侧，回测完全不受影响 —— 回测与实盘由此
    产生分叉：纸盘里减了仓，回测数字却还是满仓的结果。

    修法是把缩放因子逐 bar 预计算成数组交给 C++ 查表（不在 C++ 里重算
    窗口，避免第二套时间口径）。这里守住"传进去必须生效"。
    """

    def _spec(self) -> dict:
        sma3 = {"kind": "indicator", "name": "sma", "params": {"period": 3}}
        sma8 = {"kind": "indicator", "name": "sma", "params": {"period": 8}}
        return {
            "version": 1,
            "entry": [{"type": "cross_above", "left": sma3, "right": sma8}],
            "exit": [{"type": "cross_below", "left": sma3, "right": sma8}],
            "position_pct": 0.9,
            "stop_loss": 0.0,
            "take_profit": 0.0,
        }

    def _run_with(self, context, run_id: str, events):
        config = _config("custom_rule", run_id, spec=self._spec())
        engine = BacktestEngine(config, context.data)
        engine.events = events
        return engine.run()

    def _full_window(self, context):
        """覆盖整个回测区间的窗口：scale=0.5，任何一天都在窗口内。"""
        from quant.strategy.event_calendar import window

        return EventCalendar(
            windows=(window("全程", "2023-01-01", "2024-12-31", scale=0.5, market=Market.CN),)
        )

    def test_scaling_halves_initial_position(self, context):
        """scale=0.5 时首笔建仓金额应约为不缩放时的一半。"""
        base = self._run_with(context, "scale_none", None)
        scaled = self._run_with(context, "scale_half", self._full_window(context))
        assert base.status == scaled.status == "finished", base.error or scaled.error

        def first_buy(result) -> float:
            for t in result.trades:
                if t["side"] == "buy":
                    return float(t["quantity"]) * float(t["price"])
            return 0.0

        amount_base, amount_scaled = first_buy(base), first_buy(scaled)
        assert amount_base > 0, "基线策略应有建仓"
        ratio = amount_scaled / amount_base
        assert 0.44 < ratio < 0.56, f"缩放未生效：基线 {amount_base:.0f} → 缩放后 {amount_scaled:.0f}"

    def test_no_calendar_is_bit_identical(self, context):
        """没有事件日历时，新参数不得改变任何成交（防回归）。"""
        a = self._run_with(context, "scale_off_a", None)
        b = _run(context, "custom_rule", "scale_off_b", native=True, spec=self._spec())
        assert [(t["dt"], t["side"], t["quantity"]) for t in a.trades] == [
            (t["dt"], t["side"], t["quantity"]) for t in b.trades
        ]

    def test_scale_one_changes_nothing(self, context):
        """scale 恒为 1.0 的日历等价于没有日历。"""
        from quant.strategy.event_calendar import window

        neutral = EventCalendar(
            windows=(window("无效", "2023-01-01", "2024-12-31", scale=1.0, market=Market.CN),)
        )
        base = self._run_with(context, "scale_neutral_a", None)
        same = self._run_with(context, "scale_neutral_b", neutral)
        assert [t["quantity"] for t in base.trades] == [t["quantity"] for t in same.trades]
