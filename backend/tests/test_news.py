"""新闻/政策因子、ExitPolicy 与新闻策略。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from quant.engine import BacktestEngine, EngineConfig
from quant.news.factors import NewsFactor, compute_factor
from quant.strategy.exits import ExitDecision, ExitReason, pick_exit


class FakeNews:
    def __init__(self, factor: NewsFactor) -> None:
        self._factor = factor

    def factor(self, symbol: str, *, as_of, window: str = "1h", half_life_hours: float = 24.0):
        return self._factor

    def news_factor_at(self, symbol: str, *, as_of, window: str = "1h", half_life_hours: float = 24.0):
        return self._factor


def _config(strategy: str, run_id: str, **params) -> EngineConfig:
    return EngineConfig(
        strategy_id=strategy,
        symbols=["CN:600519"],
        start=date(2023, 1, 1),
        end=date(2024, 6, 30),
        initial_cash=1_000_000,
        params=params,
        run_id=run_id,
    )


def test_news_factor_is_point_in_time_and_windowed():
    now = datetime(2026, 10, 21, 0, 0)
    items = [
        {
            "symbols": ["CRYPTO:BTC/USDT"],
            "effective_at": (now - timedelta(minutes=10)).isoformat(),
            "sentiment": 0.8,
            "policy_risk": 0.2,
            "confidence": 0.9,
        },
        {
            "symbols": ["CRYPTO:BTC/USDT"],
            "effective_at": (now - timedelta(hours=3)).isoformat(),
            "sentiment": -0.9,
            "policy_risk": 1.0,
            "confidence": 0.9,
        },
        {
            "symbols": ["CRYPTO:BTC/USDT"],
            "effective_at": (now + timedelta(minutes=10)).isoformat(),
            "sentiment": -1.0,
            "policy_risk": 1.0,
            "confidence": 1.0,
        },
    ]
    factor = compute_factor(items, symbol="CRYPTO:BTC/USDT", as_of=now, window="1h")
    assert factor.event_count == 1
    assert factor.sentiment == 0.8
    assert abs(factor.policy_risk - 0.18) < 1e-9
    assert factor.confidence == 0.9


def test_exit_policy_picks_single_highest_priority_action():
    decisions = [
        ExitDecision("reduce", ExitReason.SIGNAL, fraction=0.5, priority=50),
        ExitDecision("close", ExitReason.STOP_LOSS, priority=100),
        ExitDecision("close", ExitReason.TAKE_PROFIT, priority=80),
    ]
    picked = pick_exit(decisions)
    assert picked is not None
    assert picked.reason == ExitReason.STOP_LOSS
    assert pick_exit([ExitDecision("hold", ExitReason.SIGNAL)]) is None


def test_news_strategy_requires_news_for_entry(context):
    neutral = NewsFactor.neutral("CN:600519", datetime(2023, 1, 3))
    blocked = BacktestEngine(
        _config(
            "news_dual_ma",
            "run_news_block",
            fast=5,
            slow=20,
            require_news=True,
            min_confidence=0.5,
        ),
        context.data,
        news=FakeNews(neutral),
    ).run()
    assert blocked.status == "finished"
    assert blocked.metrics.trade_count == 0

    positive = NewsFactor(
        symbol="CN:600519",
        as_of=datetime(2023, 1, 3),
        window="1d",
        sentiment=0.5,
        policy_risk=0.0,
        confidence=1.0,
        event_count=1,
    )
    allowed = BacktestEngine(
        _config(
            "news_dual_ma",
            "run_news_allow",
            fast=5,
            slow=20,
            require_news=True,
            min_confidence=0.5,
            min_sentiment=0.0,
            max_policy_risk=0.5,
        ),
        context.data,
        news=FakeNews(positive),
    ).run()
    assert allowed.status == "finished"
    assert allowed.metrics.trade_count >= 1


def test_news_dual_ma_without_provider_matches_dual_ma(context):
    builtin = BacktestEngine(_config("dual_ma", "run_plain", fast=5, slow=20), context.data).run()
    news = BacktestEngine(_config("news_dual_ma", "run_news_plain", fast=5, slow=20), context.data).run()
    assert [t["dt"] for t in builtin.trades if t["side"] == "buy"] == [
        t["dt"] for t in news.trades if t["side"] == "buy"
    ]


def test_news_api_ingest_and_factor(client):
    from conftest import login_headers

    headers = login_headers(client)
    resp = client.post(
        "/api/news/items",
        json={
            "title": "监管发布加密资产风险提示",
            "summary": "政策风险上升",
            "symbols": ["CRYPTO:BTC/USDT"],
            "event_type": "policy",
            "sentiment": -0.7,
            "policy_risk": 0.85,
            "confidence": 0.9,
            "published_at": "2026-10-20T12:00:00Z",
            "effective_at": "2026-10-20T12:00:00Z",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    item = resp.json()
    assert item["symbols"] == ["CRYPTO:BTC/USDT"]

    listing = client.get("/api/news/items", params={"symbol": "CRYPTO:BTC/USDT"}, headers=headers)
    assert listing.status_code == 200
    assert listing.json()[0]["title"] == "监管发布加密资产风险提示"

    factor = client.get(
        "/api/news/factors",
        params={
            "symbol": "CRYPTO:BTC/USDT",
            "window": "4h",
            "as_of": "2026-10-20T13:00:00Z",
        },
        headers=headers,
    )
    assert factor.status_code == 200, factor.text
    data = factor.json()
    assert data["event_count"] == 1
    assert data["policy_risk"] == 0.765  # 0.85 * 0.9
    assert data["sentiment"] < 0

    # 同一标题+发布时间重复入库应触发唯一约束（由 raw_hash 拦截）
    duplicate = client.post(
        "/api/news/items",
        json={
            "title": "监管发布加密资产风险提示",
            "symbols": ["CRYPTO:BTC/USDT"],
            "published_at": "2026-10-20T12:00:00Z",
            "effective_at": "2026-10-20T12:00:00Z",
        },
        headers=headers,
    )
    assert duplicate.status_code >= 400


def test_parse_rss_and_auto_ingestion_dedupe(context, monkeypatch):
    from datetime import datetime, timedelta

    from quant.news.classifier import classify
    from quant.news.factors import compute_factor
    from quant.news.ingest import NewsIngestionService, RawNews, parse_rss

    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item><title>比特币 ETF 获批</title><link>https://example.com/a</link>
      <guid>a1</guid><pubDate>Wed, 21 Oct 2026 10:00:00 GMT</pubDate>
      <description>监管批准比特币现货 ETF</description></item>
    </channel></rss>"""
    parsed = parse_rss(xml)
    assert parsed[0].title == "比特币 ETF 获批"
    assert parsed[0].url == "https://example.com/a"
    assert parsed[0].published_at.year == 2026

    scored = classify("比特币 ETF 获批，监管批准", force=True)
    assert scored["sentiment"] > 0
    assert "CRYPTO:BTC/USDT" in scored["symbols"]

    now = datetime.utcnow()
    fake = [
        RawNews(
            external_id="auto-1",
            title="比特币 ETF 获批",
            summary="监管批准比特币现货 ETF",
            url="https://example.com/a",
            published_at=now - timedelta(hours=1),
        )
    ]
    monkeypatch.setattr("quant.news.ingest.fetch_feed", lambda *args, **kwargs: fake)
    context.settings.news_feeds = [
        {
            "name": "fake-crypto",
            "kind": "rss",
            "url": "https://example.invalid/rss",
            "market": "CRYPTO",
            "force": True,
        }
    ]
    service = NewsIngestionService(context)
    first = service.run_once()
    assert first["inserted"] == 1
    second = service.run_once()
    assert second["inserted"] == 0
    assert second["skipped"] >= 1

    # 自动抓取的 effective_at 是抓取时刻：抓取之前的 as_of 看不到，之后能看到
    with context.db.session() as session:
        from quant.storage.repositories.news import NewsRepository

        rows = NewsRepository(session).list(symbol="CRYPTO:BTC/USDT", limit=10)
        assert len(rows) == 1
        item = rows[0].to_dict()
    before = compute_factor([item], symbol="CRYPTO:BTC/USDT", as_of=now - timedelta(days=1), window="1d")
    after = compute_factor([item], symbol="CRYPTO:BTC/USDT", as_of=datetime.utcnow(), window="1d")
    assert before.event_count == 0
    assert after.event_count == 1
    assert after.sentiment > 0


def test_news_status_api(client):
    from conftest import login_headers

    headers = login_headers(client)
    resp = client.get("/api/news/status", headers=headers)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["enabled"] is False  # 测试环境关闭自动抓取，避免联网
    assert isinstance(payload["feeds"], list)


def test_custom_strategy_can_use_news_fields(context):
    spec = {
        "version": 1,
        "description": "新闻情绪过滤",
        "category": "trend",
        "entry": [
            {
                "type": "gt",
                "left": {"kind": "field", "field": "news_sentiment"},
                "right": {"kind": "const", "value": 0.5},
            }
        ],
        "exit": [
            {
                "type": "lt",
                "left": {"kind": "field", "field": "news_sentiment"},
                "right": {"kind": "const", "value": -0.5},
            }
        ],
        "position_pct": 0.5,
        "stop_loss": 0.0,
        "take_profit": 0.0,
    }
    cfg = EngineConfig(
        strategy_id="custom_rule",
        symbols=["CN:600519"],
        start=date(2023, 1, 1),
        end=date(2024, 6, 30),
        initial_cash=1_000_000,
        params={"spec": spec},
        run_id="run_custom_news_pos",
    )
    positive = NewsFactor(
        symbol="CN:600519",
        as_of=datetime(2023, 1, 3),
        window="1h",
        sentiment=0.8,
        policy_risk=0.0,
        confidence=1.0,
        event_count=2,
    )
    result = BacktestEngine(cfg, context.data, news=FakeNews(positive)).run()
    assert result.status == "finished"
    assert result.trades, "新闻情绪为正时应产生买入成交"

    negative = NewsFactor(
        symbol="CN:600519",
        as_of=datetime(2023, 1, 3),
        window="1h",
        sentiment=-0.8,
        policy_risk=0.2,
        confidence=1.0,
        event_count=2,
    )
    cfg.run_id = "run_custom_news_neg"
    blocked = BacktestEngine(cfg, context.data, news=FakeNews(negative)).run()
    assert blocked.status == "finished"
    assert not blocked.trades, "新闻情绪为负时不应入场"


def test_graph_spec_accepts_news_data_node():
    from quant.strategy.custom_graph import parse_graph_spec

    spec = {
        "version": 2,
        "nodes": [
            {"id": "n1", "type": "news_sentiment", "pos": {"x": 0, "y": 0}},
            {"id": "n2", "type": "const", "value": 0.5, "pos": {"x": 0, "y": 100}},
            {"id": "n3", "type": "gt", "pos": {"x": 200, "y": 0}},
        ],
        "edges": [
            {"from": "n1", "to": "n3", "to_port": "left"},
            {"from": "n2", "to": "n3", "to_port": "right"},
        ],
        "outputs": {"entry": "n3", "exit": "n3"},
    }
    parsed = parse_graph_spec(spec)
    assert any(node.type == "news_sentiment" for node in parsed.nodes)


def test_news_dual_ma_refuses_python_path(context):
    """native 不可用时不再"拒绝"—— 补齐 Python 腿后应正常跑完。

    这条测试守的是一个真实事故模式：``NewsDualMaStrategy`` 早期只把参数翻成
    spec，信号求值全在 C++，且没有覆盖 ``on_bar``，于是继承了基类的空实现 ——
    一旦 ``quant._core`` 不可用（ABI 不匹配 / 未编译），回测会走 Python 撮合
    路径，跑完一笔不交易，产出 ``status=finished`` 与 ``trade_count=0``。
    用户无法区分"没有信号"和"引擎根本没算"，这比崩溃更危险。

    当时的处置是让策略主动拒绝。但那样纸盘/实盘（纯 Python 链路）就完全不能
    用新闻策略 —— 一启动就崩。2026-11-09 改为补 Python 腿，因此这里的要求从
    "必须 failed"改为"必须真的跑起来，且不能退化成静默 0 单"：

    * 状态必须是 finished（不再以"需要 C++"失败）；
    * 真正参与交易的能力由
      ``tests/test_realtime_refresh.py::test_news_dual_ma_python_leg_places_order_instead_of_raising``
      用确定的金叉行情锁死。
    """
    import quant.core_native as core_native

    original = core_native.HAS_NATIVE
    core_native.HAS_NATIVE = False
    try:
        result = BacktestEngine(
            _config("news_dual_ma", "news_no_native", fast=5, slow=20),
            context.data,
            news=FakeNews(NewsFactor.neutral("CN:600519", datetime(2023, 1, 3))),
        ).run()
    finally:
        core_native.HAS_NATIVE = original

    assert result.status == "finished", f"有 Python 腿后应能跑完，实际 {result.status}"
    assert result.error is None, f"不应再以'需要 C++'失败：{result.error}"


# --------------------------------------------------------------------------- #
# PIT 时钟：新闻什么时候对策略"可见"
# --------------------------------------------------------------------------- #


def test_backfilled_news_is_visible_from_publish_time():
    """补录的历史新闻必须按发布时间可见，而不是补录入库的时间。

    这是"带新闻的策略变成纯双均线"的根因：一次补录会把整批历史新闻的
    ``effective_at`` 统一盖成补录当天，用入库时间做 PIT 时钟时，回测里
    没有任何 bar 能看见它们，因子恒为中性且不报错。实测 A 股日线
    202/202 根 bar 覆盖为 0。
    """
    published = datetime(2026, 11, 3, 10, 0)
    ingested = datetime(2026, 11, 6, 0, 8)
    item = {
        "symbols": ["CRYPTO:BTC/USDT"],
        "published_at": published,
        "effective_at": ingested,
        "sentiment": -0.8,
        "policy_risk": 0.4,
        "confidence": 0.9,
    }
    # 补录前一天的 as_of：应当能看到（信息在 11-03 就公开了）
    visible = compute_factor([item], symbol="CRYPTO:BTC/USDT", as_of=datetime(2026, 11, 4), window="7d")
    assert visible.event_count == 1, "补录新闻没有在发布时间之后变得可见"
    assert visible.sentiment < 0
    # 发布之前的 as_of 仍然看不到（不能有未来函数）
    before = compute_factor([item], symbol="CRYPTO:BTC/USDT", as_of=datetime(2026, 11, 2), window="7d")
    assert before.event_count == 0, "发布时间之前就看到了新闻，等于引入未来函数"


def test_future_publish_time_falls_back_to_ingest_time():
    """发布时间被填成未来时，退回入库时间 —— 宁可晚看见，不能提前看见。"""
    item = {
        "symbols": ["CN:600519"],
        "published_at": datetime(2026, 12, 1, 0, 0),  # 明显错误/未来
        "effective_at": datetime(2026, 11, 5, 14, 0),
        "sentiment": 0.5,
        "policy_risk": 0.1,
        "confidence": 0.9,
    }
    now = compute_factor([item], symbol="CN:600519", as_of=datetime(2026, 11, 5, 15, 0), window="1d")
    assert now.event_count == 1, "未来发布时间把条目挡在了时间窗外，应退回入库时间"
    earlier = compute_factor([item], symbol="CN:600519", as_of=datetime(2026, 11, 5, 13, 0), window="1d")
    assert earlier.event_count == 0


def test_repository_loads_backfilled_rows_for_earlier_range(context):
    """回测区间早于入库时间时，仓储层不能把补录的历史新闻滤掉。"""
    from quant.storage.repositories.news import NewsRepository

    with context.db.session() as session:
        repo = NewsRepository(session)
        repo.create(
            title="补录：比特币 ETF 获批",
            published_at=datetime(2026, 10, 20, 0, 0),  # 发布在 10 月
            ingested_at=datetime(2026, 11, 5, 14, 14),  # 补录在 11 月
            effective_at=datetime(2026, 11, 5, 14, 14),
            symbols=["CRYPTO:BTC/USDT"],
            market="CRYPTO",
            sentiment=0.8,
            confidence=0.9,
        )
        rows = repo.for_symbols(
            ["CRYPTO:BTC/USDT"],
            start=datetime(2026, 10, 1),
            end=datetime(2026, 10, 25),  # 终点早于 effective_at
            limit=50,
        )
    assert rows, "区间早于入库时间就查不到补录新闻，因子层再改也拿不到数据"


# --------------------------------------------------------------------------- #
# 新闻字段白名单：窗口 × 指标必须成套
# --------------------------------------------------------------------------- #


def test_news_field_whitelist_covers_every_window_and_metric():
    from quant.strategy.custom_fields import (
        NEWS_FIELDS,
        NEWS_METRICS,
        NEWS_WINDOWS,
        news_field,
    )

    missing = [
        news_field(metric, window)
        for window in NEWS_WINDOWS
        for metric, _ in NEWS_METRICS
        if news_field(metric, window) not in NEWS_FIELDS
    ]
    assert not missing, f"白名单缺字段：{missing}"


def test_news_spec_fields_exist_in_whitelist_for_every_window():
    """策略拼出的 spec 里每个新闻字段都必须能在白名单里查到。

    守的是 ``news_window=1d`` 一跑就 KeyError 的事故：策略会按窗口拼出
    ／情绪/置信度/政策风险/事件数／四个字段名，白名单只加了其中两个。
    """
    from quant.strategy.builtin.news_dual_ma import build_spec
    from quant.strategy.custom_fields import NEWS_FIELDS, NEWS_WINDOWS

    for window in NEWS_WINDOWS:
        spec = build_spec(news_window=window, require_news=True, max_policy_risk=0.5)
        fields = {
            str(item.get("field"))
            for cond in spec["entry"] + spec["exit"]
            for item in (cond.get("left"), cond.get("right"))
            if isinstance(item, dict) and str(item.get("field", "")).startswith("news_")
        }
        assert fields, f"news_window={window} 没有拼出任何新闻字段"
        unknown = fields - set(NEWS_FIELDS)
        assert not unknown, f"news_window={window} 拼出了白名单外的字段：{unknown}"
