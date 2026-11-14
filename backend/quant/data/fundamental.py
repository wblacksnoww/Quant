"""基本面数据的 PIT（point-in-time）口径、标准 schema 与规整。

为什么单开一个模块
------------------
行情数据的时序是「价格本身就在那天发生」，基本面不是。一份 2024 年报的
报告期是 2024-12-31，但它可能到 2025-04-03 才公告。如果在 2025-01-15 的
回测里读到这份年报，就是**前视偏差**——用四个月后才公开的信息做了当时的决策。

这类 bug 在因子研究里最致命，因为它不会报错，只会让 IC 漂亮得不像话。
所以基本面数据必须带两个时间轴：

===================  ====================================================
列                    含义
===================  ====================================================
``report_date``      报告期（2024-12-31），财务数字**描述**的时点
``announce_date``    公告日（2025-04-03），数字**公开**的时点
``available_at``     可用日（``announce_date`` + 1 个交易日），回测可读的起点
``period``           期次标签（``2024年报`` / ``2025半年报``），拉取时用
===================  ====================================================

``available_at`` 比 ``announce_date`` 晚一天是刻意的：公告多在盘后发布，
当天收盘价已定、盘中能不能看到无法保证。晚一天是零成本买确定性。

公告日缺失时怎么办
------------------
退市、暂停上市、或数据源未收录的标的没有 ``实际披露``。这时**不能猜**，
也**不能丢弃**（丢弃会让早期年份的股票池系统性偏小）。用法定披露截止日兜底：

===========  ==============  ==================================
报告期        法定截止日       依据
===========  ==============  ==================================
03-31          当年 04-30      一季报
06-30          当年 08-31      半年报
09-30          当年 10-31      三季报
12-31          次年 04-30      年报
===========  ==============  ==================================

兜底日是「最坏情况」：真实披露必然不晚于它，所以用兜底日一定不前视，代价是
平均滞后 1~3 个月。审计字段 ``pit_source`` 会标出哪些行是兜底的，方便在
分析覆盖度时把「精确 PIT」和「保守 PIT」分开统计。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from typing import Any

import pandas as pd

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# 标准 schema
# --------------------------------------------------------------------------- #

IDENTITY_COLUMNS = ["symbol", "code", "report_date", "period", "announce_date", "available_at", "board"]

#: 财务指标列。名称统一成英文，单位统一成「元」与「小数」（不是百分数）。
METRIC_COLUMNS = [
    "eps",  # 每股收益（元）
    "revenue",  # 营业总收入（元）
    "revenue_yoy",  # 营收同比（小数）
    "revenue_qoq",  # 营收季度环比（小数）
    "net_profit",  # 净利润（元）
    "net_profit_yoy",  # 净利润同比（小数）
    "net_profit_qoq",  # 净利润季度环比（小数）
    "bps",  # 每股净资产（元）
    "roe",  # 净资产收益率（小数）
    "ocfps",  # 每股经营现金流（元）
    "gross_margin",  # 销售毛利率（小数）
]

#: 审计/溯源列。``pit_source`` 取 ``actual``（真实公告日）或 ``statutory``（法定兜底）。
#: ``industry`` 不参与因子计算，但分层分析时用来做行业内中性化。
AUDIT_COLUMNS = ["pit_source", "industry", "name"]

FUNDAMENTAL_COLUMNS = IDENTITY_COLUMNS + METRIC_COLUMNS + AUDIT_COLUMNS

#: 东财业绩报表（``stock_yjbb_em``）中文列 → 标准列。
#:
#: 注意 ``最新公告日期`` **不在映射里**：这个字段是「该股票最后一次业绩公告的
#: 日期」，与报告期无关（拉 2024 年报时它可能返回 2026 年的日期）。拿它当
#: 公告日会让数据整体延后一年，是典型的「字段名对、语义错」。公告日一律
#: 走 :func:`quant.data.providers.fundamental_provider.FundamentalProvider.disclosure`。
YJBB_ALIASES: dict[str, str] = {
    "股票代码": "code",
    "股票简称": "name",
    "每股收益": "eps",
    "营业总收入-营业总收入": "revenue",
    "营业总收入-同比增长": "revenue_yoy",
    "营业总收入-季度环比增长": "revenue_qoq",
    "净利润-净利润": "net_profit",
    "净利润-同比增长": "net_profit_yoy",
    "净利润-季度环比增长": "net_profit_qoq",
    "每股净资产": "bps",
    "净资产收益率": "roe",
    "每股经营现金流量": "ocfps",
    "销售毛利率": "gross_margin",
    "所处行业": "industry",
}

#: 这些列在数据源里是「百分数」（``12.34`` 表示 12.34%），统一除以 100。
PERCENT_COLUMNS = ("revenue_yoy", "revenue_qoq", "net_profit_yoy", "net_profit_qoq", "roe", "gross_margin")

#: 报告期的合法月末。基本面只有四个季度末，出现别的日期就是抓错了数据，
#: 必须显式报错而不是静默当成一期。
_VALID_PERIOD_END = {(3, 31), (6, 30), (9, 30), (12, 31)}


#: A 股板块推断。前缀决定板块，板块决定涨跌停幅度、流动性与因子中性化处理。
_BOARD_PREFIXES: tuple[tuple[str, str], ...] = (
    ("688", "科创板"),
    ("689", "科创板"),
    ("605", "沪市主板"),
    ("603", "沪市主板"),
    ("601", "沪市主板"),
    ("600", "沪市主板"),
    ("301", "创业板"),
    ("300", "创业板"),
    ("003", "深市主板"),
    ("002", "深市主板"),
    ("001", "深市主板"),
    ("000", "深市主板"),
    ("920", "北交所"),
    ("900", "沪B"),
    ("200", "深B"),
    ("43", "新三板"),
    ("83", "新三板"),
    ("87", "新三板"),
    ("40", "新三板"),
)


class PITError(ValueError):
    """基本面 PIT 口径错误（报告期非法、可用日晚于报告期等）。"""


def board_of(code: str) -> str:
    """六位代码 → 板块标签。

    业绩报表接口把新三板也一起返回（2024 年报里有 6000 多行是 83/87/43 开头的
    挂牌公司），不区分就会把非上市股票混进股票池。板块列让下游能显式过滤，
    也让涨跌停/流动性判断有依据。
    """
    c = str(code).strip()
    if len(c) != 6 or not c.isdigit():
        return "其他"
    for prefix, board in _BOARD_PREFIXES:
        if c.startswith(prefix):
            return board
    return "其他"


# --------------------------------------------------------------------------- #
# 期次与截止日
# --------------------------------------------------------------------------- #


def validate_report_date(report_date: date | str | pd.Timestamp) -> date:
    """校验并归一化报告期，非法值抛 :class:`PITError`。"""
    ts = pd.Timestamp(report_date)
    if pd.isna(ts):
        raise PITError(f"报告期为空: {report_date!r}")
    d = ts.date()
    if (d.month, d.day) not in _VALID_PERIOD_END:
        raise PITError(f"非法报告期 {d.isoformat()}：只接受 03-31 / 06-30 / 09-30 / 12-31")
    return d


def quarter_of(report_date: date) -> int:
    """报告期对应的自然季度（1=一季报，2=半年报，3=三季报，4=年报）。"""
    return {3: 1, 6: 2, 9: 3, 12: 4}[validate_report_date(report_date).month]


def period_label(report_date: date) -> str:
    """报告期 → 期次标签（披露表接口的 ``period`` 参数）。

    ``2024-12-31`` → ``2024年报``；``2025-06-30`` → ``2025半年报``；
    ``2025-03-31`` → ``2025一季``；``2025-09-30`` → ``2025三季``。

    这套标签跟巨潮/交易所的预约披露表一致，也跟 ``stock_report_disclosure``
    的入参一致——半年报叫「半年报」不叫「二季」，一季报叫「一季」不叫
    「一季报」，写错就是空表。
    """
    d = validate_report_date(report_date)
    suffix = {3: "一季", 6: "半年报", 9: "三季", 12: "年报"}[d.month]
    return f"{d.year}{suffix}"


def statutory_deadline(report_date: date) -> date:
    """法定披露截止日（最坏情况下的可用日）。"""
    d = validate_report_date(report_date)
    if d.month == 3:
        return date(d.year, 4, 30)
    if d.month == 6:
        return date(d.year, 8, 31)
    if d.month == 9:
        return date(d.year, 10, 31)
    return date(d.year + 1, 4, 30)


def available_at(
    report_date: date,
    announce_date: date | pd.Timestamp | None = None,
    *,
    lag_days: int = 1,
    grace_days: int = 0,
) -> tuple[date, str]:
    """算出「回测可以读这一天数据」的日期，以及该日期的口径来源。

    :param report_date: 报告期
    :param announce_date: 真实公告日；``None`` 或 ``NaT`` 时走法定兜底
    :param lag_days: 公告日到可用日的滞后（默认 1 天，见模块 docstring）
    :param grace_days: 兜底口径的额外缓冲。A 股每年都有 1~2% 的公司**延期披露**
        （2024 年报最晚到 7 月初才公告）。兜底日用法定截止日，对这些公司就会
        前视 1~2 个月。加一个缓冲能覆盖绝大多数延期情形，代价是真正缺披露
        日历的期次整体偏保守。精确公告日（``actual``）不受此参数影响。
    :returns: ``(available_at, pit_source)``，``pit_source`` 为 ``actual``/``statutory``
    """
    rd = validate_report_date(report_date)
    if announce_date is not None and not pd.isna(announce_date):
        ann = pd.Timestamp(announce_date).date()
        if ann < rd:
            # 公告早于报告期结束：数据源串期了（常见于抓错 report 参数），
            # 静默采用会让因子提前泄漏，必须报错。
            raise PITError(f"公告日 {ann} 早于报告期 {rd}，数据源口径异常")
        return ann + timedelta(days=lag_days), "actual"
    return statutory_deadline(rd) + timedelta(days=lag_days + grace_days), "statutory"


# --------------------------------------------------------------------------- #
# 规整
# --------------------------------------------------------------------------- #


def normalize_fundamental_frame(
    df: pd.DataFrame,
    *,
    report_date: date | str,
    announce_map: dict[str, date] | None = None,
    lag_days: int = 1,
    grace_days: int = 0,
) -> pd.DataFrame:
    """把业绩报表原始表规整成标准基本面表。

    :param df: ``stock_yjbb_em`` 的原始表（中文列）
    :param report_date: 这批数据对应的报告期
    :param announce_map: ``code -> 实际披露日``；缺省则整批走法定兜底
    :param lag_days: 公告日到可用日的滞后
    :param grace_days: 兜底口径的额外缓冲（见 :func:`available_at`）

    ``announce_map`` 由披露日历表合并而来（见
    :meth:`FundamentalProvider.disclosure`）。单只缺失时只影响那一行，
    不会让整批退化成兜底口径。
    """
    rd = validate_report_date(report_date)
    if df is None or len(df) == 0:
        return pd.DataFrame(columns=FUNDAMENTAL_COLUMNS)

    out = df.rename(columns={k: v for k, v in YJBB_ALIASES.items() if k in df.columns}).copy()

    if "code" not in out.columns:
        raise PITError(f"基本面数据缺少股票代码列，实际列: {list(df.columns)[:12]}")

    # 代码归一化。这里有个坑：``zfill(6)`` 会把脏数据洗白——字符串 "12345"
    # 补成 "012345" 就通过了六位校验。所以只在**原始列是数值型**时才补零
    # （数值型必然丢掉了前导零，``000001`` 会变成 ``1``），字符串一律要求
    # 本来就是六位。
    raw_codes = out["code"]
    codes = raw_codes.astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    if pd.api.types.is_numeric_dtype(raw_codes):
        codes = codes.str.zfill(6)
    out["code"] = codes
    out = out[out["code"].str.fullmatch(r"\d{6}")].copy()  # 只要 A 股六位代码

    for col in METRIC_COLUMNS:
        if col not in out.columns:
            out[col] = float("nan")
        out[col] = pd.to_numeric(out[col], errors="coerce")
    for col in PERCENT_COLUMNS:
        out[col] = out[col] / 100.0  # 百分数 → 小数

    out["name"] = out["name"].astype(str) if "name" in out.columns else ""
    out["industry"] = out["industry"].astype(str).replace("nan", "") if "industry" in out.columns else ""

    ann_map = announce_map or {}
    sources: list[str] = []
    avail: list[date] = []
    anns: list[Any] = []
    for code in out["code"]:
        raw = ann_map.get(code)
        av, src = available_at(rd, raw, lag_days=lag_days, grace_days=grace_days)
        avail.append(av)
        sources.append(src)
        anns.append(pd.Timestamp(raw).date() if raw is not None and not pd.isna(raw) else pd.NaT)

    out["report_date"] = pd.Timestamp(rd)
    out["period"] = period_label(rd)
    out["announce_date"] = pd.to_datetime(pd.Series(anns, index=out.index), errors="coerce")
    out["available_at"] = pd.to_datetime(pd.Series(avail, index=out.index))
    out["pit_source"] = sources
    out["board"] = [board_of(c) for c in out["code"]]
    out["symbol"] = "CN:" + out["code"]

    out = out.drop_duplicates(subset=["code"], keep="last")
    out = out.sort_values(["code"]).reset_index(drop=True)
    return out[FUNDAMENTAL_COLUMNS]


def attach_disclosure(
    frame: pd.DataFrame,
    disclosure: pd.DataFrame,
    *,
    universe_only: bool = True,
    lag_days: int = 1,
    grace_days: int = 0,
) -> pd.DataFrame:
    """把披露日历并入基本面表，重算 ``announce_date`` / ``available_at`` / ``pit_source``。

    :param frame: 已规整的基本面表（``announce_date`` 可能全是 NaT）
    :param disclosure: 披露日历，列至少含 ``code`` / ``actual_date``
    :param universe_only: ``True``（默认）用披露表做股票池白名单，只保留
        「当期正常披露」的标的；``False`` 保留全部并给未匹配的行走法定兜底

    白名单为什么默认开
    ------------------
    业绩报表接口会混进两类不该出现在当期截面里的标的：

    * 新三板/北交所挂牌公司（2024 年报里 6000 多行是 83/87/43 开头）；
    * **报告期之后才上市**的股票——它们有 2024 年的财务数字，但 2024 年的
      投资者根本买不到。

    后者是标准的 listing bias：不剔除，回测会"选中"一只当时还不存在的股票，
    收益凭空变好。披露表是按期发布的官方名单，用它做白名单等于免费拿到
    PIT 股票池，比按代码前缀猜更可靠。

    两步分离的原因：报表和披露日历是两个接口、两次请求，任何一边都可能
    单独失败或延后更新。先落「报表 + 法定兜底」，再补「真实公告日」，
    失败时数据仍可用、只是口径偏保守——比整体报错重跑更稳。
    """
    if frame is None or len(frame) == 0:
        return frame
    if disclosure is None or len(disclosure) == 0:
        # 没有日历：全部走兜底（grace 覆盖延期披露的尾部），并保留全部代码
        return _recompute_pit(frame, None, lag_days=lag_days, grace_days=grace_days)

    disc = disclosure[["code", "actual_date"]].dropna(subset=["actual_date"])
    disc = disc.drop_duplicates(subset=["code"], keep="last")
    how = "inner" if universe_only else "left"
    merged = frame.drop(columns=["announce_date", "available_at", "pit_source"], errors="ignore").merge(
        disc, on="code", how=how
    )
    if len(merged) == 0:
        return merged.reindex(columns=FUNDAMENTAL_COLUMNS)
    return _recompute_pit(merged, "actual_date", lag_days=lag_days, grace_days=grace_days)


def _recompute_pit(
    frame: pd.DataFrame,
    announce_col: str | None,
    *,
    lag_days: int,
    grace_days: int,
) -> pd.DataFrame:
    """按 ``report_date`` 与公告日列重算可用日；``announce_col`` 为空表示全走兜底。"""
    rd = pd.Timestamp(frame["report_date"].iloc[0]).date()
    raw_ann = (
        frame[announce_col]
        if announce_col and announce_col in frame.columns
        else pd.Series([pd.NaT] * len(frame), index=frame.index)
    )

    avails: list[date] = []
    sources: list[str] = []
    for raw in raw_ann:
        av, src = available_at(rd, raw, lag_days=lag_days, grace_days=grace_days)
        avails.append(av)
        sources.append(src)

    out = frame.copy()
    out["announce_date"] = pd.to_datetime(raw_ann, errors="coerce")
    out["available_at"] = pd.to_datetime(pd.Series(avails, index=out.index))
    out["pit_source"] = sources
    if announce_col:
        out = out.drop(columns=[announce_col])
    return out[FUNDAMENTAL_COLUMNS]


# --------------------------------------------------------------------------- #
# as-of 查询
# --------------------------------------------------------------------------- #


def as_of_frame(
    all_rows: pd.DataFrame, asof: date | str | pd.Timestamp, symbol: str | None = None
) -> pd.DataFrame:
    """取「在 ``asof`` 这天已知的最新一期」基本面。

    每个标的挑 ``available_at <= asof`` 里 ``report_date`` 最大的一行。
    等价于 SQL 的 ``ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY report_date DESC) = 1``，
    但用 pandas 实现避免依赖窗口函数。

    **不看 ``announce_date``**：判断"知道不知道"的唯一标准是 ``available_at``，
    它已经把公告滞后和兜底口径都编码进去了。
    """
    if all_rows is None or len(all_rows) == 0:
        return pd.DataFrame(columns=FUNDAMENTAL_COLUMNS)

    ts = pd.Timestamp(asof)
    df = all_rows
    if symbol is not None:
        df = df[df["symbol"] == symbol]
    known = df[df["available_at"] <= ts]
    if len(known) == 0:
        return pd.DataFrame(columns=FUNDAMENTAL_COLUMNS)

    idx = known.groupby("symbol")["report_date"].idxmax()
    return known.loc[idx].sort_values("symbol").reset_index(drop=True)


def pit_panel(
    base: pd.DataFrame,
    dates: Sequence[date | str | pd.Timestamp],
    *,
    symbols: Iterable[str] | None = None,
    columns: Sequence[str] | None = None,
    keep_meta: bool = True,
) -> pd.DataFrame:
    """把「带 ``available_at`` 的长表」摊成 ``(date, symbol)`` 面板。

    这是所有 PIT 面板（基本面、深度财务、股本/估值）共用的切片逻辑：对每个
    目标日期取当时**已知**的最新一期。抽出来是为了让三张表的 as-of 口径完全
    一致——三处各写一遍，早晚会有一处写成 ``<= report_date`` 而引入前视。

    :param base: 需含 ``symbol`` / ``report_date`` / ``available_at``
    :param columns: 只保留这些指标列；``None`` 表示全部（并附带 meta 列）
    :param keep_meta: 是否保留 ``available_at`` / ``pit_source``
    :returns: 列 ``date`` / ``symbol`` / ``report_date`` + 指标列
    """
    empty = pd.DataFrame(columns=["date", "symbol", "report_date"])
    if base is None or len(base) == 0:
        return empty
    if symbols is not None:
        base = base[base["symbol"].isin(set(symbols))]
        if len(base) == 0:
            return empty

    wanted = pd.DatetimeIndex(pd.to_datetime(list(dates))).unique().sort_values()
    right = base.sort_values("available_at")

    # 先定好要哪些列，**在每个快照上就裁掉**，而不是拼完再裁。全市场面板是
    # 1000+ 调仓日 × 5000 只，每块都带 name/industry 这些字符串列时，concat
    # 的临时副本会到几百 MB，4GB 地址空间很容易被打穿。
    keep = ["date", "symbol", "report_date"]
    extra = [c for c in (columns or []) if c in base.columns and c not in keep]
    keep.extend(extra)
    if not columns and keep_meta:
        for meta in ("available_at", "pit_source"):
            if meta in base.columns:
                keep.append(meta)

    chunks: list[pd.DataFrame] = []
    for ts in wanted:
        snap = as_of_frame(right[right["available_at"] <= ts], ts)
        if len(snap) == 0:
            continue
        snap = snap[[c for c in keep if c in snap.columns]].copy()
        snap.insert(0, "date", ts)
        chunks.append(snap)
    if not chunks:
        return empty
    out = pd.concat(chunks, ignore_index=True)
    # 指标列统一 float32：面板规模是「调仓日 × 5000 只 × 十几列」，float64 在
    # 拼装 + merge 时的临时副本能到几百 MB，正好顶穿 4GB 地址空间。财务比率的
    # 有效位数远低于 7 位，float32 对排序没有影响（与因子矩阵同一套理由）。
    numerics = [
        c for c in out.columns if c not in ("date", "symbol", "report_date", "available_at", "pit_source")
    ]
    for col in numerics:
        if pd.api.types.is_float_dtype(out[col]):
            out[col] = out[col].astype("float32")
    return out


__all__ = [
    "AUDIT_COLUMNS",
    "FUNDAMENTAL_COLUMNS",
    "IDENTITY_COLUMNS",
    "METRIC_COLUMNS",
    "PERCENT_COLUMNS",
    "PITError",
    "YJBB_ALIASES",
    "as_of_frame",
    "attach_disclosure",
    "available_at",
    "board_of",
    "normalize_fundamental_frame",
    "period_label",
    "quarter_of",
    "statutory_deadline",
    "validate_report_date",
]
