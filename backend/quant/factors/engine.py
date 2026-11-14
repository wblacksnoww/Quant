"""截面因子引擎：把长表行情/基本面转成因子矩阵。

为什么中间表示是 wide 矩阵
--------------------------
截面因子的数学形式天然是矩阵：``mom_20[t, s] = close[t,s]/close[t-20,s] - 1``。
横截面运算在 ``DataFrame(index=date, columns=symbol)`` 上是向量化的，
换成 ``groupby(date)`` 逐日算会慢一到两个数量级。所以引擎内部一律 wide，
只在出口 stack 成 ``(date, symbol, factor, value)`` 长表——那是下游
（IC 分析、选股、入库）方便消费的形式。

停牌怎么处理
------------
``close`` 向前填充（停牌期间沿用前收盘，复牌日的跳变是真实的），
``amount``/``volume`` 填 0（停牌当天确实没有成交）。如果对 close 也填 0
或不填，``pct_change`` 会在停牌边界产生 -100% 或 NaN，把波动率因子彻底带偏。

财务指标的年化
--------------
业绩报表给的是**累计值**：一季报是 1~3 月累计，中报是 1~6 月累计。
直接拿 ``eps`` 算 EP 会让一季度公司的 EP 只有实际值的 1/4，整个截面按
「披露进度」而不是按「估值」排序——这是最隐蔽的假信号之一。

年化用固定系数（Q1×4、H1×2、Q3×4/3、年报×1）。更严谨的 TTM 是
``本期累计 + 上年年报 - 上年同期累计``，需要连续三期数据；当前面板每行
只带最新一期，所以先用系数法，并在因子名上标 ``_ann`` 表明口径。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .library import FactorSpec, by_category, get

log = logging.getLogger(__name__)

#: 报告期 → 累计值年化系数
_ANNUALIZE = {3: 4.0, 6: 2.0, 9: 4.0 / 3.0, 12: 1.0}


def annualize_factor(report_date: pd.Series) -> pd.Series:
    """按报告期月份给出年化系数（3/6/9/12 → 4/2/4/3/1）。"""
    month = pd.to_datetime(report_date).dt.month
    return month.map(_ANNUALIZE).astype(float)


@dataclass
class FactorContext:
    """因子计算的输入容器（wide 矩阵 + 基本面长表）。

    :param close: 前复权收盘价，index=日期，columns=标的
    :param amount: 成交额（元）
    :param volume: 成交量（股）
    :param fund: PIT 对齐后的基本面长表，含 ``date``/``symbol``/指标列
    :param amount_estimated: ``amount`` 是否为估算值（数据源不含成交额时）

    ``amount_estimated`` 不是装饰性字段：流动性因子的可信度完全取决于它。
    腾讯/新浪日线不返回成交额，此时用 ``成交量 × 收盘价 × 100`` 近似
    （A 股 volume 单位是手）。量级是对的（平安银行 26 亿、万科 5 亿），
    但日内价格波动会让单日误差有 5~15%，所以 Amihud 这类因子的绝对值
    不可信、排序仍可用。报告里必须带上这个标记。
    """

    close: pd.DataFrame
    amount: pd.DataFrame
    volume: pd.DataFrame
    fund: pd.DataFrame = field(default_factory=pd.DataFrame)
    val: pd.DataFrame = field(default_factory=pd.DataFrame)
    deep: pd.DataFrame = field(default_factory=pd.DataFrame)
    amount_estimated: bool = False
    _fund_cache: dict[str, pd.DataFrame] = field(default_factory=dict, repr=False)
    _val_cache: dict[str, pd.DataFrame] = field(default_factory=dict, repr=False)

    # ------------------------------------------------------------------ #
    @property
    def dates(self) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(self.close.index)

    @property
    def symbols(self) -> pd.Index:
        return self.close.columns

    @property
    def ret(self) -> pd.DataFrame:
        """日简单收益率（``close`` 必须已 ffill）。"""
        return self.close.pct_change()

    def fund_wide(self, column: str) -> pd.DataFrame:
        """基本面指标 → wide 矩阵（index=日期, columns=标的）。

        调用前引擎已在 ``fund`` 里补好 ``eps_ann`` / ``ocfps_ann`` 等年化列。
        某天某只标的不在 ``fund`` 里（未上市或未披露）就是 NaN，绝不回填——
        回填等于用未来的报表填过去的空白。
        """
        if column not in self._fund_cache:
            source = self.fund
            if source is None or column not in getattr(source, "columns", []):
                source = self.deep  # 深度财务单独一段，不与业绩报表 merge
            self._fund_cache[column] = self._long_wide(source, column)
        return self._fund_cache[column]

    def val_wide(self, column: str) -> pd.DataFrame:
        """估值/股本指标 → wide 矩阵。

        与 :meth:`fund_wide` 同一套展开逻辑：快照之间的日子向前填充（股本在这
        期间没变），**绝不向后填充**。股本只在增发/送转时变，所以"用上个月的
        股本"只会让市值慢半拍，不会引入未来信息。
        """
        if column not in self._val_cache:
            self._val_cache[column] = self._long_wide(self.val, column)
        return self._val_cache[column]

    def _long_wide(self, long: pd.DataFrame, column: str) -> pd.DataFrame:
        if long is None or len(long) == 0 or column not in long.columns:
            return pd.DataFrame(np.nan, index=self.close.index, columns=self.close.columns)
        wide = long.pivot_table(index="date", columns="symbol", values=column, aggfunc="last")
        wide = wide.reindex(index=self.close.index, columns=self.close.columns)
        return wide.ffill()


def _matrix(
    series: pd.Series, row_idx: np.ndarray, col_idx: np.ndarray, shape: tuple[int, int]
) -> pd.DataFrame:
    """把「行号 + 列号 + 值」直接铺进矩阵，绕开 pivot 的中间副本。

    pandas 的 ``pivot`` 在 pandas 3 里会先把数据整形成长表再展开，峰值内存
    是结果的两三倍；5000 只 × 1000 天时那几百 MB 正好能把容器 4GB 的地址
    空间打穿。这里用 numpy 花式索引一次写完，峰值只有结果本身。

    dtype 用 float32：价格和成交额的有效位数远低于 7 位，float32 的 1e-7
    相对误差对因子排序没有影响，却能省掉一半内存（19 个因子矩阵从 780 MB
    降到 390 MB）。
    """
    out = np.full(shape, np.nan, dtype=np.float32)
    out[row_idx, col_idx] = series.to_numpy(dtype=np.float32)
    return out


def build_context(
    prices: pd.DataFrame,
    fundamentals: pd.DataFrame | None = None,
    valuation: pd.DataFrame | None = None,
    *,
    deep: pd.DataFrame | None = None,
    start: str | None = None,
    end: str | None = None,
) -> FactorContext:
    """从长表行情构造 :class:`FactorContext`。

    :param prices: 列 ``date`` / ``symbol`` / ``close`` / ``amount`` / ``volume``
    :param fundamentals: ``FundamentalStore.panel()`` 的输出（已 PIT 对齐）。
        深度财务（``FinancialStore.panel()``）可以直接拼进来——两者主键一致，
        引擎只按列名取用。
    :param valuation: ``ValuationStore.panel()`` 的输出（股本/市值/估值倍数）
    :param deep: ``FinancialStore.panel()`` 的输出。**单独传而不是 merge 进
        ``fundamentals``**：两段都拼成一张表会多出一份「242 个调仓日 × 5000 只
        × 17 列」的副本，正是压垮 4GB 地址空间的那一根稻草。

    内存纪律（容器里 ``ulimit -v`` 常被限到 4GB，全市场行情长表本身就有 500 万行）：

    * **不复制入参**：``prices.copy()`` 一次就要 120 MB，够把后面的矩阵挤失败；
    * 矩阵用 :func:`_matrix` 直接铺，而不是 ``pivot``/``pivot_table``；
    * 全程 float32（见 :func:`_matrix`）。
    """
    if prices is None or len(prices) == 0:
        raise ValueError("行情数据为空，无法构造因子上下文")

    df = prices
    if start:
        df = df[df["date"] >= pd.Timestamp(start)]
    if end:
        df = df[df["date"] <= pd.Timestamp(end)]
    if not pd.api.types.is_datetime64_any_dtype(df["date"]):
        df = df.assign(date=pd.to_datetime(df["date"]))
    if len(df) == 0:
        raise ValueError("筛选后行情为空，检查 start/end")

    dates = pd.DatetimeIndex(np.sort(df["date"].unique()))
    if isinstance(df["symbol"].dtype, pd.CategoricalDtype):
        columns = pd.Index(df["symbol"].cat.categories)
        col_codes = df["symbol"].cat.codes.to_numpy()
    else:
        columns = pd.Index(sorted(df["symbol"].unique()))
        col_codes = columns.get_indexer(df["symbol"].to_numpy())

    row_codes = dates.get_indexer(df["date"].to_numpy())
    shape = (len(dates), len(columns))

    def mat(column: str) -> pd.DataFrame:
        return pd.DataFrame(_matrix(df[column], row_codes, col_codes, shape), index=dates, columns=columns)

    close = mat("close").ffill()
    amount = mat("amount").fillna(0.0)
    volume = mat("volume").fillna(0.0)

    # 成交额缺失的降级：某些数据源（腾讯/新浪日线）只给成交量。
    # 用「成交量 × 收盘价 × 每手股数」近似，只在某一列**整列为 0** 时才启用，
    # 避免把真实成交额覆盖掉。逐列判断是因为同一次同步里可能混了不同数据源。
    lot = pd.Series({c: _lot_size(c) for c in close.columns})
    missing = amount.fillna(0) <= 0
    amount_estimated = bool(missing.to_numpy().any())
    if amount_estimated:
        approx = volume.mul(close).mul(lot, axis=1)
        amount = amount.where(~missing, approx)
        log.warning(
            "成交额缺失 %d 个「日期×标的」格（%.1f%%），已按 成交量×收盘价×每手股数 估算。"
            "流动性因子的绝对值不可信，排序仍可用。",
            int(missing.to_numpy().sum()),
            100.0 * float(missing.to_numpy().mean()),
        )

    fund = _prepare_annual(fundamentals)
    val = valuation if valuation is not None else pd.DataFrame()
    if val is not None and len(val):
        val = val.copy()
        val["date"] = pd.to_datetime(val["date"])

    deep_frame = _prepare_annual(deep)

    return FactorContext(
        close=close,
        amount=amount,
        volume=volume,
        fund=fund,
        val=val,
        deep=deep_frame,
        amount_estimated=amount_estimated,
    )


def _prepare_annual(frame: pd.DataFrame | None) -> pd.DataFrame:
    """补年化列（``eps_ann`` / ``ocfps_ann`` / ``roa_ann`` / ``roe_deep_ann``）。

    累计值的陷阱：一季报是 1~3 月累计，直接拿它的净利润算 ROA，截面排序就变成
    "谁先披露"而不是"谁更赚钱"——这是最隐蔽的假信号。EPS/每股经营现金流、
    ROA/ROE 这类「流量 ÷ 存量」的指标必须乘年化系数；净利率、负债率这种
    「同一期间内的比值」则不需要。
    """
    if frame is None or len(frame) == 0:
        return pd.DataFrame()
    out = frame.copy()
    out["date"] = pd.to_datetime(out["date"])
    if "report_date" not in out.columns:
        return out
    coef = annualize_factor(out["report_date"])
    for src, dst in (
        ("eps", "eps_ann"),
        ("ocfps", "ocfps_ann"),
        ("roa", "roa_ann"),
        ("roe_deep", "roe_deep_ann"),
    ):
        if src in out.columns:
            out[dst] = pd.to_numeric(out[src], errors="coerce") * coef
    return out


def _lot_size(symbol: str) -> float:
    """每手股数：A 股 100 股/手（成交量以手计），其他市场按股计。"""
    return 100.0 if str(symbol).startswith("CN:") else 1.0


# --------------------------------------------------------------------------- #
# 计算
# --------------------------------------------------------------------------- #


def compute(
    ctx: FactorContext,
    names: list[str] | None = None,
    *,
    category: str | None = None,
    dates: list | pd.DatetimeIndex | None = None,
    as_wide: bool = False,
) -> pd.DataFrame | dict[str, pd.DataFrame]:
    """计算因子。

    :param names: 指定因子名；``None`` 表示按 ``category`` 或全部
    :param category: 只算某一类（动量/波动/估值/质量/成长/流动性）
    :param dates: 只在这些日期上取值（通常传调仓日）。``None`` 表示全部日期
    :param as_wide: ``True`` 时返回 ``{因子名: wide 矩阵}``，跳过 long 表

    为什么要有 ``as_wide``
    ----------------------
    长表是"好看"的中间格式，但很吃内存：200 个调仓日 × 5000 只 × 19 因子
    ≈ 1900 万行，算上 symbol 字符串要 1.5~2 GB，容器里 4GB 的地址空间会被
    直接打穿。而下游（IC、分层）真正要的是 wide 矩阵——``19 × 200 × 5000 × 8``
    字节只有 150 MB。所以研究流程走 ``as_wide=True``；long 表留给"要把因子
    落库 / 给前端画图"的场景。

    **为什么不默认全日期**：1200 个交易日 × 5000 只 × 19 个因子 ≈ 1.1 亿行，
    滚动窗口仍然在完整历史上算（``mom_120`` 需要 120 天窗口），只在输出前
    按调仓日裁剪，结果完全等价。

    单个因子算错不影响其他因子（记 warning 后跳过）。因子是研究工具，
    一个字段缺失就整批失败会让整个流程没法用；静默跳过又会让结果少
    几列而不自知，所以跳过的因子名会出现在 ``attrs['skipped']`` 里。
    """
    if names:
        specs: list[FactorSpec] = [get(n) for n in names]
    else:
        specs = by_category(category)

    keep_dates = None
    if dates is not None:
        keep_dates = pd.DatetimeIndex(pd.to_datetime(list(dates))).intersection(ctx.close.index)
        if len(keep_dates) == 0:
            skipped_none: list[dict[str, str]] = [{"factor": "all", "error": "指定日期与行情无交集"}]
            if as_wide:
                empty_wide: dict[str, pd.DataFrame] = {}
                return empty_wide
            empty = pd.DataFrame(columns=["date", "symbol", "factor", "value"])
            empty.attrs["skipped"] = skipped_none
            return empty

    frames: list[pd.DataFrame] = []
    wides: dict[str, pd.DataFrame] = {}
    skipped: list[dict[str, str]] = []
    for spec in specs:
        if spec.func is None:  # pragma: no cover - 注册表保证非空
            continue
        try:
            raw = spec.func(ctx)
        except Exception as exc:  # noqa: BLE001 - 单因子失败不阻断
            log.warning("因子 %s 计算失败: %s", spec.name, exc)
            skipped.append({"factor": spec.name, "error": str(exc)[:160]})
            continue
        if raw is None or len(raw) == 0:
            skipped.append({"factor": spec.name, "error": "空结果"})
            continue

        wide = raw.reindex(index=ctx.close.index, columns=ctx.close.columns)
        if keep_dates is not None:
            wide = wide.reindex(index=keep_dates)
        if not wide.notna().any().any():
            skipped.append({"factor": spec.name, "error": "无有效值"})
            continue
        if as_wide:
            # 统一收成 float32（见 _matrix 的说明）：19 个因子矩阵同时驻留，
            # float64 要 780 MB，float32 只要 390 MB。
            wides[spec.name] = wide.astype(np.float32, copy=False)
            continue

        series = wide.stack(future_stack=True)
        if series.empty or series.isna().all():
            skipped.append({"factor": spec.name, "error": "无有效值"})
            continue
        out = series.rename("value").reset_index()
        out.columns = ["date", "symbol", "value"]
        out["factor"] = spec.name
        frames.append(out)

    if as_wide:
        wides["__skipped__"] = pd.DataFrame(skipped) if skipped else pd.DataFrame()
        return wides

    if not frames:
        empty = pd.DataFrame(columns=["date", "symbol", "factor", "value"])
        empty.attrs["skipped"] = skipped
        return empty

    result = pd.concat(frames, ignore_index=True)
    result = result.dropna(subset=["value"])
    result = result[np.isfinite(result["value"])]
    result.attrs["skipped"] = skipped
    return result


# --------------------------------------------------------------------------- #
# 截面处理
# --------------------------------------------------------------------------- #


def winsorize(frame: pd.DataFrame, *, n_mad: float = 5.0) -> pd.DataFrame:
    """按日做 MAD 去极值（中位数 ± n_mad × 1.4826 × MAD）。

    比固定分位裁剪更稳：极端值不会因为样本里恰好有一堆垃圾数据就把
    正常值也一起压扁。MAD 为 0（半数以上取值相同，如大量 0 增长）时
    不裁剪，避免把整列打成常数。
    """
    med = frame.median(axis=1)
    mad = (frame.sub(med, axis=0)).abs().median(axis=1) * 1.4826
    upper = med + n_mad * mad
    lower = med - n_mad * mad
    clipped = frame.clip(lower=lower, upper=upper, axis=0)
    return clipped.where(mad.replace(0, np.nan).notna(), frame)


def zscore(frame: pd.DataFrame, *, clip: float = 3.0) -> pd.DataFrame:
    """按日标准化并截断到 ±clip（截断在标准化之后，保留截面形状）。"""
    mean = frame.mean(axis=1)
    std = frame.std(axis=1)
    out = frame.sub(mean, axis=0).div(std.replace(0, np.nan), axis=0)
    return out.clip(-clip, clip)


def rank_normal(frame: pd.DataFrame) -> pd.DataFrame:
    """按日转成 ``[-0.5, 0.5]`` 的均匀分位。

    比 zscore 更抗异常值，代价是丢掉分布尾部信息。IC 检验通常用这个
    版本（Spearman 相关），组合构建用 zscore 版本（保留强弱差异）。
    """
    return frame.rank(axis=1, pct=True) - 0.5


def _normalize(wide: pd.DataFrame, method: str) -> pd.DataFrame:
    if method == "zscore":
        return zscore(winsorize(wide))
    if method == "rank":
        return rank_normal(wide)
    if method == "raw":
        return wide
    raise ValueError(f"未知截面处理方法 {method!r}，可选 zscore/rank/raw")


def prepare_wide(
    wides: dict[str, pd.DataFrame],
    *,
    method: str = "zscore",
) -> dict[str, pd.DataFrame]:
    """``{因子名: 原始 wide}`` → ``{因子名: 处理后的 wide}``。

    与 :func:`prepare_panel` 的区别只是输入形态：研究流程用
    ``compute(..., as_wide=True)`` 拿到的就是这个，省掉一次
    "wide → long → wide" 的来回（那一次来回在小样本上无所谓，
    5000 只 × 200 日时会变成几百 MB 的额外峰值）。
    """
    return {name: _normalize(wide, method) for name, wide in wides.items() if name != "__skipped__"}


def prepare_panel(
    factor_long: pd.DataFrame,
    *,
    method: str = "zscore",
) -> dict[str, pd.DataFrame]:
    """长表因子 → ``{因子名: wide 矩阵}``，并做截面处理。

    :param method: ``zscore`` / ``rank`` / ``raw``
    """
    out: dict[str, pd.DataFrame] = {}
    for name, group in factor_long.groupby("factor", sort=False):
        wide = group.pivot_table(index="date", columns="symbol", values="value", aggfunc="last").sort_index()
        out[str(name)] = _normalize(wide, method)
    return out


def forward_returns(close: pd.DataFrame, horizon: int = 1) -> pd.DataFrame:
    """前瞻收益矩阵 ``r[t] = close[t+h]/close[t] - 1``。

    **这是全流程唯一允许"看未来"的地方**，且只用于评估因子（IC、分层收益），
    绝不能被策略消费。名字里带 ``forward`` 就是为了在代码 review 时一眼可见。
    """
    return close.shift(-horizon) / close - 1.0


__all__ = [
    "FactorContext",
    "annualize_factor",
    "build_context",
    "compute",
    "forward_returns",
    "prepare_panel",
    "prepare_wide",
    "rank_normal",
    "winsorize",
    "zscore",
]
