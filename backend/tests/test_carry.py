"""持仓费（carry）：加密资金费率 / 空头借币费的口径与计提时机。

这不是"再加一个小费率"的问题。加密永续的基准资金费率是 0.01%/8h ≈ 10.95%/年，
一年期回测里它比双边手续费（0.2% 每次往返）大一个量级。此前 ``CostModel``
只有成交费用，多空两个方向的持仓成本被整体漏掉，加密策略的收益被系统性高估。

本文件锁死四件事：

1. **符号**：正费率下多头付、空头收（零和）。写反等于给多空双方发钱。
2. **只按经过的时间计提**：按 bar 数折算会让 1m 回测把一年费用压成 1/1440。
3. **只在 step 计提**：``refresh`` 是秒级的，跟着计提会放大三个数量级。
4. **C++ / Python 同口径**：两条回测路径的 ``total_carry`` 必须一致。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import pytest

from quant.core.clock import SimClock
from quant.core.events import EventBus
from quant.core.portfolio import Account
from quant.core.types import Bar, Side
from quant.engine.base import EngineConfig
from quant.engine.session import TradingSession
from quant.execution.broker import SimBroker
from quant.execution.cost import CostModel
from quant.execution.matching import MatchingEngine
from quant.strategy.base import Strategy

SYMBOL = "CRYPTO:BTC/USDT"
INITIAL = 100_000.0
FUNDING = 1e-4  # 0.01% / 8h ≈ 10.95%/年
BASE = datetime(2026, 1, 1)


# --------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------- #
def crypto_cost(**overrides) -> CostModel:
    """只有持仓费的加密成本模型：把费率从佣金/滑点里彻底隔离。"""
    base = {
        "commission_rate": 0.0,
        "min_commission": 0.0,
        "stamp_tax_rate": 0.0,
        "transfer_fee_rate": 0.0,
        "slippage_bps": 0.0,
        "funding_rate_8h": FUNDING,
    }
    base.update(overrides)
    return CostModel(**base)


class _NoopStrategy(Strategy):
    strategy_id = "test_noop"
    display_name = "空策略"

    def on_bars(self, bars) -> None:  # pragma: no cover - 只占位
        return None


def _bars(dates: list[datetime], price: float = 100_000.0) -> dict[datetime, Bar]:
    return {
        dt: Bar(
            symbol=SYMBOL,
            dt=dt,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=10.0,
            amount=price * 10.0,
        )
        for dt in dates
    }


def _frame(dates: list[datetime], price: float = 100_000.0) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "date": dt,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": 10.0,
                "amount": price * 10.0,
            }
            for dt in dates
        ]
    )


def _session(cost: CostModel, dates: list[datetime], *, quantity: float = 1.0):
    account = Account(INITIAL, name="carry_test")
    if quantity:
        pos = account.get_position(SYMBOL)
        pos.quantity = quantity
        pos.available = quantity
        pos.avg_cost = 100_000.0
        account.mark_price(SYMBOL, 100_000.0)
    broker = SimBroker(
        account,
        EventBus("carry_test"),
        matching=MatchingEngine(cost_model=cost),
    )
    session = TradingSession(
        strategy_cls=_NoopStrategy,
        strategy_params={},
        account=account,
        broker=broker,
        risk=None,
        clock=SimClock(BASE.date()),
        bus=EventBus("carry_test"),
        frames={SYMBOL: _frame(dates)},
    )
    return session, account


# --------------------------------------------------------------------- #
# 1. 费率公式与符号
# --------------------------------------------------------------------- #
def test_positive_funding_is_paid_by_long_and_received_by_short():
    """正费率是零和的：多头支出 = 空头收入，两边不能同号。"""
    cost = crypto_cost()
    long_cost = cost.carry_cost(Side.BUY, 100_000.0, 8 * 3600)
    short_cost = cost.carry_cost(Side.SELL, 100_000.0, 8 * 3600)

    assert long_cost == pytest.approx(10.0)  # 10 万 × 0.01%
    assert short_cost == pytest.approx(-10.0)
    assert long_cost + short_cost == pytest.approx(0.0)


def test_carry_scales_with_notional_and_elapsed_time():
    """费用与名义价值、经过时间都成正比。"""
    cost = crypto_cost()
    assert cost.carry_cost(Side.BUY, 200_000.0, 8 * 3600) == pytest.approx(20.0)
    assert cost.carry_cost(Side.BUY, 100_000.0, 24 * 3600) == pytest.approx(30.0)


def test_negative_funding_flips_the_direction():
    """负费率（空头付多头）时符号必须跟着翻，这是 2022 年熊市的常态。"""
    cost = crypto_cost(funding_rate_8h=-FUNDING)
    assert cost.carry_cost(Side.BUY, 100_000.0, 8 * 3600) == pytest.approx(-10.0)
    assert cost.carry_cost(Side.SELL, 100_000.0, 8 * 3600) == pytest.approx(10.0)


def test_zero_funding_charges_nothing():
    cost = crypto_cost(funding_rate_8h=0.0)
    assert cost.carry_cost(Side.BUY, 100_000.0, 365 * 86_400) == 0.0
    assert cost.carry_cost(Side.SELL, 100_000.0, 365 * 86_400) == 0.0


def test_borrow_fee_only_hits_short_positions():
    """现货杠杆空：借币费只对空头收，多头拿着不欠谁钱。"""
    cost = CostModel(
        commission_rate=0.0,
        min_commission=0.0,
        stamp_tax_rate=0.0,
        transfer_fee_rate=0.0,
        short_borrow_rate_annual=0.365,
    )
    assert cost.carry_cost(Side.BUY, 100_000.0, 86_400) == pytest.approx(0.0)
    assert cost.carry_cost(Side.SELL, 100_000.0, 86_400) == pytest.approx(100.0)


def test_crypto_default_preset_is_spot_and_charges_no_long_carry():
    """默认是**现货**：买下币持有就该零持仓费，资金费率是合约才有的。

    之前把永续 0.01%/8h 无差别套在加密上，做多现货一年被白扣 10.95%，
    收益被系统性低估。这条测试盯住默认口径。
    """
    preset = CostModel.for_market("CRYPTO")
    assert preset.instrument == "spot"
    assert preset.funding_rate_8h == 0.0
    # 现货做多：一分钱持仓费都不该有
    assert preset.carry_cost(Side.BUY, 100_000.0, 365 * 86_400) == pytest.approx(0.0)
    # 现货做空要真的借币，按 10%/年收
    assert preset.short_borrow_rate_annual == pytest.approx(0.10)
    assert preset.carry_cost(Side.SELL, 100_000.0, 365 * 86_400) == pytest.approx(10_000.0, rel=1e-2)
    assert preset.carry_mode == "spot_borrow"


def test_crypto_perp_preset_charges_funding_but_no_borrow():
    """显式选永续：付资金费率，不付借币费（两个都开就是重复计费）。"""
    preset = CostModel.for_market("CRYPTO", instrument="perp")
    assert preset.instrument == "perp"
    assert preset.funding_rate_8h == pytest.approx(1e-4)
    assert preset.short_borrow_rate_annual == 0.0
    # 年化 ≈ 10.95%，这是 BTC 永续最常见的档位
    assert preset.carry_rate_daily(Side.BUY) * 365 == pytest.approx(0.1095, rel=1e-3)
    # 零和：多头付的正是空头收的
    assert preset.carry_cost(Side.BUY, 100_000.0, 86_400) == pytest.approx(
        -preset.carry_cost(Side.SELL, 100_000.0, 86_400)
    )
    assert preset.carry_mode == "perp"


def test_spot_and_perp_differ_by_a_full_year_of_funding():
    """同一笔多头持仓一年，现货 0、永续 ≈ 10.95% —— 这就是口径差。"""
    spot = CostModel.for_market("CRYPTO", instrument="spot")
    perp = CostModel.for_market("CRYPTO", instrument="perp")
    year = 365 * 86_400
    assert spot.carry_cost(Side.BUY, 100_000.0, year) == pytest.approx(0.0)
    assert perp.carry_cost(Side.BUY, 100_000.0, year) / 100_000.0 == pytest.approx(0.1095, rel=1e-3)


def test_funding_and_borrow_cannot_both_be_on():
    """两个口径同时开 = 同一笔空头成本算两遍，必须在建模边界拒绝。"""
    with pytest.raises(ValueError, match="重复计费"):
        CostModel(funding_rate_8h=1e-4, short_borrow_rate_annual=0.1)


@pytest.mark.parametrize("market", ["CN", "US", "HK", "FUND"])
def test_other_markets_have_no_holding_cost(market):
    """股票没有"拿着就扣钱"的成本，别把加密的费率串到别的市场。"""
    preset = CostModel.for_market(market)
    assert preset.funding_rate_8h == 0.0
    assert preset.short_borrow_rate_annual == 0.0


# --------------------------------------------------------------------- #
# 2. 会话计提时机
# --------------------------------------------------------------------- #
def test_first_step_only_records_the_baseline():
    """第一根 bar 没有"之前"，不能凭空收一笔。"""
    dates = [BASE, BASE + timedelta(days=1)]
    session, account = _session(crypto_cost(), dates)
    bars = _bars(dates)
    session.step(BASE, {SYMBOL: bars[BASE]})
    assert account.total_carry == 0.0

    session.step(BASE + timedelta(days=1), {SYMBOL: bars[BASE + timedelta(days=1)]})
    assert account.total_carry == pytest.approx(30.0)  # 1 天 = 3 × 10


def test_carry_is_deducted_from_cash_and_tracked_separately():
    """持仓费吃权益、但不进手续费——两者混记就没法归因。"""
    dates = [BASE, BASE + timedelta(days=1)]
    session, account = _session(crypto_cost(), dates)
    bars = _bars(dates)
    session.step(BASE, {SYMBOL: bars[BASE]})
    session.step(BASE + timedelta(days=1), {SYMBOL: bars[BASE + timedelta(days=1)]})

    assert account.cash == pytest.approx(INITIAL - 30.0)
    assert account.total_carry == pytest.approx(30.0)
    assert account.total_fees == 0.0
    assert account.snapshot().total_carry == pytest.approx(30.0)


def test_short_position_receives_funding():
    """正费率环境下空头是收租方，现金应该变多。"""
    dates = [BASE, BASE + timedelta(days=1)]
    session, account = _session(crypto_cost(), dates, quantity=-1.0)
    bars = _bars(dates)
    session.step(BASE, {SYMBOL: bars[BASE]})
    session.step(BASE + timedelta(days=1), {SYMBOL: bars[BASE + timedelta(days=1)]})

    assert account.total_carry == pytest.approx(-30.0)
    assert account.cash == pytest.approx(INITIAL + 30.0)


def test_carry_accrues_by_elapsed_time_not_bar_count():
    """同一段时间，1440 根 1m bar 与 1 根日线必须计提出同一个数。

    这是最容易写错的一条：按 bar 数折算会让分钟级回测的持仓费变成日线的
    1/1440，实测一年期 1m 回测的收益会比日线高 10 个百分点以上。
    """
    day = BASE + timedelta(days=1)
    daily_session, daily_account = _session(crypto_cost(), [BASE, day])
    daily_bars = _bars([BASE, day])
    daily_session.step(BASE, {SYMBOL: daily_bars[BASE]})
    daily_session.step(day, {SYMBOL: daily_bars[day]})

    minute_dates = [BASE + timedelta(minutes=i) for i in range(0, 24 * 60 + 1)]
    minute_session, minute_account = _session(crypto_cost(), minute_dates)
    minute_bars = _bars(minute_dates)
    for dt in minute_dates:
        minute_session.step(dt, {SYMBOL: minute_bars[dt]})

    assert minute_account.total_carry == pytest.approx(daily_account.total_carry, rel=1e-6)


def test_refresh_never_charges_carry():
    """refresh 是秒级的：跟着计提会把一天的费用放大成上千倍。"""
    dates = [BASE, BASE + timedelta(days=1)]
    session, account = _session(crypto_cost(), dates)
    bars = _bars(dates)
    session.step(BASE, {SYMBOL: bars[BASE]})

    for second in range(1, 101):
        session.refresh(BASE + timedelta(seconds=second), {SYMBOL: bars[BASE]})
    assert account.total_carry == 0.0, "refresh 期间不该产生任何持仓费"

    session.step(BASE + timedelta(days=1), {SYMBOL: bars[BASE + timedelta(days=1)]})
    assert account.total_carry == pytest.approx(30.0)


def test_flat_account_charges_nothing():
    dates = [BASE, BASE + timedelta(days=1)]
    session, account = _session(crypto_cost(), dates, quantity=0.0)
    bars = _bars(dates)
    session.step(BASE, {SYMBOL: bars[BASE]})
    session.step(BASE + timedelta(days=1), {SYMBOL: bars[BASE + timedelta(days=1)]})
    assert account.total_carry == 0.0


# --------------------------------------------------------------------- #
# 3. 配置传递
# --------------------------------------------------------------------- #
def test_explicit_cost_dict_without_carry_keys_keeps_market_default():
    """界面传费率时通常只改佣金和滑点，没填的字段应保持市场预设。

    否则「改了个滑点」会连带把持仓费口径重置：现货多出借币费、
    永续丢掉资金费率，而用户完全看不出来。
    """
    cfg = EngineConfig(
        strategy_id="buy_hold",
        symbols=[SYMBOL],
        start=BASE.date(),
        end=BASE.date(),
        cost={"commission_rate": 1e-3, "min_commission": 0.0, "slippage_bps": 5.0},
    )
    cfg.validate()
    model = cfg.cost_model()
    assert model.commission_rate == pytest.approx(1e-3)
    assert model.slippage_bps == pytest.approx(5.0)
    # 用户只改了费率，工具类型仍是现货默认，持仓费口径不能漂移
    assert model.instrument == "spot"
    assert model.funding_rate_8h == 0.0
    assert model.short_borrow_rate_annual == pytest.approx(0.10)


def test_switching_to_perp_switches_the_whole_carry_block():
    """选了永续但没填资金费率：要用永续默认，不能留着现货的借币费。"""
    cfg = EngineConfig(
        strategy_id="buy_hold",
        symbols=[SYMBOL],
        start=BASE.date(),
        end=BASE.date(),
        cost={"instrument": "perp"},
    )
    cfg.validate()
    model = cfg.cost_model()
    assert model.carry_mode == "perp"
    assert model.funding_rate_8h == pytest.approx(1e-4)
    assert model.short_borrow_rate_annual == 0.0


def test_explicit_zero_funding_is_respected():
    """显式传 0 = 我要关掉它，不能被市场预设覆盖回来。"""
    cfg = EngineConfig(
        strategy_id="buy_hold",
        symbols=[SYMBOL],
        start=BASE.date(),
        end=BASE.date(),
        cost={"instrument": "perp", "funding_rate_8h": 0.0},
    )
    cfg.validate()
    model = cfg.cost_model()
    assert model.instrument == "perp"
    assert model.funding_rate_8h == 0.0


def test_cost_echo_reports_effective_instrument():
    """结果里的成本回显要说清「这一跑到底按现货还是永续算」。"""
    cfg = EngineConfig(
        strategy_id="buy_hold",
        symbols=[SYMBOL],
        start=BASE.date(),
        end=BASE.date(),
        cost={"instrument": "perp"},
    )
    cfg.validate()
    model = cfg.cost_model()
    echo = model.to_config_dict()
    assert echo["instrument"] == "perp"
    assert echo["funding_rate_8h"] == pytest.approx(1e-4)
    # 喂给 C++ 的数值表不能混字符串
    assert "instrument" not in model.to_dict()


# --------------------------------------------------------------------- #
# 4. C++ / Python 等价
# --------------------------------------------------------------------- #
class _FrameData:
    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame

    def bars(self, symbol, start, end, **kwargs):
        return self.frame

    def minute_bars(self, symbol, start, end, **kwargs):
        return self.frame

    def history(self, symbol, start, end, **kwargs):
        return self.frame


def _funding_backtest(native: bool):
    from quant import core_native
    from quant.engine import BacktestEngine

    # 一路上涨的行情：buy_hold 全程持仓，持仓费必然被计进去
    days = [BASE + timedelta(days=i) for i in range(90)]
    frame = pd.DataFrame(
        [
            {
                "date": dt,
                "open": 100_000.0 + 100 * i,
                "high": 100_500.0 + 100 * i,
                "low": 99_500.0 + 100 * i,
                "close": 100_000.0 + 100 * i,
                "volume": 100.0,
                "amount": (100_000.0 + 100 * i) * 100.0,
            }
            for i, dt in enumerate(days)
        ]
    )
    cfg = EngineConfig(
        strategy_id="buy_hold",
        symbols=[SYMBOL],
        start=days[0].date(),
        end=days[-1].date(),
        initial_cash=1_000_000.0,
        cost=crypto_cost().to_dict(),
        params={"position_pct": 0.9},
    )
    original = core_native.HAS_NATIVE
    core_native.HAS_NATIVE = native
    try:
        return BacktestEngine(cfg, _FrameData(frame)).run()
    finally:
        core_native.HAS_NATIVE = original


def test_native_and_python_paths_charge_the_same_carry():
    from quant import core_native

    if not core_native.HAS_NATIVE:
        pytest.skip("C++ 扩展未构建")

    py = _funding_backtest(native=False)
    native = _funding_backtest(native=True)
    assert py.status == native.status == "finished"
    assert py.equity_curve[-1]["total_carry"] > 0, "持仓费根本没计提"
    assert py.equity_curve[-1]["total_carry"] == pytest.approx(
        native.equity_curve[-1]["total_carry"], rel=1e-6
    )
    assert py.equity_curve[-1]["total_equity"] == pytest.approx(
        native.equity_curve[-1]["total_equity"], rel=1e-9
    )
