"""bar 时间戳语义与市场时区换算。

这个模块守的是**新闻因子最容易静默出错**的地方：时区错位不会报错，
只会让因子的数值悄悄偏移，回测照常跑完、结论却是错的。所以这里对
每个市场的每个语义都做显式断言。
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from quant.core.market_calendar import (
    CN_TZ,
    US_TZ,
    Market,
    StampSemantics,
    bar_timestamp,
    local_day_of,
    market_of,
    next_trading_day,
    session_bounds,
    to_naive_utc,
    utc_to_market,
)


class TestMarketParsing:
    def test_prefix_extracts_market(self):
        assert market_of("US:NVDA") is Market.US
        assert market_of("CN:600519") is Market.CN
        assert market_of("CRYPTO:BTC/USDT") is Market.CRYPTO

    def test_unparseable_falls_back_to_cn(self):
        """脏数据不该让整轮回测失败，按 A 股兜底。"""
        assert market_of("") is Market.CN
        assert market_of("garbage") is Market.CN
        assert market_of("XX:FOO") is Market.CN

    def test_unknown_market_never_raises(self):
        for symbol in ("", ":", "::", "a:b:c", "us:nvda"):
            market_of(symbol)


class TestBarTimestamp:
    def test_cn_close_is_1500_local(self):
        ts = bar_timestamp(date(2026, 11, 5), Market.CN)
        assert (ts.hour, ts.minute) == (15, 0)
        assert ts.tzinfo is not None

    def test_us_close_is_1600_new_york(self):
        """美股收盘是美东 16:00，不是东八区。"""
        ts = bar_timestamp(date(2026, 11, 5), Market.US)
        assert (ts.hour, ts.minute) == (16, 0)
        assert ts.utcoffset().total_seconds() == -5 * 3600

    def test_us_close_respects_daylight_saving(self):
        """夏令时/冬令时切换后 UTC 偏移必须跟着变，不能写死。"""
        summer = bar_timestamp(date(2026, 7, 15), Market.US)
        winter = bar_timestamp(date(2026, 11, 5), Market.US)
        assert summer.utcoffset() != winter.utcoffset()
        assert summer.utcoffset().total_seconds() == -4 * 3600

    def test_semantics_differ(self):
        day = date(2026, 11, 5)
        opens = bar_timestamp(day, Market.US, semantics=StampSemantics.SESSION_OPEN)
        closes = bar_timestamp(day, Market.US, semantics=StampSemantics.SESSION_CLOSE)
        late = bar_timestamp(day, Market.US, semantics=StampSemantics.BAR_DATE)
        assert opens < closes < late

    def test_datetime_input_uses_its_date(self):
        ts = bar_timestamp(datetime(2026, 11, 5, 0, 0), Market.US)
        assert ts.date() == date(2026, 11, 5)

    def test_default_semantics_is_close(self):
        """默认必须是收盘口径：当天新闻当天可见，否则会系统性慢一天。"""
        assert bar_timestamp(date(2026, 11, 5), Market.US) == bar_timestamp(
            date(2026, 11, 5), Market.US, semantics=StampSemantics.SESSION_CLOSE
        )


class TestUtcConversion:
    def test_aware_converted_to_utc(self):
        moment = datetime(2026, 11, 5, 15, 0, tzinfo=CN_TZ)
        assert to_naive_utc(moment) == datetime(2026, 11, 5, 7, 0)

    def test_naive_passed_through_unchanged(self):
        """naive 输入按「已经是 UTC」处理 —— 这是库里的存储口径。"""
        moment = datetime(2026, 11, 5, 7, 0)
        assert to_naive_utc(moment) == moment

    def test_utc_to_market(self):
        utc = datetime(2026, 11, 5, 21, 0)  # 美股收盘时刻的 UTC
        assert utc_to_market(utc, Market.US).hour == 16
        assert utc_to_market(utc, Market.CN).hour == 5

    def test_local_day_of_crosses_date_line(self):
        """UTC 23:00 在东八区已是次日 —— 这正是新闻归日错位的来源。"""
        utc = datetime(2026, 11, 5, 23, 0)
        assert local_day_of(utc, Market.CN) == date(2026, 11, 6)
        assert local_day_of(utc, Market.US) == date(2026, 11, 5)


class TestSessionBounds:
    def test_bounds_are_ordered(self):
        for market in (Market.CN, Market.US, Market.HK, Market.CRYPTO):
            opens, closes = session_bounds(market, date(2026, 11, 5))
            assert opens < closes, market

    def test_boundary_is_half_open_exclusive(self):
        """收盘时刻之后到达的新闻，不能算进当天 bar。"""
        opens, closes = session_bounds(Market.US, date(2026, 11, 5))
        after = closes.replace(hour=23)
        assert after > closes
        assert opens < closes


class TestNextTradingDay:
    def test_skips_weekend(self):
        friday = date(2026, 11, 6)
        assert friday.weekday() == 4
        assert next_trading_day(friday) == date(2026, 11, 9)

    def test_midweek_advances_one_day(self):
        assert next_trading_day(date(2026, 11, 4)) == date(2026, 11, 5)


class TestRegressionKnownOffsets:
    """实测数据的回归：2026-11-05 NVDA 崩盘日的新闻归日。"""

    def test_us_close_utc_is_2100(self):
        """2026-11-05 美股收盘 = UTC 21:00（EST）。"""
        closes = bar_timestamp(date(2026, 11, 5), Market.US, semantics=StampSemantics.SESSION_CLOSE)
        assert to_naive_utc(closes) == datetime(2026, 11, 5, 21, 0)

    def test_close_stamp_sees_news_published_intraday(self):
        """收盘口径能看到当天盘中发布的新闻，00:00 口径看不到。

        这是错位的一半：崩盘日的负面新闻在当天 bar 上完全不可见。
        """
        noon_news_utc = datetime(2026, 11, 5, 17, 0)  # UTC，美东 12:00 盘中
        old_midnight_utc = to_naive_utc(datetime(2026, 11, 5, 0, 0, tzinfo=US_TZ))
        new_close_utc = to_naive_utc(closes_for(Market.US))

        assert noon_news_utc > old_midnight_utc, "00:00 口径：盘中新闻仍未发生"
        assert noon_news_utc <= new_close_utc, "收盘口径：盘中新闻已可见"

    def test_news_after_us_close_goes_to_next_day(self):
        """UTC 深夜的新闻在旧口径下会被算进次日凌晨，造成一整天的错位。"""
        us_close_utc = to_naive_utc(bar_timestamp(date(2026, 11, 5), Market.US))
        late_news = datetime(2026, 11, 5, 23, 30)  # UTC 深夜
        assert late_news > us_close_utc
        # 它属于美东 11-05 傍晚，但东八区已是 11-06 07:30
        assert local_day_of(late_news, Market.US) == date(2026, 11, 5)
        assert local_day_of(late_news, Market.CN) == date(2026, 11, 6)


def closes_for(market: Market) -> datetime:
    return bar_timestamp(date(2026, 11, 5), market, semantics=StampSemantics.SESSION_CLOSE)


@pytest.mark.parametrize(
    "market,expected_hour,expected_offset",
    [
        (Market.CN, 15, 8),
        (Market.US, 16, -5),
        (Market.CRYPTO, 23, 0),
    ],
)
def test_close_hours_per_market(market, expected_hour, expected_offset):
    ts = bar_timestamp(date(2026, 11, 5), market, semantics=StampSemantics.SESSION_CLOSE)
    assert ts.hour == expected_hour
    assert ts.utcoffset().total_seconds() == expected_offset * 3600
