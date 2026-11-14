"""估值股本、深度财务、成交额真值三张新表的口径与存储。

这组测试锁的是「口径」而不是「数字」——数字会随数据源变，口径错了则所有
下游因子一起错，且不会报错：

1. **估值表**只收六位 A 股代码，负 PE 必须保留（亏损公司的估值分位是真实信息，
   删掉等于让截面只剩盈利公司，估值因子直接失效）；
2. **三张报表**必须 outer join：银行没有存货、券商没有营业成本，内连接会把
   金融股整段丢掉（A 股近两成市值）；
3. **公告日**三级降级顺序不能反：披露日历 → NOTICE_DATE → 法定截止日，
   任何一环写反都会让数据提前可见；
4. **成交额**只按日期对齐覆盖 amount 列，价格一律不动。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant.data.amount_store import AmountStore
from quant.data.financial_deep import compute_derived
from quant.data.financial_store import FinancialStore
from quant.data.providers.em_datacenter import (
    attach_announce,
    normalize_codes,
    normalize_statements,
    normalize_valuation,
)
from quant.data.valuation_store import ValuationStore, period_ends


# --------------------------------------------------------------------------- #
# 归一化
# --------------------------------------------------------------------------- #
def test_normalize_codes_does_not_launder_dirty_codes():
    """``zfill(6)`` 会把 "12345" 洗成合法代码，字符串列必须原样校验。"""
    raw = pd.Series(["600519", "12345", "000001"])
    codes = normalize_codes(raw)
    assert codes.tolist() == ["600519", "12345", "000001"]

    numeric = pd.Series([1, 600519])
    assert normalize_codes(numeric).tolist() == ["000001", "600519"]


def test_normalize_valuation_keeps_negative_pe_and_drops_non_a_shares():
    raw = pd.DataFrame(
        {
            "SECURITY_CODE": ["600519", "00700", "430047", "000002"],
            "SECURITY_NAME_ABBR": ["贵州茅台", "腾讯", "北交票", "万科A"],
            "BOARD_NAME": ["白酒", "互联网", "北交所", "地产"],
            "TRADE_DATE": ["2024-09-30 00:00:00"] * 4,
            "CLOSE_PRICE": [1500.0, 400.0, 5.0, 9.0],
            "TOTAL_SHARES": [1.25e9, 9e9, 1e8, 1.19e10],
            "FREE_SHARES_A": [1.25e9, 9e9, 1e8, 9.7e9],
            "TOTAL_MARKET_CAP": [1.8e12, 3.6e12, 5e8, 1.07e11],
            "NOTLIMITED_MARKETCAP_A": [1.8e12, 3.6e12, 5e8, 8.7e10],
            "PE_TTM": [20.0, -30.0, 15.0, -12.0],
            "PE_LAR": [21.0, -31.0, 14.0, 9.0],
            "PB_MRQ": [7.0, 3.0, 1.5, 0.4],
            "PS_TTM": [10.0, 4.0, 2.0, 0.3],
            "PCF_OCF_TTM": [18.0, 20.0, 9.0, -8.0],
            "CHANGE_RATE": [1.0, 2.0, 0.0, -1.0],
        }
    )
    out = normalize_valuation(raw)
    assert set(out["code"]) == {"600519", "000002"}
    assert out["symbol"].tolist() == ["CN:000002", "CN:600519"]
    # 负 PE 保留：万科 -12 必须还在
    assert float(out.loc[out["code"] == "000002", "pe_ttm"].iloc[0]) == pytest.approx(-12.0)
    assert out["date"].dt.date.tolist() == [date(2024, 9, 30)] * 2


def test_normalize_valuation_empty_input_returns_typed_frame():
    out = normalize_valuation(pd.DataFrame())
    assert len(out) == 0
    assert "total_shares" in out.columns


# --------------------------------------------------------------------------- #
# 三表合并
# --------------------------------------------------------------------------- #
def _balance() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "SECURITY_CODE": ["600519"],
            "REPORT_DATE": ["2024-09-30 00:00:00"],
            "NOTICE_DATE": ["2024-10-26 00:00:00"],
            "SECURITY_NAME_ABBR": ["贵州茅台"],
            "TOTAL_ASSETS": [3.0e11],
            "TOTAL_LIABILITIES": [6.0e10],
            "TOTAL_EQUITY": [2.4e11],
            "CURRENT_RATIO": [4.0],
        }
    )


def _income() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "SECURITY_CODE": ["600519", "600036"],
            "REPORT_DATE": ["2024-09-30 00:00:00"] * 2,
            "NOTICE_DATE": ["2024-10-26 00:00:00"] * 2,
            "TOTAL_OPERATE_INCOME": [1.2e11, 2.5e11],
            "OPERATE_COST": [1.0e10, 0.0],
            "PARENT_NETPROFIT": [6.0e10, 1.1e11],
        }
    )


def test_normalize_statements_outer_joins_financials():
    """券商/银行没有 ``OPERATE_COST`` 与存货，内连接会整段丢掉它们。"""
    out = normalize_statements(_balance(), _income(), None)
    assert len(out) == 2
    assert "CN:600036" in set(out["symbol"])
    row = out[out["code"] == "600036"].iloc[0]
    assert pd.isna(row["total_assets"])  # 这一期没有它的资产负债表
    assert row["revenue"] == pytest.approx(2.5e11)


def test_normalize_statements_reports_missing_tables_gracefully():
    out = normalize_statements(None, None, None)
    assert len(out) == 0
    assert "report_date" in out.columns


# --------------------------------------------------------------------------- #
# 公告日三级降级
# --------------------------------------------------------------------------- #
def test_attach_announce_prefers_disclosure_calendar():
    frame = normalize_statements(_balance(), _income(), None)
    disc = pd.DataFrame(
        {
            "symbol": ["CN:600519"],
            "report_date": [pd.Timestamp("2024-09-30")],
            "announce_date": [pd.Timestamp("2024-10-25")],
        }
    )
    out = attach_announce(frame, disc)
    q = out[out["symbol"] == "CN:600519"].iloc[0]
    assert q["announce_date"] == pd.Timestamp("2024-10-25")
    assert q["available_at"] == pd.Timestamp("2024-10-26")  # 公告日 + 1
    assert q["pit_source"] == "actual"


def test_attach_announce_falls_back_to_notice_then_statutory():
    frame = normalize_statements(_balance(), _income(), None)
    frame.loc[:, "notice_date"] = pd.NaT
    out = attach_announce(frame, None)
    row = out.iloc[0]
    # 2024 三季报的法定截止日是 10-31，加 30 天缓冲
    assert row["pit_source"] == "statutory"
    assert row["available_at"] >= pd.Timestamp("2024-11-30")


def test_attach_announce_never_earlier_than_notice_date():
    """披露日历缺失时用 NOTICE_DATE，但整体不得早于它——早读就是前视。"""
    frame = normalize_statements(_balance(), _income(), None)
    out = attach_announce(frame, None)
    row = out[out["symbol"] == "CN:600519"].iloc[0]
    assert row["pit_source"] == "notice"
    assert row["available_at"] >= pd.Timestamp("2024-10-26")


# --------------------------------------------------------------------------- #
# 比率
# --------------------------------------------------------------------------- #
def _periods(symbol: str = "CN:600519", n: int = 8) -> pd.DataFrame:
    periods = pd.date_range("2022-12-31", periods=n, freq="QE")
    revenue = [100.0 + 10 * i for i in range(n)]
    profit = [10.0 + i for i in range(n)]
    return pd.DataFrame(
        {
            "symbol": symbol,
            "code": symbol.split(":")[1],
            "report_date": periods,
            "total_assets": [1000.0] * n,
            "total_equity": [500.0] * n,
            "total_liab": [500.0] * n,
            "revenue": revenue,
            "operate_cost": [60.0] * n,
            "net_profit": profit,
            "ocf": [12.0] * n,
            "cash": [100.0] * n,
            "accounts_rece": [50.0] * n,
            "inventory": [40.0] * n,
        }
    )


def test_compute_derived_ratios():
    out = compute_derived(_periods())
    last = out.iloc[-1]
    assert last["roa"] == pytest.approx(last["net_profit"] / 1000.0)
    assert last["debt_ratio"] == pytest.approx(0.5)
    assert last["net_margin"] == pytest.approx(last["net_profit"] / last["revenue"])
    assert last["gross_margin"] == pytest.approx((last["revenue"] - 60.0) / last["revenue"])
    assert last["ocf_to_profit"] == pytest.approx(12.0 / last["net_profit"])
    assert last["asset_turnover"] == pytest.approx(last["revenue"] / 1000.0)


def test_compute_derived_yoy_uses_same_quarter_last_year():
    """同比必须 ``shift(4)``（去年同期），不是 ``shift(1)``（上一季）。"""
    frame = _periods(n=8)
    out = compute_derived(frame)
    row = out.iloc[4]
    prev = frame.iloc[0]
    assert row["rev_yoy"] == pytest.approx(row["revenue"] / prev["revenue"] - 1.0)
    assert out.iloc[:4]["rev_yoy"].isna().all()


def test_compute_derived_blanks_meaningless_denominators():
    frame = _periods(n=2)
    frame.loc[:, "total_equity"] = -1.0  # 资不抵债
    out = compute_derived(frame)
    assert out["roe_deep"].isna().all()
    # 负净利时 ocf/profit 的符号没有经济含义，置空
    frame2 = _periods(n=2)
    frame2.loc[:, "net_profit"] = -5.0
    assert compute_derived(frame2)["ocf_to_profit"].isna().all()


# --------------------------------------------------------------------------- #
# 估值存储
# --------------------------------------------------------------------------- #
def _valuation_frame(dates, symbols=("CN:000001", "CN:600519")) -> pd.DataFrame:
    rows = []
    for i, ts in enumerate(dates):
        for j, sym in enumerate(symbols):
            rows.append(
                {
                    "date": pd.Timestamp(ts),
                    "symbol": sym,
                    "code": sym.split(":")[1],
                    "name": sym,
                    "board": "主板",
                    "close": 10.0 + i,
                    "total_shares": 1e9 * (1 + j),
                    "free_shares": 8e8 * (1 + j),
                    "total_mcap": (10.0 + i) * 1e9 * (1 + j),
                    "free_mcap": (10.0 + i) * 8e8 * (1 + j),
                    "pe_ttm": 12.0,
                    "pe_lyr": 13.0,
                    "pb": 1.5,
                    "ps_ttm": 2.0,
                    "pcf_ttm": 9.0,
                }
            )
    return pd.DataFrame(rows)


def test_valuation_store_panel_forward_fills_shares(tmp_path):
    """快照之间用最近一期股本，绝不向后填。"""
    store = ValuationStore(root=tmp_path)
    store.save(_valuation_frame(["2024-01-31", "2024-02-29"]))
    days = pd.to_datetime(["2024-01-31", "2024-02-15", "2024-03-05"])
    panel = store.panel(days, columns=["total_shares"])

    assert len(panel) == 3 * 2
    feb_mid = panel[(panel["date"] == pd.Timestamp("2024-02-15")) & (panel["symbol"] == "CN:000001")]
    assert feb_mid["report_date"].iloc[0] == pd.Timestamp("2024-01-31")

    # 3-05 之后没有快照，仍用 2-29 的股本；这里是"向后看"的填充，合法
    mar = panel[panel["date"] == pd.Timestamp("2024-03-05")]
    assert set(mar["report_date"]) == {pd.Timestamp("2024-02-29")}


def test_valuation_store_idempotent_save_and_coverage(tmp_path):
    store = ValuationStore(root=tmp_path)
    frame = _valuation_frame(["2024-01-31"])
    store.save(frame)
    store.save(frame)  # 重复写不能翻倍
    cov = store.coverage()
    assert cov["rows"] == 2
    assert cov["dates"] == 1


def test_period_ends_picks_last_trading_day_of_each_month():
    days = pd.to_datetime(["2024-01-30", "2024-01-31", "2024-02-01", "2024-02-29", "2024-03-01"])
    ends = period_ends(days, "monthly")
    assert [d.date() for d in ends] == [date(2024, 1, 31), date(2024, 2, 29), date(2024, 3, 1)]


def test_period_ends_daily_returns_everything():
    days = pd.to_datetime(["2024-01-02", "2024-01-03"])
    assert len(period_ends(days, "daily")) == 2
    with pytest.raises(ValueError):
        period_ends(days, "hourly")


# --------------------------------------------------------------------------- #
# 深度财务存储
# --------------------------------------------------------------------------- #
class _FakeStatementProvider:
    """按报告期返回合成三表，避免测试依赖网络。"""

    def __init__(self) -> None:
        self.calls: list[date] = []

    @staticmethod
    def periods(start_year: int, end_year: int | None = None, **_):
        return [date(2024, 9, 30), date(2024, 12, 31)]

    def statements(self, report_date):
        self.calls.append(pd.Timestamp(report_date).date())
        rows = []
        for code in ("600519", "000001"):
            rows.append(
                {
                    "symbol": f"CN:{code}",
                    "code": code,
                    "name": code,
                    "board": "主板",
                    "report_date": pd.Timestamp(report_date),
                    "notice_date": pd.Timestamp(report_date) + pd.Timedelta(days=20),
                    "announce_date": pd.NaT,
                    "available_at": pd.NaT,
                    "pit_source": "statutory",
                    "total_assets": 1000.0,
                    "total_liab": 400.0,
                    "total_equity": 600.0,
                    "revenue": 500.0,
                    "operate_cost": 300.0,
                    "net_profit": 50.0,
                    "ocf": 60.0,
                    "cash": 100.0,
                    "accounts_rece": 80.0,
                    "inventory": 70.0,
                }
            )
        return pd.DataFrame(rows)


def test_financial_store_sync_computes_pit_and_ratios(tmp_path):
    provider = _FakeStatementProvider()
    store = FinancialStore(root=tmp_path, provider=provider)
    result = store.sync(start_year=2024, end_year=2024)

    assert result["periods_fetched"] == 2
    assert provider.calls == [date(2024, 9, 30), date(2024, 12, 31)]

    frame = store.load()
    assert len(frame) == 4
    assert frame["roa"].notna().all()
    # 公告日 = NOTICE_DATE，可用日 = 公告日 + 1
    assert (frame["available_at"] > frame["announce_date"]).all()


def test_financial_store_panel_respects_availability(tmp_path):
    """公告日之前不能看到这一期——这是整个 PIT 的唯一目的。"""
    store = FinancialStore(root=tmp_path, provider=_FakeStatementProvider())
    store.sync(start_year=2024, end_year=2024)

    before = store.panel([pd.Timestamp("2024-10-01")])
    assert len(before) == 0  # 9-30 的报表 10-20 才公告

    after = store.panel([pd.Timestamp("2024-11-01")], columns=["roa"])
    assert len(after) == 2
    assert after["report_date"].unique().tolist() == [pd.Timestamp("2024-09-30")]


def test_financial_store_skips_existing_periods(tmp_path):
    provider = _FakeStatementProvider()
    store = FinancialStore(root=tmp_path, provider=provider)
    store.sync(start_year=2024, end_year=2024)
    again = store.sync(start_year=2024, end_year=2024)
    assert again["periods_fetched"] == 0
    assert again["periods_skipped"] == 2


# --------------------------------------------------------------------------- #
# 成交额
# --------------------------------------------------------------------------- #
def _prices() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"] * 2),
            "symbol": ["CN:000001"] * 3 + ["CN:600519"] * 3,
            "close": [10.0, 10.1, 10.2, 100.0, 101.0, 102.0],
            "volume": [1000.0] * 6,
            "amount": [0.0] * 6,
        }
    )


def test_amount_store_fill_only_touches_amount(tmp_path):
    store = AmountStore(root=tmp_path)
    store.save(
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
                "symbol": ["CN:000001"] * 3,
                "amount": [1.0e7, 2.0e7, 3.0e7],
                "turnover": [0.5, 0.6, 0.7],
            }
        )
    )
    prices = _prices()
    filled = store.fill(prices)

    got = filled[(filled["symbol"] == "CN:000001") & (filled["date"] == pd.Timestamp("2024-01-03"))]
    assert got["amount"].iloc[0] == pytest.approx(2.0e7)
    # 600519 没有真值，保持 0（引擎会用估算兜底）
    other = filled[filled["symbol"] == "CN:600519"]["amount"]
    assert (other == 0).all()
    # 原始表不能被改
    assert (prices["amount"] == 0).all()
    assert (filled["close"] == prices["close"]).all()


def test_amount_store_sync_is_incremental(tmp_path):
    class _FakeProvider:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def kline(self, symbol, start, end):
            self.calls.append(symbol)
            return pd.DataFrame(
                {
                    "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
                    "amount": [1.0e7, 1.1e7],
                    "turnover": [0.5, 0.6],
                }
            )

    provider = _FakeProvider()
    store = AmountStore(root=tmp_path, provider=provider)
    first = store.sync(["CN:000001", "CN:600519"], "2024-01-01", "2024-01-10")
    assert first["ok"] == 2
    assert len(provider.calls) == 2

    second = store.sync(["CN:000001", "CN:600519"], "2024-01-01", "2024-01-10")
    assert second["ok"] == 0
    assert second["skipped"] == 2
    assert len(provider.calls) == 2  # 没有重复请求
    assert store.coverage()["symbols"] == 2
