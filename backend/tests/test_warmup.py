"""指标预热：把 start 改晚几天，成交不该凭空消失。

## 这个 bug 长什么样

`rolling(period, min_periods=period)` 让前 `period-1` 根 bar 全是 NaN。
如果回测严格从 `config.start` 取数，最长的那个周期在区间前段全是 NaN，
这段里的金叉/死叉**根本检测不到**，表现为"同样的策略和参数，只是把起始
日期改晚一周，一笔都不成交"。

实盘侧本来就有 `warmup_days=120`（`engine/live.py`），回测缺这一层等于
"实盘能触发的信号、回测里消失"，两边永远对不上。

## 这里守什么

1. 区间起点附近的信号能正常触发（预热补齐了 NaN 段）
2. 预热段本身不许成交、不许进权益曲线
3. Python 路径与 C++ 路径对预热的处理一致（逐笔成交、权益曲线逐点相同）
4. 预热不会越界取数（多加载的天数受周期约束，不是"从头开始读"）

第 3 条最关键：C++ 那条腿如果只用同一个时间戳既当"数据起点"又当"交易
起点"，就会变成"预热段可以下单"或"预热段完全没有数据"，两种都是静默错误。
"""

from __future__ import annotations

from datetime import date

import pytest

from quant import core_native
from quant.engine import BacktestEngine, EngineConfig
from quant.engine.backtest import _WARMUP_DAY_FACTOR, _WARMUP_MIN_DAYS

SYMBOL = "600519"


def _cfg(run_id: str, *, start: date, strategy_id: str = "dual_ma", params=None) -> EngineConfig:
    return EngineConfig(
        strategy_id=strategy_id,
        symbols=[SYMBOL],
        start=start,
        end=date(2024, 6, 30),
        initial_cash=1_000_000,
        params=params if params is not None else {"fast": 10, "slow": 30},
        cost={},
        run_id=run_id,
    )


def test_warmup_bars_from_params():
    """预热根数取 params 里的最大周期。"""
    engine = BacktestEngine(_cfg("warm_params", start=date(2023, 1, 1)), data=None)
    assert engine._warmup_bars() == 30

    engine = BacktestEngine(
        _cfg("warm_params2", start=date(2023, 1, 1), params={"fast": 3, "slow": 8}),
        data=None,
    )
    assert engine._warmup_bars() == 8


def test_warmup_bars_from_spec_indicators():
    """拼装策略：周期写在 spec 的 indicator 节点里，也要认出来。"""
    sma60 = {"kind": "indicator", "name": "sma", "params": {"period": 60}}
    sma5 = {"kind": "indicator", "name": "sma", "params": {"period": 5}}
    spec = {
        "version": 1,
        "entry": [{"type": "cross_above", "left": sma5, "right": sma60}],
        "exit": [{"type": "cross_below", "left": sma5, "right": sma60}],
        "position_pct": 0.9,
    }
    engine = BacktestEngine(
        _cfg("warm_spec", start=date(2023, 1, 1), strategy_id="custom_rule", params={"spec": spec}),
        data=None,
    )
    assert engine._warmup_bars() == 60, "spec 里的 indicator 周期没被识别 —— 预热会退化成 0 根"


def test_no_period_params_means_no_warmup():
    """没有周期参数（如 buy_hold）就不该多读数据。"""
    engine = BacktestEngine(
        _cfg("warm_none", start=date(2023, 1, 1), strategy_id="buy_hold", params={}),
        data=None,
    )
    assert engine._warmup_bars() == 0


@pytest.mark.parametrize("start", [date(2023, 1, 1), date(2023, 2, 1), date(2023, 3, 1)])
def test_trades_survive_later_start(context, start):
    """把 start 往后推一两个月，成交不该归零。

    预热没生效时，靠后的 start 会落进 NaN 段，信号全被吞掉 —— 这条断言
    就是那个现象的直接反例。
    """
    result = BacktestEngine(_cfg(f"warm_{start.isoformat()}", start=start), context.data).run()
    assert result.status == "finished", result.error
    assert len(result.trades) >= 1, (
        f"start={start} 时零成交。若预热生效，双均线在 2023 年任意月份起步都应能等到金叉。"
    )


def test_warmup_segment_does_not_leak_into_equity(context):
    """权益曲线必须从 start 当天开始，预热段一根都不能进来。"""
    start = date(2023, 3, 1)
    result = BacktestEngine(_cfg("warm_equity", start=start), context.data).run()
    assert result.status == "finished", result.error
    assert result.equity_curve, "权益曲线为空"
    first_day = result.equity_curve[0]["dt"][:10]
    assert first_day == start.isoformat(), (
        f"权益曲线从 {first_day} 开始，早于配置起点 {start} —— 预热段漏进了权益曲线，收益与回撤都会被低估"
    )
    for point in result.equity_curve:
        assert point["dt"][:10] >= start.isoformat(), f"权益点 {point['dt']} 早于起点"


def test_warmup_segment_has_no_trades(context):
    """预热段允许推 bar、算指标，但不许成交。"""
    start = date(2023, 3, 1)
    result = BacktestEngine(_cfg("warm_trades", start=start), context.data).run()
    assert result.status == "finished", result.error
    early = [t for t in result.trades if t["dt"][:10] < start.isoformat()]
    assert not early, f"预热段出现了 {len(early)} 笔成交，例 {early[:3]}"


def test_warmup_note_records_bounded_load(context):
    """多加载的天数受周期约束，不是"从第一根数据开始读"。

    越界取数会让回测悄悄读到远超指标所需的历史，既慢又容易掩盖数据问题。
    """
    start = date(2023, 3, 1)
    engine = BacktestEngine(_cfg("warm_note", start=start), context.data)
    engine.run()
    assert engine._warmup_note is not None, "30 周期却没有任何预热记录"
    load_start, trade_start, bars = engine._warmup_note
    assert trade_start == start
    assert bars == 30
    slack = int(30 * _WARMUP_DAY_FACTOR) + _WARMUP_MIN_DAYS
    assert (start - load_start).days <= slack, f"多加载了 {(start - load_start).days} 天，超出上限 {slack} 天"
    assert load_start < start, "load_start 应早于交易起点"


@pytest.mark.skipif(not core_native.HAS_NATIVE, reason="C++ 扩展未构建")
def test_python_and_native_agree_with_warmup(context):
    """预热存在时，两条腿仍须逐笔、逐点一致。

    这是预热最容易翻车的地方：C++ 那条腿原本只认一个 start 时间戳，
    如果按它同时做"数据起点"和"交易起点"，要么预热段能下单（成交变多），
    要么预热段没数据（指标仍是 NaN，信号消失）。两种都不会报错。
    """
    start = date(2023, 3, 1)
    cfg = _cfg("warm_equiv", start=start)

    native = BacktestEngine(cfg, context.data).run()
    assert native.status == "finished", native.error
    assert native.trades, "C++ 路径零成交，无法比对"

    original = core_native.HAS_NATIVE
    core_native.HAS_NATIVE = False
    try:
        py = BacktestEngine(_cfg("warm_equiv_py", start=start), context.data).run()
    finally:
        core_native.HAS_NATIVE = original

    assert py.status == "finished", py.error
    a = [(t["dt"], t["side"], t["quantity"], t["price"]) for t in native.trades]
    b = [(t["dt"], t["side"], t["quantity"], t["price"]) for t in py.trades]
    assert a == b, f"预热下两条腿成交不一致：C++ {len(a)} 笔 vs Python {len(b)} 笔"

    ea = [(p["dt"], round(p["total_equity"], 4)) for p in native.equity_curve]
    eb = [(p["dt"], round(p["total_equity"], 4)) for p in py.equity_curve]
    assert ea == eb, f"预热下两条腿权益曲线不一致（长度 {len(ea)} vs {len(eb)}）"
