"""影响传导层：把「发生了什么」映射成「影响谁、往哪个方向」。

## 为什么单独一个文件

这一层修的是两个"看起来正常、实际反着来"的失效：

1. **方向反了**：`"Democrats win US House"` 命中正面词 `win`，文本情绪 +0.26。
   但民主党掌权对大型科技股意味着监管收紧。文本情绪回答"这条新闻读起来
   是好是坏"，策略需要的是"对我的持仓是好是坏"——两者不是一回事。
2. **范围反了**：宏观新闻打成 `symbols=["ALL"]` 后对任何标的等权命中，
   A 股标的在吃美国大选的"情绪"，美股标的在吃中国央行逆回购的情绪。

这两类失效都不会报错，只会让回测结论悄悄偏离 —— 所以必须有测试盯住。
"""

from __future__ import annotations

from datetime import datetime

from quant.news.factors import compute_factor
from quant.news.impacts import (
    impacts_for,
    match_events,
    net_bias,
    resolve_targets,
    sectors_of,
)

NVDA = "US:NVDA"
CN = "CN:600519"


class TestEventMatching:
    def test_midterm_election_detected(self):
        """中期选举必须被识别为独立事件，不能淹没在 policy 里。"""
        rules = match_events("Democrats win US House to secure control of Congress in midterms")
        assert "us_election" in [r.name for r in rules]

    def test_chinese_election_detected(self):
        rules = match_events("特朗普中期选举受挫 美联储主席沃什或卸下政治束缚")
        assert "us_election" in [r.name for r in rules]

    def test_higher_priority_first(self):
        """选举优先级高于泛政治，排序必须稳定。"""
        rules = match_events("Trump loses midterm elections")
        names = [r.name for r in rules]
        assert names[0] == "us_election"


class TestDirection:
    def test_election_is_bearish_for_tech(self):
        """核心用例：文本情绪偏正（win），但对科技股方向必须是负的。

        这是本层存在的理由 —— 旧实现下这条新闻给 NVDA 贡献 +0.26。
        """
        bias, reasons = net_bias(
            "Democrats win US House to secure control of Congress in midterms", NVDA
        )
        assert bias < 0, f"选举对科技股应为利空，实际 {bias:+.2f}（理由 {reasons}）"

    def test_hawkish_fed_is_bearish_for_growth(self):
        bias, _ = net_bias("美联储哈马克：政策将需要转向限制性立场", NVDA)
        assert bias < 0

    def test_export_control_is_bearish_for_semi(self):
        bias, _ = net_bias("Chip export controls tighten on China", NVDA)
        assert bias < 0

    def test_data_center_expansion_is_bullish(self):
        bias, _ = net_bias("OpenAI to expand data center capacity, raises capex", NVDA)
        assert bias > 0

    def test_contraction_flips_expansion_event(self):
        """「数据中心延误、成本高昂、态度转冷」讲的是资本开支放缓，方向要翻。"""
        bias, _ = net_bias("因数据中心延误与高昂成本，微软对新云服务商态度转冷", NVDA)
        assert bias < 0, "数据中心+收缩语境应为利空，不能因为命中'数据中心'就判利好"

    def test_bias_preserves_strength(self):
        """偏置要保留量级：强事件与弱事件的绝对值不能都等于 1。"""
        strong, _ = net_bias("Chip export controls tighten on China", NVDA)
        weak, _ = net_bias("OpenAI raises data center capex", NVDA)
        assert abs(strong) < 1.0 and abs(weak) < 1.0
        assert abs(strong) > abs(weak), f"出口管制应强于算力扩张，实际 {strong} vs {weak}"

    def test_boe_rate_hike_is_not_fed_event(self):
        """英国央行加息 ≠ 美联储加息。

        「加息」是通用词，全球央行都会用。实测中英国央行 8-1 投票
        上调利率被 `fed_hawkish` 命中，以 -0.50 的强度压到 NVDA 上，
        属于误判。事件规则必须校验**主体**。
        """
        text = "英国央行以8-1投票将基准利率上调至4%。英国央行委员曼恩主张加息50个基点。"
        assert net_bias(text, NVDA)[0] == 0.0

    def test_ecb_rate_hike_is_not_fed_event(self):
        text = "欧洲央行管委Zigman称12月加息可能性相当大"
        assert net_bias(text, NVDA)[0] == 0.0

    def test_fed_hike_still_detected_with_subject(self):
        """加了主体校验后，真正的美联储消息不能被误杀。"""
        assert net_bias("美联储哈马克：政策将需要转向限制性立场", NVDA)[0] < 0
        assert net_bias("Fed's Powell signals another rate hike", NVDA)[0] < 0

    def test_backlash_flips_expansion_event(self):
        """「反对声浪之下…改变数据中心项目推进方式」也应判为受阻。"""
        bias, _ = net_bias("反对声浪之下 OpenAI将改变数据中心项目推进方式", NVDA)
        assert bias < 0, "反对声浪表明扩张受阻，不应判利好"


class TestScope:
    def test_us_macro_does_not_hit_cn_stock(self):
        """美国大选不该影响 A 股标的。这是旧实现最离谱的地方。"""
        assert net_bias("Democrats win US House in midterms", CN)[0] == 0.0
        assert impacts_for("Democrats win US House in midterms", CN) == []

    def test_cn_policy_does_not_hit_us_stock(self):
        """中国地方消费政策不该影响美股标的。"""
        bias, _ = net_bias("河南：加力促进汽车消费，开展新能源汽车下乡活动", NVDA)
        assert bias == 0.0

    def test_explicit_market_is_respected(self):
        """条目已标 market 时只作用于同市场。"""
        bias, _ = net_bias("midterm elections: Democrats win", CN)
        assert bias == 0.0

    def test_unrelated_symbol_gets_no_impact(self):
        assert net_bias("美联储加息", "US:XYZ")[0] == 0.0


class TestSectorExpansion:
    def test_nvda_is_tech_and_semi(self):
        secs = sectors_of(NVDA)
        assert "TECH" in secs and "SEMI" in secs

    def test_sector_resolves_to_symbols(self):
        targets = resolve_targets("SEMI", ("US",))
        assert NVDA in targets

    def test_unknown_sector_resolves_empty(self):
        assert resolve_targets("NOT_A_SECTOR", ("US",)) == []


class TestFactorIntegration:
    """因子层：影响传导必须真的改变输出，而不是只在模块里自娱自乐。"""

    def _items(self) -> list[dict]:
        return [
            {
                "title": "Democrats win US House to secure control of Congress in midterms",
                "sentiment": 0.26,
                "confidence": 0.59,
                "policy_risk": 0.35,
                "published_at": "2026-11-04 18:00:00",
                "symbols": ["ALL"],
                "market": "",
            },
            {
                "title": "河南：加力促进汽车消费，开展新能源汽车下乡活动",
                "sentiment": 0.0,
                "confidence": 0.45,
                "policy_risk": 0.55,
                "published_at": "2026-11-04 19:00:00",
                "symbols": ["ALL"],
                "market": "",
            },
        ]

    def test_election_flips_sentiment_sign(self):
        """原始文本情绪 +0.26，聚合后对 NVDA 必须为负。"""
        f = compute_factor(self._items(), symbol=NVDA, as_of=datetime(2026, 11, 4, 23, 59), window="1d")
        assert f.event_count == 1, "只该命中选举那条，河南那条不该进"
        assert f.sentiment < 0, f"聚合后仍为正（{f.sentiment:+.3f}），方向修正没生效"

    def test_cn_stock_unaffected(self):
        f = compute_factor(self._items(), symbol=CN, as_of=datetime(2026, 11, 4, 23, 59), window="1d")
        assert f.event_count == 0
        assert f.sentiment == 0.0

    def test_no_news_still_neutral(self):
        f = compute_factor([], symbol=NVDA, as_of=datetime(2026, 11, 4), window="1d")
        assert f.event_count == 0 and f.sentiment == 0.0


class TestBackwardCompat:
    """老行为里仍然正确的部分必须保住。"""

    def test_direct_symbol_still_matches(self):
        items = [
            {
                "title": "Some completely unrelated headline",
                "sentiment": 0.5,
                "confidence": 0.9,
                "policy_risk": 0.0,
                "published_at": "2026-11-04 12:00:00",
                "symbols": [NVDA],
                "market": "",
            }
        ]
        f = compute_factor(items, symbol=NVDA, as_of=datetime(2026, 11, 4, 23, 59), window="1d")
        assert f.event_count == 1, "显式标注该标的的条目必须命中，不管事件层认不认识"

    def test_market_field_still_matches(self):
        items = [
            {
                "title": "unrelated",
                "sentiment": 0.0,
                "confidence": 0.8,
                "policy_risk": 0.0,
                "published_at": "2026-11-04 12:00:00",
                "symbols": [],
                "market": "US",
            }
        ]
        f = compute_factor(items, symbol=NVDA, as_of=datetime(2026, 11, 4, 23, 59), window="1d")
        assert f.event_count == 1


class TestCrossMarketSource:
    """来源市场 ≠ 影响市场：加密媒体发的美股新闻必须能作用于美股标的。

    实测背景：2026 中期选举的 10 条英文报道全部来自 Cointelegraph，
    因此 ``market='CRYPTO'``。早期实现把 ``market`` 当成硬过滤
    （``raw_market == market`` 否则直接 False），结果「Democrats win
    US House」这些最直接的暴跌驱动在 NVDA 上被全部丢弃 —— 11-04 那天
    NVDA 跌 3.17%，因子却是 0 条、情绪 0.000。

    ``market`` 描述的是**新闻归属**（哪家媒体、哪个板块），
    影响是**内容效果**，两者必须分开判断。
    """

    def _item(self, title: str, market: str, symbols: list[str] | None = None) -> dict:
        return {
            "title": title,
            "sentiment": 0.0,
            "confidence": 0.8,
            "policy_risk": 0.0,
            "published_at": "2026-11-04 09:27:34",
            "symbols": symbols or [],
            "market": market,
        }

    def test_crypto_source_can_drive_us_election_signal(self):
        items = [
            self._item(
                "US midterm elections 2026 as it happened: Democrats take Senate",
                "CRYPTO",
            )
        ]
        f = compute_factor(items, symbol=NVDA, as_of=datetime(2026, 11, 4, 21, 0), window="1d")
        assert f.event_count == 1, "加密媒体发的中期选举报道必须影响美股标的"
        assert f.sentiment < 0, "选举对科技股应为利空"

    def test_crypto_source_does_not_leak_to_cn(self):
        """跨市场放行后仍要被事件层挡住，不能外溢到 A 股。"""
        items = [
            self._item(
                "US midterm elections 2026 as it happened: Democrats take Senate",
                "CRYPTO",
            )
        ]
        f = compute_factor(items, symbol=CN, as_of=datetime(2026, 11, 4, 15, 0), window="1d")
        assert f.event_count == 0

    def test_pure_crypto_news_stays_in_crypto(self):
        """纯加密新闻不该因为放行跨市场就污染美股。"""
        items = [self._item("Binance hackers move 81% of stolen Solana tokens", "CRYPTO")]
        f = compute_factor(items, symbol=NVDA, as_of=datetime(2026, 11, 4, 21, 0), window="1d")
        assert f.event_count == 0

    def test_same_market_fast_path_unchanged(self):
        """同市场新闻走快路径，不依赖事件层识别。"""
        items = [self._item("Some completely unrelated US headline", "US")]
        f = compute_factor(items, symbol=NVDA, as_of=datetime(2026, 11, 4, 21, 0), window="1d")
        assert f.event_count == 1
