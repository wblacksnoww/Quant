// 账本 / 费用 / 撮合 / 券商 / 风控 —— 与 Python 版逐点对齐。
#include "qcore.hpp"
#include <cstdio>
#include <cstring>

namespace qcore {

double py_round(double v, int digits) {
  char buf[64];
  std::snprintf(buf, sizeof(buf), "%.*f", digits, v);
  return std::atof(buf);
}

double round_price_half_up(double v, int digits) {
  // Decimal(str(value)).quantize(1e-digits, ROUND_HALF_UP) 的等价实现：
  // 先用 %.12f 拿到十进制字符串，再做半上舍入。
  char buf[64];
  std::snprintf(buf, sizeof(buf), "%.*f", digits + 6, v);
  // 解析小数点后 digits+6 位，第 digits+1 位起决定舍入
  const char* dot = std::strchr(buf, '.');
  if (dot == nullptr) return std::atof(buf);
  int keep = digits;
  const char* p = dot + 1 + keep;
  int next_digit = (*p) ? (*p - '0') : 0;
  double factor = 1.0;
  for (int i = 0; i < digits; ++i) factor *= 10.0;
  double scaled = std::atof(buf) * factor;
  // 用字符串做半上，避免浮点加 0.5 的边界
  std::string s(buf);
  std::size_t pos = s.find('.');
  std::string digits_str = s.substr(pos + 1);
  if (static_cast<int>(digits_str.size()) > keep && digits_str[keep] >= '5') {
    // 半上：第 keep 位后 >=5 则进位
    long long whole = 0;
    {
      std::string int_part = s.substr(0, pos);
      whole = std::atoll(int_part.c_str());
    }
    long long frac = 0;
    for (int i = 0; i < keep; ++i) {
      frac = frac * 10 + (i < static_cast<int>(digits_str.size()) ? digits_str[i] - '0' : 0);
    }
    frac += 1;  // half-up
    long long carry_limit = 1;
    for (int i = 0; i < keep; ++i) carry_limit *= 10;
    if (frac >= carry_limit) {
      whole += 1;
      frac -= carry_limit;
    }
    char out[64];
    if (keep == 0)
      std::snprintf(out, sizeof(out), "%lld", whole);
    else
      std::snprintf(out, sizeof(out), "%lld.%0*lld", whole, keep, frac);
    return std::atof(out);
  }
  return std::atof(s.substr(0, pos + 1 + (keep > 0 ? keep : 0)).c_str());
}

std::string iso_from_ns(ClockNs ns) {
  // naive UTC → "YYYY-MM-DDTHH:MM:SS"（Python datetime.isoformat() 无微秒时省略）
  int64_t secs = ns / 1000000000LL;
  int millis = static_cast<int>((ns % 1000000000LL) / 1000000LL);
  int64_t days = secs / 86400;
  int64_t rem = secs % 86400;
  if (rem < 0) { rem += 86400; days -= 1; }
  int hh = static_cast<int>(rem / 3600), mm = static_cast<int>((rem % 3600) / 60), ss = static_cast<int>(rem % 60);
  // civil days → Y/M/D（Howard Hinnant 算法）
  int64_t z = days + 719468;
  int64_t era = (z >= 0 ? z : z - 146096) / 146097;
  int64_t doe = z - era * 146097;
  int64_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
  int64_t y = yoe + era * 400;
  int64_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
  int64_t mp = (5 * doy + 2) / 153;
  int64_t d = doy - (153 * mp + 2) / 5 + 1;
  int64_t m = mp + (mp < 10 ? 3 : -9);
  y += (m <= 2);
  char buf[48];
  if (millis != 0)
    std::snprintf(buf, sizeof(buf), "%04lld-%02lld-%02lldT%02d:%02d:%02d.%03d000",
                  static_cast<long long>(y), static_cast<long long>(m), static_cast<long long>(d), hh, mm, ss, millis);
  else
    std::snprintf(buf, sizeof(buf), "%04lld-%02lld-%02lldT%02d:%02d:%02d",
                  static_cast<long long>(y), static_cast<long long>(m), static_cast<long long>(d), hh, mm, ss);
  return buf;
}

// ------------------------------------------------------------------ //
// 市场规则
// ------------------------------------------------------------------ //
SymbolRules rules_for(const std::string& symbol) {
  // symbol 形如 "MARKET:CODE"
  SymbolRules r;
  std::string market, code;
  auto colon = symbol.find(':');
  if (colon != std::string::npos) {
    market = symbol.substr(0, colon);
    code = symbol.substr(colon + 1);
  } else {
    code = symbol;
  }
  if (market == "US") { r = {1, false, 0.0, 2, true}; return r; }
  if (market == "HK") { r = {100, false, 0.0, 3, true}; return r; }
  if (market == "CRYPTO") { r = {1, false, 0.0, 8, true}; return r; }
  if (market == "FUND") { r = {1, false, 0.0, 4}; return r; }
  // CN：按代码前缀
  if (code.rfind("688", 0) == 0 || code.rfind("689", 0) == 0) { r = {200, true, 0.20, 2}; return r; }
  if (code.rfind("300", 0) == 0 || code.rfind("301", 0) == 0) { r = {100, true, 0.20, 2}; return r; }
  if (code.rfind("8", 0) == 0 || code.rfind("43", 0) == 0 || code.rfind("92", 0) == 0) { r = {100, true, 0.30, 2}; return r; }
  // 债券/货币/跨境/黄金 ETF 支持 T+0 回转，必须先于通用 ETF 前缀判断
  if (code.rfind("511", 0) == 0 || code.rfind("513", 0) == 0 || code.rfind("518", 0) == 0) { r = {100, false, 0.10, 2}; return r; }
  if (code.rfind("51", 0) == 0 || code.rfind("56", 0) == 0 || code.rfind("58", 0) == 0 ||
      code.rfind("15", 0) == 0 || code.rfind("16", 0) == 0 || code.rfind("588", 0) == 0 ||
      code.rfind("159", 0) == 0) { r = {100, true, 0.10, 2}; return r; }
  r = {100, true, 0.10, 2};
  return r;
}

// ------------------------------------------------------------------ //
// 费用
// ------------------------------------------------------------------ //
double CostModel::slippage_price(bool buy, double price) const {
  double rate = slippage_bps / 10000.0;
  if (rate == 0) return price;
  return buy ? price * (1.0 + rate) : price * (1.0 - rate);
}

FeeBreakdown CostModel::fees(bool buy, double price, double qty, double gross) const {
  double value = gross;
  FeeBreakdown f;
  if (value > 0) {
    f.commission = std::max(min_commission, commission_rate * value);
    if (!buy || stamp_both_sides) f.stamp_tax = stamp_tax_rate * value;
    f.transfer_fee = transfer_fee_rate * value;
    // 港股规费：与 Python CostModel._hk_statutory_fees 保持逐位等价
    double hk = value * (hk_txn_levy_rate + hk_trading_fee_rate);
    if (hk_settlement_fee_rate > 0) {
      hk += std::max(hk_settlement_fee_min, value * hk_settlement_fee_rate);
    }
    f.transfer_fee += hk;
  }
  return f;
}

double CostModel::estimate_buy_cost(double price, double qty) const {
  double value = std::abs(price * qty);
  FeeBreakdown f = fees(true, price, qty, value);
  // 滑点以 FeeBreakdown.slippage 的形式从现金扣掉（镜像 Python
  // CostModel.estimate_buy_cost），估算时漏掉会让「按可用资金刚好买满」
  // 的单在落账时现金不足。
  double slip = std::abs(slippage_price(true, price) - price) * std::abs(qty);
  return value + f.total() + slip;
}

double CostModel::carry_cost(bool buy, double notional, double seconds) const {
  // 镜像 Python CostModel.carry_cost：按名义价值 × 实际经过时间计提。
  // 资金费率是零和的（正费率多头付、空头收），符号写反等于白送 20%/年。
  double value = std::abs(notional);
  if (value <= 0.0 || seconds <= 0.0) return 0.0;
  double cost = 0.0;
  if (funding_rate_8h != 0.0) {
    double hours = funding_hours > 1e-9 ? funding_hours : 1e-9;
    double funding = value * funding_rate_8h * (seconds / (hours * 3600.0));
    cost += buy ? funding : -funding;
  }
  if (short_borrow_rate_annual != 0.0 && !buy) {
    double year = std::max(carry_days_per_year, 1.0) * 86400.0;
    cost += value * short_borrow_rate_annual * (seconds / year);
  }
  return cost;
}

CostModel cost_from_dict(const std::map<std::string, double>& d, bool stamp_both_sides) {
  CostModel c;
  c.stamp_both_sides = stamp_both_sides;
  auto get = [&](const char* k, double def) {
    auto it = d.find(k);
    return it != d.end() ? it->second : def;
  };
  if (!d.empty()) {
    c.commission_rate = get("commission_rate", c.commission_rate);
    c.min_commission = get("min_commission", c.min_commission);
    c.stamp_tax_rate = get("stamp_tax_rate", c.stamp_tax_rate);
    c.transfer_fee_rate = get("transfer_fee_rate", c.transfer_fee_rate);
    c.slippage_bps = get("slippage_bps", c.slippage_bps);
    c.hk_txn_levy_rate = get("hk_txn_levy_rate", c.hk_txn_levy_rate);
    c.hk_trading_fee_rate = get("hk_trading_fee_rate", c.hk_trading_fee_rate);
    c.hk_settlement_fee_rate = get("hk_settlement_fee_rate", c.hk_settlement_fee_rate);
    c.hk_settlement_fee_min = get("hk_settlement_fee_min", c.hk_settlement_fee_min);
    c.funding_rate_8h = get("funding_rate_8h", c.funding_rate_8h);
    c.funding_hours = get("funding_hours", c.funding_hours);
    c.short_borrow_rate_annual = get("short_borrow_rate_annual", c.short_borrow_rate_annual);
    c.carry_days_per_year = get("carry_days_per_year", c.carry_days_per_year);
  }
  return c;
}

// ------------------------------------------------------------------ //
// 订单
// ------------------------------------------------------------------ //
bool Order::is_open() const {
  return status == "pending" || status == "submitted" || status == "partial";
}
bool Order::is_final() const {
  return status == "filled" || status == "cancelled" || status == "rejected" || status == "expired";
}
double Order::remaining() const { return std::max(0.0, quantity - filled_quantity); }

void Order::apply_fill(double qty, double price, const FeeBreakdown& f) {
  double total_qty = filled_quantity + qty;
  if (total_qty <= 0) return;
  avg_fill_price = (avg_fill_price * filled_quantity + price * qty) / total_qty;
  filled_quantity = total_qty;
  fees.commission += f.commission;
  fees.stamp_tax += f.stamp_tax;
  fees.transfer_fee += f.transfer_fee;
  fees.slippage += f.slippage;
  status = remaining() == 0 ? "filled" : "partial";
}

void Order::reject(const std::string& r, ClockNs now) { status = "rejected"; reason = r; updated_ns = now; }
void Order::cancel_order(ClockNs now) { status = "cancelled"; reason = "用户撤单"; updated_ns = now; }
void Order::expire_order(const std::string& r, ClockNs now) { status = "expired"; reason = r; updated_ns = now; }

// ------------------------------------------------------------------ //
// 账户
// ------------------------------------------------------------------ //
Account::Account(double initial) : initial_cash(initial), cash(initial) {}

double Account::market_value() const {
  double mv = 0.0;
  for (const auto& [sym, pos] : positions) mv += pos.market_value();
  return mv;
}
double Account::gross_exposure() const {
  double g = 0.0;
  for (const auto& [sym, pos] : positions) g += std::abs(pos.market_value());
  return g;
}
double Account::short_notional() const {
  double n = 0.0;
  for (const auto& [sym, pos] : positions)
    if (pos.is_short()) n += std::abs(pos.market_value());
  return n;
}
double Account::unrealized_pnl() const {
  double u = 0.0;
  for (const auto& [sym, pos] : positions) u += pos.unrealized();
  return u;
}
void Account::split_close_open(const std::string& symbol, bool buy, double qty, double& close_qty,
                               double& open_qty) const {
  auto it = positions.find(symbol);
  double pos_qty = it != positions.end() ? it->second.quantity : 0.0;
  double delta = buy ? qty : -qty;  // 该笔成交对持仓的符号
  if (pos_qty != 0.0 && (pos_qty > 0) != (delta > 0)) {
    close_qty = std::min(std::abs(pos_qty), qty);
    open_qty = qty - close_qty;
    return;
  }
  close_qty = 0.0;
  open_qty = qty;
}
Position& Account::get_position(const std::string& symbol) { return positions[symbol]; }
double Account::last_price_of(const std::string& symbol) const {
  // 优先全局盯市价（每日 mark 必刷新），其次才退回持仓价。
  // 反过来会有陈旧价陷阱：mark_price 只在持仓非空时写 Position::last_price，
  // 清仓后仓位对象仍留在 map 里，它的 last_price 就永久冻结在平仓前，
  // 风控按「陈旧价 × 数量」估敞口会大面积误拒（BTC 实测 4 个金叉全被拒）。
  auto it = last_prices.find(symbol);
  if (it != last_prices.end() && it->second > 0.0) return it->second;
  auto pit = positions.find(symbol);
  return pit != positions.end() ? pit->second.last_price : 0.0;
}
void Account::mark_price(const std::string& symbol, double price) {
  if (is_nan(price) || price <= 0) return;
  last_prices[symbol] = price;
  auto it = positions.find(symbol);
  if (it != positions.end() && !it->second.flat()) it->second.last_price = price;
}
void Account::freeze(double amount) {
  if (amount <= 0) return;
  if (amount > available_cash() + 1e-6) {
    char buf[128];
    std::snprintf(buf, sizeof(buf), "可用资金不足：需要 %.2f，可用 %.2f", amount, available_cash());
    throw std::runtime_error(buf);
  }
  frozen_cash += amount;
}
void Account::unfreeze(double amount) {
  if (amount <= 0) return;
  frozen_cash = std::max(0.0, frozen_cash - amount);
}
void Account::charge_carry(double amount) {
  if (amount == 0.0) return;
  cash -= amount;
  total_carry += amount;
}
double Account::realized_pnl_for(const std::string& symbol, bool buy, double price, double qty, double fees_total) const {
  // 平仓段才有已实现盈亏（买回平空也算）；与 apply_fill 用同一分解，口径一致
  double close_qty = 0.0, open_qty = 0.0;
  split_close_open(symbol, buy, qty, close_qty, open_qty);
  if (close_qty <= 0) return 0.0;
  auto it = positions.find(symbol);
  double avg = it != positions.end() ? it->second.avg_cost : 0.0;
  bool short_close = it != positions.end() && it->second.is_short();
  double fees_close = qty > 0 ? fees_total * (close_qty / qty) : fees_total;
  return short_close ? (avg - price) * close_qty - fees_close
                     : (price - avg) * close_qty - fees_close;
}
void Account::apply_fill(const Fill& fill) {
  Position& pos = get_position(fill.symbol);
  double gross = std::abs(fill.price * fill.quantity);
  double fees_total = fill.fees.total();
  double close_qty = 0.0, open_qty = 0.0;
  split_close_open(fill.symbol, fill.buy, fill.quantity, close_qty, open_qty);
  double fees_close = fill.quantity > 0 ? fees_total * (close_qty / fill.quantity) : fees_total;
  double fees_open = fees_total - fees_close;
  SymbolRules rules = rules_for(fill.symbol);

  // 闸门 1：不允许做空的市场出现开空量直接拒绝（镜像 ShortNotAllowed）
  if (open_qty > 0 && !fill.buy && !rules.can_short) {
    char buf[160];
    std::snprintf(buf, sizeof(buf),
                  "%s 所在市场不允许做空，卖出 %.8g 中有 %.8g 会开空仓",
                  fill.symbol.c_str(), fill.quantity, open_qty);
    throw std::runtime_error(buf);
  }
  // 闸门 2：开空保证金（空头名义 × ratio ≤ 权益；开空瞬间权益不变）
  if (open_qty > 0 && !fill.buy) {
    double notional_after = (std::abs(pos.quantity) + open_qty) * fill.price;
    double eq = equity();
    if (notional_after * short_margin_ratio > eq + 1e-6) {
      char buf[192];
      std::snprintf(buf, sizeof(buf),
                    "%s 开空保证金不足：空头名义 %.2f × 保证金率 %g 超过权益 %.2f",
                    fill.symbol.c_str(), notional_after, short_margin_ratio, eq);
      throw std::runtime_error(buf);
    }
  }
  // 闸门 3：买入现金充足（加多与买回平空同一条）
  if (fill.buy) {
    double cost = gross + fees_total;
    if (cost > available_cash() + 1e-6) {
      char buf[192];
      std::snprintf(buf, sizeof(buf),
                    "成交需要 %.2f，可用资金 %.2f；撮合层应已缩减数量，此处出现说明漏检",
                    cost, available_cash());
      throw std::runtime_error(buf);
    }
  }

  double realized = 0.0;
  // 平仓段
  if (close_qty > 0) {
    realized = pos.is_short() ? (pos.avg_cost - fill.price) * close_qty - fees_close
                              : (fill.price - pos.avg_cost) * close_qty - fees_close;
    pos.realized_pnl += realized;
    pos.quantity += (fill.buy ? 1.0 : -1.0) * close_qty;
    if (pos.quantity == 0) {
      pos.avg_cost = 0.0;
      pos.opened_ns = 0;
    }
  }
  // 开仓段：多头成本 = 金额 + 费用；空头成本 = 卖出净所得（金额 - 费用）。
  // 空头赚的是「卖得净价 - 买回价」，把费用加进空头成本会破坏
  // 「已实现 + 未实现 = 总盈亏」恒等式。
  if (open_qty > 0) {
    double new_abs = std::abs(pos.quantity) + open_qty;
    double open_gross = fill.price * open_qty;
    double new_cost = fill.buy ? std::abs(pos.cost_value()) + open_gross + fees_open
                               : std::abs(pos.cost_value()) + open_gross - fees_open;
    pos.avg_cost = new_cost / new_abs;
    pos.quantity += (fill.buy ? 1.0 : -1.0) * open_qty;
    if (pos.opened_ns == 0) pos.opened_ns = fill.dt_ns;
    if (!(fill.buy && rules.t_plus_1)) pos.available += (fill.buy ? 1.0 : -1.0) * open_qty;
  }

  // 现金：买入付 gross+fees，卖出收 gross-fees（与多空方向无关）
  cash += fill.buy ? -(gross + fees_total) : (gross - fees_total);
  realized_pnl += realized;
  if (pos.quantity == 0) {
    pos.available = 0.0;
  } else if (pos.is_short()) {
    pos.available = pos.quantity;  // 空头只存在于 T+0 市场，全部可平
  } else {
    pos.available = std::min(pos.available, pos.quantity);
  }
  total_fees += fees_total;
  turnover += gross;
  trade_count += 1;
  mark_price(fill.symbol, fill.price);
}
void Account::on_new_session() {
  for (auto& [sym, pos] : positions) pos.available = pos.quantity;
}
int Account::holding_count() const {
  int n = 0;
  for (const auto& [sym, pos] : positions) if (!pos.flat()) n++;
  return n;
}

// ------------------------------------------------------------------ //
// 撮合
// ------------------------------------------------------------------ //
MatchOutcome Matcher::match(const Order& order, const BarView& bar, double available_cash) const {
  SymbolRules rules = rules_for(*bar.symbol);
  if (!is_nan(bar.volume) && bar.volume <= 0)
    return {false, 0, 0, "suspended", "当日无成交（停牌）"};
  if (bar.open <= 0) return {false, 0, 0, "no_price", "缺少开盘价"};

  double limit_up = bar.limit_up, limit_down = bar.limit_down;
  if (is_nan(limit_up) && is_nan(limit_down)) {
    if (bar.prev_close > 0 && rules.limit_pct > 0) {
      limit_up = round_price_half_up(bar.prev_close * (1 + rules.limit_pct), rules.price_digits);
      limit_down = round_price_half_up(bar.prev_close * (1 - rules.limit_pct), rules.price_digits);
    } else {
      limit_up = limit_down = NAN_;
    }
  }

  if (rules.limit_pct > 0) {
    char buf[96];
    if (order.buy && !is_nan(limit_up) && bar.low >= limit_up - 1e-6) {
      std::snprintf(buf, sizeof(buf), "一字涨停（%.2f）买不进", limit_up);
      return {false, 0, 0, "limit_up", buf};
    }
    if (!order.buy && !is_nan(limit_down) && bar.high <= limit_down + 1e-6) {
      std::snprintf(buf, sizeof(buf), "一字跌停（%.2f）卖不出", limit_down);
      return {false, 0, 0, "limit_down", buf};
    }
  }

  double base_price;
  if (!order.is_limit) {
    base_price = bar.open;
  } else {
    double lp = order.limit_price;
    if (lp <= 0) return {false, 0, 0, "no_price", "限价单缺少价格"};
    char buf[128];
    if (order.buy) {
      if (bar.low > lp + 1e-9) {
        std::snprintf(buf, sizeof(buf), "最低价 %.2f 未触及限价 %.2f", bar.low, lp);
        return {false, 0, 0, "price_not_touched", buf};
      }
      base_price = std::min(lp, bar.open);
    } else {
      if (bar.high < lp - 1e-9) {
        std::snprintf(buf, sizeof(buf), "最高价 %.2f 未触及限价 %.2f", bar.high, lp);
        return {false, 0, 0, "price_not_touched", buf};
      }
      base_price = std::max(lp, bar.open);
    }
  }

  // 滑点不写进成交价，而是作为费用单独收（见 Matcher::fees）。
  // 早前这里是 price = cost.slippage_price(...)，而 fees() 又把价差记进
  // FeeBreakdown，落账按 gross + total 结算 → 同一笔滑点扣两遍；
  // 且成交价被推出限价范围，与「成交价即策略看到的价格」的约定相反。
  double price = base_price;

  double requested = order.remaining();
  double qty = requested;
  if (volume_limit_pct > 0 && bar.volume > 0) {
    double capacity = bar.volume * volume_limit_pct;
    if (capacity <= 0) {
      char buf[64];
      std::snprintf(buf, sizeof(buf), "成交量 %.0f 过小", bar.volume);
      return {false, 0, 0, "no_liquidity", buf};
    }
    qty = std::min(qty, capacity);
  }
  int lot = rules.lot_size;
  if (lot > 1 && order.buy) qty = std::floor(qty / lot) * lot;

  // 跳空保护：可用现金不足以按成交价买入原数量时缩减（镜像 Python match）
  bool cash_capped = false;
  MatchOutcome out;
  out.requested = requested;
  if (order.buy && available_cash >= 0) {
    double affordable = affordable_quantity(available_cash, price, static_cast<double>(lot));
    if (affordable < qty) {
      cash_capped = true;
      qty = affordable;
    }
  }
  if (qty <= 0) {
    if (cash_capped || (order.buy && available_cash >= 0 && requested > 0)) {
      char buf[160];
      std::snprintf(buf, sizeof(buf),
                    "可用资金 %.2f 不足以成交一手，成交价 %.2f 高于下单时估价（跳空）",
                    available_cash >= 0 ? available_cash : 0.0, price);
      return {false, 0, 0, "insufficient_cash", buf, false, requested};
    }
    return {false, 0, 0, "no_liquidity", "不足一个交易单位"};
  }
  out.filled = true;
  out.price = price;
  out.qty = qty;
  out.cash_capped = cash_capped;
  return out;
}

double Matcher::affordable_quantity(double cash, double price, double lot) const {
  if (cash <= 0 || price <= 0) return 0.0;
  if (lot > 1) {
    double q = std::floor(cash / price / lot) * lot;
    while (q > 0 && cost.estimate_buy_cost(price, q) > cash) q -= lot;
    return std::max(0.0, q);
  }
  double lo = 0.0, hi = cash / price;
  for (int k = 0; k < 64; ++k) {
    double mid = (lo + hi) / 2.0;
    if (cost.estimate_buy_cost(price, mid) <= cash)
      lo = mid;
    else
      hi = mid;
  }
  return lo;
}

FeeBreakdown Matcher::fees(const Order& order, double price, double qty, double base_price) const {
  double gross = price * qty;
  FeeBreakdown base = cost.fees(order.buy, price, qty, gross);
  // 滑点只在这一处收一次：成交价不含它，按基点从基准价折算成费用。
  double slip = 0.0;
  if (base_price > 0.0)
    slip = std::abs(cost.slippage_price(order.buy, base_price) - base_price) * std::abs(qty);
  base.slippage = slip;
  return base;
}

// ------------------------------------------------------------------ //
// 券商
// ------------------------------------------------------------------ //
Broker::Broker(Account& a, const CostModel& cost, double vol_pct, ClockNs t0, int max_order_age_days)
    : acct(a),
      matcher{cost, vol_pct},
      now_ns_(t0),
      max_order_age_days_(max_order_age_days < 0 ? 0 : max_order_age_days) {}

std::string Broker::next_id(const char* prefix) {
  char buf[32];
  std::snprintf(buf, sizeof(buf), "%s%016zx", prefix, static_cast<size_t>(id_seq_++));
  return buf;
}

Order& Broker::record(Order o) {
  if (o.id.empty()) o.id = next_id("ord_");
  return orders.emplace(o.id, std::move(o)).first->second;
}

size_t Broker::open_order_count() const {
  size_t n = 0;
  for (const auto& [id, o] : orders) if (o.is_open()) n++;
  return n;
}
bool Broker::has_open_order(const std::string& symbol) const {
  for (const auto& [id, o] : orders)
    if (o.symbol == symbol && o.is_open()) return true;
  return false;
}
std::vector<Fill> Broker::take_fills() { return std::move(fills); }

double Broker::estimate_cash(const Order& o) const {
  double price = o.is_limit && o.limit_price > 0 ? o.limit_price : acct.last_price_of(o.symbol);
  if (price <= 0) price = o.is_limit && o.limit_price > 0 ? o.limit_price : 1.0;
  double buffer = o.is_limit ? 1.0 : 1.02;
  return matcher.cost.estimate_buy_cost(price * buffer, o.quantity);
}

double Broker::sellable(const std::string& symbol, const std::string& exclude_id) const {
  auto it = acct.positions.find(symbol);
  double avail = it != acct.positions.end() ? it->second.available : 0.0;
  double pending = 0.0;
  for (const auto& [id, o] : orders) {
    if (o.symbol == symbol && !o.buy && o.is_open() && o.id != exclude_id)
      pending += o.quantity - o.filled_quantity;
  }
  return std::max(0.0, avail - pending);
}

std::optional<std::string> Broker::validate(const Order& o) {
  if (o.quantity <= 0) return std::string("委托数量必须大于 0");
  if (o.is_limit && o.limit_price <= 0) return std::string("限价单必须提供有效限价");
  SymbolRules rules = rules_for(o.symbol);
  if (rules.lot_size > 1 && o.buy) {
    double rounded = std::floor(o.quantity / rules.lot_size) * rules.lot_size;
    if (std::abs(o.quantity - rounded) > 1e-9)
      return "买入数量须为 " + std::to_string(rules.lot_size) + " 股的整数倍";
  }
  auto it = acct.positions.find(o.symbol);
  double pos_qty = it != acct.positions.end() ? it->second.quantity : 0.0;
  bool full_exit = !o.buy && std::abs(o.quantity - pos_qty) <= 1e-9;
  if (rules.lot_size > 1) {
    double rem = std::fmod(o.quantity, rules.lot_size);
    bool valid = rem <= 1e-9 || rules.lot_size - rem <= 1e-9 || full_exit;
    if (!valid) return std::string("委托数量不合法");
  }
  if (o.buy) {
    double need = estimate_cash(o);
    if (need > acct.available_cash() + 1e-6) {
      char buf[128];
      std::snprintf(buf, sizeof(buf), "可用资金不足：需要 %.2f，可用 %.2f", need, acct.available_cash());
      return std::string(buf);
    }
  } else {
    double s = sellable(o.symbol, o.id);
    if (o.quantity > s + 1e-9 && !rules.can_short) {
      char buf[128];
      std::snprintf(buf, sizeof(buf), "可卖数量不足：可卖 %.0f，委托 %.0f", s, o.quantity);
      return std::string(buf);
    }
    // 做空市场放行：超出可卖数量的部分是开空，撮合时按保证金容量缩减
  }
  return std::nullopt;
}

void Broker::submit(Order o) {
  if (o.id.empty()) o.id = next_id("ord_");
  o.created_ns = now_ns_;
  auto [it, inserted] = orders.emplace(o.id, std::move(o));
  Order& order = it->second;

  auto reason = validate(order);
  if (reason) {
    order.reject(*reason, now_ns_);
    return;
  }
  if (order.buy) {
    double frozen = estimate_cash(order);
    try {
      acct.freeze(frozen);
    } catch (const std::exception& exc) {
      order.reject(exc.what(), now_ns_);
      return;
    }
    order.frozen_cash = frozen;
  } else {
    // 开空部分冻结保证金（镜像 Python broker.submit）
    SymbolRules srules = rules_for(order.symbol);
    double sellable_qty = sellable(order.symbol, order.id);
    double extra_short = std::max(0.0, order.quantity - sellable_qty);
    if (extra_short > 0 && srules.can_short) {
      double price = order.is_limit && order.limit_price > 0
                         ? order.limit_price
                         : acct.last_price_of(order.symbol);
      if (price <= 0) price = 1.0;
      double buffer = order.is_limit ? 1.0 : 1.02;
      double margin = price * buffer * extra_short * acct.short_margin_ratio;
      try {
        acct.freeze(margin);
      } catch (const std::exception& exc) {
        std::string msg = std::string("开空保证金不足：") + exc.what();
        order.reject(msg, now_ns_);
        return;
      }
      order.frozen_cash = margin;
    }
    order.has_frozen_qty = true;
  }
  order.status = "submitted";
  order.submitted_ns = now_ns_;
  order.updated_ns = now_ns_;
  queued.push_back(order.id);
}

bool Broker::cancel(const std::string& id, ClockNs now) {
  auto it = orders.find(id);
  if (it == orders.end() || !it->second.is_open()) return false;
  it->second.cancel_order(now);
  release_reservation(it->second);
  drop(id);
  return true;
}

void Broker::release_reservation(Order& o) {
  if (o.frozen_cash != 0.0) {
    acct.unfreeze(o.frozen_cash);
    o.frozen_cash = 0.0;
  }
  o.has_frozen_qty = false;
}

void Broker::drop(const std::string& id) {
  auto rm = [&](std::vector<std::string>& v) {
    for (size_t i = 0; i < v.size(); ++i)
      if (v[i] == id) { v.erase(v.begin() + i); break; }
  };
  rm(live);
  rm(queued);
}

void Broker::on_bar(const BarView& bar) {
  now_ns_ = bar.dt_ns;
  acct.mark_price(*bar.symbol, bar.close);
  if (!queued.empty()) {
    for (const auto& id : queued) live.push_back(id);
    queued.clear();
  }
  // Python: for order in list(self._live) —— 快照迭代，drop 只影响之后的撮合
  std::vector<std::string> snapshot = live;
  for (const auto& id : snapshot) {
    auto it = orders.find(id);
    if (it == orders.end() || !it->second.is_open()) continue;
    Order& o = it->second;
    if (o.symbol != *bar.symbol) continue;
    try_match(o, bar);
  }
}

bool Broker::try_match(Order& o, const BarView& bar) {
  if (!o.is_open() || o.symbol != *bar.symbol) return false;
  // 买入单：本单已冻结资金 + 剩余可用现金，一起交给撮合器做跳空保护
  double cash_for_fill = -1.0;
  if (o.buy) cash_for_fill = acct.available_cash() + o.frozen_cash;
  MatchOutcome out = matcher.match(o, bar, cash_for_fill);
  if (!out.filled) {
    if (out.reason == "suspended" || out.reason == "limit_up" || out.reason == "limit_down" ||
        out.reason == "insufficient_cash") {
      o.last_block = out.reason;
      o.last_block_detail = out.detail;
    }
    return false;
  }
  double qty = out.qty;
  // 跳空缩减：记录到订单上，便于审计与前端解释
  if (out.cash_capped) {
    o.cash_capped = true;
    char buf[160];
    std::snprintf(buf, sizeof(buf), "跳空保护：原计划 %.0f 股，按可用资金缩减为 %.0f 股",
                  out.requested, out.qty);
    o.cash_capped_detail = buf;
  }
  auto it = acct.positions.find(o.symbol);
  double pos_qty = it != acct.positions.end() ? it->second.quantity : 0.0;
  double price = out.price;
  if (!o.buy) {
    SymbolRules srules = rules_for(o.symbol);
    if (qty > pos_qty && !srules.can_short) {
      qty = std::max(0.0, pos_qty);
    } else if (srules.can_short) {
      // 开空部分受保证金容量约束（镜像 Python broker._short_capacity）
      double close_part = std::min(std::max(0.0, pos_qty), qty);
      double short_part = qty - close_part;
      double capacity_notional =
          acct.equity() / acct.short_margin_ratio - acct.short_notional();
      double capacity = std::max(0.0, capacity_notional) / (price > 0 ? price : 1.0);
      if (short_part > capacity + 1e-12) qty = close_part + std::max(0.0, capacity);
    }
  }
  if (qty <= 0) return false;
  FeeBreakdown fees = matcher.fees(o, price, qty, bar.open);
  double realized = acct.realized_pnl_for(o.symbol, o.buy, price, qty, fees.total());
  Fill fill;
  fill.id = next_id("fl_");
  fill.order_id = o.id;
  fill.symbol = o.symbol;
  fill.buy = o.buy;
  fill.quantity = qty;
  fill.price = price;
  fill.dt_ns = bar.dt_ns;
  fill.fees = fees;
  fill.realized_pnl = realized;
  fill.strategy = o.strategy;
  fill.tag = o.tag;

  release_reservation(o);
  acct.apply_fill(fill);
  o.apply_fill(qty, price, fees);

  if (o.is_open() && o.buy) {
    double refreeze = matcher.cost.estimate_buy_cost(price, o.remaining());
    try {
      acct.freeze(refreeze);
      o.frozen_cash = refreeze;
    } catch (const std::exception&) {
      o.expire_order("剩余数量资金不足", now_ns_);
    }
  }
  if (o.is_open() && !o.buy) o.has_frozen_qty = true;

  fills.push_back(std::move(fill));
  return true;
}

void Broker::end_of_day(ClockNs now) {
  now_ns_ = now;
  constexpr ClockNs kNsPerDay = 86400000000000LL;
  for (size_t k = 0; k < live.size(); ) {
    Order& o = orders.at(live[k]);
    bool expire_day = o.is_open() && o.tif_day;
    bool expire_age = false;
    // GTC 挂单寿命：超期撤销，避免资金被永久冻结（镜像 Python end_of_day）
    if (o.is_open() && !o.tif_day && max_order_age_days_ > 0 && o.created_ns > 0) {
      ClockNs age_days = (now - o.created_ns) / kNsPerDay;
      expire_age = age_days >= static_cast<ClockNs>(max_order_age_days_);
    }
    if (expire_day || expire_age) {
      if (expire_day) {
        o.expire_order("当日未成交", now);
      } else {
        char buf[96];
        std::snprintf(buf, sizeof(buf), "挂单超过 %d 天未成交", max_order_age_days_);
        o.expire_order(buf, now);
      }
      release_reservation(o);
      drop(o.id);
    } else {
      k++;
    }
  }
}

// ------------------------------------------------------------------ //
// 风控
// ------------------------------------------------------------------ //
std::string RiskManager::pre_trade(const Order& o, Account& acct, ClockNs now_ns, size_t open_orders,
                                   int holding_count) {
  double equity = acct.equity();
  int64_t day = now_ns / 86400000000000LL;
  if (day != today_day) {
    today_day = day;
    day_start_equity = equity;
    // on_new_day：目前只有频率规则需要，用不到额外动作
  }
  peak_equity = std::max(peak_equity, equity);
  if (day_start_equity <= 0) day_start_equity = equity;

  double drawdown = peak_equity > 0 ? 1.0 - equity / peak_equity : 0.0;
  double daily_pnl = day_start_equity > 0 ? equity / day_start_equity - 1.0 : 0.0;
  double last_price = acct.last_price_of(o.symbol);
  double px = o.is_limit && o.limit_price > 0 ? o.limit_price : last_price;

  for (const auto& rule : rules) {
    if (!rule.enabled) continue;
    char buf[160];
    if (rule.id == "max_position_pct") {
      if (equity > 0 && px > 0) {
        auto it = acct.positions.find(o.symbol);
        double mv = it != acct.positions.end() ? it->second.market_value() : 0.0;
        double projected;
        if (!o.buy) {
          // SELL：开空部分受约束；纯平多（无开空量或市场不允许做空）放行
          SymbolRules srules = rules_for(o.symbol);
          double sellable_qty =
              it != acct.positions.end() && !it->second.is_short()
                  ? std::max(0.0, it->second.available)
                  : 0.0;
          double short_qty = srules.can_short ? std::max(0.0, o.quantity - sellable_qty) : 0.0;
          if (short_qty <= 0) continue;
          projected = (std::abs(mv) + px * short_qty) / equity;
        } else if (it != acct.positions.end() && it->second.is_short()) {
          // 买回平空：敞口只减不增
          projected = std::max(0.0, std::abs(mv) - px * o.quantity) / equity;
        } else {
          projected = (mv + px * o.quantity) / equity;
        }
        double limit = rule.p_limit;
        if (projected > limit + 1e-9) {
          std::snprintf(buf, sizeof(buf), "[风控:%s] %s 目标仓位 %.1f%% 超过上限 %.1f%%",
                        rule.id.c_str(), o.symbol.c_str(), projected * 100, limit * 100);
          return buf;
        }
      }
    } else if (rule.id == "max_order_value_pct") {
      if (equity > 0 && px > 0) {
        // 减仓单豁免（镜像 Python risk/base.py::_reduces_exposure）。
        // 这条规则防的是「开仓梭哈」，不是「任何一笔委托的名义金额」。
        // 做空浮亏时空头名义市值会超过权益，平仓单金额随之超限 →
        // 平仓被拒 → 仓位锁死无法止损（实测 SPY 做空被拒 84 次）。
        auto pit = acct.positions.find(o.symbol);
        if (pit != acct.positions.end() && !pit->second.flat()) {
          double before = std::abs(pit->second.quantity);
          double signed_qty = o.buy ? o.quantity : -o.quantity;
          double after = std::abs(pit->second.quantity + signed_qty);
          if (after < before - 1e-12) continue;
        }
        double value = px * o.quantity;
        if (value / equity > rule.p_limit + 1e-9) {
          std::snprintf(buf, sizeof(buf), "[风控:%s] 单笔金额 %.0f 元占权益 %.1f%%，超过 %.1f%%",
                        rule.id.c_str(), value, value / equity * 100, rule.p_limit * 100);
          return buf;
        }
      }
    } else if (rule.id == "max_positions") {
      if (o.buy) {
        auto it = acct.positions.find(o.symbol);
        bool opening = it == acct.positions.end() || it->second.flat();
        if (opening && holding_count >= static_cast<int>(rule.p_limit)) {
          std::snprintf(buf, sizeof(buf), "[风控:%s] 已持有 %d 只，达到上限 %d",
                        rule.id.c_str(), holding_count, static_cast<int>(rule.p_limit));
          return buf;
        }
      }
    } else if (rule.id == "daily_loss_limit") {
      if (o.buy && daily_pnl <= -rule.p_limit) {
        std::snprintf(buf, sizeof(buf), "[风控:%s] 当日亏损 %.2f%% 触及熔断线 %.2f%%，暂停开仓",
                      rule.id.c_str(), daily_pnl * 100, -rule.p_limit * 100);
        return buf;
      }
    } else if (rule.id == "max_drawdown") {
      if (drawdown >= rule.p_limit) {
        // 熔断只拦「开新仓」，不拦「离场」（镜像 Python _reduces_exposure）。
        // 做空浮亏时回撤扩大，若把买回平空也拒掉，空单就永久锁死：
        // 回撤继续放大 → 继续熔断 → 硬扛到回测结束。实测 ETH 被锁 81 天。
        auto pit = acct.positions.find(o.symbol);
        bool reduces = false;
        if (pit != acct.positions.end() && !pit->second.flat()) {
          double before = std::abs(pit->second.quantity);
          double signed_qty = o.buy ? o.quantity : -o.quantity;
          double after = std::abs(pit->second.quantity + signed_qty);
          reduces = after < before - 1e-12;
        }
        if (!reduces) {
          std::snprintf(buf, sizeof(buf), "[风控:%s] 当前回撤 %.2f%% 超过阈值 %.2f%%，停止开仓",
                        rule.id.c_str(), drawdown * 100, rule.p_limit * 100);
          return buf;
        }
      }
    } else if (rule.id == "order_rate_limit") {
      double now_s = static_cast<double>(now_ns) / 1e9;
      while (!rate_ts.empty() && now_s - rate_ts.front() > rule.p_window) rate_ts.pop_front();
      if (static_cast<int>(rate_ts.size()) >= rule.p_max_orders) {
        std::snprintf(buf, sizeof(buf), "[风控:%s] %.0f 秒内已下单 %zu 次，超过上限 %d",
                      rule.id.c_str(), rule.p_window, rate_ts.size(), rule.p_max_orders);
        return buf;
      }
      rate_ts.push_back(now_s);
    } else if (rule.id == "blacklist") {
      for (const auto& s : rule.p_symbols)
        if (s == o.symbol) {
          std::snprintf(buf, sizeof(buf), "[风控:%s] %s 在黑名单中", rule.id.c_str(), o.symbol.c_str());
          return buf;
        }
    } else if (rule.id == "lot_size") {
      if (o.buy) {
        SymbolRules sr = rules_for(o.symbol);
        if (sr.lot_size > 1) {
          double rounded = std::floor(o.quantity / sr.lot_size) * sr.lot_size;
          if (std::abs(o.quantity - rounded) > 1e-9) {
            std::snprintf(buf, sizeof(buf), "[风控:%s] 买入数量 %s 不是 %d 的整数倍",
                          rule.id.c_str(), std::to_string(o.quantity).c_str(), sr.lot_size);
            return buf;
          }
        }
      }
    }
  }
  return "";
}

}  // namespace qcore
