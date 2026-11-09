// 回测主循环：严格镜像 engine.session.TradingSession.step 的时序。
#include "strategy_py.hpp"
#include <pybind11/functional.h>
#include <pybind11/numpy.h>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <cmath>
#include <ctime>

namespace py = pybind11;
namespace qcore {

namespace {

struct StrategyParams {
  // dual_ma / rsi / momentum / buy_hold / custom 共用
  int fast = 10, slow = 30, period = 14, lookback = 20, top_k = 1, rebalance_days = 0;
  double position_pct = 0.95, stop_loss = 0.08, take_profit = 0.0;
  double oversold = 30.0, overbought = 70.0, min_momentum = -1.0;
  CompiledSpec spec;
  // 节流用的 bar 间隔 = rebalance_days * bars_per_day（Python 侧预计算后传入）。
  // rebalance_days 的单位是「交易日」，直接拿它跟 bar 序号做差，在 1m 下差 1440 倍。
  // 必须放在结构体末尾：eng.p = {...} 是聚合初始化，中途插 int 字段会让
  // 第 7 个值 0.95 落进 int 字段并触发 -Wnarrowing 编译错误。
  int rebalance_bars = 0;
};

// 内置策略 / 拼装策略共用的下单辅助（镜像 strategy.base 的 _size 与 order_target_percent）

// order_target_percent 的噪音门槛：目标市值与当前市值差不到这个金额就跳过。
// 必须与标的价格无关 —— 曾写成 price * 100（=100 个标的），高价标的上门槛会
// 超过账户总资产（BTC 76000 → 760 万），10 万本金每次调仓都被跳过，
// 动量轮动因此恒零成交。数值须与 Python 的 REBALANCE_MIN_AMOUNT 保持一致。
constexpr double kRebalanceMinAmount = 100.0;

// 引擎日志条目。C++ 侧只产出少量关键事件（事件窗口减仓、风控拒单），
// 格式与 Python 侧 {ts, level, message} 对齐，回测结果里可直接合并展示。
struct LogEntry {
  std::string ts;
  std::string level;
  std::string message;
};

struct Engine {
  std::vector<std::string> symbols;
  std::vector<Columns> cols;                       // 每标的列
  std::vector<SymbolRules> rules;
  std::unordered_map<std::string, size_t> symbol_idx;
  Account acct;
  Broker broker;
  RiskManager risk;
  StrategyKind kind;
  StrategyParams p;
  std::string strategy_name;
  // 指标预热段的截止时刻：在此之前只喂数据、不许下单。
  // 回测会多加载一段行情把 SMA/RSI 算热（否则区间起点处指标是 NaN，
  // 金叉/死叉检测不到，"只把起始日改晚一周"就会一笔不成交）。
  // Python 路径靠 StrategyContext.warmup 拦截；这里对应拦截，
  // 否则两条路径在预热段行为不一致，等价性测试会失败。
  ClockNs trade_start_ns = 0;
  std::vector<LogEntry> logs;
  // 内置策略状态（每标的）
  std::unordered_map<std::string, Indicator> dual_fast, dual_slow, rsi_state;
  std::optional<int> last_rebalance_day;
  // 拼装策略状态（每标的）
  std::vector<std::optional<SpecState>> spec_states;
  // 事件窗口仓位缩放（每标的，与 cols[s] 等长）。空表示该标的不缩放。
  std::vector<std::vector<double>> scales;

  // 取某标的在 bar i 的目标仓位缩放因子。
  // 缺数组 / 缺该根 bar → 1.0（不缩放），与 Python prompt 的默认分支一致。
  double scale_at(size_t sym, size_t i) const {
    if (sym >= scales.size() || i >= scales[sym].size()) return 1.0;
    const double v = scales[sym][i];
    // NaN 参与乘法会把仓位毁成 0，务必挡掉
    if (!(v >= 0.0)) return 1.0;
    return std::min(v, 1.0);
  }

  // 记一条引擎日志。时间戳用 bar 时刻的纳秒偏移转成 ISO 字符串，
  // 与 Python 侧 datetime.isoformat() 观感一致即可（不追求逐字节相同）。
  void log_at(ClockNs now, const std::string& level, const std::string& message) {    // 日志量有上限：分钟级回测 7×24 跑一年会到百万根 bar，
    // 无节制地记会让结果体膨胀到传不动。
    if (logs.size() >= 500) return;
    int64_t secs = now / 1000000000LL;
    std::time_t t = static_cast<std::time_t>(secs);
    std::tm tm{};
    gmtime_r(&t, &tm);
    char buf[32];
    std::strftime(buf, sizeof(buf), "%Y-%m-%dT%H:%M:%S", &tm);
    logs.push_back({std::string(buf), level, message});
  }

  Engine(const std::vector<std::string>& syms, double cash, const CostModel& cost, double vol_pct,
         StrategyKind k, int max_order_age_days = 30)
      : symbols(syms),
        acct(cash),
        broker(acct, cost, vol_pct, 0, max_order_age_days),
        kind(k) {
    for (size_t i = 0; i < syms.size(); ++i) symbol_idx[syms[i]] = i;
    rules.resize(syms.size());
    for (auto& r : rules) r = SymbolRules{};  // 占位，引擎稍后填
  }

  size_t idx_of(const std::string& s) const { return symbol_idx.at(s); }
  double price_at(size_t sym, size_t cursor) const { return cols[sym].close[cursor]; }

  // ctx.price：当前 bar 收盘价（mark 已在撮合阶段完成）
  double price_now(size_t sym, size_t cursor) const {
    if (cursor < cols[sym].n) return cols[sym].close[cursor];
    return acct.last_price_of(symbols[sym]);
  }

  bool has_open_order(size_t sym) const { return broker.has_open_order(symbols[sym]); }

  // direction=short 时入场信号开空、退出信号平空（镜像 Python StrategyContext.submit 翻转）
  bool direction_short = false;

  double round_lot(double qty, size_t sym) const {
    int lot = rules[sym].lot_size;
    if (lot <= 1) return qty;
    return std::floor(qty / lot) * lot;
  }

  double size_percent(size_t sym, bool buy, double percent, double price) const {
    // Python StrategyContext.cash = available_cash（扣除冻结），不是原始现金
    double budget = acct.equity() * std::max(0.0, std::min(1.0, percent));
    if (buy) budget = std::min(budget, acct.available_cash()) / 1.02;
    return round_lot(budget / price, sym);
  }

  void submit_order(size_t sym, bool buy, double qty, bool is_limit, double limit_price,
                    const std::string& tag, ClockNs now) {
    // 预热段：不下单（与 Python 路径的 StrategyContext.warmup 对齐）
    if (trade_start_ns > 0 && now < trade_start_ns) return;
    Order o;
    o.symbol = symbols[sym];
    o.buy = buy;
    o.quantity = qty;
    o.is_limit = is_limit;
    o.limit_price = limit_price;
    o.tif_day = true;
    o.strategy = strategy_name;
    o.tag = tag;
    o.created_ns = now;
    // 风控前置（StrategyContext.submit）
    std::string blocked = risk.pre_trade(o, acct, now, broker.open_order_count(), acct.holding_count());
    if (!blocked.empty()) {
      Order& recorded = broker.record(std::move(o));
      recorded.reject(blocked, now);
      return;
    }
    broker.submit(std::move(o));
  }

  void buy_percent(size_t sym, double percent, const std::string& tag, ClockNs now) {
    double price = price_now(sym, cursor_of(sym));
    if (price <= 0) return;
    if (direction_short) {
      // 做空模式：入场信号变成卖出开空，目标名义 = 权益 × percent；
      // 超出保证金容量的部分由 Broker 按权益缩减（镜像 Python ctx.submit 翻转）
      double notional = acct.equity() * std::max(0.0, std::min(1.0, percent));
      double qty = round_lot(notional / price, sym);
      if (qty <= 0) return;
      submit_order(sym, false, qty, false, 0.0, tag, now);
      return;
    }
    double qty = size_percent(sym, true, percent, price);
    if (qty <= 0) return;
    submit_order(sym, true, qty, false, 0.0, tag, now);
  }

  // 条件价穿越时的成交价。
  //
  // 「保守」的方向随触发类型反转，不能一律取 min/max：
  //   * 止损（below=true）：开盘已跳空跌破，止损价成交不到，只能按更低的
  //     开盘价 → 取 min。这是更不利的价格，符合「宁可高估亏损」。
  //   * 止盈（below=false）：开盘已跳空高开越过，实际能卖在更高的开盘价。
  //     按止盈价算反而低估收益 → 取 max。
  // 统一表述：取盘中真实可达的那个价格。
  static double exit_fill_price(double open_price, double trigger_price, bool below) {
    if (!(open_price > 0)) return trigger_price;
    return below ? std::min(trigger_price, open_price) : std::max(trigger_price, open_price);
  }

  // 按指定价格平仓（市价单会顺延到下一根 bar 的开盘，止损/止盈需要当日成交）。
  void close_pos_at(size_t sym, const std::string& tag, ClockNs now, double price) {
    auto it = acct.positions.find(symbols[sym]);
    if (it == acct.positions.end()) return;
    double qty = 0.0;
    bool buy = false;
    if (direction_short && it->second.is_short()) {
      qty = std::abs(it->second.quantity);
      buy = true;  // 平空 = 买入
    } else {
      qty = it->second.available;
      buy = false;
    }
    if (qty <= 0 || price <= 0) return;
    submit_order(sym, buy, qty, true, price, tag, now);
  }

  void close_pos(size_t sym, const std::string& tag, ClockNs now, double fraction = 1.0) {
    auto it = acct.positions.find(symbols[sym]);
    if (it == acct.positions.end()) return;
    if (direction_short && it->second.is_short()) {
      // 做空模式：退出信号变成买入平空（空头 available = quantity，为负）
      double short_abs = std::abs(it->second.quantity);
      if (short_abs <= 0) return;
      double qty = fraction >= 1.0 ? short_abs : round_lot(short_abs * fraction, sym);
      if (qty <= 0) return;
      submit_order(sym, true, qty, false, 0.0, tag, now);
      return;
    }
    double available = it->second.available;
    if (available <= 0) return;
    double qty = fraction >= 1.0 ? available : round_lot(available * fraction, sym);
    if (qty <= 0) return;
    submit_order(sym, false, qty, false, 0.0, tag, now);
  }

  void order_target_percent(size_t sym, double target, const std::string& tag, ClockNs now) {
    double price = price_now(sym, cursor_of(sym));
    if (price <= 0) return;
    if (direction_short) {
      // 做空模式：target 是空头敞口占权益的目标比例
      double target_value = acct.equity() * target;
      auto it = acct.positions.find(symbols[sym]);
      double short_abs = 0.0;
      if (it != acct.positions.end() && it->second.is_short())
        short_abs = std::abs(it->second.market_value());
      double diff = target_value - short_abs;
      if (std::abs(diff) < kRebalanceMinAmount) return;
      if (diff > 0) {
        double qty = round_lot(diff / price, sym);
        if (qty > 0) submit_order(sym, false, qty, false, 0.0, tag, now);
      } else {
        double qty = round_lot(std::abs(diff) / price, sym);
        if (it != acct.positions.end()) qty = std::min(qty, std::abs(it->second.quantity));
        if (qty > 0) submit_order(sym, true, qty, false, 0.0, tag, now);
      }
      return;
    }
    double target_value = acct.equity() * target;
    auto it = acct.positions.find(symbols[sym]);
    double mv = it != acct.positions.end() ? it->second.market_value() : 0.0;
    double diff = target_value - mv;
    if (std::abs(diff) < kRebalanceMinAmount) return;  // 与 Python REBALANCE_MIN_AMOUNT 一致
    if (diff > 0) {
      double qty = round_lot(diff / price, sym);
      if (qty > 0) submit_order(sym, true, qty, false, 0.0, tag, now);
    } else {
      double qty = round_lot(std::abs(diff) / price, sym);
      auto pit = acct.positions.find(symbols[sym]);
      double available = pit != acct.positions.end() ? pit->second.available : 0.0;
      qty = std::min(qty, available);
      if (qty > 0) submit_order(sym, false, qty, false, 0.0, tag, now);
    }
  }

  // ---- 内置策略 ---- //
  int cursor_of(size_t sym) const { return static_cast<int>(cursor_[sym]); }
  std::vector<size_t> cursor_;

  void ensure_builtin_states() {
    for (size_t s = 0; s < symbols.size(); ++s) {
      const std::string& sym = symbols[s];
      if (kind == StrategyKind::DualMa) {
        dual_fast.emplace(sym, Indicator(Indicator::Kind::SMA, p.fast));
        dual_slow.emplace(sym, Indicator(Indicator::Kind::SMA, p.slow));
      } else if (kind == StrategyKind::RsiReversion) {
        rsi_state.emplace(sym, Indicator(Indicator::Kind::RSI, p.period));
      }
    }
  }

  void update_builtin_states(size_t sym, size_t i) {
    const Columns& c = cols[sym];
    double close = c.close[i];
    double high = c.high[i], low = c.low[i];
    double close_prev = i > 0 ? c.close[i - 1] : NAN_;
    const std::string& sym_name = symbols[sym];
    if (kind == StrategyKind::DualMa) {
      dual_fast.at(sym_name).update(close, high, low, close, close_prev);
      dual_slow.at(sym_name).update(close, high, low, close, close_prev);
    } else if (kind == StrategyKind::RsiReversion) {
      rsi_state.at(sym_name).update(close, high, low, close, close_prev);
    }
  }

  // 内置策略逻辑（严格对应 Python on_bar/on_bars）
  void run_builtin(const std::vector<size_t>& bar_syms, const std::vector<size_t>& bar_idx, ClockNs now) {
    // bar_syms 与 bar_idx 是**并行数组**：位置 k 上是「标的 s 在本时刻的 bar 序号」。
    // 必须按位置 k 取 bar_idx[k]，不能写 bar_idx[s] —— s 是标的索引，两者只在
    // s == k 时碰巧相等。单标的回测 s 恒为 0，错误被完全掩盖；一旦跑多标的，
    // 第二个标的会读到第一个标的的 bar 位置，指标与撮合全错位。
    if (kind == StrategyKind::DualMa) {
      for (size_t k = 0; k < bar_syms.size(); ++k) dual_ma_on_bar(bar_syms[k], bar_idx[k], now);
    } else if (kind == StrategyKind::RsiReversion) {
      for (size_t k = 0; k < bar_syms.size(); ++k) rsi_on_bar(bar_syms[k], bar_idx[k], now);
    } else if (kind == StrategyKind::BuyHold) {
      buy_hold_on_bars(bar_syms, bar_idx, now);
    } else if (kind == StrategyKind::MomentumRotation) {
      momentum_on_bars(bar_syms, bar_idx, now);
    }
  }

  void dual_ma_on_bar(size_t sym, size_t i, ClockNs now) {
    const std::string& sym_name = symbols[sym];
    if (cursor_[sym] + 1 < static_cast<size_t>(p.slow) + 2) return;  // len(history) < need
    double fast = dual_fast.at(sym_name).value();
    double slow = dual_slow.at(sym_name).value();
    double fast_prev = dual_fast.at(sym_name).previous();
    double slow_prev = dual_slow.at(sym_name).previous();
    double signal = 0.0;
    if (!is_nan(fast) && !is_nan(slow) && !is_nan(fast_prev) && !is_nan(slow_prev)) {
      double diff = fast - slow, prev = fast_prev - slow_prev;
      if (diff > 0 && prev <= 0) signal = 1.0;
      else if (diff < 0 && prev >= 0) signal = -1.0;
    }
    auto it = acct.positions.find(sym_name);
    bool flat = it == acct.positions.end() || it->second.flat();
    double available = it != acct.positions.end() ? it->second.available : 0.0;
    if (has_open_order(sym)) return;

    // 多个退出规则 → 唯一动作（与 apply_exit 相同的优先级：止损100 / 止盈80 / 信号50）
    int action = 0;  // 0=hold 1=stop 2=tp 3=signal
    double close = cols[sym].close[i];
    if (!flat && (direction_short || available > 0)) {
      double cost = it->second.avg_cost;
      if (cost > 0) {
        // 空头盈亏方向相反：价格跌 → 盈利
        double pnl = direction_short ? 1.0 - close / cost : close / cost - 1.0;
        if (p.stop_loss > 0 && pnl <= -p.stop_loss) action = 1;
        if (p.take_profit > 0 && pnl >= p.take_profit && action == 0) action = 2;
      }
    }
    if (signal < 0 && !flat && action == 0) action = 3;
    if (action != 0) {
      close_pos(sym, action == 1 ? "stop_loss" : (action == 2 ? "take_profit" : "signal"), now);
      return;
    }
    if (signal > 0 && flat) {
      buy_percent(sym, p.position_pct, "golden_cross", now);
    }
  }

  void rsi_on_bar(size_t sym, size_t i, ClockNs now) {
    const std::string& sym_name = symbols[sym];
    if (cursor_[sym] + 1 < static_cast<size_t>(p.period) + 5) return;
    double current = rsi_state.at(sym_name).value();
    if (is_nan(current)) return;
    auto it = acct.positions.find(sym_name);
    bool flat = it == acct.positions.end() || it->second.flat();
    double available = it != acct.positions.end() ? it->second.available : 0.0;
    if (has_open_order(sym)) return;
    if (!flat && (direction_short || available > 0)) {
      double cost = it->second.avg_cost;
      double pnl =
          direction_short ? 1.0 - cols[sym].close[i] / cost : cols[sym].close[i] / cost - 1.0;
      if (cost > 0 && p.stop_loss > 0 && pnl <= -p.stop_loss) {
        close_pos(sym, "stop_loss", now);
        return;
      }
    }
    if (current <= p.oversold && flat) {
      buy_percent(sym, p.position_pct, "rsi_oversold", now);
    } else if (current >= p.overbought && !flat) {
      close_pos(sym, "rsi_overbought", now);
    }
  }

  void buy_hold_on_bars(const std::vector<size_t>& bar_syms, const std::vector<size_t>& bar_idx, ClockNs now) {
    if (bar_syms.empty()) return;
    double weight = 1.0 / static_cast<double>(bar_syms.size());
    double max_weight = p.position_pct != 0.0 ? p.position_pct : 1.0;
    for (size_t s : bar_syms) {
      auto it = acct.positions.find(symbols[s]);
      bool flat = it == acct.positions.end() || it->second.flat();
      if (flat && !has_open_order(s)) {
        buy_percent(s, std::min(weight, max_weight) * 0.98, "buy_hold", now);
      }
    }
  }

  void momentum_on_bars(const std::vector<size_t>& bar_syms, const std::vector<size_t>& bar_idx, ClockNs now) {
    for (size_t s : bar_syms)
      if (cursor_[s] + 1 < static_cast<size_t>(p.lookback) + 1) return;
    // day_index / last_rebalance_day 存的是 **bar 序号**（名字是历史包袱）。
    // 参数 rebalance_days 的单位是交易日，必须先乘 bars_per_day 换算成 bar 数，
    // 否则 1m 加密下 rebalance_days=5 会变成「每 5 分钟调仓」，与字面差 1440 倍。
    int day_index = static_cast<int>(cursor_[bar_syms[0]]);
    if (last_rebalance_day.has_value() && day_index - *last_rebalance_day < p.rebalance_bars) return;
    last_rebalance_day = day_index;

    // bar_idx 与 bar_syms 是**并行数组**（位置 k 一一对应），不能拿标的索引 s
    // 去索引 bar_idx —— 那只在 s == k 时碰巧正确。单标的下 s 恒为 0 时无事，
    // 但混合标的（如 600519 + 000001）会让第二个标的取到别人的 bar 位置，
    // 动量算错甚至越界。这曾导致轮动策略在单标的回测里恒零成交。
    std::vector<std::pair<size_t, double>> scores;
    for (size_t k = 0; k < bar_syms.size(); ++k) {
      size_t s = bar_syms[k];
      size_t i = bar_idx[k];
      if (i < static_cast<size_t>(p.lookback)) continue;
      double momentum = cols[s].close[i] / cols[s].close[i - p.lookback] - 1.0;
      scores.emplace_back(s, momentum);
    }
    std::stable_sort(scores.begin(), scores.end(),
                     [](auto& a, auto& b) { return a.second > b.second; });
    std::vector<size_t> top;
    for (auto& [s, m] : scores) {
      if (m >= p.min_momentum) top.push_back(s);
      if (static_cast<int>(top.size()) >= p.top_k) break;
    }
    double weight = top.empty() ? 0.0 : p.position_pct / static_cast<double>(top.size());
    for (size_t s : bar_syms) {
      bool selected = std::find(top.begin(), top.end(), s) != top.end();
      auto it = acct.positions.find(symbols[s]);
      bool flat = it == acct.positions.end() || it->second.flat();
      if (!selected && !flat && !has_open_order(s)) close_pos(s, "rotation_out", now);
    }
    for (size_t s : top) {
      if (!has_open_order(s)) order_target_percent(s, weight, "rotation_in", now);
    }
  }

  // 拼装策略
  void run_custom(const std::vector<size_t>& bar_syms, const std::vector<size_t>& bar_idx, ClockNs now) {
    for (size_t k = 0; k < bar_syms.size(); ++k) {
      size_t s = bar_syms[k];
      size_t i = bar_idx[k];
      // 与 Python _on_symbol 语义对齐：在途委托期间不再评估（市价单次日成交）
      if (has_open_order(s)) continue;
      // warmup：与 Python spec_lookback 对齐（lookback + 2 行历史才评估）
      size_t min_rows = static_cast<size_t>(p.spec.lookback) + 2;
      if (i + 1 < min_rows) continue;
      if (!spec_states[s].has_value()) spec_states[s].emplace(p.spec);
      // 窗口重喂：与 Python history(n) 滑窗口径一致（ewm 类指标需要全窗口重算）
      spec_states[s]->reset();
      size_t begin = i - min_rows + 1;
      std::pair<bool, bool> sig{false, false};
      for (size_t k = begin; k <= i; ++k) sig = spec_states[s]->step(k, cols[s]);
      auto [entry, exit] = sig;
      const std::string& sym_name = symbols[s];
      auto it = acct.positions.find(sym_name);
      bool flat = it == acct.positions.end() || it->second.flat();
      double available = it != acct.positions.end() ? it->second.available : 0.0;
      if (has_open_order(s)) continue;

      if (!flat && (direction_short || available > 0) && it->second.avg_cost > 0) {
        // 盘中触发：用当日 low/high 判断条件价是否被穿越，而不是收盘价。
        //
        // 收盘价判断等于「一天只看一次」，那一天盘中的跌幅完全吃不到。实测
        // 2026-11-05 NVDA 单日 −9.26%，其中开盘缺口只占 −2.03%，其余
        // −7.38% 全在盘中 —— 收盘才反应等于已经跌完。
        //
        // 成交价：开盘价已越过条件价时按开盘价（跳空成交不到条件价），
        // 否则按条件价。方向不同的"保守"取法见 resolve_exit_price()。
        if (p.spec.stop_loss > 0) {
          const double stop_price = it->second.avg_cost * (1.0 - p.spec.stop_loss);
          const bool crossed =
              direction_short ? cols[s].high[i] >= stop_price : cols[s].low[i] <= stop_price;
          if (crossed) {
            close_pos_at(s, "stop_loss", now, exit_fill_price(cols[s].open[i], stop_price, true));
            continue;
          }
        }
        if (p.spec.take_profit > 0) {
          const double tp_price = it->second.avg_cost * (1.0 + p.spec.take_profit);
          const bool crossed =
              direction_short ? cols[s].low[i] <= tp_price : cols[s].high[i] >= tp_price;
          if (crossed) {
            close_pos_at(s, "take_profit", now,
                         exit_fill_price(cols[s].open[i], tp_price, false));
            continue;
          }
        }
      }
      if (flat) {
        // 事件窗口内减仓：乘数作用在目标仓位上（与 Python _target_percent 对齐）
        if (entry) {
          const double scale = scale_at(s, i);
          if (scale < 1.0) {
            log_at(now, "info",
                   sym_name + " 事件窗口减仓：目标仓位 " +
                       std::to_string(static_cast<int>(p.spec.position_pct * 100)) + "% -> " +
                       std::to_string(static_cast<int>(p.spec.position_pct * scale * 100)) + "%");
          }
          buy_percent(s, p.spec.position_pct * scale, "entry", now);
        }
      } else if (direction_short || available > 0) {
        if (exit) close_pos(s, "exit", now);
      }
    }
  }

};

struct Snapshot {
  ClockNs dt_ns;
  double cash, frozen_cash, market_value, total_equity, realized_pnl, unrealized, total_fees;
  int position_count;
  double total_carry = 0.0;
};

}  // namespace

py::dict run_backtest_native(
    std::vector<std::string> symbols, std::string bar_interval, int64_t start_ns, int64_t end_ns,
    double initial_cash, double risk_free_rate, std::map<std::string, double> cost_dict,
    bool stamp_both_sides, double volume_limit_pct, py::list risk_rules, std::string strategy_id,
    py::dict params,
    std::vector<py::array_t<int64_t, py::array::c_style | py::array::forcecast>> dates,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> opens,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> highs,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> lows,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> closes,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> volumes,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> amounts,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> prev_closes,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> limit_ups,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> limit_downs,
    std::vector<std::map<std::string, py::array_t<double, py::array::c_style | py::array::forcecast>>> extras,
    py::function progress, int max_order_age_days, std::string direction,
    int64_t data_start_ns,
    std::vector<py::array_t<double, py::array::c_style | py::array::forcecast>> position_scales) {
  StrategyKind kind = strategy_kind(strategy_id);
  CostModel cost = cost_from_dict(cost_dict, stamp_both_sides);

  Engine eng(symbols, initial_cash, cost, volume_limit_pct, kind, max_order_age_days);
  eng.strategy_name = strategy_id;
  // start_ns 是「允许交易的起点」；data_start_ns 是喂进来的第一根 bar 的时刻。
  // 两者之间有差 = 指标预热段：只加热指标状态，不下单、不记快照。
  // data_start_ns 缺省（0）时视为没有预热，与旧行为一致。
  const int64_t eff_data_start_ns = data_start_ns > 0 ? data_start_ns : start_ns;
  eng.trade_start_ns = start_ns;
  eng.direction_short = (direction == "short");
  // 参数
  auto getf = [&](const char* k, double def) {
    if (params.contains(k) && !params[k].is_none()) return py::cast<double>(params[k]);
    return def;
  };
  auto geti = [&](const char* k, int def) {
    if (params.contains(k) && !params[k].is_none()) return static_cast<int>(py::cast<double>(params[k]));
    return def;
  };
  // 各策略的 ParamSpec 默认值（与 Python 内置策略一一对应）
  if (kind == StrategyKind::DualMa) {
    eng.p = {10, 30, 14, 20, 1, 5, 0.95, 0.08, 0.0, 30.0, 70.0, -1.0};
  } else if (kind == StrategyKind::RsiReversion) {
    eng.p = {10, 30, 14, 20, 1, 5, 0.90, 0.10, 0.0, 30.0, 70.0, -1.0};
  } else if (kind == StrategyKind::MomentumRotation) {
    eng.p = {10, 30, 14, 20, 1, 5, 0.95, 0.08, 0.0, 30.0, 70.0, -1.0};
  } else if (kind == StrategyKind::BuyHold) {
    eng.p = {10, 30, 14, 20, 1, 0, 1.00, 0.08, 0.0, 30.0, 70.0, -1.0};
  } else {
    eng.p = {10, 30, 14, 20, 1, 5, 0.95, 0.08, 0.0, 30.0, 70.0, -1.0};
  }
  eng.p.fast = geti("fast", eng.p.fast);
  eng.p.slow = geti("slow", eng.p.slow);
  eng.p.period = geti("period", eng.p.period);
  eng.p.lookback = geti("lookback", eng.p.lookback);
  eng.p.top_k = geti("top_k", eng.p.top_k);
  eng.p.rebalance_days = geti("rebalance_days", eng.p.rebalance_days);
  // 时间语义只在 Python 侧维护：bars_per_day 由 market + bar_interval 算好后传入，
  // C++ 这里只做一次乘法（与 position_scales 的预计算同一模式）。日线恒为 1，
  // 既有回测基线不受影响；缺省 1 保证直接调用 C++ 时按日线语义安全退化。
  int bars_per_day = 1;
  if (params.contains("bars_per_day") && !params["bars_per_day"].is_none())
    bars_per_day = std::max(1, static_cast<int>(py::cast<double>(params["bars_per_day"])));
  eng.p.rebalance_bars = std::max(1, eng.p.rebalance_days * bars_per_day);
  eng.p.position_pct = getf("position_pct", eng.p.position_pct);
  eng.p.stop_loss = getf("stop_loss", eng.p.stop_loss);
  eng.p.take_profit = getf("take_profit", eng.p.take_profit);
  eng.p.oversold = getf("oversold", eng.p.oversold);
  eng.p.overbought = getf("overbought", eng.p.overbought);
  eng.p.min_momentum = getf("min_momentum", eng.p.min_momentum);
  if (params.contains("spec") && !params["spec"].is_none())
    eng.p.spec = compile_spec_py(py::cast<py::dict>(params["spec"]));
  eng.spec_states.resize(symbols.size());

  // 事件窗口仓位缩放（逐 bar，由 Python 侧按 market_calendar 预计算）
  //
  // 为什么不在 C++ 里算：窗口判定需要「bar 时间戳 → 含收盘时刻的绝对时刻 → 市场时区」，
  // 这套语义只在 quant/core/market_calendar.py 维护一份。在 C++ 里复制一遍等于
  // 制造第二个时间口径，两边迟早漂移。这里只做 O(1) 查表。
  //
  // 语义与 strategy/custom.py::_target_percent 一致：缩放因子乘在目标仓位上。
  eng.scales.resize(symbols.size());
  for (size_t s = 0; s < symbols.size() && s < position_scales.size(); ++s) {
    const auto& arr = position_scales[s];
    if (arr.size() == 0) continue;
    eng.scales[s].assign(arr.data(), arr.data() + arr.size());
  }

  // 数据
  eng.cols.resize(symbols.size());
  eng.cursor_.assign(symbols.size(), 0);
  std::vector<std::vector<int64_t>> date_s(symbols.size());
  for (size_t s = 0; s < symbols.size(); ++s) {
    Columns& c = eng.cols[s];
    auto rd = [](py::array_t<double> a) -> const double* {
      if (a.size() == 0) return nullptr;
      return a.data();
    };
    c.n = dates[s].size();
    date_s[s].resize(c.n);
    for (size_t i = 0; i < c.n; ++i) date_s[s][i] = dates[s].data()[i];
    c.open = rd(opens[s]);
    c.high = rd(highs[s]);
    c.low = rd(lows[s]);
    c.close = rd(closes[s]);
    c.volume = rd(volumes[s]);
    c.amount = rd(amounts[s]);
    c.prev_close = rd(prev_closes[s]);
    c.limit_up = limit_ups[s].size() ? rd(limit_ups[s]) : nullptr;
    c.limit_down = limit_downs[s].size() ? rd(limit_downs[s]) : nullptr;
    for (auto& [k, arr] : extras[s]) c.extra[k] = arr.size() ? arr.data() : nullptr;
    eng.rules[s] = rules_for(symbols[s]);
  }

  // 风控规则
  for (auto item : risk_rules) {
    py::dict d = py::cast<py::dict>(item);
    RiskRuleCfg cfg;
    cfg.id = py::cast<std::string>(d["id"]);
    cfg.enabled = d.contains("enabled") ? py::cast<bool>(d["enabled"]) : true;
    if (d.contains("limit") && !d["limit"].is_none()) cfg.p_limit = py::cast<double>(d["limit"]);
    if (d.contains("max_orders") && !d["max_orders"].is_none())
      cfg.p_max_orders = static_cast<int>(py::cast<double>(d["max_orders"]));
    if (d.contains("window_seconds") && !d["window_seconds"].is_none())
      cfg.p_window = py::cast<double>(d["window_seconds"]);
    if (d.contains("symbols") && !d["symbols"].is_none()) {
      for (auto s : py::cast<py::list>(d["symbols"])) cfg.p_symbols.push_back(py::cast<std::string>(s));
    }
    eng.risk.rules.push_back(cfg);
  }

  eng.ensure_builtin_states();

  // 时间戳并集（date 列存的是相对 ns 偏移 + start_ns）
  std::vector<int64_t> all;
  for (auto& v : date_s)
    for (int64_t x : v) all.push_back(x);
  std::sort(all.begin(), all.end());
  all.erase(std::unique(all.begin(), all.end()), all.end());

  std::vector<std::unordered_map<int64_t, size_t>> index_maps(symbols.size());
  for (size_t s = 0; s < symbols.size(); ++s)
    for (size_t i = 0; i < eng.cols[s].n; ++i) index_maps[s][date_s[s][i]] = i;

  size_t total = all.size();
  size_t done = 0;
  int64_t last_day = -1;
  ClockNs last_ns = eff_data_start_ns;
  // 上一次计提持仓费的时刻（0 = 尚未计提过，第一根 bar 只记基准不计费）
  ClockNs last_carry_ns = 0;
  bool has_progress = !progress.is_none();
  auto report = [&](size_t step) {
    if (!has_progress) return;
    if (step % std::max<size_t>(1, total / 200) == 0 || step == total) {
      py::gil_scoped_acquire acquire;
      try {
        progress(static_cast<double>(step) / static_cast<double>(total),
                 std::to_string(step) + "/" + std::to_string(total));
      } catch (const py::error_already_set&) {
      }
    }
  };

  std::vector<Snapshot> snapshots;
  {
    py::gil_scoped_release release;  // 纯 C++ 状态推进，释放 GIL
  for (size_t step = 1; step <= total; ++step) {
    int64_t ts = all[step - 1];
    // 收集本时间戳有数据的标的
    std::vector<size_t> bar_syms, bar_idx;
    for (size_t s = 0; s < symbols.size(); ++s) {
      auto it = index_maps[s].find(ts);
      if (it != index_maps[s].end()) {
        bar_syms.push_back(s);
        bar_idx.push_back(it->second);
      }
    }
    if (bar_syms.empty()) { done++; continue; }

    ClockNs moment_ns = ts;
    last_ns = moment_ns;
    int64_t day = moment_ns / 86400000000000LL;
    if (day != last_day) {
      last_day = day;
      eng.acct.on_new_session();
    }

    // 1) 撮合上一根 bar 的订单 + 重估
    std::vector<BarView> views(bar_syms.size());
    for (size_t k = 0; k < bar_syms.size(); ++k) {
      size_t s = bar_syms[k], i = bar_idx[k];
      const Columns& c = eng.cols[s];
      views[k].symbol = &eng.symbols[s];
      views[k].dt_ns = moment_ns;
      views[k].open = c.open[i];
      views[k].high = c.high[i];
      views[k].low = c.low[i];
      views[k].close = c.close[i];
      views[k].volume = c.volume[i];
      views[k].amount = c.amount[i];
      views[k].prev_close = c.prev_close ? c.prev_close[i] : NAN_;
      views[k].limit_up = c.limit_up ? c.limit_up[i] : NAN_;
      views[k].limit_down = c.limit_down ? c.limit_down[i] : NAN_;
      eng.broker.on_bar(views[k]);
      eng.cursor_[s] = i;
      // 内置指标状态每根 bar 都要更新（即使策略稍后 warmup-return）
      eng.update_builtin_states(s, i);
    }
    // Python step 第 2 步：撮合后再按收盘价重估一遍（覆盖 apply_fill 的成交价 mark）
    for (size_t k = 0; k < bar_syms.size(); ++k) {
      size_t s = bar_syms[k], i = bar_idx[k];
      eng.acct.mark_price(eng.symbols[s], eng.cols[s].close[i]);
    }

    // 1.5) 持仓费（镜像 Python TradingSession._accrue_carry）
    //      按经过的秒数计提，而不是按 bar 数：1m 与 1d 两条路径口径才一致。
    //      放在重估之后、快照之前，权益曲线里才看得到这笔成本。
    if (last_carry_ns != 0) {
      double seconds = static_cast<double>(moment_ns - last_carry_ns) / 1e9;
      if (seconds > 0.0) {
        if (seconds > 366.0 * 86400.0) seconds = 366.0 * 86400.0;
        double carry = 0.0;
        for (auto& kv : eng.acct.positions) {
          const Position& pos = kv.second;
          if (pos.flat()) continue;
          double notional = std::abs(pos.market_value());
          if (notional <= 0.0) continue;
          carry += eng.broker.matcher.cost.carry_cost(pos.quantity > 0.0, notional, seconds);
        }
        if (carry != 0.0) eng.acct.charge_carry(carry);
      }
    }
    last_carry_ns = moment_ns;

    // 2) 重估 + 权益快照（与 Python step 顺序一致）
    //    预热段（ts < start_ns）只算指标、不记快照，否则权益曲线会多出前端
    //    看不到的早期点，收益率基准也跟着错位。
    if (moment_ns >= start_ns) {
      Snapshot snap;
      snap.dt_ns = moment_ns;
      snap.cash = eng.acct.cash;
      snap.frozen_cash = eng.acct.frozen_cash;
      snap.market_value = eng.acct.market_value();
      snap.total_equity = eng.acct.equity();
      snap.realized_pnl = eng.acct.realized_pnl;
      snap.unrealized = eng.acct.unrealized_pnl();
      snap.total_fees = eng.acct.total_fees;
      snap.total_carry = eng.acct.total_carry;
      snap.position_count = eng.acct.holding_count();
      snapshots.push_back(snap);
    }

    // 3) 策略
    if (kind == StrategyKind::CustomRule)
      eng.run_custom(bar_syms, bar_idx, moment_ns);
    else
      eng.run_builtin(bar_syms, bar_idx, moment_ns);

    // 4) 日终（DAY 单过期）
    eng.broker.end_of_day(moment_ns);

    done++;
    report(step);
  }
  }  // gil_scoped_release

  report(total);
  // session.finish()：回测结束时撤销所有未成交挂单（TradingSession.finish）
  for (auto& [id, o] : eng.broker.orders) {
    if (o.is_open()) {
      o.status = "cancelled";
      o.reason = "回测结束";
      o.updated_ns = last_ns;
      if (o.frozen_cash != 0.0) {
        eng.acct.unfreeze(o.frozen_cash);
        o.frozen_cash = 0.0;
      }
    }
  }

  // ---- 结果组装 ---- //
  py::list equity;
  for (const auto& s : snapshots) {
    double total_return = initial_cash > 0 ? s.total_equity / initial_cash - 1.0 : 0.0;
    double cash_ratio = s.total_equity > 0 ? s.cash / s.total_equity : 0.0;
    py::dict d;
    d["dt"] = iso_from_ns(s.dt_ns);
    d["cash"] = py_round(s.cash, 2);
    d["frozen_cash"] = py_round(s.frozen_cash, 2);
    d["market_value"] = py_round(s.market_value, 2);
    d["total_equity"] = py_round(s.total_equity, 2);
    d["initial_cash"] = py_round(initial_cash, 2);
    d["realized_pnl"] = py_round(s.realized_pnl, 2);
    d["unrealized_pnl"] = py_round(s.unrealized, 2);
    d["total_fees"] = py_round(s.total_fees, 2);
    d["total_carry"] = py_round(s.total_carry, 2);
    d["total_return"] = py_round(total_return, 6);
    d["cash_ratio"] = py_round(cash_ratio, 6);
    d["position_ratio"] = py_round(1.0 - cash_ratio, 6);
    d["position_count"] = s.position_count;
    equity.append(d);
  }

  py::list trades;
  for (const auto& f : eng.broker.fills) {
    py::dict d;
    double gross = std::abs(f.price * f.quantity);
    d["id"] = f.id;
    d["order_id"] = f.order_id;
    d["symbol"] = f.symbol;
    d["side"] = f.buy ? "buy" : "sell";
    d["quantity"] = f.quantity;
    d["price"] = py_round(f.price, 4);
    d["gross"] = py_round(gross, 4);
    py::dict fees;
    fees["commission"] = py_round(f.fees.commission, 4);
    fees["stamp_tax"] = py_round(f.fees.stamp_tax, 4);
    fees["transfer_fee"] = py_round(f.fees.transfer_fee, 4);
    fees["slippage"] = py_round(f.fees.slippage, 4);
    fees["total"] = py_round(f.fees.total(), 4);
    d["fees"] = fees;
    d["cash_flow"] = py_round((f.buy ? -1.0 : 1.0) * gross - f.fees.total(), 4);
    d["realized_pnl"] = py_round(f.realized_pnl, 4);
    d["dt"] = iso_from_ns(f.dt_ns);
    d["strategy"] = f.strategy;
    d["tag"] = f.tag;
    trades.append(d);
  }

  py::list orders;
  for (const auto& [id, o] : eng.broker.orders) {
    py::dict d;
    d["id"] = o.id;
    d["symbol"] = o.symbol;
    d["side"] = o.buy ? "buy" : "sell";
    d["quantity"] = o.quantity;
    d["order_type"] = o.is_limit ? "limit" : "market";
    d["limit_price"] = o.is_limit ? py::cast<py::object>(py::float_(o.limit_price)) : py::none();
    d["tif"] = o.tif_day ? "DAY" : "GTC";
    d["status"] = o.status;
    d["filled_quantity"] = o.filled_quantity;
    d["avg_fill_price"] = py_round(o.avg_fill_price, 4);
    py::dict fees;
    fees["commission"] = py_round(o.fees.commission, 4);
    fees["stamp_tax"] = py_round(o.fees.stamp_tax, 4);
    fees["transfer_fee"] = py_round(o.fees.transfer_fee, 4);
    fees["slippage"] = py_round(o.fees.slippage, 4);
    fees["total"] = py_round(o.fees.total(), 4);
    d["fees"] = fees;
    d["created_at"] = iso_from_ns(o.created_ns);
    d["submitted_at"] = o.submitted_ns ? py::cast<py::object>(py::str(iso_from_ns(o.submitted_ns))) : py::none();
    d["updated_at"] = o.updated_ns ? py::cast<py::object>(py::str(iso_from_ns(o.updated_ns))) : py::none();
    d["strategy"] = o.strategy;
    d["tag"] = o.tag;
    d["reason"] = o.reason;
    py::dict meta;
    if (o.frozen_cash != 0.0) meta["frozen_cash"] = o.frozen_cash;
    if (o.has_frozen_qty) meta["frozen_qty"] = o.remaining();
    if (!o.last_block.empty()) {
      meta["last_block"] = o.last_block;
      meta["last_block_detail"] = o.last_block_detail;
    }
    d["meta"] = meta;
    orders.append(d);
  }

  py::list positions;
  for (const auto& [sym, pos] : eng.acct.positions) {
    if (pos.flat()) continue;
    py::dict d;
    double mv = pos.market_value();
    double cost_value = pos.cost_value();
    d["symbol"] = sym;
    d["quantity"] = pos.quantity;
    d["available"] = pos.available;
    d["direction"] = pos.is_short() ? "short" : "long";
    d["avg_cost"] = py_round(pos.avg_cost, 4);
    d["last_price"] = py_round(pos.last_price, 4);
    d["cost_value"] = py_round(cost_value, 2);
    d["market_value"] = py_round(mv, 2);
    d["unrealized_pnl"] = py_round(mv - cost_value, 2);
    // 分母取绝对值：空头 cost_value 为负，直接除会把盈亏符号翻反（与 Python 口径一致）
    d["unrealized_pct"] = py_round(cost_value != 0 ? (mv - cost_value) / std::abs(cost_value) : 0.0, 6);
    d["realized_pnl"] = py_round(pos.realized_pnl, 2);
    d["total_pnl"] = py_round(pos.realized_pnl + (mv - cost_value), 2);
    d["opened_at"] = pos.opened_ns ? py::cast<py::object>(py::str(iso_from_ns(pos.opened_ns))) : py::none();
    positions.append(d);
  }

  py::dict out;
  out["status"] = "finished";
  out["equity_curve"] = equity;
  out["trades"] = trades;
  out["orders"] = orders;
  out["positions"] = positions;
  out["steps"] = static_cast<uint64_t>(total);
  // 导出引擎日志。此前恒为空列表，导致 C++ 路径下所有引擎侧提示被静默丢弃
  // （事件窗口减仓、风控拒单等），结果里看不到任何痕迹，排查时容易
  // 误判成"策略没执行"。格式与 Python 侧一致：{ts, level, message}。
  {
    py::list logs;
    for (const auto& line : eng.logs) {
      py::dict item;
      item["ts"] = py::str(line.ts);
      item["level"] = py::str(line.level);
      item["message"] = py::str(line.message);
      logs.append(item);
    }
    out["logs"] = logs;
  }
  return out;
}

}  // namespace qcore
