"""多因子选股组合回测：把 IC 检验过的因子拼成一个可交易组合。

不是单元测试，是研究脚本。回答三个问题：
1. 把 10 个 IC 显著的因子等权拼起来，top-N 等权、周频换仓，扣真实费用后
   还剩多少超额？
2. 换手和费用吃掉多少？组合对市值/流动性的暴露有多深？
3. 剔掉规模与流动性因子（换成可投资性过滤）之后，超额还活着吗？

用法（必须带内存约束，同 factor ic）：
    cd backend && MALLOC_ARENA_MAX=2 ../.venv/bin/python \
        ../scripts/factor_strategy.py [--top-n 100 --min-amount-wan 3000]

输出：outputs/factor_strategy.html（报告）+ stdout 摘要。

口径说明
--------
- 前瞻收益用 factor 引擎的 forward_returns，**只有评估用**，组合按
  「t 日收盘打分 → t+h 收盘结算」持有，与 IC 同一假设。
- 退市/停牌期间 fwd 为 NaN 的持仓按 0 收益冻结（卖不出去，不是消失），
  这是保守口径；股票池本身来自本地缓存，退市股覆盖不全，存在残余
  幸存者偏差——策略与基准同偏差，**看相对差值，不看绝对收益**。
- 费用：买 0.13%（佣金万 2.5 + 滑点 0.1%），卖 0.18%（佣金 + 印花税
  0.05% + 滑点 0.1%）。按换手双边计提。冲击成本未建模（见报告 caveat）。
"""

from __future__ import annotations

import argparse
import gc
import sys
from datetime import date, timedelta
from pathlib import Path

# 让脚本在 repo 任意位置都能 import quant（backend 在 sys.path 之外时）
_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import numpy as np  # noqa: E402 - sys.path 注入必须在 import quant 之前
import pandas as pd  # noqa: E402

# 实测方向（36 因子全市场 IC）：拼组合用经验证的方向，不用注册表的先验——
# amihud_20 的先验就是错的（标 -1，实测 +0.060）。
# (name, sign)  sign=+1 表示因子值越大越好
DEFAULT_COMPOSITE: list[tuple[str, int]] = [
    ("max_ret_20", -1),
    ("vol_20", -1),
    ("mom_60", -1),
    ("amihud_20", +1),
    ("bp_pb", +1),
    ("sp_ttm", +1),
    ("ep_ttm", +1),
    ("cfp", +1),
    ("turnover_real_20", -1),
    ("ln_mcap", -1),
    ("accrual_deep", -1),
]

# 剔掉规模与纯流动性因子后的「可投资版」：剩下的都是价格行为 + 估值 + 应计，
# 不再押注小市值与低流动性，配合更高的成交额门槛。
TRADABLE_COMPOSITE: list[tuple[str, int]] = [
    ("max_ret_20", -1),
    ("vol_20", -1),
    ("mom_60", -1),
    ("bp_pb", +1),
    ("sp_ttm", +1),
    ("ep_ttm", +1),
    ("cfp", +1),
    ("accrual_deep", -1),
]


# --------------------------------------------------------------------------- #
# 数据准备：与 `quant factor ic` 完全同一条链路
# --------------------------------------------------------------------------- #
def build_factor_context(start: date, end: date, rebalance: int):
    from quant.config import get_settings
    from quant.data.fundamental_store import FundamentalStore
    from quant.data.universe import cached_symbols, load_prices
    from quant.factors.engine import build_context
    from quant.server.context import build_data_service

    fund = FundamentalStore()
    service = build_data_service(get_settings())
    symbols = cached_symbols(service.store)
    if not symbols:
        print("本地没有行情缓存。先跑 `quant data prices`。", file=sys.stderr)
        sys.exit(2)

    from quant.data.amount_store import AmountStore

    amount_cov = AmountStore().coverage()
    prices, stat = load_prices(
        service.store,
        symbols,
        start,
        end,
        amount_store=AmountStore() if amount_cov["rows"] else None,
    )
    print(f"行情：{stat['loaded']}/{stat['symbols']} 只可用，缺缓存 {stat['missing']}，样本不足 {stat['thin']}")
    if len(prices) == 0:
        print("没有可用行情。", file=sys.stderr)
        sys.exit(2)

    trade_dates = pd.DatetimeIndex(sorted(prices["date"].unique()))
    rebalance_dates = trade_dates[:: max(1, rebalance)]

    fund_panel = (
        fund.panel(rebalance_dates, columns=["eps", "bps", "roe", "ocfps", "gross_margin", "revenue_yoy", "net_profit_yoy"])
        if len(fund.load())
        else pd.DataFrame()
    )
    from quant.data.financial_store import FinancialStore

    fin_store = FinancialStore(announce_source=None)
    deep_panel = pd.DataFrame()
    if len(fin_store.load()):
        deep = fin_store.panel(
            rebalance_dates,
            columns=[
                "roa",
                "roe_deep",
                "net_margin",
                "debt_ratio",
                "asset_turnover",
                "ocf_to_profit",
                "accrual_deep",
                "rev_yoy",
                "profit_yoy",
                "equity_growth",
            ],
        )
        if len(deep):
            deep_panel = deep

    from quant.data.valuation_store import ValuationStore

    val_store = ValuationStore()
    val_panel = (
        val_store.panel(
            rebalance_dates,
            columns=["total_shares", "free_shares", "total_mcap", "free_mcap", "pe_ttm", "pb", "ps_ttm", "pcf_ttm"],
        )
        if len(val_store.load())
        else pd.DataFrame()
    )

    ctx = build_context(prices, fund_panel, val_panel, deep=deep_panel)
    del prices, fund_panel, deep_panel, val_panel
    gc.collect()
    return ctx, rebalance_dates


# --------------------------------------------------------------------------- #
# 组合回测核心
# --------------------------------------------------------------------------- #
def backtest(
    score: pd.DataFrame,
    fwd: pd.DataFrame,
    tradable: pd.DataFrame,
    *,
    top_n: int,
    horizon: int,
    cost_buy: float,
    cost_sell: float,
) -> dict:
    """等权 top-N，持有 horizon 天，按换手双边计费。

    :param score: 综合得分矩阵（越大越好）
    :param tradable: 可投资过滤矩阵（True = 当日可买入）
    :param fwd: 前瞻收益矩阵（评估用，见模块 docstring 的口径说明）
    """
    dates = [d for d in score.index if d in fwd.index]
    # 尾部调仓日的前瞻收益残缺（数据终点前 5 天），覆盖不足一半的期次跳过
    dates = [d for d in dates if float(fwd.loc[d].notna().mean()) >= 0.5]

    period_ret_gross: list[float] = []
    period_ret_net: list[float] = []
    bench_ret: list[float] = []
    period_dates: list[pd.Timestamp] = []
    turnover_buy: list[float] = []
    turnover_sell: list[float] = []
    holdings_n: list[int] = []
    prev_set: frozenset[str] = frozenset()

    for t in dates:
        s = score.loc[t]
        row_fwd = fwd.loc[t]
        # 候选只按「当日有分数 + 当日可交易」筛，不看 fwd——按未来有行情筛
        # 属于偷看未来。fwd 缺失（停牌/退市尾段）的持仓按 0 冻结。
        cand = s[s.notna() & tradable.loc[t].fillna(False)]
        if len(cand) < top_n // 2:
            continue

        picked = cand.sort_values(ascending=False).index[:top_n]
        picked_set = frozenset(picked)

        # fwd 缺失（停牌/退市尾段）的持仓按 0 冻结：卖不出去，不是消失。
        r = row_fwd.reindex(picked).fillna(0.0).to_numpy(dtype="float64")
        gross = float(r.mean())

        # 基准：同一过滤下的等权全池（不是全市场，否则比的是过滤的贡献）
        bench_cand = s.index[s.notna() & tradable.loc[t].fillna(False)]
        br = row_fwd.reindex(bench_cand).fillna(0.0).to_numpy(dtype="float64")
        bench = float(br.mean()) if len(br) else 0.0

        kept = len(prev_set & picked_set)
        n_old = len(prev_set)
        tb = (top_n - kept) / top_n if prev_set else 1.0  # 首期全买入
        ts = (n_old - kept) / top_n if prev_set else 0.0
        cost = tb * cost_buy + ts * cost_sell

        period_ret_gross.append(gross)
        period_ret_net.append(gross - cost)
        bench_ret.append(bench)
        period_dates.append(t)
        turnover_buy.append(tb)
        turnover_sell.append(ts)
        holdings_n.append(len(picked))
        prev_set = picked_set

    net = np.array(period_ret_net, dtype="float64")
    gross = np.array(period_ret_gross, dtype="float64")
    bench = np.array(bench_ret, dtype="float64")
    return {
        "dates": period_dates,
        "net": net,
        "gross": gross,
        "bench": bench,
        "turnover_buy": np.array(turnover_buy),
        "turnover_sell": np.array(turnover_sell),
        "holdings_n": holdings_n,
    }


def perf_stats(ret: np.ndarray, dates: list, horizon: int, label: str) -> dict:
    """年化与风险指标。periods_per_year 按 252/horizon 折算。"""
    if len(ret) == 0:
        return {"label": label}
    years = max((dates[-1] - dates[0]).days / 365.25, 1e-9)
    ppy = 252.0 / horizon
    equity = np.cumprod(1.0 + ret)
    total = float(equity[-1] - 1.0)
    cagr = float(equity[-1] ** (1.0 / years) - 1.0)
    vol = float(ret.std(ddof=1) * np.sqrt(ppy))
    sharpe = float(ret.mean() / (ret.std(ddof=1) + 1e-12) * np.sqrt(ppy))
    peak = np.maximum.accumulate(equity)
    dd = equity / peak - 1.0
    maxdd = float(dd.min())
    win = float((ret > 0).mean())
    return {
        "label": label,
        "periods": len(ret),
        "total": total,
        "cagr": cagr,
        "vol": vol,
        "sharpe": sharpe,
        "maxdd": maxdd,
        "win_rate": win,
        "years": years,
    }


def yearly_table(dates: list, net: np.ndarray, bench: np.ndarray, horizon: int) -> list[dict]:
    df = pd.DataFrame({"date": pd.DatetimeIndex(dates), "net": net, "bench": bench})
    df["year"] = df["date"].dt.year
    out = []
    for year, g in df.groupby("year"):
        252.0 / horizon
        out.append(
            {
                "year": int(year),
                "net": float(np.prod(1 + g["net"]) - 1),
                "bench": float(np.prod(1 + g["bench"]) - 1),
                "excess": float(np.prod(1 + g["net"]) - np.prod(1 + g["bench"])),
                "periods": len(g),
            }
        )
    return out


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #
def _svg_equity(dates, curves: dict[str, tuple], width=920, height=320) -> str:
    n = len(dates)
    x0, x1 = 0.0, float(n - 1)
    lo = min(float(v.min()) for _, v, _ in curves.values())
    hi = max(float(v.max()) for _, v, _ in curves.values())
    if hi <= lo:
        hi, lo = 1.0, 0.0
    pad_l, pad_r, pad_t, pad_b = 48.0, 12.0, 14.0, 24.0
    w, h = width - pad_l - pad_r, height - pad_t - pad_b

    def px(i: int) -> float:
        return pad_l + (i - x0) / (x1 - x0) * w

    def py(v: float) -> float:
        return pad_t + (hi - v) / (hi - lo) * h

    lines = []
    for _, (color, vals, dash) in curves.items():
        pts = " ".join(f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(vals))
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        lines.append(
            f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="1.8"{dash_attr} />'
        )
    # 网格与刻度
    grid = []
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        y = py(v)
        grid.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" stroke="#e5e7eb" stroke-width="1" />')
        grid.append(f'<text x="{pad_l - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="11" fill="#6b7280">{v:+.0%}</text>')
    xticks = []
    for i in range(0, n, max(1, n // 8)):
        d = pd.Timestamp(dates[i])
        xticks.append(f'<text x="{px(i):.1f}" y="{height - 6}" text-anchor="middle" font-size="11" fill="#6b7280">{d.strftime("%Y-%m")}</text>')
    legend = []
    lx = pad_l + 4
    for label, (color, _, dash) in curves.items():
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        legend.append(f'<line x1="{lx}" y1="8" x2="{lx + 22}" y2="8" stroke="{color}" stroke-width="2"{dash_attr} />')
        legend.append(f'<text x="{lx + 28}" y="12" font-size="11" fill="#374151">{label}</text>')
        lx += 28 + len(label) * 11 + 18

    return (
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" role="img">'
        + "".join(grid)
        + "".join(xticks)
        + "".join(lines)
        + "".join(legend)
        + "</svg>"
    )


def make_html(payload: dict) -> str:
    css = """
    :root { --ink:#14161a; --muted:#6b7280; --line:#e5e7eb; --bg:#fff; --soft:#f7f8fa;
            --up:#c0392b; --down:#1f8a54; }
    * { box-sizing:border-box; }
    body { margin:0; padding:40px 44px 64px; background:var(--bg); color:var(--ink);
           font:14px/1.65 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif; }
    h1 { font-size:22px; margin:0 0 4px; letter-spacing:.5px; }
    h2 { font-size:15px; margin:40px 0 12px; color:var(--ink);
         border-bottom:1px solid var(--line); padding-bottom:8px; }
    .sub { color:var(--muted); font-size:12.5px; margin-bottom:28px; }
    .cards { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin:20px 0; }
    .card { background:var(--soft); border:1px solid var(--line); border-radius:6px; padding:12px 14px; }
    .card .k { font-size:11.5px; color:var(--muted); }
    .card .v { font-size:19px; font-weight:600; margin-top:2px; }
    .v.up { color:var(--up); } .v.down { color:var(--down); }
    table { border-collapse:collapse; width:100%; font-size:13px; }
    th,td { border-bottom:1px solid var(--line); padding:7px 10px; text-align:right; }
    th { color:var(--muted); font-weight:500; font-size:12px; }
    td:first-child, th:first-child { text-align:left; }
    .pos { color:var(--up); } .neg { color:var(--down); }
    .note { background:var(--soft); border-left:3px solid var(--muted); padding:12px 16px;
            font-size:12.5px; color:#374151; margin-top:14px; }
    """

    s = payload["stats"]
    by_year = payload["yearly"]

    def pct(x: float | None) -> str:
        return "—" if x is None else f"{x:+.1%}"

    def num(x: float | None, d: int = 2) -> str:
        return "—" if x is None else f"{x:.{d}f}"

    def cls(x: float | None) -> str:
        if x is None:
            return ""
        return "pos" if x > 0 else "neg"

    cards = "".join(
        f'<div class="card"><div class="k">{k}</div><div class="v {cls(v)}">{fmt(v)}</div></div>'
        for k, v, fmt in [
            ("累计收益", s["total"], lambda x: pct(x)),
            ("年化收益", s["cagr"], lambda x: pct(x)),
            ("Sharpe（费后）", s["sharpe"], lambda x: num(x)),
            ("最大回撤", s["maxdd"], lambda x: pct(x)),
        ]
    )

    bench = payload["bench_stats"]
    compare_rows = "".join(
        f"<tr><td>{row['label']}</td><td class='{cls(row['total'])}'>{pct(row['total'])}</td>"
        f"<td class='{cls(row['cagr'])}'>{pct(row['cagr'])}</td><td>{num(row['sharpe'])}</td>"
        f"<td class='{cls(row['maxdd'])}'>{pct(row['maxdd'])}</td><td>{num(row['turnover'],0) if row.get('turnover') is not None else '—'}</td>"
        f"<td>{pct(row.get('excess'))}</td></tr>"
        for row in payload["compare"]
    )

    yearly_rows = "".join(
        f"<tr><td>{r['year']}</td><td class='{cls(r['net'])}'>{pct(r['net'])}</td>"
        f"<td class='{cls(r['bench'])}'>{pct(r['bench'])}</td>"
        f"<td class='{cls(r['excess'])}'>{pct(r['excess'])}</td><td>{r['periods']}</td></tr>"
        for r in by_year
    )

    robust_rows = "".join(
        f"<tr><td>Top {r['n']}</td><td class='{cls(r['total'])}'>{pct(r['total'])}</td>"
        f"<td class='{cls(r['cagr'])}'>{pct(r['cagr'])}</td><td>{num(r['sharpe'])}</td>"
        f"<td class='{cls(r['maxdd'])}'>{pct(r['maxdd'])}</td><td>{num(r['turnover'],0)}%</td></tr>"
        for r in payload["robustness"]
    )

    factors_li = "".join(
        f"<li><code>{name}</code>（{'+' if sg > 0 else '−'}）</li>" for name, sg in payload["factors"]
    )

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>多因子选股组合回测 · {payload['title']}</title>
<style>{css}</style></head><body>
<h1>多因子选股组合回测</h1>
<div class="sub">{payload['title']} · {payload['params']} · 生成于 {payload['generated']}</div>

<h2>费后表现（主配置）</h2>
<div class="cards">{cards}</div>
{_svg_equity(payload["dates"], payload["curves"])}

<h2>对照组</h2>
<table>
<tr><th>组合</th><th>累计</th><th>年化</th><th>Sharpe</th><th>最大回撤</th><th>单期换手</th><th>超额（累计）</th></tr>
{compare_rows}
</table>

<h2>分年收益</h2>
<table>
<tr><th>年份</th><th>策略（费后）</th><th>基准（等权池）</th><th>超额</th><th>期数</th></tr>
{yearly_rows}
</table>

<h2>持仓数量稳健性</h2>
<table>
<tr><th>配置</th><th>累计</th><th>年化</th><th>Sharpe</th><th>最大回撤</th><th>单期买入换手</th></tr>
{robust_rows}
</table>

<h2>组合因子构成（等权，截面分位拼分）</h2>
<ul style="columns:2;font-size:13px">{factors_li}</ul>

<div class="note">
<b>口径与限制</b>
<br>· 前瞻收益按 t 收盘打分、t+{payload['horizon']} 收盘结算；停牌/退市尾段持仓按 0 冻结。
<br>· 费用：买 {pct(payload['cost_buy'])} / 卖 {pct(payload['cost_sell'])}，含佣金、印花税、滑点各 0.1%；<b>冲击成本未建模</b>——
资金量大时低流动性持仓的真实成本远高于此，min-amount 过滤只是缓解不是消除。
<br>· 股票池来自本地行情缓存，退市股覆盖不全，<b>存在残余幸存者偏差</b>：绝对收益偏乐观，
策略与基准同偏差，应看相对超额。
<br>· 基准是同一过滤下的等权全池（含费前）；分年超额 = 复利差。
<br>· {bench['label']}：累计 {pct(bench['total'])}，年化 {pct(bench['cagr'])}，最大回撤 {pct(bench['maxdd'])}。
</div>
</body></html>"""


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--top-n", type=int, default=100)
    ap.add_argument("--horizon", type=int, default=5)
    ap.add_argument("--rebalance", type=int, default=5)
    ap.add_argument("--min-amount-wan", type=float, default=3000.0, help="日均成交额下限（万元）")
    ap.add_argument("--min-amount-wan-tradable", type=float, default=10000.0, help="可投资版成交额下限（万元）")
    ap.add_argument("--years", type=float, default=5)
    ap.add_argument("--start", type=str, default=None)
    ap.add_argument("--end", type=str, default=None)
    ap.add_argument("--cost-buy", type=float, default=0.0013)
    ap.add_argument("--cost-sell", type=float, default=0.0018)
    ap.add_argument("--html", type=str, default=None)
    args = ap.parse_args()

    end = date.fromisoformat(args.end) if args.end else date.today()
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=365 * args.years)

    print(f"区间 {start} ~ {end}，调仓每 {args.rebalance} 交易日，持有 {args.horizon} 天")
    ctx, rebalance_dates = build_factor_context(start, end, args.rebalance)

    from quant.factors.engine import compute, forward_returns

    all_names = sorted({n for n, _ in DEFAULT_COMPOSITE + TRADABLE_COMPOSITE} | {"amount_20"})
    computed = compute(ctx, names=all_names, dates=rebalance_dates, as_wide=True)
    assert isinstance(computed, dict)
    skipped = computed.pop("__skipped__", pd.DataFrame())
    if len(skipped):
        for row in skipped.itertuples(index=False):
            print(f"跳过 {row.factor}: {row.error}", file=sys.stderr)

    # 可投资过滤：20 日均成交额（元）
    amount_raw = ctx.amount.rolling(20, min_periods=15).mean()
    fwd = forward_returns(ctx.close, horizon=args.horizon)

    def composite_signal(combo: list[tuple[str, int]]) -> pd.DataFrame:
        # 分母按「该格实际可用的因子数」归一，而不是 len(combo)：
        # 要求 11 个因子全非缺失才打分的话，任何一个基本面字段没热身完
        # （或某只股票缺一个科目）就会把候选整批毒成 NaN——2022 年因此
        # 只剩 7 个调仓期。缺一个分量就降权，比缺一个就出局诚实。
        acc = None
        cnt = None
        for name, sign in combo:
            wide = computed.get(name)
            if wide is None or wide.empty:
                print(f"因子 {name} 不可用，跳过", file=sys.stderr)
                continue
            r = wide.rank(axis=1, pct=True)
            # 截面分位 [0,1] 居中到 [-1,1] 再按方向定向，等权累加
            part = (sign * (2.0 * r - 1.0)).fillna(0.0)
            mask = wide.notna().astype("float32")
            acc = part if acc is None else acc + part
            cnt = mask if cnt is None else cnt + mask
        if acc is None:
            print("组合内没有任何可用因子。", file=sys.stderr)
            sys.exit(2)
        # 至少 2/3 的分量可用才参与排名，避免只剩一两个分量的股票被
        # 单因子噪声顶着进组合
        need = max(3, int(len(combo) * 2 / 3))
        out = acc / cnt.replace(0.0, np.nan)
        return out.where(cnt >= need)

    def tradable_mask(min_wan: float) -> pd.DataFrame:
        return amount_raw >= min_wan * 1e4

    results = {}

    # 主配置：全因子 + 默认流动性门槛
    score = composite_signal(DEFAULT_COMPOSITE)
    cov = score.notna().mean(axis=1)
    ready = cov[cov > 0.8]
    if len(ready):
        print(f"组合分覆盖：首期 {cov.index[0]:%Y-%m-%d}（{cov.iloc[0]:.0%}），80% 覆盖于 {ready.index[0]:%Y-%m-%d}")
    else:
        print("组合分覆盖未达 80%", file=sys.stderr)
    mask = tradable_mask(args.min_amount_wan)
    for n in (50, 100, 200):
        results[f"top{n}"] = backtest(
            score, fwd, mask, top_n=n, horizon=args.horizon,
            cost_buy=args.cost_buy, cost_sell=args.cost_sell,
        )
    main_bt = results[f"top{args.top_n}"] if f"top{args.top_n}" in results else backtest(
        score, fwd, mask, top_n=args.top_n, horizon=args.horizon,
        cost_buy=args.cost_buy, cost_sell=args.cost_sell,
    )
    results[f"top{args.top_n}"] = main_bt

    # 可投资版：剔规模/流动性因子 + 更高门槛
    score_t = composite_signal(TRADABLE_COMPOSITE)
    mask_t = tradable_mask(args.min_amount_wan_tradable)
    bt_t = backtest(
        score_t, fwd, mask_t, top_n=args.top_n, horizon=args.horizon,
        cost_buy=args.cost_buy, cost_sell=args.cost_sell,
    )

    horizon = args.horizon
    stats = perf_stats(main_bt["net"], main_bt["dates"], horizon, f"主配置 Top{args.top_n} 费后")
    stats_g = perf_stats(main_bt["gross"], main_bt["dates"], horizon, "主配置 费前")
    stats_b = perf_stats(main_bt["bench"], main_bt["dates"], horizon, "等权基准（同池）")
    stats_t = perf_stats(bt_t["net"], bt_t["dates"], horizon, f"可投资版 Top{args.top_n} 费后")
    stats_t_b = perf_stats(bt_t["bench"], bt_t["dates"], horizon, "可投资版基准")

    avg_turn = float(main_bt["turnover_buy"].mean() + main_bt["turnover_sell"].mean())
    avg_turn_t = float(bt_t["turnover_buy"].mean() + bt_t["turnover_sell"].mean())

    compare = [
        {**stats, "turnover": avg_turn * 100, "excess": stats["total"] - stats_b["total"]},
        {**stats_g, "turnover": None, "excess": None},
        {**stats_b, "turnover": None, "excess": None},
        {**stats_t, "turnover": avg_turn_t * 100, "excess": stats_t["total"] - stats_t_b["total"]},
        {**stats_t_b, "turnover": None, "excess": None},
    ]

    robustness = []
    for n in (50, 100, 200):
        bt = results[f"top{n}"]
        st = perf_stats(bt["net"], bt["dates"], horizon, f"Top {n}")
        robustness.append(
            {**st, "n": n, "turnover": float((bt["turnover_buy"].mean() + bt["turnover_sell"].mean()) * 100)}
        )

    yearly = yearly_table(main_bt["dates"], main_bt["net"], main_bt["bench"], horizon)

    # 净值曲线（费后 vs 费前 vs 基准）
    eq_net = np.cumprod(1 + main_bt["net"])
    eq_gross = np.cumprod(1 + main_bt["gross"])
    eq_bench = np.cumprod(1 + main_bt["bench"])
    curves = {
        "策略（费后）": ("#c0392b", eq_net, None),
        "策略（费前）": ("#e8a33d", eq_gross, "4 3"),
        "等权基准": ("#6b7280", eq_bench, "2 3"),
    }

    payload = {
        "title": f"Top{args.top_n} 等权 · {args.rebalance} 日换仓 · {len(DEFAULT_COMPOSITE)} 因子等权",
        "params": f"持有 {horizon} 天 · 门槛 ≥{args.min_amount_wan:.0f} 万元日均成交额 · 买 {args.cost_buy:.2%} / 卖 {args.cost_sell:.2%}",
        "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M"),
        "horizon": horizon,
        "cost_buy": args.cost_buy,
        "cost_sell": args.cost_sell,
        "stats": stats,
        "bench_stats": stats_b,
        "compare": compare,
        "yearly": yearly,
        "robustness": robustness,
        "factors": DEFAULT_COMPOSITE,
        "dates": main_bt["dates"],
        "curves": curves,
    }

    html = make_html(payload)
    out_html = Path(args.html) if args.html else Path(__file__).resolve().parent.parent / "outputs" / "factor_strategy.html"
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(html, encoding="utf-8")

    # stdout 摘要
    print(f"\n== 主配置 Top{args.top_n}（费后）==")
    print(f"  累计 {stats['total']:+.1%}  年化 {stats['cagr']:+.1%}  Sharpe {stats['sharpe']:.2f}  最大回撤 {stats['maxdd']:+.1%}  胜率 {stats['win_rate']:.0%}")
    print(f"  基准（等权池）累计 {stats_b['total']:+.1%}  年化 {stats_b['cagr']:+.1%}  最大回撤 {stats_b['maxdd']:+.1%}")
    print(f"  超额（累计）{stats['total'] - stats_b['total']:+.1%}")
    print(f"  费用拖累 {(stats_g['total'] - stats['total']):+.1%}，单期双边换手 {avg_turn:.0%}")
    print(f"\n== 可投资版（剔规模/流动性因子，门槛 {args.min_amount_wan_tradable:.0f} 万）==")
    print(f"  累计 {stats_t['total']:+.1%}  年化 {stats_t['cagr']:+.1%}  Sharpe {stats_t['sharpe']:.2f}  最大回撤 {stats_t['maxdd']:+.1%}")
    print(f"  超额（对同池基准）{stats_t['total'] - stats_t_b['total']:+.1%}")
    print(f"\n报告：{out_html}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
