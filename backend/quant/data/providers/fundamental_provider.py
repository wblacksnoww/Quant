"""A 股基本面数据源：业绩报表 + 财报披露日历。

两个接口各管一件事，这是刻意的拆分
----------------------------------
* ``ak.stock_yjbb_em(date=...)``——按报告期批量返回全市场财务数字（EPS、营收、
  净利、ROE、毛利率……），**但没有可靠的公告日**。它的「最新公告日期」列是
  该股票最后一次公告的日期，与报告期无关（拉 2024 年报会返回 2026 年的日期），
  拿它当 PIT 时间轴会让数据整体延后一年。
* ``ak.stock_report_disclosure(period=...)``——按报告期返回全市场的预约披露日、
  变更记录和**实际披露日**，这才是 PIT 需要的真值。

所以同步流程是「报表 + 日历 → 按 code 合并 → 算 available_at」。两个请求任何
一个失败都不该让整批不可用：报表落了、日历没落，就走法定截止日兜底（保守但
不前视），下次同步再补精确值。

为什么不用 ``stock_financial_abstract``
---------------------------------------
单只接口给 106 个指标、回溯到 2010 年，字段比业绩报表丰富得多，但它是**逐只**
拉的：5000 只 × 1s ≈ 1.4 小时，且同样没有公告日。全市场横截面研究优先要
「宽度 + PIT 正确」，12 个核心指标够算估值/质量/成长三类因子；需要深度指标时
再按标的调 :meth:`FundamentalProvider.deep_metrics` 补。
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

from ...core.errors import DataProviderUnavailable
from ..fundamental import (
    attach_disclosure,
    normalize_fundamental_frame,
    period_label,
    validate_report_date,
)
from .akshare_provider import _retry

log = logging.getLogger(__name__)

#: 披露日历接口的期次后缀（与交易所口径一致：一季报叫「一季」，半年报叫「半年报」）
_DISCLOSURE_MARKETS = ("沪深京", "沪市", "深市", "北交所")


class FundamentalProvider:
    """A 股基本面数据源。

    :param retries: 单次请求的重试次数
    :param pause: 期次之间的间隔秒数（披露表接口对连续请求比较敏感）
    """

    name = "akshare_fundamental"
    market = "CN"

    def __init__(self, retries: int = 3, pause: float = 0.3) -> None:
        self.retries = retries
        self.pause = pause

    @staticmethod
    def _ak():
        try:
            import akshare as ak  # noqa: PLC0415 - 惰性导入，没装 akshare 也能起服务
        except ImportError as exc:  # pragma: no cover
            raise DataProviderUnavailable("未安装 akshare，请 pip install akshare") from exc
        return ak

    # ------------------------------------------------------------------ #
    # 期次
    # ------------------------------------------------------------------ #
    @staticmethod
    def periods(start_year: int, end_year: int | None = None, *, today: date | None = None) -> list[date]:
        """生成报告期列表（升序），跳过尚未结束的期次。

        一期数据只有在报告期结束之后才可能存在，把未来的期次也列进去只会
        白白浪费请求（接口返回空表）。当前季度结束但未到法定截止日的期次
        仍保留——那时可能已有一部分公司提前披露，拉回来是有效的。
        """
        end_year = end_year or date.today().year
        now = today or date.today()
        out: list[date] = []
        for year in range(start_year, end_year + 1):
            for month, day in ((3, 31), (6, 30), (9, 30), (12, 31)):
                rd = date(year, month, day)
                if rd <= now:
                    out.append(rd)
        return out

    # ------------------------------------------------------------------ #
    # 披露日历
    # ------------------------------------------------------------------ #
    def disclosure(self, report_date: date | str) -> pd.DataFrame:
        """按报告期返回全市场披露日历。

        :returns: 列 ``code`` / ``name`` / ``plan_date`` / ``actual_date``
            （``actual_date`` 为 ``NaT`` 表示尚未披露或数据源未收录）
        """
        rd = validate_report_date(report_date)
        label = period_label(rd)
        ak = self._ak()

        last_exc: Exception | None = None
        for market in _DISCLOSURE_MARKETS:
            try:
                raw = _retry(
                    lambda m=market: ak.stock_report_disclosure(market=m, period=label),
                    attempts=self.retries,
                    what=f"披露日历 {label}",
                )
            except Exception as exc:  # noqa: BLE001 - 换下一个市场维度重试
                last_exc = exc
                continue
            if raw is not None and len(raw) > 0:
                return self._normalize_disclosure(raw)

        if last_exc is not None:
            raise DataProviderUnavailable(f"披露日历 {label} 拉取失败: {last_exc}") from last_exc
        return pd.DataFrame(columns=["code", "name", "plan_date", "actual_date"])

    @staticmethod
    def _normalize_disclosure(raw: pd.DataFrame) -> pd.DataFrame:
        cols = {str(c).strip(): c for c in raw.columns}
        code_col = cols.get("股票代码")
        if code_col is None:
            return pd.DataFrame(columns=["code", "name", "plan_date", "actual_date"])

        out = pd.DataFrame(
            {
                "code": raw[code_col].astype(str).str.strip().str.zfill(6),
                "name": raw[cols["股票简称"]].astype(str) if "股票简称" in cols else "",
                "plan_date": pd.to_datetime(raw[cols["首次预约"]], errors="coerce")
                if "首次预约" in cols
                else pd.NaT,
                "actual_date": pd.to_datetime(raw[cols["实际披露"]], errors="coerce")
                if "实际披露" in cols
                else pd.NaT,
            }
        )
        out = out[out["code"].str.fullmatch(r"\d{6}")]
        return out.drop_duplicates(subset=["code"], keep="last").reset_index(drop=True)

    # ------------------------------------------------------------------ #
    # 业绩报表
    # ------------------------------------------------------------------ #
    def report(self, report_date: date | str, *, grace_days: int = 30) -> pd.DataFrame:
        """按报告期返回全市场财务数字（未合并公告日，``announce_date`` 为空）。"""
        rd = validate_report_date(report_date)
        ak = self._ak()
        raw = _retry(
            lambda: ak.stock_yjbb_em(date=rd.strftime("%Y%m%d")),
            attempts=self.retries,
            what=f"业绩报表 {rd}",
        )
        return normalize_fundamental_frame(raw, report_date=rd, grace_days=grace_days)

    def fetch(
        self,
        report_date: date | str,
        *,
        universe_only: bool = True,
        grace_days: int = 30,
    ) -> pd.DataFrame:
        """报表 + 披露日历合并，得到带精确 PIT 的一期数据。

        :param universe_only: 用披露表做股票池白名单（剔除新三板与期间未上市），
            见 :func:`quant.data.fundamental.attach_disclosure`
        :param grace_days: 披露日历不可用时的兜底缓冲天数

        披露日历失败时降级：返回只有法定兜底口径的报表（``pit_source`` 全为
        ``statutory``），而不是抛错——一期数据缺失比口径保守更糟。
        """
        rd = validate_report_date(report_date)
        frame = self.report(rd, grace_days=grace_days)
        if len(frame) == 0:
            return frame
        try:
            disc = self.disclosure(rd)
        except Exception as exc:  # noqa: BLE001 - 降级而非失败
            log.warning("披露日历 %s 不可用，退回法定截止日口径: %s", rd, exc)
            return frame
        if len(disc) == 0:
            log.warning("披露日历 %s 为空，退回法定截止日口径", rd)
            return frame
        return attach_disclosure(
            frame, disc, universe_only=universe_only, grace_days=grace_days
        )

    def deep_metrics(self, symbol: str) -> pd.DataFrame:
        """单只标的的深度财务指标（``stock_financial_abstract``）。

        返回原始宽表转长表：``report_date`` / ``metric`` / ``value``。
        不含公告日——这是「补充信息」，不能直接进 PIT 因子，除非外部提供
        披露日。仅供人工查看与报表导出。
        """
        ak = self._ak()
        from ...core.markets import parse_instrument  # noqa: PLC0415

        inst = parse_instrument(symbol)
        raw = _retry(
            lambda: ak.stock_financial_abstract(symbol=inst.code),
            attempts=self.retries,
            what=f"财务摘要 {symbol}",
        )
        if raw is None or len(raw) == 0:
            return pd.DataFrame(columns=["report_date", "metric", "value"])

        id_cols = [c for c in ("选项", "指标") if c in raw.columns]
        value_cols = [c for c in raw.columns if str(c).isdigit() and len(str(c)) == 8]
        long = raw.melt(id_vars=id_cols, value_vars=value_cols, var_name="report_date", value_name="value")
        long = long.rename(columns={"指标": "metric"})
        long["report_date"] = pd.to_datetime(long["report_date"], format="%Y%m%d", errors="coerce")
        long["value"] = pd.to_numeric(long["value"], errors="coerce")
        return long.dropna(subset=["report_date"]).reset_index(drop=True)


__all__ = ["FundamentalProvider"]
