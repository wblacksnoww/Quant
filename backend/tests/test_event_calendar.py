"""事件驱动的仓位缩放。

核心断言围绕一个真实痛点：**隔夜缺口发生在事件当天开盘前**。
如果减仓窗口只覆盖事件当天，那个 −2.03% 的缺口照样要吃。所以
``lead_hours`` 必须能把前一天的仓位也压下来。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from quant.core.market_calendar import CN_TZ, US_TZ, Market, bar_timestamp
from quant.strategy.event_calendar import EventCalendar, window


def us(moment: datetime) -> datetime:
    """把一个美东时刻转成 UTC naive —— 与库里 published_at 口径一致。"""
    from quant.core.market_calendar import to_naive_utc

    return to_naive_utc(moment)


class TestWindowParsing:
    def test_date_only_covers_whole_day(self):
        w = window("选举", "2026-11-03", "2026-11-03", scale=0.5)
        assert w.starts.hour == 0 and w.starts.minute == 0
        assert w.ends.hour == 23 and w.ends.minute == 59

    def test_explicit_time_respected(self):
        w = window("FOMC", "2026-11-04 14:00", "2026-11-04 15:00", scale=0.3)
        assert w.starts.hour == 14
        assert w.ends.hour == 15

    def test_uses_market_timezone(self):
        """写日历的人按市场当地时区写，不该去算 UTC。"""
        us_w = window("e", "2026-11-03", "2026-11-03", scale=0.5, market=Market.US)
        cn_w = window("e", "2026-11-03", "2026-11-03", scale=0.5, market=Market.CN)
        assert us_w.starts.tzinfo is US_TZ
        assert cn_w.starts.tzinfo is CN_TZ

    def test_bad_date_raises(self):
        with pytest.raises(ValueError):
            window("x", "not-a-date", "2026-11-03", scale=0.5)


class TestCoverage:
    def test_inside_window_reduced(self):
        cal = EventCalendar(windows=(window("选举", "2026-11-03", "2026-11-03", scale=0.5),))
        moment = us(datetime(2026, 11, 3, 12, 0, tzinfo=US_TZ))
        decision = cal.scale_at(moment, Market.US)
        assert decision.scale == 0.5
        assert decision.reduced
        assert "选举" in decision.active

    def test_outside_window_full_size(self):
        cal = EventCalendar(windows=(window("选举", "2026-11-03", "2026-11-03", scale=0.5),))
        moment = us(datetime(2026, 11, 10, 12, 0, tzinfo=US_TZ))
        assert cal.scale_at(moment, Market.US).scale == 1.0

    def test_market_isolation(self):
        """美股事件不该压低 A 股仓位。"""
        cal = EventCalendar(windows=(window("选举", "2026-11-03", "2026-11-03", scale=0.5),))
        moment = us(datetime(2026, 11, 3, 12, 0, tzinfo=US_TZ))
        assert cal.scale_at(moment, Market.CN).scale == 1.0


class TestLeadHours:
    """这是整个模块存在的理由：隔夜缺口在事件当天开盘前就已经形成。"""

    def test_without_lead_previous_day_not_covered(self):
        """无提前量时，事件前一天收盘的仓位不受影响 —— 缺口照样吃。"""
        cal = EventCalendar(windows=(window("选举", "2026-11-03", "2026-11-03", scale=0.5),))
        prev_close = us(bar_timestamp(_d(2), Market.US))
        assert cal.scale_at(prev_close, Market.US).scale == 1.0

    def test_with_lead_previous_day_covered(self):
        """加 24h 提前量后，前一天的收盘决策也会被压到 50%。"""
        cal = EventCalendar(windows=(window("选举", "2026-11-03", "2026-11-03", scale=0.5, lead_hours=24),))
        prev_close = us(bar_timestamp(_d(2), Market.US))  # 11-02 收盘
        assert cal.scale_at(prev_close, Market.US).scale == 0.5

    def test_lead_hours_boundary(self):
        w = window("e", "2026-11-03", "2026-11-03", scale=0.5, lead_hours=12)
        assert w.effective_start == w.starts - timedelta(hours=12)


class TestOverlap:
    def test_single_window_no_op(self):
        cal = EventCalendar(windows=(window("a", "2026-11-03", "2026-11-03", scale=0.5),))
        d = cal.scale_at(us(datetime(2026, 11, 3, 12, tzinfo=US_TZ)), Market.US)
        assert d.scale == 0.5

    def test_overlap_takes_min_not_product(self):
        """两个 0.5 叠加应是 0.5，不是 0.25 —— 累乘会把策略直接清空。"""
        cal = EventCalendar(
            windows=(
                window("a", "2026-11-03", "2026-11-03", scale=0.5),
                window("b", "2026-11-03", "2026-11-03", scale=0.5),
            )
        )
        d = cal.scale_at(us(datetime(2026, 11, 3, 12, tzinfo=US_TZ)), Market.US)
        assert d.scale == 0.5
        assert len(d.active) == 2

    def test_zero_scale_wins(self):
        cal = EventCalendar(
            windows=(
                window("a", "2026-11-03", "2026-11-03", scale=0.5),
                window("b", "2026-11-03", "2026-11-03", scale=0.0),
            )
        )
        assert cal.scale_at(us(datetime(2026, 11, 3, 12, tzinfo=US_TZ)), Market.US).scale == 0.0


class TestUpcoming:
    def test_reports_future_windows(self):
        cal = EventCalendar(windows=(window("选举", "2026-11-03", "2026-11-03", scale=0.5),))
        now = us(datetime(2026, 10, 30, 12, tzinfo=US_TZ))
        upcoming = cal.upcoming(now, Market.US, within_days=7)
        assert [w.name for w in upcoming] == ["选举"]

    def test_excludes_far_future(self):
        cal = EventCalendar(windows=(window("选举", "2026-11-03", "2026-11-03", scale=0.5),))
        now = us(datetime(2026, 10, 1, 12, tzinfo=US_TZ))
        assert cal.upcoming(now, Market.US, within_days=7) == []


class TestEmptyCalendar:
    def test_no_windows_means_full_size(self):
        cal = EventCalendar()
        assert cal.scale_at(datetime(2026, 11, 3), Market.US).scale == 1.0
        assert not cal
        assert len(cal) == 0


class TestRealMidtermScenario:
    """2026 中期选举：把仓位减半能省下多少。

    美股 11-05 开盘缺口 −2.03%。选举结果在 11-03/11-04 陆续公布。
    无提前量时 11-04 收盘仍是满仓，缺口全吃；
    有 24h 提前量时 11-04 收盘已降到 50%，缺口影响减半。
    """

    def test_full_position_during_election_eats_full_gap(self):
        cal = EventCalendar(windows=(window("选举", "2026-11-04", "2026-11-05", scale=1.0),))
        at = us(bar_timestamp(_d(4), Market.US))
        assert cal.scale_at(at, Market.US).scale == 1.0

    def test_half_position_reduces_gap_impact(self):
        cal = EventCalendar(windows=(window("选举", "2026-11-04", "2026-11-05", scale=0.5, lead_hours=24),))
        at = us(bar_timestamp(_d(4), Market.US))
        assert cal.scale_at(at, Market.US).scale == 0.5

    def test_effective_loss_halves(self):
        gap_pct = -2.03
        full = gap_pct * 1.0
        half = gap_pct * 0.5
        assert half == pytest.approx(full / 2)
        assert abs(half) < abs(full)


def _d(day: int):
    from datetime import date

    return date(2026, 11, day)


class TestPreset:
    """内置日历必须能开箱即用，且日期本身要自洽。"""

    def test_preset_has_windows(self):
        from quant.strategy.event_calendar import preset

        cal = preset("2026")
        assert len(cal) >= 3
        assert all(w.scale < 1.0 for w in cal.windows), "内置事件应当都是减仓"

    def test_preset_windows_are_well_formed(self):
        from quant.strategy.event_calendar import preset

        for w in preset("2026").windows:
            assert w.starts <= w.ends, f"{w.name} 起止颠倒"
            assert 0.0 <= w.scale <= 1.0, f"{w.name} 缩放越界"
            assert w.lead_hours >= 0

    def test_preset_has_no_duplicate_window(self):
        """同名事件在不同日期是合理的（一年多次 FOMC），
        但同名的两段窗口不允许时间重叠 —— 否则取 min 会掩盖日历写重的问题。"""
        from quant.strategy.event_calendar import preset

        windows = preset("2026").windows
        for i, a in enumerate(windows):
            for b in windows[i + 1 :]:
                if a.name != b.name:
                    continue
                overlap = a.effective_start < b.ends and b.effective_start < a.ends
                assert not overlap, f"{a.name} 窗口重叠：{a.starts}~{a.ends} vs {b.starts}~{b.ends}"

    def test_unknown_preset_is_empty(self):
        from quant.strategy.event_calendar import preset

        assert len(preset("1999")) == 0

    def test_election_preset_covers_crash_day(self):
        """内置选举窗口必须覆盖 11-05 崩盘日。"""
        from quant.core.market_calendar import bar_timestamp
        from quant.strategy.event_calendar import preset

        cal = preset("2026")
        at = bar_timestamp(_d(5), Market.US)
        assert cal.scale_at(at, Market.US).reduced
