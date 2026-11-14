"""东财数据中心（datacenter-web）原始 HTTP 客户端。

为什么不用 akshare 的对应封装
------------------------------
1. **本机跑不起来**：akshare 的 ``stock_zh_a_hist`` / ``stock_zh_a_daily`` 会用
   ``py_mini_racer`` 解 JS 混淆参数，而 V8 isolate 启动时要预留大片虚拟地址空间。
   容器里 ``ulimit -v`` 被限到 4GB，进程直接 ``Fatal process out of memory:
   Failed to reserve memory for new V8 Isolate`` —— 是 abort，不是异常，
   ``try/except`` 接不住。所以凡是过 mini_racer 的接口一律不能用。
2. **接口本身不需要它**：``datacenter-web.eastmoney.com/api/data/v1/get`` 只要
   ``reportName`` + ``filter`` 两个参数，返回纯 JSON，没有签名环节。
3. **批量粒度对**：一张报表能按**报告期**或**交易日**一次拿全市场，5000 只
   分页十来次就够；逐只拉要 5000 次。

可用的报表（均已实测）
----------------------
* ``RPT_VALUEANALYSIS_DET``——每个交易日全市场的收盘价、**总股本**、**流通股本**、
  总市值、流通市值、PE/PB/PS/PCF。股本类因子的唯一来源。
* ``RPT_DMSK_FN_BALANCE`` / ``RPT_DMSK_FN_INCOME`` / ``RPT_DMSK_FN_CASHFLOW``——
  按报告期的资产负债表 / 利润表 / 现金流量表摘要，**带 NOTICE_DATE**。

公告日的坑（与 ``stock_yjbb_em`` 同源）
---------------------------------------
这三张表的 ``NOTICE_DATE`` 是**最后一次更新**的日期，可能远晚于首次披露
（补录、更正、重述都会刷新它）。拿它当 PIT 时间轴是**安全但保守**的：只会晚、
不会早。要精确就用披露日历按 ``(symbol, report_date)`` 覆盖，见
:func:`attach_announce`。
"""

from __future__ import annotations

import logging
import time
from datetime import date

import pandas as pd
import requests

from ...core.errors import DataProviderUnavailable

log = logging.getLogger(__name__)

DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"

#: 单页上限。实测 500 稳定；再大接口会悄悄截断到 500，表现成"少了半张表"。
MAX_PAGE_SIZE = 500

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# --------------------------------------------------------------------------- #
# 报表名
# --------------------------------------------------------------------------- #
REPORT_VALUATION = "RPT_VALUEANALYSIS_DET"
REPORT_BALANCE = "RPT_DMSK_FN_BALANCE"
REPORT_INCOME = "RPT_DMSK_FN_INCOME"
REPORT_CASHFLOW = "RPT_DMSK_FN_CASHFLOW"

#: 估值表的东财列 → 标准列
VALUATION_ALIASES: dict[str, str] = {
    "SECURITY_CODE": "code",
    "SECURITY_NAME_ABBR": "name",
    "BOARD_NAME": "industry",
    "TRADE_DATE": "date",
    "CLOSE_PRICE": "close",
    "TOTAL_SHARES": "total_shares",
    "FREE_SHARES_A": "free_shares",
    "TOTAL_MARKET_CAP": "total_mcap",
    "NOTLIMITED_MARKETCAP_A": "free_mcap",
    "PE_TTM": "pe_ttm",
    "PE_LAR": "pe_lyr",
    "PB_MRQ": "pb",
    "PS_TTM": "ps_ttm",
    "PCF_OCF_TTM": "pcf_ttm",
    "CHANGE_RATE": "change_pct",
}

VALUATION_COLUMNS = [
    "date",
    "symbol",
    "code",
    "name",
    "industry",
    "board",
    "close",
    "total_shares",
    "free_shares",
    "total_mcap",
    "free_mcap",
    "pe_ttm",
    "pe_lyr",
    "pb",
    "ps_ttm",
    "pcf_ttm",
]

#: 三表的东财列 → 标准列（不同板块字段有差异，缺列一律置 NaN，不补 0）
BALANCE_ALIASES: dict[str, str] = {
    "TOTAL_ASSETS": "total_assets",
    "TOTAL_LIABILITIES": "total_liab",
    "TOTAL_EQUITY": "total_equity",
    "FIXED_ASSET": "fixed_asset",
    "MONETARYFUNDS": "cash",
    "ACCOUNTS_RECE": "accounts_rece",
    "INVENTORY": "inventory",
    "ACCOUNTS_PAYABLE": "accounts_payable",
    "CURRENT_RATIO": "current_ratio",
    "DEBT_ASSET_RATIO": "debt_asset_ratio",
}

INCOME_ALIASES: dict[str, str] = {
    "TOTAL_OPERATE_INCOME": "revenue",
    "OPERATE_COST": "operate_cost",
    "TOTAL_OPERATE_COST": "total_operate_cost",
    "PARENT_NETPROFIT": "net_profit",
    "DEDUCT_PARENT_NETPROFIT": "deduct_net_profit",
    "OPERATE_PROFIT": "operate_profit",
    "TOTAL_PROFIT": "total_profit",
    "SALE_EXPENSE": "sale_expense",
    "MANAGE_EXPENSE": "manage_expense",
    "FINANCE_EXPENSE": "finance_expense",
}

CASHFLOW_ALIASES: dict[str, str] = {
    "NETCASH_OPERATE": "ocf",
    "NETCASH_INVEST": "icf",
    "NETCASH_FINANCE": "fcf",
    "SALES_SERVICES": "sales_cash",
    "CCE_ADD": "cash_add",
}

#: 三表合并后除身份列以外的全部数值列（顺序即落盘顺序的一部分）
DEEP_METRIC_COLUMNS = [
    "total_assets",
    "total_liab",
    "total_equity",
    "fixed_asset",
    "cash",
    "accounts_rece",
    "inventory",
    "accounts_payable",
    "current_ratio",
    "debt_asset_ratio",
    "revenue",
    "operate_cost",
    "total_operate_cost",
    "net_profit",
    "deduct_net_profit",
    "operate_profit",
    "total_profit",
    "sale_expense",
    "manage_expense",
    "finance_expense",
    "ocf",
    "icf",
    "fcf",
    "sales_cash",
    "cash_add",
]

#: 保留的板块。新三板（43/83/87）与北交所（92）不在行情/基本面池里
_A_SHARE_BOARDS = ("沪市主板", "深市主板", "创业板", "科创板")

IDENTITY = [
    "symbol",
    "code",
    "name",
    "report_date",
    "notice_date",
    "announce_date",
    "available_at",
    "pit_source",
]


# --------------------------------------------------------------------------- #
# 请求
# --------------------------------------------------------------------------- #
def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": _UA, "Referer": "https://data.eastmoney.com/"})
    return s


def query(
    report: str,
    filt: str,
    *,
    columns: str = "ALL",
    page_size: int = MAX_PAGE_SIZE,
    sort: tuple[str, int] | None = None,
    timeout: float = 20.0,
    retries: int = 3,
    session: requests.Session | None = None,
) -> pd.DataFrame:
    """拉取一张报表的**全部分页**，返回原始列名的 DataFrame。

    :param filt: 东财过滤表达式，如 ``"(REPORT_DATE='2024-09-30')"``
    :param sort: ``(列名, 1|-1)``
    :raises DataProviderUnavailable: 网络/解析失败

    空结果是**正常结果**（该期还没人披露），返回空表而不是抛错；只有网络层
    失败才抛。两者混起来会让「同步 35 期、其中 3 期空表」变成「同步失败」。
    """
    sess = session or _session()
    rows: list[dict] = []
    page = 1
    pages = 1
    while page <= pages:
        params = {
            "reportName": report,
            "columns": columns,
            "filter": filt,
            "pageNumber": page,
            "pageSize": min(page_size, MAX_PAGE_SIZE),
            "source": "WEB",
            "client": "WEB",
        }
        if sort:
            params["sortColumns"] = sort[0]
            params["sortTypes"] = sort[1]

        last: Exception | None = None
        payload: dict | None = None
        for attempt in range(retries):
            try:
                resp = sess.get(DC_URL, params=params, timeout=timeout)
                resp.raise_for_status()
                payload = resp.json()
                break
            except Exception as exc:  # noqa: BLE001 - 网络抖动统一重试
                last = exc
                if attempt < retries - 1:
                    time.sleep(0.6 * (attempt + 1))
        if payload is None:
            raise DataProviderUnavailable(f"东财数据中心 {report} 第 {page} 页失败: {last}") from last

        result = payload.get("result") or {}
        if page == 1:
            pages = int(result.get("pages") or 0)
            if not result.get("data"):
                return pd.DataFrame()
        rows.extend(result.get("data") or [])
        page += 1

    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# 归一化
# --------------------------------------------------------------------------- #
def normalize_codes(series: pd.Series) -> pd.Series:
    """代码归一化为六位字符串。

    接口返回的是字符串（``"000001"``），但别依赖这一点：数值型会丢前导零，
    而 ``zfill(6)`` 又会把脏数据洗成合法代码（``12345`` → ``012345``）。
    所以先判类型，字符串只认本来就是六位的。
    """
    raw = series
    codes = raw.astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    if pd.api.types.is_numeric_dtype(raw):
        codes = codes.str.zfill(6)
    return codes


def normalize_valuation(raw: pd.DataFrame, *, trade_date: date | str | None = None) -> pd.DataFrame:
    """估值/股本原始表 → 标准长表（一行 = 一只标的某天）。"""
    if raw is None or len(raw) == 0:
        return pd.DataFrame(columns=VALUATION_COLUMNS)

    out = raw.rename(columns={k: v for k, v in VALUATION_ALIASES.items() if k in raw.columns}).copy()
    if "code" not in out.columns:
        raise DataProviderUnavailable(f"估值表缺少代码列，实际列: {list(raw.columns)[:12]}")

    out["code"] = normalize_codes(out["code"])
    out = out[out["code"].str.fullmatch(r"\d{6}")].copy()  # 剔除港美股与新三板

    if "date" in out.columns:
        out["date"] = pd.to_datetime(out["date"], errors="coerce")
    else:
        out["date"] = pd.NaT
    if trade_date is not None:
        out["date"] = out["date"].fillna(pd.Timestamp(trade_date))
    out = out.dropna(subset=["date"])
    if len(out) == 0:
        return pd.DataFrame(columns=VALUATION_COLUMNS)

    for col in (
        "close",
        "total_shares",
        "free_shares",
        "total_mcap",
        "free_mcap",
        "pe_ttm",
        "pe_lyr",
        "pb",
        "ps_ttm",
        "pcf_ttm",
    ):
        out[col] = pd.to_numeric(out[col], errors="coerce") if col in out.columns else float("nan")

    # 市值单位是元、股本是股、PE/PB 是倍数。负 PE 保留（亏损公司），
    # 由因子层决定怎么处理，这里不做"看起来更干净"的清洗。
    out["name"] = out["name"].astype(str) if "name" in out.columns else ""
    # 东财的 ``BOARD_NAME`` 是**行业**（"白酒""银行Ⅱ"），不是板块。板块要按代码判，
    # 而且必须把新三板/北交所剔掉——行情池和基本面池都不含它们，留着只会在
    # 市值因子里出现一批没有价格、没有财报的标的。
    out["industry"] = out["industry"].astype(str) if "industry" in out.columns else ""
    out["board"] = [board_of(c) for c in out["code"]]
    out = out[out["board"].isin(_A_SHARE_BOARDS)].copy()
    out["symbol"] = "CN:" + out["code"]

    out = out.drop_duplicates(subset=["date", "code"], keep="last")
    out = out.sort_values(["date", "code"]).reset_index(drop=True)
    return out[VALUATION_COLUMNS]


def normalize_statements(
    balance: pd.DataFrame | None,
    income: pd.DataFrame | None,
    cashflow: pd.DataFrame | None,
    *,
    report_date: date | str | None = None,
) -> pd.DataFrame:
    """三表按 ``(code, report_date)`` 合并成一张宽表。

    三张表主键一致（``SECURITY_CODE`` + ``REPORT_DATE``），但行数不同：银行
    没有 ``INVENTORY``、券商没有 ``OPERATE_COST``。所以用 **outer join**——
    内连接会静默丢掉金融股，而金融股在 A 股占了近两成市值。
    """
    frames = []
    for raw, aliases in ((balance, BALANCE_ALIASES), (income, INCOME_ALIASES), (cashflow, CASHFLOW_ALIASES)):
        if raw is None or len(raw) == 0:
            continue
        keep = {k: v for k, v in aliases.items() if k in raw.columns}
        cols = ["SECURITY_CODE", "REPORT_DATE"] + list(keep)
        for extra in ("NOTICE_DATE", "SECURITY_NAME_ABBR"):
            if extra in raw.columns:
                cols.append(extra)
        sub = raw[[c for c in dict.fromkeys(cols) if c in raw.columns]].rename(columns=keep)
        if "NOTICE_DATE" not in sub.columns and report_date is not None:
            sub["NOTICE_DATE"] = pd.NaT
        frames.append(sub)

    if not frames:
        return pd.DataFrame(columns=IDENTITY + DEEP_METRIC_COLUMNS)

    merged = frames[0]
    for sub in frames[1:]:
        # NOTICE_DATE/名称在三表里重复出现，只保留第一份，否则 join 后变成
        # notice_date_x / _y，后面每处都得改名。
        drop = [c for c in ("NOTICE_DATE", "SECURITY_NAME_ABBR") if c in merged.columns and c in sub.columns]
        merged = merged.merge(sub.drop(columns=drop), on=["SECURITY_CODE", "REPORT_DATE"], how="outer")

    merged["code"] = normalize_codes(merged["SECURITY_CODE"])
    merged = merged[merged["code"].str.fullmatch(r"\d{6}")].copy()
    if len(merged) == 0:
        return pd.DataFrame(columns=IDENTITY + DEEP_METRIC_COLUMNS)

    merged["report_date"] = pd.to_datetime(merged["REPORT_DATE"], errors="coerce")
    if report_date is not None:
        merged["report_date"] = merged["report_date"].fillna(pd.Timestamp(report_date))
    merged["notice_date"] = pd.to_datetime(merged.get("NOTICE_DATE"), errors="coerce")
    merged["name"] = (
        merged["SECURITY_NAME_ABBR"].astype(str) if "SECURITY_NAME_ABBR" in merged.columns else ""
    )

    merged = merged.drop(
        columns=[
            c
            for c in ("SECURITY_CODE", "REPORT_DATE", "NOTICE_DATE", "SECURITY_NAME_ABBR")
            if c in merged.columns
        ]
    )
    for col in DEEP_METRIC_COLUMNS:
        merged[col] = pd.to_numeric(merged[col], errors="coerce") if col in merged.columns else float("nan")

    merged = merged.dropna(subset=["report_date"])
    merged = merged.drop_duplicates(subset=["code", "report_date"], keep="last")
    merged["symbol"] = "CN:" + merged["code"]
    merged["board"] = [board_of(c) for c in merged["code"]]

    for col in ("announce_date", "available_at"):
        merged[col] = pd.NaT
    merged["pit_source"] = "statutory"

    merged = merged.sort_values(["report_date", "code"]).reset_index(drop=True)
    return merged[IDENTITY + ["board"] + DEEP_METRIC_COLUMNS]


def board_of(code: str) -> str:
    from ..fundamental import board_of as _board_of  # noqa: PLC0415 - 避免循环导入

    return _board_of(code)


def attach_announce(
    frame: pd.DataFrame,
    announce_map: pd.DataFrame | dict | None,
    *,
    lag_days: int = 1,
    grace_days: int = 30,
) -> pd.DataFrame:
    """补 ``announce_date`` / ``available_at`` / ``pit_source``。

    :param announce_map: 两种形态都接受——``{code: date}``（单期）或带
        ``symbol``/``report_date``/``announce_date`` 三列的 DataFrame（全历史，
        来自 :class:`FundamentalStore`，口径是交易所**实际披露日**）

    ``available_at = 公告日 + lag_days``。取公告日的优先级：

    1. 披露日历的实际披露日（精确）；
    2. 报表自带的 ``notice_date``（保守，可能被更正公告刷新得很晚）；
    3. 法定截止日 + ``grace_days``（最保守的兜底）。

    这条链只会越走越保守，任何一环缺失都不会让数据提前可见。
    """
    from ..fundamental import statutory_deadline  # noqa: PLC0415 - 避免循环导入

    if frame is None or len(frame) == 0:
        return frame

    out = frame.copy()
    if "notice_date" not in out.columns:
        out["notice_date"] = pd.NaT
    out["notice_date"] = pd.to_datetime(out["notice_date"], errors="coerce")
    out["report_date"] = pd.to_datetime(out["report_date"], errors="coerce")

    disc = pd.Series(pd.NaT, index=out.index, dtype="datetime64[ns]")
    if isinstance(announce_map, pd.DataFrame) and len(announce_map) > 0:
        ref = announce_map[["symbol", "report_date", "announce_date"]].copy()
        ref["report_date"] = pd.to_datetime(ref["report_date"])
        ref = ref.dropna(subset=["report_date"]).drop_duplicates(
            subset=["symbol", "report_date"], keep="last"
        )
        mapped = out[["symbol", "report_date"]].merge(ref, on=["symbol", "report_date"], how="left")
        disc = pd.Series(pd.to_datetime(mapped["announce_date"]).to_numpy(), index=out.index)
    elif isinstance(announce_map, dict) and announce_map:
        disc = pd.to_datetime(out["code"].map(lambda c: announce_map.get(c)), errors="coerce")

    fallback = out["report_date"].map(
        lambda d: (
            pd.Timestamp(statutory_deadline(d.date())) + pd.Timedelta(days=grace_days)
            if pd.notna(d)
            else pd.NaT
        )
    )
    announce = disc.where(disc.notna(), out["notice_date"])
    announce = announce.where(announce.notna(), fallback)
    # 口径来源必须跟着"最终用了哪个日期"走：先按披露日历 → NOTICE_DATE →
    # 法定兜底的顺序判定，而不是先判 disc 再补日期。顺序写反的后果是
    # pit_source 说 "actual"、日期其实是兜底值，报告里的口径统计全错。
    source = pd.Series("statutory", index=out.index, dtype=object)
    source = source.where(out["notice_date"].isna(), "notice")
    source = source.where(disc.isna(), "actual")

    out["announce_date"] = pd.to_datetime(announce)
    out["available_at"] = out["announce_date"] + pd.Timedelta(days=lag_days)
    out["pit_source"] = source
    return out


# --------------------------------------------------------------------------- #
# Provider
# --------------------------------------------------------------------------- #
class EastmoneyDatacenter:
    """数据中心三张报表 + 每日估值的批量拉取。

    :param page_size: 分页大小（≤500）
    :param pause: 每页之间的间隔（秒）。接口对连续请求比较宽容，但一次同步要
        几百页，稍微停一下比被封强。
    """

    name = "eastmoney_datacenter"
    market = "CN"

    def __init__(
        self, *, page_size: int = MAX_PAGE_SIZE, pause: float = 0.05, retries: int = 3, timeout: float = 20.0
    ) -> None:
        self.page_size = min(page_size, MAX_PAGE_SIZE)
        self.pause = pause
        self.retries = retries
        self.timeout = timeout
        self._sess = _session()

    # ------------------------------------------------------------------ #
    def _query(self, report: str, filt: str, *, sort: tuple[str, int] | None = None) -> pd.DataFrame:
        frame = query(
            report,
            filt,
            page_size=self.page_size,
            sort=sort,
            timeout=self.timeout,
            retries=self.retries,
            session=self._sess,
        )
        if self.pause:
            time.sleep(self.pause)
        return frame

    # ------------------------------------------------------------------ #
    def valuation(self, trade_date: date | str) -> pd.DataFrame:
        """某个交易日的全市场估值/股本截面。非交易日返回空表。"""
        ts = pd.Timestamp(trade_date).date()
        raw = self._query(REPORT_VALUATION, f"(TRADE_DATE='{ts.isoformat()}')", sort=("SECURITY_CODE", 1))
        return normalize_valuation(raw, trade_date=ts)

    def balance(self, report_date: date | str) -> pd.DataFrame:
        return self._query(REPORT_BALANCE, _period_filter(report_date))

    def income(self, report_date: date | str) -> pd.DataFrame:
        return self._query(REPORT_INCOME, _period_filter(report_date))

    def cashflow(self, report_date: date | str) -> pd.DataFrame:
        return self._query(REPORT_CASHFLOW, _period_filter(report_date))

    def statements(self, report_date: date | str) -> pd.DataFrame:
        """一期三表合并后的宽表（未补公告日）。"""
        rd = pd.Timestamp(report_date).date()
        return normalize_statements(self.balance(rd), self.income(rd), self.cashflow(rd), report_date=rd)

    @staticmethod
    def periods(start_year: int, end_year: int | None = None, *, today: date | None = None) -> list[date]:
        from .fundamental_provider import FundamentalProvider  # noqa: PLC0415 - 复用同一套期次规则

        return FundamentalProvider.periods(start_year, end_year, today=today)


def _period_filter(report_date: date | str) -> str:
    ts = pd.Timestamp(report_date).normalize()
    if (ts.month, ts.day) not in ((3, 31), (6, 30), (9, 30), (12, 31)):
        raise ValueError(f"非法报告期 {ts.date()}（必须是 3/6/9/12 月末）")
    return f"(REPORT_DATE='{ts.date().isoformat()}')"


__all__ = [
    "BALANCE_ALIASES",
    "CASHFLOW_ALIASES",
    "DEEP_METRIC_COLUMNS",
    "EastmoneyDatacenter",
    "INCOME_ALIASES",
    "REPORT_BALANCE",
    "REPORT_CASHFLOW",
    "REPORT_INCOME",
    "REPORT_VALUATION",
    "VALUATION_ALIASES",
    "VALUATION_COLUMNS",
    "attach_announce",
    "normalize_codes",
    "normalize_statements",
    "normalize_valuation",
    "query",
]
