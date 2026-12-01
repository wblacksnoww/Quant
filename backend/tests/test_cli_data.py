"""CLI 的数据与因子子命令：参数解析与失败路径。

这里不打网络，也不碰真实数据目录。重点验证三件容易出错的事：

1. 参数名与 dest 一致（``--start-year`` → ``start_year``），写错了 argparse
   不会报错，只会在运行时 ``AttributeError``；
2. **空数据时要给出可执行的提示并返回非零退出码**，而不是打印一张空表让人
   以为"跑成功了"；
3. 基本面为空的库不能让 ``factor ic`` 崩掉——估值类因子跳过，行情类照算。
"""

from __future__ import annotations

import pandas as pd

from quant import cli


def test_parser_accepts_data_actions():
    parser = cli.build_parser()
    args = parser.parse_args(["data", "sync", "--start-year", "2020", "--force"])
    assert args.command == "data"
    assert args.action == "sync"
    assert args.start_year == 2020
    assert args.force is True

    args = parser.parse_args(["data", "prices", "--limit", "50", "--source", "auto"])
    assert args.limit == 50
    assert args.source == "auto"


def test_parser_accepts_factor_actions():
    parser = cli.build_parser()
    args = parser.parse_args(["factor", "ic", "--horizon", "10", "--groups", "10"])
    assert args.action == "ic"
    assert args.horizon == 10
    assert args.groups == 10


def test_factor_list_prints_all_registered(capsys):
    code = cli.main(["factor", "list"])
    out = capsys.readouterr().out
    assert code == 0
    assert "mom_20" in out
    assert "ep" in out
    assert "共" in out


def test_data_coverage_on_empty_store_reports_actionable_hint(tmp_path, monkeypatch, capsys):
    """空库时提示「运行 quant data sync」，而不是静默成功。"""
    from quant.data.fundamental_store import FundamentalStore

    empty = FundamentalStore(root=tmp_path / "fund")
    monkeypatch.setattr("quant.data.fundamental_store.FundamentalStore", lambda *a, **k: empty)

    code = cli.main(["data", "coverage"])
    out = capsys.readouterr().out
    assert code == 0
    assert "quant data sync" in out


def test_data_prices_refuses_empty_universe(monkeypatch, capsys, tmp_path):
    """股票池为空时必须以非零退出码结束，否则脚本会以为同步成功了。"""
    from quant.data.fundamental_store import FundamentalStore

    empty = FundamentalStore(root=tmp_path / "fund")
    monkeypatch.setattr("quant.data.fundamental_store.FundamentalStore", lambda *a, **k: empty)

    code = cli.main(["data", "prices"])
    err = capsys.readouterr().err
    assert code == 2
    assert "股票池为空" in err


def test_factor_ic_without_price_cache_fails_loudly(monkeypatch, capsys):
    monkeypatch.setattr("quant.data.universe.cached_symbols", lambda store: [])
    code = cli.main(["factor", "ic"])
    err = capsys.readouterr().err
    assert code == 2
    assert "quant data prices" in err


def test_factor_ic_runs_with_prices_but_no_fundamental(monkeypatch, capsys, tmp_path):
    """基本面为空时要能只算行情类因子，而不是整批失败。

    真实场景很常见：先拉了行情、还没同步基本面。此时估值/质量/成长因子
    应该被跳过，动量/波动/流动性照常出结果。
    """
    from quant.data.fundamental_store import FundamentalStore

    dates = pd.bdate_range("2024-01-02", periods=160)
    rows = []
    for i in range(60):
        symbol = f"CN:{i:06d}"
        base = 10.0 + i * 0.1
        for j, dt in enumerate(dates):
            close = base * (1.0 + 0.001 * i) ** (j / 20.0)
            rows.append(
                {
                    "date": dt,
                    "symbol": symbol,
                    "close": close,
                    "amount": close * 1e6,
                    "volume": 1e6,
                }
            )
    prices = pd.DataFrame(rows)

    monkeypatch.setattr("quant.data.universe.cached_symbols", lambda store: sorted(prices["symbol"].unique()))
    monkeypatch.setattr(
        "quant.data.universe.load_prices",
        lambda *a, **k: (
            prices,
            {
                "symbols": prices["symbol"].nunique(),
                "loaded": prices["symbol"].nunique(),
                "missing": 0,
                "thin": 0,
            },
        ),
    )
    empty = FundamentalStore(root=tmp_path / "fund")
    monkeypatch.setattr("quant.data.fundamental_store.FundamentalStore", lambda *a, **k: empty)

    code = cli.main(["factor", "ic", "--factors", "mom_20,vol_20", "--horizon", "5"])
    out = capsys.readouterr().out
    assert code == 0
    assert "mom_20" in out
    assert "vol_20" in out
