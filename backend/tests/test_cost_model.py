"""交易成本模型：默认值必须偏保守，且各市场费项齐全。

回测最隐蔽的错误不是算错，而是**漏算**：零滑点、漏掉港股规费、
小资金忽略最低佣金，都会让同一个策略在报表上"多赚一点"。
这里把每个市场的默认成本钉住，任何一次"不经意把费率改成 0"
都会立刻被测试抓到。
"""

from __future__ import annotations

import pytest

from quant.core.types import Side
from quant.execution.cost import DEFAULT_SLIPPAGE_BPS, CostModel

GROSS = 100_000.0


# --------------------------------------------------------------------------- #
# 默认滑点：零滑点是最乐观假设，不能做默认
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("market", ["CN", "HK", "US", "CRYPTO"])
def test_default_slippage_is_positive_for_real_markets(market: str) -> None:
    cost = CostModel.for_market(market)
    assert cost.slippage_bps > 0, f"{market} 默认滑点为 0：回测会系统性高估收益"
    assert cost.slippage_bps == pytest.approx(DEFAULT_SLIPPAGE_BPS[market])


def test_fund_market_has_no_engine_cost() -> None:
    """场外基金不经引擎撮合，引擎侧费用应为 0（申赎费在基金模块单独记）。"""
    assert CostModel.for_market("FUND").is_zero_cost


def test_explicit_zero_override_can_disable_slippage() -> None:
    """要与历史结果逐点对比时可以显式关掉，并且能被识别出来。"""
    cost = CostModel.for_market("CN", {"slippage_bps": 0})
    assert cost.is_zero_slippage
    assert not cost.is_zero_cost


def test_is_zero_cost_detection() -> None:
    zero = CostModel(
        commission_rate=0,
        min_commission=0,
        stamp_tax_rate=0,
        transfer_fee_rate=0,
        slippage_bps=0,
    )
    assert zero.is_zero_cost
    assert CostModel.for_market("CN").is_zero_cost is False


# --------------------------------------------------------------------------- #
# 港股规费
# --------------------------------------------------------------------------- #
def test_hk_includes_statutory_fees() -> None:
    """港股有交易征费/交易费/结算费三项硬成本，漏掉会让小额交易成本低估一半。"""
    hk = CostModel.for_market("HK")
    assert hk.hk_txn_levy_rate == pytest.approx(2.7e-5)
    assert hk.hk_trading_fee_rate == pytest.approx(5.65e-5)
    assert hk.hk_settlement_fee_rate == pytest.approx(2e-5)
    assert hk.hk_settlement_fee_min == pytest.approx(2.0)


def test_hk_fees_exceed_stamp_tax_only_model() -> None:
    hk = CostModel.for_market("HK")
    without = CostModel(
        commission_rate=1e-4,
        min_commission=0.0,
        stamp_tax_rate=1e-3,
        transfer_fee_rate=0.0,
        slippage_bps=hk.slippage_bps,
        stamp_both_sides=True,
    )
    full = hk.fees(Side.BUY, 100.0, 1000.0, gross=GROSS)
    partial = without.fees(Side.BUY, 100.0, 1000.0, gross=GROSS)
    assert full.total > partial.total


def test_hk_settlement_has_minimum_charge() -> None:
    """结算费有最低 2 元：极小额成交时费率折算会失真，最低值必须兜底。"""
    hk = CostModel.for_market("HK")
    tiny = hk.fees(Side.BUY, 1.0, 10.0, gross=10.0)
    # 10 元 × 0.002% = 0.0002 元，远低于 2 元最低值
    assert tiny.transfer_fee >= 2.0


def test_hk_fees_are_symmetric() -> None:
    """港股印花税双边 + 规费双向：买卖费用应相同。"""
    hk = CostModel.for_market("HK")
    buy = hk.fees(Side.BUY, 100.0, 1000.0, gross=GROSS)
    sell = hk.fees(Side.SELL, 100.0, 1000.0, gross=GROSS)
    assert buy.total == pytest.approx(sell.total)


# --------------------------------------------------------------------------- #
# A 股口径
# --------------------------------------------------------------------------- #
def test_cn_stamp_tax_only_on_sell() -> None:
    cn = CostModel.for_market("CN")
    assert cn.stamp_tax_rate == pytest.approx(5e-4)
    buy = cn.fees(Side.BUY, 100.0, 1000.0, gross=GROSS)
    sell = cn.fees(Side.SELL, 100.0, 1000.0, gross=GROSS)
    assert buy.stamp_tax == 0.0
    assert sell.stamp_tax == pytest.approx(GROSS * 5e-4)


def test_cn_round_trip_cost_is_realistic() -> None:
    """A 股 10 万往返成本应在 10bp 量级（佣金 3bp×2 + 印花税 5bp + 过户费 + 滑点×2）。"""
    cn = CostModel.for_market("CN")
    buy = cn.fees(Side.BUY, 100.0, 1000.0, gross=GROSS)
    sell = cn.fees(Side.SELL, 100.0, 1000.0, gross=GROSS)
    total_bp = (buy.total + sell.total) / GROSS * 1e4
    assert 8.0 < total_bp < 16.0, f"往返成本 {total_bp:.2f}bp 偏离合理区间"


def test_min_commission_dominates_small_orders() -> None:
    """1 万元成交走最低佣金 5 元 = 5bp，小资金策略的成本被这条主导。"""
    cn = CostModel.for_market("CN")
    small = cn.fees(Side.BUY, 20.0, 500.0, gross=10_000.0)
    assert small.commission == pytest.approx(5.0)
    large = cn.fees(Side.BUY, 20.0, 50_000.0, gross=1_000_000.0)
    assert large.commission == pytest.approx(300.0)


# --------------------------------------------------------------------------- #
# 序列化往返
# --------------------------------------------------------------------------- #
def test_to_dict_roundtrip_preserves_hk_fees() -> None:
    hk = CostModel.for_market("HK")
    restored = CostModel.from_dict(hk.to_dict())
    assert restored == hk


def test_overrides_do_not_merge_market_preset() -> None:
    """显式覆盖时不能悄悄保留别的市场默认值。"""
    cost = CostModel.for_market("HK", {"commission_rate": 2e-4})
    # 只给了佣金，其余按 dataclass 默认（A 股口径），不叠加港股预设
    assert cost.commission_rate == pytest.approx(2e-4)
    assert cost.stamp_tax_rate == pytest.approx(5e-4)
