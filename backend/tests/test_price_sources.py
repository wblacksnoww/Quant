"""行情源口径的回归测试。

背景：新浪日线没有复权参数，却曾作为默认源把 raw 价写进 ``_qfq`` 缓存，
与其它片段拼成「同一文件混两种复权基准」，25% 的文件在除权日附近出现
超涨跌停的假收益。这组测试锁住三件事：

1. CLI 的 prices 源选择里没有 sina（用 argparse choices 挡）。
2. 日线回退链在腾讯失败时**抛错**而不是退到新浪（错误数据比缺数据糟）。
3. 雪球 ``daily_ohlc`` 的 schema 与单位换算正确（重建缓存的路径）。
"""

from __future__ import annotations

import pytest

from quant.data.providers.akshare_provider import AkShareProvider
from quant.data.providers.xueqiu_provider import XueqiuProvider


# --------------------------------------------------------------------------- #
# 1. CLI 源选择
# --------------------------------------------------------------------------- #
def test_prices_source_choices_exclude_sina():
    """新浪不复权，不允许再被选为日线同步源。"""
    from quant.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["data", "prices", "--source", "tencent"])
    assert args.source == "tencent"
    with pytest.raises(SystemExit):
        parser.parse_args(["data", "prices", "--source", "sina"])


# --------------------------------------------------------------------------- #
# 2. 日线回退链不再退到新浪
# --------------------------------------------------------------------------- #
def test_daily_cn_fallback_raises_instead_of_sina(monkeypatch):
    """腾讯挂了就该抛错：静默换新浪等于往缓存里写不复权数据。"""
    provider = AkShareProvider()

    def _no_akshare():
        # 真实 _ak 在 akshare 缺失时抛 DataProviderUnavailable
        from quant.core.errors import DataProviderUnavailable

        raise DataProviderUnavailable("akshare 不可用")

    def _tencent_down(*a, **k):
        raise RuntimeError("501")

    called = []

    def _sina_spy(*a, **k):  # 不该被调到
        called.append(a)
        raise AssertionError("新浪不应出现在日线回退链里")

    monkeypatch.setattr(provider, "_ak", _no_akshare)
    monkeypatch.setattr("quant.data.providers.akshare_provider.tencent_daily", _tencent_down)
    monkeypatch.setattr("quant.data.providers.akshare_provider.sina_daily_cn", _sina_spy)

    from quant.core.errors import DataProviderUnavailable

    with pytest.raises(DataProviderUnavailable):
        provider._daily_cn(_fake_inst(), "2024-01-01", "2024-06-01", adjust="qfq")
    assert not called


def _fake_inst():
    from quant.core.markets import parse_instrument

    return parse_instrument("CN:600519")


# --------------------------------------------------------------------------- #
# 3. 雪球 daily_ohlc 的 schema 与单位
# --------------------------------------------------------------------------- #
@pytest.fixture()
def _xq_frame(monkeypatch):
    import pandas as pd

    fake = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
            "open": [10.0, 10.2],
            "high": [10.5, 10.6],
            "low": [9.9, 10.1],
            "close": [10.2, 10.4],
            "volume": [100_000.0, 200_000.0],  # 股
            "amount": [1_020_000.0, 2_080_000.0],  # 元
            "chg": [0.1, 0.2],  # close - 昨收
            "turnover": [0.5, 1.0],
            "mcap": [1e10, 1.01e10],
        }
    )

    def _kline(self, symbol, start, end):
        return fake

    monkeypatch.setattr(XueqiuProvider, "kline", _kline)
    return fake


def test_xueqiu_daily_ohlc_schema(_xq_frame):
    from datetime import date

    out = XueqiuProvider().daily_ohlc("CN:600519", date(2024, 1, 1), date(2024, 1, 31))
    assert list(out.columns) == [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "prev_close",
        "limit_up",
        "limit_down",
    ]
    # 成交量：股 → 手（store 的 A 股约定）
    assert out["volume"].tolist() == [1000.0, 2000.0]
    # prev_close 用 chg 反推，两根都有
    assert out["prev_close"].iloc[0] == pytest.approx(10.1)
    assert out["prev_close"].iloc[1] == pytest.approx(10.2)
    # 涨跌停按 10% 主板推算
    assert out["limit_up"].iloc[0] == pytest.approx(10.1 * 1.1, abs=0.02)
    assert out["limit_down"].iloc[0] == pytest.approx(10.1 * 0.9, abs=0.02)
    # 成交额保持元
    assert out["amount"].iloc[0] == 1_020_000.0
