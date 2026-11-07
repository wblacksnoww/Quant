"""事件驱动的仓位缩放：在已知风险窗口前后主动降低敞口。

**为什么这比「新闻驱动的止损」更值得做**

新闻止损永远是**被动**的：事件已经发生、价格已经开始动，才得到信号。
而选举、FOMC、CPI 这类事件的**日期是提前一年公开的** —— 系统完全可以在
事件窗口内主动降低敞口，而不是等暴跌发生后再补救。

实测对照（NVDA，2026-11-05 单日 −9.26%）：

* 新闻止损：最快也只能在当天开盘执行，仍要吃下 −2.03% 的隔夜缺口。
* 事件减仓：选举在 11-03/11-04（美东），提前一天把仓位压到 50%，
  隔夜缺口的影响直接减半。

两者不冲突，是**纵深防御**：事件窗口管「事前」，盘中止损管「事中」，
新闻因子管「事后确认」。

**设计要点**

1. 事件是**日历**（``EventWindow``），不是文本匹配 —— 不依赖新闻是否
   恰好被抓到，也不会因为标题措辞变化而失效。
2. 缩放是**乘数**（0~1），作用于策略原本计算出的目标仓位，
   不改变策略的入场/离场逻辑本身。
3. 窗口有明确的**缓冲期**（``lead_hours``）：事件前就开始减仓，
   而不是等当天 —— 隔夜缺口正是发生在「事件当天开盘前」。
4. 支持**多事件重叠**：取最严格的缩放（最小值），不做累乘。
   三个事件叠加到 0.5×0.5×0.5=0.125 是过度反应，不是风控。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ..core.market_calendar import Market, market_tz, to_naive_utc


@dataclass(frozen=True, slots=True)
class EventWindow:
    """一个已知的日历事件窗口。

    :param name: 事件标识（用于日志与审计）
    :param starts: 事件开始时刻（带时区，按市场当地时区给）
    :param ends: 事件结束时刻
    :param scale: 窗口内的仓位乘数，0~1。0 表示完全空仓
    :param lead_hours: 提前多少小时开始减仓。隔夜缺口发生在事件当天开盘前，
        所以对美股事件通常设 12~24 小时，把前一天的仓位也压下来
    :param markets: 作用于哪些市场；空元组表示全市场
    :param note: 人类可读的说明
    """

    name: str
    starts: datetime
    ends: datetime
    scale: float
    lead_hours: float = 0.0
    markets: tuple[Market, ...] = ()
    note: str = ""

    @property
    def effective_start(self) -> datetime:
        """含提前量的窗口起点。"""
        return self.starts - timedelta(hours=max(0.0, self.lead_hours))

    def covers(self, moment: datetime, market: Market) -> bool:
        """该窗口是否覆盖这个时刻与市场。"""
        if self.markets and market not in self.markets:
            return False
        # 统一到 UTC naive 比较：事件时刻可能带时区，moment 来自 bar 换算
        at = to_naive_utc(moment)
        lo = to_naive_utc(self.effective_start)
        hi = to_naive_utc(self.ends)
        return lo <= at <= hi


@dataclass(frozen=True, slots=True)
class ScaleDecision:
    """一次缩放判定的结果。"""

    scale: float = 1.0
    active: tuple[str, ...] = ()

    @property
    def reduced(self) -> bool:
        return self.scale < 1.0 - 1e-9

    def describe(self) -> str:
        if not self.active:
            return "无事件窗口"
        return f"处于 {'/'.join(self.active)} 窗口，仓位缩放至 {self.scale:.0%}"


@dataclass
class EventCalendar:
    """事件日历：按时刻查当前生效的仓位乘数。

    保持**无状态**（除了构造时的窗口列表），便于在多引擎间共享与单测。
    """

    windows: tuple[EventWindow, ...] = ()
    # 未命中任何窗口时的默认乘数（通常是 1.0）
    default_scale: float = 1.0

    def scale_at(self, moment: datetime, market: Market) -> ScaleDecision:
        """该时刻该市场的仓位乘数。

        多事件重叠时取**最小值**（最严格），不累乘 —— 三个事件叠加到
        0.5³ 会让策略无谓地清仓，那不是风控是自残。
        """
        hits = [w for w in self.windows if w.covers(moment, market)]
        if not hits:
            return ScaleDecision(scale=self.default_scale)
        scale = min(w.scale for w in hits)
        return ScaleDecision(
            scale=max(0.0, min(1.0, scale)),
            active=tuple(sorted(w.name for w in hits)),
        )

    def upcoming(self, moment: datetime, market: Market, *, within_days: float = 7.0) -> list[EventWindow]:
        """未来一段时间内将要生效的事件（用于运行前预警）。"""
        horizon = to_naive_utc(moment) + timedelta(days=within_days)
        out = []
        for w in self.windows:
            if w.markets and market not in w.markets:
                continue
            start = to_naive_utc(w.effective_start)
            if to_naive_utc(moment) <= start <= horizon:
                out.append(w)
        return sorted(out, key=lambda w: to_naive_utc(w.effective_start))

    def __bool__(self) -> bool:
        return bool(self.windows)

    def __len__(self) -> int:
        return len(self.windows)


def window(
    name: str,
    start: str,
    end: str,
    *,
    scale: float,
    market: Market = Market.US,
    lead_hours: float = 0.0,
    note: str = "",
) -> EventWindow:
    """构造事件窗口的便捷函数。

    ``start`` / ``end`` 接受 ``YYYY-MM-DD`` 或 ``YYYY-MM-DD HH:MM``，
    按**市场当地时区**解释（写日历的人不会去算 UTC）。

    当只给日期时：
    * ``start`` 取当天开盘前（00:00），配合 ``lead_hours`` 覆盖前一晚
    * ``end`` 取当天收盘（23:59），即整个交易日

    这对美股尤其重要：选举日「美东 11-03」的隔夜缺口发生在美东 11-04
    开盘，所以窗口必须从 11-03 00:00 开始并带 lead_hours。
    """
    tz = market_tz(market)
    return EventWindow(
        name=name,
        starts=_parse_local(start, tz, end_of_day=False),
        ends=_parse_local(end, tz, end_of_day=True),
        scale=scale,
        lead_hours=lead_hours,
        markets=(market,),
        note=note,
    )


def _parse_local(text: str, tz: object, *, end_of_day: bool) -> datetime:
    raw = str(text).strip().replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d" and end_of_day:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        return parsed.replace(tzinfo=tz)  # type: ignore[arg-type]
    raise ValueError(f"无法解析事件日期: {text!r}")


#: 2026 年美股已知的高风险日历。**只收录日期公开、影响可预期的事件**，
#: 不做"预测"，只把已知的日历事实写下来。
#:
#: 缩放比例是经验值，不是最优化结果：选举/FOMC 这类事件的不确定性会
#: 在结果落地后迅速释放，所以窗口只覆盖事件当天 + 提前量，不做长期减仓。
PRESET_2026 = (
    # 美国中期选举：11-03 投票，结果陆续公布
    window(
        "中期选举",
        "2026-11-03",
        "2026-11-05",
        scale=0.5,
        lead_hours=24,
        note="两党争夺国会控制权，科技监管与财政政策预期大幅波动",
    ),
    # FOMC 议息会议（2026 年 8 次，取关键的季度会议）
    window(
        "FOMC", "2026-12-09", "2026-12-10", scale=0.6, lead_hours=24, note="利率决议 + 点阵图，成长股估值敏感"
    ),
    window("FOMC", "2026-09-16", "2026-09-17", scale=0.6, lead_hours=24, note="季度会议，含经济预测摘要"),
    # CPI 数据日：通胀读数直接改变降息路径预期
    window(
        "CPI", "2026-11-12", "2026-11-12", scale=0.75, lead_hours=12, note="核心 CPI 超预期会推升长端利率"
    ),
)


def preset(name: str = "2026") -> EventCalendar:
    """内置日历。``name="2026"`` 返回 :data:`PRESET_2026`，其余返回空日历。"""
    if str(name).strip() == "2026":
        return EventCalendar(windows=PRESET_2026)
    return EventCalendar()


__all__ = [
    "PRESET_2026",
    "EventCalendar",
    "EventWindow",
    "ScaleDecision",
    "preset",
    "window",
]
