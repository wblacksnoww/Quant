"""市场开闭判定。

这个函数守着纸盘/实盘的「能不能下单」，错了不会报错，只会让订单在错误的
时段被静默拒掉（或在本该停止的时段继续下单）。

历史 bug：美股偏移写死 UTC-4，冬令时整体错一小时 ——
美东 16:30 已收盘却被判成开市、15:00 还在交易却被判成闭市。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from quant.data.calendar import is_market_open


def utc(y: int, m: int, d: int, h: int, mi: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=UTC)


class TestUS:
    """美股 09:30-16:00 美东。夏令时 EDT=UTC-4、冬令时 EST=UTC-5。"""

    @pytest.mark.parametrize(
        "moment",
        [
            utc(2026, 7, 15, 13, 30),  # 夏令时 09:30 开盘那一刻
            utc(2026, 7, 15, 19, 59),  # 夏令时 15:59
            utc(2026, 12, 15, 14, 30),  # 冬令时 09:30
            utc(2026, 12, 15, 20, 59),  # 冬令时 15:59
        ],
    )
    def test_open_during_session(self, moment):
        assert is_market_open("US", moment) is True

    @pytest.mark.parametrize(
        "moment",
        [
            utc(2026, 7, 15, 13, 29),  # 夏令时开盘前
            utc(2026, 7, 15, 20, 0),  # 夏令时 16:00 已收盘
            utc(2026, 12, 15, 14, 29),  # 冬令时开盘前
            utc(2026, 12, 15, 21, 0),  # 冬令时 16:00 已收盘
        ],
    )
    def test_closed_outside_session(self, moment):
        assert is_market_open("US", moment) is False

    def test_winter_after_close_is_not_open(self):
        """回归：美东冬令时 16:30（UTC 21:30）必须判为闭市。

        旧的固定 UTC-4 偏移会把 21:30 算成 17:30 —— 恰好落在收盘后，
        但那是巧合；真正错的是 15:00 被算成 14:00，交易时段被凭空截断。
        """
        assert is_market_open("US", utc(2026, 12, 15, 21, 30)) is False

    def test_winter_mid_afternoon_is_open(self):
        """回归：美东冬令时 15:00（UTC 20:00）仍在交易，旧实现判为闭市。"""
        assert is_market_open("US", utc(2026, 12, 15, 20, 0)) is True

    def test_weekend_closed(self):
        assert is_market_open("US", utc(2026, 11, 7, 15, 0)) is False  # 周六


class TestCN:
    """A 股 09:30-11:30、13:00-15:00（北京时间 UTC+8）。"""

    def test_morning_session(self):
        assert is_market_open("CN", utc(2026, 11, 6, 1, 30)) is True

    def test_lunch_break_closed(self):
        assert is_market_open("CN", utc(2026, 11, 6, 4, 0)) is False

    def test_afternoon_session(self):
        assert is_market_open("CN", utc(2026, 11, 6, 6, 0)) is True

    def test_after_close(self):
        assert is_market_open("CN", utc(2026, 11, 6, 7, 0)) is False


class TestCrypto:
    """虚拟货币 7×24：任何时刻都在开市，周末也一样。"""

    @pytest.mark.parametrize(
        "moment",
        [
            utc(2026, 11, 7, 0, 0),  # 周六凌晨
            utc(2026, 11, 7, 3, 17),  # 周六深夜
            utc(2026, 11, 8, 12, 0),  # 周日中午
            utc(2026, 11, 6, 22, 0),  # 周五美股收盘后
            utc(2026, 1, 1, 0, 0),  # 元旦
        ],
    )
    def test_always_open(self, moment):
        assert is_market_open("CRYPTO", moment) is True

    def test_lowercase_and_whitespace(self):
        assert is_market_open(" crypto ", utc(2026, 11, 7, 3, 0)) is True


class TestUnknownMarket:
    def test_falls_back_to_cn(self):
        """未知市场按 A 股处理，不抛异常。"""
        assert is_market_open("MARS", utc(2026, 11, 6, 1, 30)) is True
        assert is_market_open("MARS", utc(2026, 11, 6, 20, 0)) is False

    def test_naive_moment_treated_as_utc(self):
        assert is_market_open("CRYPTO", datetime(2026, 11, 7, 3, 0)) is True
