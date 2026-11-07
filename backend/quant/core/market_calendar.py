"""交易日历与「bar 时间戳」的语义定义。

**为什么需要这个模块**

系统里有两套互不相干的时间表示，直接比较会错位：

* 新闻的 ``published_at`` —— **UTC naive**（``ingest`` 用 ``utcfromtimestamp``
  与 ``utcnow_naive()`` 写入）。
* 日线 bar 的 ``date`` —— **交易所当地日期** naive，恒为 00:00。

把这两者当同一把尺子用，等于把 UTC 时钟和当地日历混着比。实测在
2026-11-05（NVDA 单日 −9.26%）附近，一天之内就有 41 条新闻被归错日：
UTC 16:00~23:59 对应东八区次日 00:00~07:59，这批凌晨新闻被算进了
「已经结束的前一个交易日」。

本模块只做一件事：把「某市场的某根 bar」翻译成**带时区的绝对时刻**，
供 PIT 比较使用。所有需要和新闻时间对齐的地方都应经由这里，
不要自己写 ``+timedelta(hours=8)``。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from enum import Enum
from zoneinfo import ZoneInfo

from .markets import Market

CN_TZ = ZoneInfo("Asia/Shanghai")
US_TZ = ZoneInfo("America/New_York")
HK_TZ = ZoneInfo("Asia/Hong_Kong")
UTC_TZ = UTC


class StampSemantics(str, Enum):
    """bar 时间戳代表这一天的哪个时刻。

    选定哪个**决定新闻可见性的先后**，不是纯粹的技术细节：

    * :attr:`SESSION_OPEN` —— 当天开盘时刻。语义最保守：bar 只能看到开盘前
      已发布的新闻，绝无未来函数，但会系统性慢一天。
    * :attr:`SESSION_CLOSE` —— 当天收盘时刻（默认）。当天全天发布的新闻都
      可见，信号在收盘后产生、次一交易日开盘执行。这才是日线策略的正确口径。
    * :attr:`BAR_DATE` —— 当天 23:59（当地）。比收盘更宽松，允许盘后新闻
      进入当天因子，适合「盘后出消息、次日反应」的场景。
    """

    SESSION_OPEN = "session_open"
    SESSION_CLOSE = "session_close"
    BAR_DATE = "bar_date"


# 各市场的常规交易时段（当地时钟），用于把 bar date 展开成绝对时刻。
# 夏令时由 ZoneInfo 自动处理，不需要手工判断 DST。
_SESSIONS: dict[Market, tuple[time, time]] = {
    Market.CN: (time(9, 30), time(15, 0)),
    Market.US: (time(9, 30), time(16, 0)),
    Market.HK: (time(9, 30), time(16, 0)),
    # 加密货币 7×24：以 UTC 零点划分自然日
    Market.CRYPTO: (time(0, 0), time(23, 59, 59)),
    # 场外基金按净值日，无盘中概念
    Market.FUND: (time(0, 0), time(23, 59, 59)),
}

_MARKET_TZ: dict[Market, ZoneInfo] = {
    Market.CN: CN_TZ,
    Market.US: US_TZ,
    Market.HK: HK_TZ,
    Market.CRYPTO: UTC_TZ,
    Market.FUND: CN_TZ,
}

_DEFAULT_MARKET = Market.CN


def market_of(symbol: str) -> Market:
    """从 ``US:NVDA`` 这类标识里取出市场；无法识别时按 A 股处理。

    解析失败不抛异常：新闻因子在批量回填时会碰到各种脏数据，
    一个坏标的id不该让整轮回测失败。
    """
    head = (symbol or "").split(":", 1)[0].strip().upper()
    try:
        return Market(head)
    except ValueError:
        return _DEFAULT_MARKET


def market_tz(market: Market) -> ZoneInfo:
    """该市场的展示时区。"""
    return _MARKET_TZ.get(market, CN_TZ)


def session_bounds(market: Market, day: date) -> tuple[datetime, datetime]:
    """某市场某交易日的（开盘, 收盘）绝对时刻（带时区）。"""
    tz = market_tz(market)
    opens, closes = _SESSIONS.get(market, _SESSIONS[_DEFAULT_MARKET])
    return (
        datetime.combine(day, opens, tzinfo=tz),
        datetime.combine(day, closes, tzinfo=tz),
    )


def bar_timestamp(
    day: date | datetime,
    market: Market | None = None,
    *,
    semantics: StampSemantics = StampSemantics.SESSION_CLOSE,
    intraday: bool | None = None,
) -> datetime:
    """把一根 bar 的时间戳翻译成它代表的**具体时刻**（带时区）。

    :param day: bar 的日期（naive 日期或 datetime）
    :param market: 所属市场；None 时按 A 股处理（历史默认）
    :param semantics: 时间戳语义，见 :class:`StampSemantics`
    :param intraday: 是否为分钟级 bar；None 时按「有无时分秒」自动推断

    两种输入形态，处理方式不同：

    * **纯日期 / 日线 bar** —— 按 ``semantics`` 展开成该交易日的开盘或收盘时刻。
    * **分钟级 bar** —— 数据本身携带精确时刻，直接用（收盘语义下 +1 分钟，
      表示 bar 走完）。若展开成"当天收盘"，一天内所有 bar 会压成同一时刻，
      新闻 PIT 与事件窗口全部失真。虚拟货币 7×24、且分钟级回测只有 Crypto
      支持，这个场景是常态而非边角。

    ``intraday`` 为什么要显式给：加密市场 7×24 的第一根 1 分钟 bar 就是
    00:00，与日线时间戳完全相同，靠"有无时分秒"推断必然误判。
    """
    tz = market_tz(market or _DEFAULT_MARKET)
    if isinstance(day, datetime):
        if day.tzinfo is not None:
            return day
        if intraday is None:
            intraday = (day.hour, day.minute, day.second) != (0, 0, 0)
        if intraday:
            moment = day.replace(tzinfo=tz)
            if semantics is StampSemantics.SESSION_OPEN:
                return moment
            return moment + timedelta(minutes=1)
        day = day.date()

    if market is None:
        market = _DEFAULT_MARKET

    if semantics is StampSemantics.BAR_DATE:
        return datetime.combine(day, time(23, 59, 59), tzinfo=tz)

    opens, closes = session_bounds(market, day)
    return opens if semantics is StampSemantics.SESSION_OPEN else closes


def to_naive_utc(moment: datetime) -> datetime:
    """统一成 UTC naive —— 与库里 ``published_at`` 的口径一致。

    只有 naive 输入才按「已经是 UTC」原样返回；带时区的输入会真正换算。
    """
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(UTC).replace(tzinfo=None)


def utc_to_market(moment: datetime, market: Market) -> datetime:
    """UTC naive → 该市场当地带时区时刻，便于展示。"""
    aware = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment
    return aware.astimezone(market_tz(market))


def local_day_of(moment: datetime, market: Market) -> date:
    """某 UTC 时刻落在该市场的哪一天。"""
    return utc_to_market(moment, market).date()


def next_trading_day(day: date, market: Market | None = None) -> date:
    """下一个交易日。

    * 股票市场：仅跳过周末（不含节假日历）。
    * 虚拟货币：**7×24 无休市**，次日即下一交易日。

    节假日需要交易所日历，当前数据源不提供；这里只解决「周六日」这个
    最常见、也最容易造成整周错位的情形。真正的节假日需接入交易所日历。
    """
    nxt = day + timedelta(days=1)
    if market is Market.CRYPTO:
        return nxt
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


# 一个交易日的常规交易分钟数。只用于把「交易日」单位的参数换算成 bar 数；
# 日线恒为 1，因此既有回测基线不受影响。
_SESSION_MINUTES: dict[Market, int] = {
    Market.CN: 240,       # 9:30-11:30 + 13:00-15:00
    Market.US: 390,       # 9:30-16:00
    Market.HK: 330,       # 9:30-12:00 + 13:00-16:00
    Market.CRYPTO: 1440,  # 7×24
    Market.FUND: 1440,    # 净值日按自然日
}
_BAR_MINUTES: dict[str, int] = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}


def bars_per_session_day(market: Market | str | None, bar_interval: str) -> int:
    """一个交易日折合多少根 bar。

    ``rebalance_days`` / ``lookback`` 这类参数的单位是「交易日」，但引擎
    节流用的是 **bar 序号**。日线时 1 bar = 1 交易日，恒返回 1（既有回测
    基线不变）；分钟级必须换算，否则 1m 加密下 ``rebalance_days=5`` 会变成
    「每 5 分钟调仓」，与字面差 1440 倍。

    时间语义只在这里维护一份：C++ 引擎不复制日历，由 Python 侧算好
    ``bars_per_day`` 传进去（与 ``position_scales`` 同一模式）。未知周期
    保守返回 1，避免把间隔放大成永不调仓。
    """
    if not bar_interval or bar_interval == "1d":
        return 1
    minutes = _BAR_MINUTES.get(bar_interval)
    if minutes is None:
        return 1
    if isinstance(market, Market):
        m = market
    else:
        try:
            m = Market(str(market).strip().upper()) if market else Market.CN
        except ValueError:
            m = Market.CN
    return max(1, _SESSION_MINUTES.get(m, 240) // minutes)


__all__ = [
    "CN_TZ",
    "HK_TZ",
    "US_TZ",
    "Market",
    "StampSemantics",
    "bar_timestamp",
    "bars_per_session_day",
    "local_day_of",
    "market_of",
    "market_tz",
    "next_trading_day",
    "session_bounds",
    "to_naive_utc",
    "utc_to_market",
]
