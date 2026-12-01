"""基本面 PIT 口径：报告期、法定截止日、可用日与 as-of 查询。

基本面数据最容易出的错不是"算错"，而是"用早了"。一份 2024 年报的报告期是
2024-12-31，实际要到 2025-03 才公告；回测如果在 2025-01 就读到它，等于用
两个月后才公开的信息做当时的决策。这类前视偏差不会报错，只会让 IC 好看得
不像话——所以本文件锁死三件事：

1. **可用日 = 公告日 + 1**，不是公告日当天，也不是报告期；
2. **公告日缺失时退到法定截止日**，宁可保守一个月，不能猜；
3. **as-of 查询只认 ``available_at``**，不看 ``report_date``，也不看今天。

用合成数据而非真实接口：真实数据的公告日会变，用它断言等于把测试绑在
交易所日程上。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant.data.fundamental import (
    PITError,
    as_of_frame,
    attach_disclosure,
    available_at,
    board_of,
    normalize_fundamental_frame,
    period_label,
    statutory_deadline,
    validate_report_date,
)


# --------------------------------------------------------------------------- #
# 期次与截止日
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("report_date", "label"),
    [
        (date(2024, 3, 31), "2024一季"),
        (date(2024, 6, 30), "2024半年报"),
        (date(2024, 9, 30), "2024三季"),
        (date(2024, 12, 31), "2024年报"),
    ],
)
def test_period_label_matches_exchange_convention(report_date, label):
    """期次标签必须跟披露表接口一致：半年报叫「半年报」，不叫「二季」。"""
    assert period_label(report_date) == label


def test_statutory_deadline_crosses_year_for_annual_report():
    """年报截止日在**次年** 4 月 30 日——写成当年会让所有年报提前一年可用。"""
    assert statutory_deadline(date(2024, 12, 31)) == date(2025, 4, 30)
    assert statutory_deadline(date(2024, 3, 31)) == date(2024, 4, 30)
    assert statutory_deadline(date(2024, 6, 30)) == date(2024, 8, 31)
    assert statutory_deadline(date(2024, 9, 30)) == date(2024, 10, 31)


@pytest.mark.parametrize("bad", [date(2024, 1, 31), date(2024, 5, 30), date(2024, 12, 30)])
def test_invalid_report_date_rejected(bad):
    """非季末日期是数据源抓错，必须显式报错而不是当成一期。"""
    with pytest.raises(PITError):
        validate_report_date(bad)


# --------------------------------------------------------------------------- #
# 可用日
# --------------------------------------------------------------------------- #
def test_available_at_uses_announce_plus_lag():
    """精确公告日：可用日 = 公告日 + 1 天（公告多在盘后，当天不保证能看到）。"""
    av, src = available_at(date(2024, 12, 31), date(2025, 3, 15))
    assert src == "actual"
    assert av == date(2025, 3, 16)


def test_available_at_falls_back_to_statutory_deadline():
    """公告日缺失：用法定截止日，并标记口径来源供审计。"""
    av, src = available_at(date(2024, 12, 31), None)
    assert src == "statutory"
    assert av == date(2025, 5, 1)


def test_grace_days_only_delays_statutory_rows():
    """缓冲只作用于兜底口径，不拖慢已知公告日的标的。"""
    av, src = available_at(date(2024, 12, 31), None, grace_days=30)
    assert src == "statutory"
    assert av == date(2025, 5, 31)

    av2, src2 = available_at(date(2024, 12, 31), date(2025, 3, 15), grace_days=30)
    assert src2 == "actual"
    assert av2 == date(2025, 3, 16)


def test_announce_before_report_date_is_an_error():
    """公告早于报告期说明数据源串期了，静默采用会让因子提前泄漏。"""
    with pytest.raises(PITError):
        available_at(date(2024, 12, 31), date(2024, 11, 1))


# --------------------------------------------------------------------------- #
# 规整
# --------------------------------------------------------------------------- #
def _raw_yjbb() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "股票代码": [600519, "000001", "830001", "12345"],
            "股票简称": ["贵州茅台", "平安银行", "某挂牌公司", "坏数据"],
            "每股收益": [68.5, 2.15, 0.3, 1.0],
            "营业总收入-营业总收入": [1.7e11, 1.5e11, 1e8, 1e6],
            "营业总收入-同比增长": [15.7, -10.9, 5.0, 1.0],
            "净利润-净利润": [8.6e10, 4.5e10, 1e7, 1e5],
            "净利润-同比增长": [19.2, 2.3, -3.0, 0.0],
            "每股净资产": [200.0, 20.0, 3.0, 2.0],
            "净资产收益率": [30.5, 10.08, 8.0, 5.0],
            "每股经营现金流量": [70.0, 3.0, 0.1, 0.2],
            "销售毛利率": [91.0, 20.0, 30.0, 25.0],
            "所处行业": ["白酒", "银行", "机械", "其他"],
        }
    )


def test_normalize_converts_percent_to_decimal_and_pads_code():
    out = normalize_fundamental_frame(_raw_yjbb(), report_date=date(2024, 12, 31))
    # 百分数 → 小数：15.7 表示 15.7%，存成 0.157
    assert out.loc[out["code"] == "600519", "revenue_yoy"].iloc[0] == pytest.approx(0.157)
    assert out.loc[out["code"] == "600519", "roe"].iloc[0] == pytest.approx(0.305)
    # int 型代码补零到六位
    assert "000001" in set(out["code"])
    # 非六位代码直接剔除
    assert "12345" not in set(out["code"])
    assert set(out["symbol"]) == {"CN:600519", "CN:000001", "CN:830001"}


def test_normalize_marks_board_for_filtering():
    out = normalize_fundamental_frame(_raw_yjbb(), report_date=date(2024, 12, 31))
    mapping = dict(zip(out["code"], out["board"], strict=True))
    assert mapping["600519"] == "沪市主板"
    assert mapping["000001"] == "深市主板"
    assert mapping["830001"] == "新三板"


@pytest.mark.parametrize(
    ("code", "board"),
    [
        ("688111", "科创板"),
        ("300750", "创业板"),
        ("920001", "北交所"),
        ("002594", "深市主板"),
        ("601318", "沪市主板"),
        ("abc", "其他"),
    ],
)
def test_board_of(code, board):
    assert board_of(code) == board


def test_normalize_without_announce_map_uses_statutory():
    out = normalize_fundamental_frame(_raw_yjbb(), report_date=date(2024, 12, 31))
    assert set(out["pit_source"]) == {"statutory"}
    assert (pd.to_datetime(out["available_at"]) > pd.Timestamp("2025-04-30")).all()


# --------------------------------------------------------------------------- #
# 披露日历并入：股票池白名单
# --------------------------------------------------------------------------- #
def test_attach_disclosure_drops_undisclosed_symbols():
    """披露表是当期官方名单：不在里面的是新三板或报告期后才上市，必须剔除。

    不剔除就是 listing bias——回测会选中一只当时还买不到的股票。
    """
    frame = normalize_fundamental_frame(_raw_yjbb(), report_date=date(2024, 12, 31))
    disc = pd.DataFrame(
        {
            "code": ["600519", "000001"],
            "actual_date": pd.to_datetime(["2025-04-03", "2025-03-15"]),
        }
    )
    out = attach_disclosure(frame, disc, universe_only=True)
    assert set(out["code"]) == {"600519", "000001"}
    assert set(out["pit_source"]) == {"actual"}
    assert out.loc[out["code"] == "600519", "available_at"].iloc[0] == pd.Timestamp("2025-04-04")


def test_attach_disclosure_can_keep_all_when_asked():
    """``universe_only=False`` 时保留全部，未匹配的走兜底口径。"""
    frame = normalize_fundamental_frame(_raw_yjbb(), report_date=date(2024, 12, 31))
    disc = pd.DataFrame({"code": ["600519"], "actual_date": pd.to_datetime(["2025-04-03"])})
    out = attach_disclosure(frame, disc, universe_only=False)
    assert len(out) == 3
    assert out.loc[out["code"] == "830001", "pit_source"].iloc[0] == "statutory"


def test_attach_disclosure_without_calendar_keeps_statutory():
    """披露日历整批失败时降级而不是报错：数据仍可用，只是偏保守。"""
    frame = normalize_fundamental_frame(_raw_yjbb(), report_date=date(2024, 12, 31))
    out = attach_disclosure(frame, pd.DataFrame(columns=["code", "actual_date"]))
    assert len(out) == len(frame)
    assert set(out["pit_source"]) == {"statutory"}


# --------------------------------------------------------------------------- #
# as-of 查询
# --------------------------------------------------------------------------- #
def _two_period_rows() -> pd.DataFrame:
    """两只标的、两期数据，公告日错开——用来验证「只看到该看的」。"""
    rows = [
        # 600519 年报 4/3 公告，一季报 4/25 公告
        ("CN:600519", "600519", "2024-12-31", "2025-03-15", "2025-03-16", "actual", 10.0),
        ("CN:600519", "600519", "2025-03-31", "2025-04-25", "2025-04-26", "actual", 3.0),
        # 000001 年报 4/20 公告，一季报 4/28 公告
        ("CN:000001", "000001", "2024-12-31", "2025-04-20", "2025-04-21", "actual", 2.0),
        ("CN:000001", "000001", "2025-03-31", "2025-04-28", "2025-04-29", "actual", 0.6),
    ]
    frame = pd.DataFrame(
        rows,
        columns=["symbol", "code", "report_date", "announce_date", "available_at", "pit_source", "eps"],
    )
    for col in ("report_date", "announce_date", "available_at"):
        frame[col] = pd.to_datetime(frame[col])
    frame["period"] = frame["report_date"].map(period_label)
    frame["board"] = frame["code"].map(board_of)
    for col in (
        "revenue",
        "bps",
        "roe",
        "ocfps",
        "gross_margin",
        "revenue_yoy",
        "net_profit_yoy",
        "name",
        "industry",
    ):
        frame[col] = None
    return frame


def test_as_of_returns_nothing_before_first_announcement():
    """2025-01 既没有年报也没有一季报，必须返回空——这就是防前视。"""
    snap = as_of_frame(_two_period_rows(), "2025-01-15")
    assert len(snap) == 0


def test_as_of_picks_latest_known_period():
    """4/22：茅台的年报已可见（3/16），平安银行的年报刚可见（4/21），一季报都还没出。"""
    snap = as_of_frame(_two_period_rows(), "2025-04-22")
    assert len(snap) == 2
    assert set(pd.to_datetime(snap["report_date"]).dt.date.astype(str)) == {"2024-12-31"}
    assert snap.loc[snap["symbol"] == "CN:000001", "eps"].iloc[0] == pytest.approx(2.0)


def test_as_of_switches_to_new_period_one_day_after_announcement():
    """4/26 茅台一季报可用（4/25 公告 + 1 天），平安银行仍是年报。"""
    snap = as_of_frame(_two_period_rows(), "2025-04-26")
    mao = snap[snap["symbol"] == "CN:600519"].iloc[0]
    ping = snap[snap["symbol"] == "CN:000001"].iloc[0]
    assert mao["report_date"] == pd.Timestamp("2025-03-31")
    assert mao["eps"] == pytest.approx(3.0)
    assert ping["report_date"] == pd.Timestamp("2024-12-31")


def test_as_of_filter_by_symbol():
    snap = as_of_frame(_two_period_rows(), "2025-12-31", symbol="CN:600519")
    assert len(snap) == 1
    assert snap.iloc[0]["eps"] == pytest.approx(3.0)
