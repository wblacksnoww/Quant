"""交易成本模型（A 股 / 美股 / 港股 / 虚拟货币 / 场外基金）。

A 股规则依据（2024 年起沪深两市统一口径）：

* **佣金**：双向收取 ``佣金率 × 成交金额``，不足最低值按最低值收（默认 5 元）。
* **印花税**：**仅卖出**收取，税率 0.05%（2023-08-28 由 0.1% 下调）。
* **过户费**：双向收取，费率 0.001%（万分之 0.1）。
* **滑点**：按基点折算成价格偏移，买上卖下，并把偏移额计入费用明细，
  这样"成交价"始终是策略看到的价格，成本不会藏在价格里让人误解。

境外市场的默认费率是**近似值**（各家券商差异大，正式使用请在请求里覆盖）：

* **美股**（``CostModel.for_market("US")``）：佣金 0.01%、无最低佣金、
  无印花税与过户费；无涨跌停、T+0 见 :mod:`quant.execution.rules`。
* **港股**（``CostModel.for_market("HK")``）：佣金 0.01%、印花税 0.1% **双边**；
  交易所与结算机构收取的三项固定费也计入（见 ``hk_*`` 字段）——
  它们是按成交额比例收的硬成本，忽略它们会让小额交易的成本被低估一半以上：
  交易征费 0.0027%、交易费 0.00565%、结算费 0.002%（最低 2 元）。
* **虚拟货币**（``CostModel.for_market("CRYPTO")``）：佣金 0.1% **双边**、无最低佣金、
  无印花税与过户费（各家交易所差异大，正式使用请在请求里覆盖）。

**关于持仓费（carry）**

虚拟货币是唯一有显著"拿着就要付钱"成本的市场，本模型用两个独立字段表达，
按**持仓名义价值 × 实际经过的时间**计提（不是按 bar 数，所以 1m 与 1d 口径一致）：

* ``funding_rate_8h``：永续合约资金费率，每 ``funding_hours`` 小时结算一次。
  **正费率 = 多头付给空头**，所以多头的持仓费为正（支出）、空头为负（收入）。
  默认 0.01%/8h ≈ 10.95%/年（BTC 永续的历史基准档）。
* ``short_borrow_rate_annual``：空头借币年化费率，**只对空头收**。
  这是"现货杠杆做空"的成本；永续做空付的是资金费率而不是借币费，
  **两个字段不要同时开**（会重复计费）。默认 0（按永续口径）。

现货只做多、或者不打算计持仓费时，显式传 0 即可。以前这两个字段都不存在，
加密多空回测只扣了手续费——一年 11% 量级的持仓成本被整体漏掉，结论会明显偏乐观。
* **场外基金**（``CostModel.for_market("FUND")``）：引擎费用全 0 —— 申赎费在
  基金模块按申赎记录单独记账，不经过本模型。

**关于默认滑点**

默认值按市场给一个保守的起步值（A 股 5bp、港股 8bp、美股 2bp、加密 5bp），
因为零滑点意味着"策略永远按理论价成交"——这是最乐观的假设，绝大多数用户
不会主动去改它，于是回测收益被系统性高估。想让结果与历史基线可比时，
显式传 ``slippage_bps=0`` 即可。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.types import FeeBreakdown, Side

# 各市场默认滑点（基点）。零滑点是最乐观假设，不适合做默认值。
DEFAULT_SLIPPAGE_BPS: dict[str, float] = {
    "CN": 5.0,
    "HK": 8.0,
    "US": 2.0,
    "CRYPTO": 5.0,
    "FUND": 0.0,
}


@dataclass(frozen=True, slots=True)
class CostModel:
    """默认按 A 股口径；境外市场用 :meth:`for_market` 取预设。"""

    commission_rate: float = 3e-4  # 佣金 0.03%
    min_commission: float = 5.0  # 单笔最低佣金（元）
    stamp_tax_rate: float = 5e-4  # 印花税 0.05%，仅卖出（stamp_both_sides=True 时双边）
    transfer_fee_rate: float = 1e-5  # 过户费 0.001%，双向
    # 滑点（基点，1bp = 0.01%）。
    # 默认 0 保持「历史回测可复现」；EngineConfig 会按市场注入
    # :data:`DEFAULT_SLIPPAGE_BPS` 的保守值，显式传 0 可关闭。
    slippage_bps: float = 0.0
    stamp_both_sides: bool = False  # 港股印花税买卖双边
    # 港股三项固定费（按成交额比例，双向）。A 股/美股/加密为 0。
    hk_txn_levy_rate: float = 0.0  # 交易征费（SFC）0.0027%
    hk_trading_fee_rate: float = 0.0  # 交易费（HKEX）0.00565%
    hk_settlement_fee_rate: float = 0.0  # 结算费（HKSCC）0.002%
    hk_settlement_fee_min: float = 0.0  # 结算费最低收费（2 港元）

    # --- 持仓费（carry）：只有虚拟货币有显著量级 ----------------------- #
    # 永续资金费率，每 funding_hours 小时结算一次；正 = 多头付、空头收。
    funding_rate_8h: float = 0.0
    funding_hours: float = 8.0
    # 空头借币年化（现货杠杆空）。与资金费率二选一，同时开会重复计费。
    short_borrow_rate_annual: float = 0.0
    # 年化天数：加密 365 天连续交易，不做交易日折算
    carry_days_per_year: float = 365.0

    # ------------------------------------------------------------------ #
    def _slippage_rate(self) -> float:
        return self.slippage_bps / 10_000.0

    def slippage_price(self, side: Side, price: float) -> float:
        """把滑点折进价格：买入抬价、卖出压价。"""
        rate = self._slippage_rate()
        if rate == 0:
            return price
        return price * (1.0 + rate) if side is Side.BUY else price * (1.0 - rate)

    def _hk_statutory_fees(self, value: float) -> float:
        """港股交易所/结算机构固定费（按成交额比例，最低结算费单独兜底）。"""
        if value <= 0:
            return 0.0
        total = value * (self.hk_txn_levy_rate + self.hk_trading_fee_rate)
        if self.hk_settlement_fee_rate > 0:
            settle = max(self.hk_settlement_fee_min, value * self.hk_settlement_fee_rate)
            total += settle
        return total

    def fees(self, side: Side, price: float, quantity: float, *, gross: float | None = None) -> FeeBreakdown:
        """计算一笔成交的全部费用。

        ``gross`` 允许显式传入成交金额（当成交价与参考价不同时可保持口径一致）。
        滑点成本按"参考价 × 数量"的偏移计入。

        港股的交易征费/交易费/结算费并入 ``transfer_fee``（同为「交易所与结算机构
        收取的规费」，与 A 股过户费同性质），这样既有 ``FeeBreakdown`` 结构不用改，
        前端也能从 ``transfer_fee`` 看到这笔成本确实存在。
        """
        value = float(gross) if gross is not None else abs(float(price) * float(quantity))
        commission = max(self.min_commission, self.commission_rate * value) if value > 0 else 0.0
        stamp = 0.0
        if value > 0 and (side is Side.SELL or self.stamp_both_sides):
            stamp = self.stamp_tax_rate * value
        transfer_fee = self.transfer_fee_rate * value if value > 0 else 0.0
        transfer_fee += self._hk_statutory_fees(value)
        return FeeBreakdown(
            commission=commission,
            stamp_tax=stamp,
            transfer_fee=transfer_fee,
            slippage=0.0,
        )

    # ------------------------------------------------------------------ #
    def estimate_buy_cost(self, price: float, quantity: float) -> float:
        """买入所需现金总额（成交额 + 费用 + 滑点），用于资金校验与下单量折算。

        滑点必须算进来：它最终会以 ``FeeBreakdown.slippage`` 的形式从现金里
        扣掉（见 :meth:`MatchingEngine.fees`），估算时漏掉它，就会出现
        「按可用资金刚好买满、落账时现金不足」的跳空误判。
        """
        value = abs(price * quantity)
        fees = self.fees(Side.BUY, price, quantity, gross=value)
        return value + fees.total + self._slippage_cost(Side.BUY, price, quantity)

    def estimate_sell_proceeds(self, price: float, quantity: float) -> float:
        """卖出可回收现金（成交额 - 费用 - 滑点）。"""
        value = abs(price * quantity)
        fees = self.fees(Side.SELL, price, quantity, gross=value)
        return value - fees.total - self._slippage_cost(Side.SELL, price, quantity)

    def _slippage_cost(self, side: Side, price: float, quantity: float) -> float:
        """滑点造成的金额损耗（按基准价折算，不改变成交价）。"""
        if price <= 0 or quantity == 0:
            return 0.0
        return abs(self.slippage_price(side, price) - price) * abs(quantity)

    # ------------------------------------------------------------------ #
    # 持仓费（carry）
    # ------------------------------------------------------------------ #
    def carry_cost(self, side: Side, notional: float, seconds: float) -> float:
        """一段时间内某方向持仓的**净**持仓成本，正 = 支出，负 = 收入。

        参数用「名义价值 + 经过的秒数」而不是「价格 + 数量 + bar 数」：

        * 名义价值按**当时市价**取，持仓涨了就该多付，跌了少付；
        * 秒数让日线与分钟线口径一致 —— 用 bar 数折算的话，1m 回测会
          按"每天一根"计费，把一整年的持仓费压成 1/1440。

        资金费率是零和的：同一时刻多头付的正是空头收的。所以做空在
        正费率环境里是**收租**（``funding_rate_8h > 0`` 时返回负数）。
        这个符号很容易写反 —— 写反等于给多空双方都发钱，回测凭空多出
        20%/年，因此 :func:`tests.test_carry` 专门盯死符号。
        """
        value = abs(float(notional or 0.0))
        if value <= 0.0 or seconds <= 0.0:
            return 0.0
        cost = 0.0
        if self.funding_rate_8h:
            hours = max(self.funding_hours, 1e-9)
            funding = value * self.funding_rate_8h * (seconds / (hours * 3600.0))
            cost += funding if side is Side.BUY else -funding
        if self.short_borrow_rate_annual and side is Side.SELL:
            year = max(self.carry_days_per_year, 1.0) * 86_400.0
            cost += value * self.short_borrow_rate_annual * (seconds / year)
        return cost

    def carry_rate_daily(self, side: Side) -> float:
        """某方向的日费率（占名义价值），用于日志与结果里的口径说明。"""
        return self.carry_cost(side, 1.0, 86_400.0)

    def max_affordable_quantity(self, cash: float, price: float, lot_size: int = 100) -> float:
        """在给定现金和价格下可买入的最大数量。

        整手市场（``lot_size > 1``）返回整手的整数倍；任意数量市场
        （虚拟货币等）按费用二分逼近返回小数数量。
        """
        if price <= 0 or cash <= 0:
            return 0.0
        if lot_size > 1:
            raw = int(cash / price)
            qty = (raw // lot_size) * lot_size
            while qty > 0 and self.estimate_buy_cost(price, qty) > cash:
                qty -= lot_size
            return float(max(0, qty))
        lo, hi = 0.0, cash / price
        for _ in range(64):
            mid = (lo + hi) / 2.0
            if self.estimate_buy_cost(price, mid) <= cash:
                lo = mid
            else:
                hi = mid
        return lo

    def to_dict(self) -> dict[str, float | bool]:
        return {
            "commission_rate": self.commission_rate,
            "min_commission": self.min_commission,
            "stamp_tax_rate": self.stamp_tax_rate,
            "transfer_fee_rate": self.transfer_fee_rate,
            "slippage_bps": self.slippage_bps,
            "stamp_both_sides": self.stamp_both_sides,
            "hk_txn_levy_rate": self.hk_txn_levy_rate,
            "hk_trading_fee_rate": self.hk_trading_fee_rate,
            "hk_settlement_fee_rate": self.hk_settlement_fee_rate,
            "hk_settlement_fee_min": self.hk_settlement_fee_min,
            "funding_rate_8h": self.funding_rate_8h,
            "funding_hours": self.funding_hours,
            "short_borrow_rate_annual": self.short_borrow_rate_annual,
            "carry_days_per_year": self.carry_days_per_year,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> CostModel:
        if not data:
            return cls()
        known = {f: data[f] for f in cls.__dataclass_fields__ if f in data}  # type: ignore[attr-defined]
        return cls(**known)

    @classmethod
    def for_market(cls, market: str, overrides: dict | None = None) -> CostModel:
        """按市场取默认费率；``overrides`` 非空时以显式参数为准。

        注意：``overrides`` 来自 API 的 ``cost`` 输入（意味着用户显式给出了
        一组完整费率），此时不再叠加市场预设，避免"改了一个字段、
        其余悄悄变成另一个市场的默认值"这类难以察觉的行为。
        """
        if overrides:
            return cls.from_dict(overrides)
        presets = {
            "CN": cls(slippage_bps=DEFAULT_SLIPPAGE_BPS["CN"]),
            "US": cls(
                commission_rate=1e-4,
                min_commission=0.0,
                stamp_tax_rate=0.0,
                transfer_fee_rate=0.0,
                slippage_bps=DEFAULT_SLIPPAGE_BPS["US"],
            ),
            "HK": cls(
                commission_rate=1e-4,
                min_commission=0.0,
                stamp_tax_rate=1e-3,
                transfer_fee_rate=0.0,
                slippage_bps=DEFAULT_SLIPPAGE_BPS["HK"],
                stamp_both_sides=True,
                # 交易所与结算机构的固定规费：真实成本里占比不小，
                # 忽略它们会让港股小额交易的有效费率被低估一半以上。
                hk_txn_levy_rate=2.7e-5,
                hk_trading_fee_rate=5.65e-5,
                hk_settlement_fee_rate=2e-5,
                hk_settlement_fee_min=2.0,
            ),
            "CRYPTO": cls(
                commission_rate=1e-3,
                min_commission=0.0,
                stamp_tax_rate=0.0,
                transfer_fee_rate=0.0,
                slippage_bps=DEFAULT_SLIPPAGE_BPS["CRYPTO"],
                # 永续资金费率基准档 0.01%/8h ≈ 10.95%/年：
                # 这是 BTC/ETH 永续最常见的结算费率，忽略它等于给多头
                # 白送一年 11% 的收益（也正是本模型此前缺的那一块）。
                funding_rate_8h=1e-4,
                funding_hours=8.0,
                # 永续做空付资金费率而不是借币费；现货杠杆空改设
                # short_borrow_rate_annual=0.10 并把 funding_rate_8h 置 0。
                short_borrow_rate_annual=0.0,
            ),
            # 场外基金不经引擎撮合；这里给全 0 预设避免静默回退到 A 股费率
            "FUND": cls(
                commission_rate=0.0,
                min_commission=0.0,
                stamp_tax_rate=0.0,
                transfer_fee_rate=0.0,
                slippage_bps=0.0,
            ),
        }
        return presets.get(str(market).strip().upper(), presets["CN"])

    # ------------------------------------------------------------------ #
    @property
    def is_zero_cost(self) -> bool:
        """是否完全无成本（用于回测结果里的"乐观假设"告警）。"""
        return (
            self.slippage_bps <= 0
            and self.commission_rate <= 0
            and self.stamp_tax_rate <= 0
            and self.transfer_fee_rate <= 0
            and self.hk_txn_levy_rate <= 0
            and self.hk_trading_fee_rate <= 0
            and self.hk_settlement_fee_rate <= 0
            and self.funding_rate_8h == 0
            and self.short_borrow_rate_annual <= 0
        )

    @property
    def is_zero_slippage(self) -> bool:
        return self.slippage_bps <= 0


__all__ = ["DEFAULT_SLIPPAGE_BPS", "CostModel"]
