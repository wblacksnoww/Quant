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

**关于持仓费（carry）：取决于交易的是现货还是合约，不是取决于市场**

同样是 BTC，``CRYPTO:BTC/USDT`` 现货与永续合约的成本结构完全不同，模型用
``instrument`` 区分（``"spot"`` / ``"perp"``），默认 **spot**——本系统的加密行情与
交易通道都是现货，直接买卖币是"买下资产"，持有期间没有周期性现金流出：

====================  ==========================  ==========================
工具                  做多持有                     做空持有
====================  ==========================  ==========================
现货 spot             **0**（买下就是你的）        借币利息（``short_borrow_rate_annual``）
永续 perp             付资金费率（正费率时）         **收**资金费率（正费率时）
====================  ==========================  ==========================

两个字段按**持仓名义价值 × 实际经过的时间**计提（不是按 bar 数，
所以 1m 与 1d 口径一致）：

* ``funding_rate_8h``：永续资金费率，每 ``funding_hours`` 小时结算一次。
  **正费率 = 多头付、空头收**（零和）。基准档 0.01%/8h ≈ 10.95%/年。
  **仅 ``instrument="perp"`` 时生效**，现货恒为 0。
* ``short_borrow_rate_annual``：空头借币年化，**只对空头收**，
  是现货杠杆做空的成本。永续做空付的是资金费率、不借币，所以两字段互斥。

把资金费率算到现货上是错的（做多现货一年白扣 11%）；
反过来把现货当零成本也是错的（做空现货要真的借币）。所以这两个字段
被 ``__post_init__`` 强约束为**不能同时为正**，:attr:`carry_mode` 会回显实际口径。
* **场外基金**（``CostModel.for_market("FUND")``）：引擎费用全 0 —— 申赎费在
  基金模块按申赎记录单独记账，不经过本模型。

**关于默认滑点**

默认值按市场给一个保守的起步值（A 股 5bp、港股 8bp、美股 2bp、加密 5bp），
因为零滑点意味着"策略永远按理论价成交"——这是最乐观的假设，绝大多数用户
不会主动去改它，于是回测收益被系统性高估。想让结果与历史基线可比时，
显式传 ``slippage_bps=0`` 即可。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..core.types import FeeBreakdown, Side

# 持仓费相关字段：判定"用户是否显式给过 carry"、以及市场预设补齐时共用。
CARRY_FIELDS: tuple[str, ...] = (
    "funding_rate_8h",
    "funding_hours",
    "short_borrow_rate_annual",
    "carry_days_per_year",
)

# 现货杠杆做空的借币年化（交易所杠杆日息 0.02%~0.03%，折年 7%~11%）。
# 取偏保守档：做空回测若按零成本算，等于白送一年 10% 的收益。
DEFAULT_SPOT_BORROW_ANNUAL = 0.10

# 永续资金费率基准档（0.01%/8h ≈ 10.95%/年）。
DEFAULT_PERP_FUNDING_8H = 1e-4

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
    # 交易工具类型，决定持仓费的来源（这是本次修正的核心）：
    #   "spot"  现货：做多零持仓费（买下就是你的），做空付借币利息
    #   "perp"  永续：做多付/做空收资金费率（零和）
    # 非加密市场留空串，carry 恒为 0。
    instrument: str = ""
    # 永续资金费率，每 funding_hours 小时结算一次；正 = 多头付、空头收。
    # 只在 instrument="perp" 时由预设开启，现货恒为 0。
    funding_rate_8h: float = 0.0
    funding_hours: float = 8.0
    # 空头借币年化（现货杠杆空）。与资金费率互斥，同时开会重复计费。
    short_borrow_rate_annual: float = 0.0
    # 年化天数：加密 365 天连续交易，不做交易日折算
    carry_days_per_year: float = 365.0

    def __post_init__(self) -> None:
        # 两个持仓费口径是互斥的：永续空头付资金费率（不借币），
        # 现货空头借币付利息（没有资金费率）。同时开会把同一笔空头
        # 成本算两遍，做空收益被系统性压低，且这种错误不会报错、
        # 只会让结论悄悄偏掉，所以在模型边界直接拒绝。
        if self.funding_rate_8h and self.short_borrow_rate_annual:
            raise ValueError(
                "funding_rate_8h 与 short_borrow_rate_annual 不能同时为正："
                "永续空头付资金费率、现货空头付借币利息，两者是互斥口径，"
                "同时开启会重复计费。永续请设 short_borrow_rate_annual=0，"
                "现货请设 funding_rate_8h=0。"
            )

    @property
    def carry_mode(self) -> str:
        """实际生效的持仓费口径，用于日志与结果回显。"""
        if self.funding_rate_8h:
            return "perp"
        if self.short_borrow_rate_annual:
            return "spot_borrow"
        return "none"

    @property
    def carry_label(self) -> str:
        """人类可读的口径说明（写进回测结论，避免误读成本来源）。"""
        if self.carry_mode == "perp":
            annual = self.funding_rate_8h * (365.0 * 24.0 / max(self.funding_hours, 1e-9))
            return f"永续资金费率 {self.funding_rate_8h * 100:.4f}%/{self.funding_hours:g}h（≈{annual * 100:.2f}%/年，多付空收）"
        if self.carry_mode == "spot_borrow":
            return f"现货做多免费、做空借币 {self.short_borrow_rate_annual * 100:.2f}%/年"
        return "不计持仓费"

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
        """数值费率表。**不含** ``instrument``。

        这个字典的消费方是 C++ 引擎（``std::map<std::string, double>``）
        与数据库的历史费率快照，都是纯数值语义；混进字符串会让 pybind11
        在类型转换上直接抛错。工具类型由 :attr:`carry_mode` 单独回显。
        """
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

    def to_config_dict(self) -> dict[str, float | bool | str]:
        """带回 ``instrument`` 的完整配置，用于存库 / 回显 / API 响应。

        与 :meth:`to_dict` 分开：前者可以安全喂给 C++，后者保留口径信息。
        """
        return {**self.to_dict(), "instrument": self.instrument}

    @classmethod
    def from_dict(cls, data: dict | None) -> CostModel:
        if not data:
            return cls()
        known = {f: data[f] for f in cls.__dataclass_fields__ if f in data}  # type: ignore[attr-defined]
        if "instrument" in known:
            known["instrument"] = str(known["instrument"] or "").strip().lower()
        return cls(**known)

    @classmethod
    def for_market(
        cls, market: str, overrides: dict | None = None, *, instrument: str = ""
    ) -> CostModel:
        """按市场取默认费率；``overrides`` 非空时以显式参数为准。

        注意：``overrides`` 来自 API 的 ``cost`` 输入（意味着用户显式给出了
        一组完整费率），此时不再叠加市场预设，避免"改了一个字段、
        其余悄悄变成另一个市场的默认值"这类难以察觉的行为 —— 但调用方
        （:meth:`EngineConfig.cost_model`）会先把预设铺底再传进来，
        所以用户只填一项也不会丢其余默认值。

        ``instrument`` 只对虚拟货币有意义：``"spot"``（默认，现货）或
        ``"perp"``（永续合约）。两者持仓费结构完全不同，见模块文档。
        """
        mode = str(instrument or "").strip().lower()
        if mode not in ("", "spot", "perp"):
            raise ValueError(f"instrument 只支持 spot/perp，当前 {instrument!r}")
        if overrides:
            merged = dict(overrides)
            if mode:
                merged.setdefault("instrument", mode)
            return cls.from_dict(merged)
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
            "CRYPTO": cls._crypto_preset(mode or "spot"),
            # 场外基金不经引擎撮合；这里给全 0 预设避免静默回退到 A 股费率
            "FUND": cls(
                commission_rate=0.0,
                min_commission=0.0,
                stamp_tax_rate=0.0,
                transfer_fee_rate=0.0,
                slippage_bps=0.0,
            ),
        }
        preset = presets.get(str(market).strip().upper(), presets["CN"])
        # 非加密市场不接受工具类型（没有资金费率这个概念，传了也没意义）
        if preset.instrument or not mode:
            return preset
        return replace(preset, instrument=mode)

    @classmethod
    def _crypto_preset(cls, mode: str) -> CostModel:
        """虚拟货币预设：现货与永续的持仓费完全不同。

        现货（默认）：做多买下资产，持有期间**没有任何周期性现金流出**，
        ``funding_rate_8h=0``；做空要真借币，按 10%/年计借币费。
        之前把永续 0.01%/8h 无差别套在所有加密回测上，等于给现货多头
        白扣一年 11%，这正是"现货不该有持有费"要修的地方。

        永续：多头付、空头收资金费率（零和），不借币。
        """
        common = dict(
            commission_rate=1e-3,
            min_commission=0.0,
            stamp_tax_rate=0.0,
            transfer_fee_rate=0.0,
            slippage_bps=DEFAULT_SLIPPAGE_BPS["CRYPTO"],
            funding_hours=8.0,
        )
        if mode == "perp":
            return cls(
                **common,
                instrument="perp",
                funding_rate_8h=DEFAULT_PERP_FUNDING_8H,
                short_borrow_rate_annual=0.0,
            )
        return cls(
            **common,
            instrument="spot",
            funding_rate_8h=0.0,
            short_borrow_rate_annual=DEFAULT_SPOT_BORROW_ANNUAL,
        )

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
