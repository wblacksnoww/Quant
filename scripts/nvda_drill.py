"""NVDA 模拟操盘：真实行情 + 真实新闻库，跑带新闻过滤的策略。

不是单元测试，是一次实测脚本。回答三个问题：
1. 真实新闻条件下，news_dual_ma 到底怎么交易？
2. 新闻因子在关键时点取到了什么值？和实际涨跌对得上吗？
3. 哪个门槛（情绪 / 置信度 / require_news）真正起作用？

用法：
    cd backend && .venv312/bin/python ../scripts/nvda_drill.py

首次运行若缺 NVDA 行情，脚本会自动用腾讯源拉取并写入 data/store/。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import pandas as pd  # noqa: E402

from quant.data.store import DataStore, MarketDataService  # noqa: E402
from quant.engine import BacktestEngine, EngineConfig  # noqa: E402
from quant.news.factors import NewsFactor, compute_factor  # noqa: E402

SYMBOL = "US:NVDA"
DB = ROOT / "data" / "quant.db"
STORE = ROOT / "data" / "store"


# --------------------------------------------------------------------------- #
# 数据准备
# --------------------------------------------------------------------------- #
def ensure_bars(start: date = date(2026, 1, 1)) -> Path:
    """确保 NVDA 日线已落盘，缺则用腾讯源拉取。"""
    target = STORE / "US_NVDA_qfq.parquet"
    if target.exists():
        return target
    from quant.data.providers.akshare_provider import tencent_daily

    frame = tencent_daily(SYMBOL, start, date.today())
    frame["date"] = pd.to_datetime(frame["date"])
    STORE.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(target, index=False)
    print(f"已拉取 {SYMBOL} 日线 {len(frame)} 根 → {target}")
    return target


class DbNewsSource:
    """从 sqlite 读新闻，按可配口径决定哪些条目对该标的可见。

    mode:
      all        —— 现状：symbols 含 ALL 的条目对任何标的都命中
      skip_empty —— 只收显式标了 ALL 的，symbols 为空的丢掉
      us_only    —— 只收带 US: 前缀的条目
      none       —— 不用新闻（纯技术基线）
    close_hour:
      True 时把日线 bar 的 as_of（00:00）推到当天 23:59，
      模拟"当天收盘后可知"的口径，用于对照现状的滞后问题。
    """

    def __init__(self, mode: str = "all", *, close_hour: bool = False):
        self.mode = mode
        self.close_hour = close_hour
        self.calls: list[tuple[str, datetime, str]] = []
        self._items = self._load()

    def _load(self) -> list[dict]:
        con = sqlite3.connect(DB)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute("SELECT * FROM news_items").fetchall()
        finally:
            con.close()
        items = []
        for row in rows:
            if self.mode == "none":
                continue
            symbols = [str(s).upper() for s in (json.loads(row["symbols"]) if row["symbols"] else [])]
            if self.mode == "skip_empty" and not symbols:
                continue
            if self.mode == "us_only" and not any(s.startswith("US:") for s in symbols):
                continue
            items.append(
                {
                    "title": row["title"],
                    "sentiment": row["sentiment"],
                    "policy_risk": row["policy_risk"],
                    "confidence": row["confidence"],
                    "published_at": row["published_at"],
                    "effective_at": row["effective_at"],
                    "symbols": symbols,
                    "market": row["market"] or "",
                }
            )
        return items

    def factor(
        self,
        symbol: str,
        *,
        as_of: datetime,
        window: str = "1h",
        half_life_hours: float = 24.0,
    ) -> NewsFactor:
        self.calls.append((symbol, as_of, window))
        if self.close_hour and (as_of.hour, as_of.minute, as_of.second) == (0, 0, 0):
            as_of = as_of + timedelta(hours=23, minutes=59)
        if not self._items:
            return NewsFactor.neutral(symbol, as_of, window)
        return compute_factor(
            self._items, symbol=symbol, as_of=as_of, window=window, half_life_hours=half_life_hours
        )


# --------------------------------------------------------------------------- #
# 运行
# --------------------------------------------------------------------------- #
BASE_PARAMS = {
    "fast": 3,
    "slow": 8,
    "position_pct": 0.95,
    "stop_loss": 0.08,
    "take_profit": 0.0,
    "news_window": "1d",
    "min_confidence": 0.0,
    "min_sentiment": -1.0,
    "max_policy_risk": 1.0,
    "require_news": False,
    "news_half_life": 24.0,
}


def run(label: str, *, start: date, end: date, news_mode: str = "all",
        close_hour: bool = False, strategy: str = "news_dual_ma", overrides: dict | None = None):
    params = {k: v for k, v in BASE_PARAMS.items() if strategy == "news_dual_ma"}
    if strategy != "news_dual_ma":
        params = {"fast": BASE_PARAMS["fast"], "slow": BASE_PARAMS["slow"],
                  "position_pct": 0.95, "stop_loss": 0.08, "take_profit": 0.0}
    params.update(overrides or {})
    cfg = EngineConfig(
        strategy_id=strategy,
        symbols=[SYMBOL],
        start=start,
        end=end,
        initial_cash=1_000_000,
        params=params,
        cost={},
        run_id=f"drill_{label[:16]}",
    )
    news = DbNewsSource(news_mode, close_hour=close_hour)
    service = MarketDataService(DataStore(root=STORE))
    result = BacktestEngine(cfg, service, news=news).run()
    return result, news


def line(label: str, result, news) -> str:
    m = result.metrics
    return (
        f"  {label:32s} 收益 {m.total_return*100:7.2f}%  回撤 {m.max_drawdown*100:6.2f}%  "
        f"成交 {len(result.trades):2d}  问新闻 {len(news.calls):4d}"
    )


def factor_table(start: date, end: date) -> None:
    """逐日对照：涨跌 vs 现状因子 vs 收盘口径因子 —— 暴露 PIT 滞后。"""
    frame = pd.read_parquet(STORE / "US_NVDA_qfq.parquet")
    frame["date"] = pd.to_datetime(frame["date"])
    frame = frame[(frame["date"] >= start.isoformat()) & (frame["date"] <= end.isoformat())]
    frame["chg"] = frame["close"].pct_change() * 100

    now, close = DbNewsSource("all"), DbNewsSource("all", close_hour=True)
    have_news = {str(r[0])[:10] for r in sqlite3.connect(DB).execute("SELECT published_at FROM news_items")}

    print(f"\n{'日期':12s} {'涨跌':>8s} {'现状(00:00)':>18s} {'收盘口径(23:59)':>20s}")
    print("  " + "-" * 60)
    for _, row in frame.iterrows():
        d = str(row["date"])[:10]
        if d not in have_news and abs(row["chg"] or 0) < 1:
            continue
        a = now.factor(SYMBOL, as_of=row["date"].to_pydatetime(), window="1d")
        b = close.factor(SYMBOL, as_of=row["date"].to_pydatetime(), window="1d")
        flag = "  <<" if a.event_count == 0 and b.event_count > 5 else ""
        print(
            f"  {d:12s} {row['chg']:7.2f}% "
            f"{a.event_count:3d}条 sf={a.sentiment:6.3f}   "
            f"{b.event_count:3d}条 sf={b.sentiment:6.3f}{flag}"
        )


def main() -> None:
    ensure_bars()
    start, end = date(2026, 10, 1), date(2026, 11, 6)

    print(f"NVDA 模拟操盘  {start} ~ {end}  （真实行情 + 真实新闻库）")

    print("\n【一】新闻因子逐日体检（<< 标记 = 现状看不到、收盘才看得到）")
    factor_table(date(2026, 10, 26), end)

    print("\n【二】现状口径（as_of = bar 00:00）")
    for label, over in [
        ("纯技术", {"_pure": True}),
        ("news 默认(min_sent=-1)", {}),
        ("news min_sent=0", {"min_sentiment": 0.0}),
        ("news require_news", {"require_news": True}),
        ("news min_conf=0.6", {"min_confidence": 0.6}),
    ]:
        if over.pop("_pure", None):
            r, n = run(label, start=start, end=end, news_mode="none", strategy="dual_ma")
        else:
            r, n = run(label, start=start, end=end, overrides=over)
        print(line(label, r, n))

    print("\n【三】收盘口径（as_of = 当天 23:59，修正滞后）")
    for label, over in [
        ("纯技术", {"_pure": True}),
        ("news 默认(min_sent=-1)", {}),
        ("news min_sent=0", {"min_sentiment": 0.0}),
        ("news require_news", {"require_news": True}),
        ("news min_conf=0.6", {"min_confidence": 0.6}),
    ]:
        if over.pop("_pure", None):
            r, n = run(label, start=start, end=end, news_mode="none", close_hour=True, strategy="dual_ma")
        else:
            r, n = run(label, start=start, end=end, close_hour=True, overrides=over)
        print(line(label, r, n))

    print("\n【四】逐笔明细（收盘口径 · require_news）")
    r, _ = run("detail", start=start, end=end, close_hour=True, overrides={"require_news": True})
    if not r.trades:
        print("  无成交 —— require_news 拦掉了全部入场")
    for t in r.trades:
        print(f"  {t['dt'][:10]} {t['side']:4s} {t['quantity']:9.1f} @ {t['price']:8.2f}  费 {t['fees']['total']:.2f}")


if __name__ == "__main__":
    main()
