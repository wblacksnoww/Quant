"""盘中触发判定：用日线 OHLC 模拟盘中止损。

核心要守的两件事：
1. **不能有未来函数** —— 触发判断只能看当天 OHLC 与上一根 bar 算出的条件价。
2. **保守假设** —— 同一根 bar 多线命中时无法还原盘中路径，必须按不利方向。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from quant.core.types import Bar
from quant.strategy.intraday import (
    FillReference,
    IntradayGuard,
    TriggerKind,
    TriggerSpec,
    evaluate_exit,
)


def bar(
    open_: float,
    high: float,
    low: float,
    close: float,
    *,
    symbol: str = "US:NVDA",
    day: int = 5,
) -> Bar:
    return Bar(
        symbol=symbol,
        dt=datetime(2026, 11, day),
        open=open_,
        high=high,
        low=low,
        close=close,
    )


class TestStopLoss:
    def test_triggers_when_low_breaks_stop(self):
        """盘中跌破止损线 → 触发，按止损价成交。"""
        result = evaluate_exit(bar(200, 202, 195, 196), stop_loss=198)
        assert result.triggered
        assert result.kind is TriggerKind.STOP_LOSS
        assert result.fill_price == 198

    def test_no_trigger_when_low_above_stop(self):
        result = evaluate_exit(bar(200, 202, 199, 201), stop_loss=198)
        assert not result.triggered

    def test_gap_down_fills_at_open_not_stop(self):
        """开盘已跳空跌破止损线：止损价根本成交不到，必须按开盘价。"""
        result = evaluate_exit(bar(190, 192, 188, 189), stop_loss=198)
        assert result.triggered
        assert result.fill_price == 190, "跳空时必须按开盘价成交，否则低估亏损"
        assert result.fill_price < 198

    def test_gap_down_is_worse_than_stop(self):
        """保守性检查：跳空成交价必须比止损价更不利。"""
        result = evaluate_exit(bar(185, 190, 180, 182), stop_loss=198)
        assert result.fill_price <= 198


class TestTakeProfit:
    def test_triggers_when_high_crosses(self):
        result = evaluate_exit(bar(200, 215, 199, 214), take_profit=210)
        assert result.triggered
        assert result.kind is TriggerKind.TAKE_PROFIT
        assert result.fill_price == 210

    def test_gap_up_fills_at_open(self):
        result = evaluate_exit(bar(220, 222, 218, 221), take_profit=210)
        assert result.fill_price == 220


class TestPriority:
    def test_stop_loss_beats_take_profit(self):
        """同一 bar 两条线都命中且无法判断先后 → 按止损（风控优先）。"""
        result = evaluate_exit(bar(200, 215, 190, 200), stop_loss=195, take_profit=210)
        assert result.kind is TriggerKind.STOP_LOSS
        assert result.ambiguous, "必须标记为歧义，供审计"

    def test_ambiguous_flag_set(self):
        result = evaluate_exit(bar(200, 215, 190, 200), stop_loss=195, take_profit=210)
        assert result.ambiguous

    def test_single_hit_not_ambiguous(self):
        result = evaluate_exit(bar(200, 202, 190, 195), stop_loss=195)
        assert result.triggered and not result.ambiguous


class TestNewsExit:
    def test_news_exit_fills_at_close(self):
        """新闻信号来自收盘后，按收盘价执行。"""
        result = evaluate_exit(bar(200, 202, 199, 196), news_exit=True)
        assert result.triggered
        assert result.kind is TriggerKind.NEWS_EXIT
        assert result.fill_price == 196

    def test_price_trigger_beats_news_exit(self):
        result = evaluate_exit(bar(200, 202, 190, 195), stop_loss=195, news_exit=True)
        assert result.kind is TriggerKind.STOP_LOSS


class TestDisabled:
    def test_no_conditions_never_triggers(self):
        result = evaluate_exit(bar(200, 210, 190, 200))
        assert not result.triggered

    def test_zero_price_ignored(self):
        result = evaluate_exit(bar(200, 210, 190, 200), stop_loss=0, take_profit=0)
        assert not result.triggered


class TestGuardState:
    def test_same_day_fires_once(self):
        guard = IntradayGuard()
        b = bar(200, 202, 190, 195)
        assert guard.evaluate(b, stop_loss=195).triggered
        assert not guard.evaluate(b, stop_loss=195).triggered, "同一根 bar 不能重复触发"

    def test_resets_on_new_day(self):
        guard = IntradayGuard()
        assert guard.evaluate(bar(200, 202, 190, 195, day=5), stop_loss=195).triggered
        assert guard.evaluate(bar(200, 202, 190, 195, day=6), stop_loss=195).triggered

    def test_symbols_independent(self):
        guard = IntradayGuard()
        assert guard.evaluate(bar(200, 202, 190, 195, symbol="US:NVDA"), stop_loss=195).triggered
        assert guard.evaluate(bar(200, 202, 190, 195, symbol="US:AAPL"), stop_loss=195).triggered


class TestNoLookahead:
    def test_decision_uses_only_ohlc_and_threshold(self):
        """同样的 OHLC 与阈值，无论收盘价高低，判定必须一致。

        这是防未来函数的直接检验：若实现里偷看了 close 去"修正"判定，
        这条会失败。
        """
        a = evaluate_exit(bar(200, 205, 190, 191), stop_loss=195)
        b = evaluate_exit(bar(200, 205, 190, 204), stop_loss=195)
        assert a.triggered == b.triggered
        assert a.fill_price == b.fill_price


class TestRealCrashScenario:
    """2026-11-05 NVDA 崩盘日的真实 OHLC。"""

    def test_crash_day_with_stop_at_prev_close_2pct(self):
        """前收 200.13，2% 止损线 = 196.13。

        开盘 196.07 已跌破 → 按开盘价 196.07 成交，
        而不是按 196.13 成交（那一天的跌幅比止损线更深）。
        """
        crash = bar(196.07, 196.25, 181.46, 181.60)
        stop = 200.13 * 0.98
        result = evaluate_exit(crash, stop_loss=stop)
        assert result.triggered
        assert result.fill_price == pytest.approx(196.07)
        loss_pct = (result.fill_price / 200.13 - 1) * 100
        assert loss_pct == pytest.approx(-2.03, abs=0.01), f"止损后亏损应约 -2.03%，实际 {loss_pct:.2f}%"

    def test_crash_day_intraday_stop_saves_the_rest(self):
        """没有止损时亏 −9.26%，有止损时亏 −2.03%：省下 7.2 个点。"""
        crash = bar(196.07, 196.25, 181.46, 181.60)
        no_stop = (crash.close / 200.13 - 1) * 100
        with_stop = (evaluate_exit(crash, stop_loss=200.13 * 0.98).fill_price / 200.13 - 1) * 100
        saved = with_stop - no_stop  # 两者都是负数，差距为正即「少亏」
        assert no_stop == pytest.approx(-9.26, abs=0.01)
        assert with_stop == pytest.approx(-2.03, abs=0.01)
        assert saved > 7, f"应省下 7 个点以上，实际 {saved:.2f}"


class TestFillReference:
    def test_trigger_price_reference_is_available(self):
        spec = TriggerSpec(TriggerKind.STOP_LOSS, 198, FillReference.TRIGGER_PRICE)
        assert spec.price == 198
        assert spec.reference is FillReference.TRIGGER_PRICE

    def test_default_reference_is_conservative(self):
        spec = TriggerSpec(TriggerKind.STOP_LOSS, 198)
        assert spec.reference is FillReference.LOWER
