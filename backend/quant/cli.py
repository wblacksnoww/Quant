"""命令行入口。

quant serve                  启动 Web 服务
quant backtest ...           命令行跑一次回测（不需要浏览器）
quant fetch ...              预拉行情到本地缓存
quant data sync ...          同步基本面（PIT 口径的业绩报表 + 披露日历）
quant data prices ...        批量拉全市场日线
quant data coverage          数据覆盖度体检
quant factor list            列出可用因子
quant factor ic ...          因子 IC / 分层有效性评估
quant keygen                 生成主密钥
quant doctor                 环境与安全自检
quant user create ...        创建用户
"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:  # 允许 `python -m quant.cli` 直接运行
    sys.path.insert(0, str(BASE))


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )


# --------------------------------------------------------------------------- #
# serve
# --------------------------------------------------------------------------- #


def serve(args: argparse.Namespace) -> int:
    import uvicorn

    from quant.config import get_settings

    settings = get_settings()
    if args.host:
        settings.host = args.host
    if args.port:
        settings.port = args.port
    _setup_logging(args.verbose)
    uvicorn.run(
        "quant.server.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        reload=args.reload,
        workers=args.workers if not args.reload else 1,
        log_level="debug" if args.verbose else "info",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
    return 0


# --------------------------------------------------------------------------- #
# backtest
# --------------------------------------------------------------------------- #


def backtest(args: argparse.Namespace) -> int:
    from quant.config import get_settings
    from quant.data.store import MarketDataService
    from quant.engine import BacktestEngine, EngineConfig
    from quant.server.context import build_data_service
    from quant.strategy.registry import list_strategies

    _setup_logging(args.verbose)
    settings = get_settings()

    available = {s["id"] for s in list_strategies()}
    if args.strategy not in available:
        print(f"未知策略 {args.strategy!r}，可用：{', '.join(sorted(available))}", file=sys.stderr)
        return 2

    symbols = [s.strip().zfill(6) for s in args.symbols.split(",") if s.strip()]
    end = date.fromisoformat(args.end) if args.end else date.today()
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=365 * 3)

    data: MarketDataService = build_data_service(settings)
    params = json.loads(args.params) if args.params else {}
    config = EngineConfig(
        strategy_id=args.strategy,
        symbols=symbols,
        start=start,
        end=end,
        initial_cash=args.cash,
        params=params,
        benchmark=args.benchmark,
        risk=[] if args.no_risk else None,
    )
    from quant.news.provider import NewsFactorProvider
    from quant.storage.db import Database

    news_db = Database(settings.database_url)
    news_db.create_all()
    news = NewsFactorProvider(
        news_db,
        config.symbols,
        start=datetime.combine(start, datetime.min.time()),
        end=datetime.combine(end, datetime.max.time()),
    )
    engine = BacktestEngine(config, data, news=news)
    engine.on_progress(lambda p, m: print(f"\r[{p * 100:5.1f}%] {m[:60]:<60}", end="", flush=True))
    try:
        result = engine.run()
    finally:
        news_db.dispose()
    print()

    if result.status == "failed":
        print(f"回测失败: {result.error}", file=sys.stderr)
        return 1

    metrics = result.metrics.to_dict()
    print("\n====== 回测结果 ======")
    print(f"策略        {result.strategy_id}")
    print(f"区间        {metrics['start']} ~ {metrics['end']}")
    print(f"初始/期末   {metrics['initial_equity']:,.0f} → {metrics['final_equity']:,.0f}")
    print(f"总收益      {metrics['total_return']:.2%}")
    print(f"年化收益    {metrics['annual_return']:.2%}")
    print(f"夏普/索提诺 {metrics['sharpe']:.2f} / {metrics['sortino']:.2f}")
    print(f"最大回撤    {metrics['max_drawdown']:.2%}（持续 {metrics['max_drawdown_days']} 个交易日）")
    print(f"胜率        {metrics['win_rate']:.1%}（{metrics['trade_count']} 笔平仓）")
    print(f"总费用      {metrics['total_fees']:,.2f}")

    if args.output:
        Path(args.output).write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n完整结果已写入 {args.output}")
    return 0


# --------------------------------------------------------------------------- #
# fetch
# --------------------------------------------------------------------------- #


def fetch(args: argparse.Namespace) -> int:
    from quant.config import get_settings
    from quant.server.context import build_data_service

    _setup_logging(args.verbose)
    settings = get_settings()
    service = build_data_service(settings)
    symbols = [s.strip().zfill(6) for s in args.symbols.split(",") if s.strip()]
    end = date.fromisoformat(args.end) if args.end else date.today()
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=365 * args.years)
    print(f"拉取 {len(symbols)} 个标的：{start} ~ {end}，数据源 {service.provider.name}")
    result = service.store.refresh_many(symbols, start, end)
    for symbol, rows in result.items():
        flag = "OK " if rows else "FAIL"
        print(f"  [{flag}] {symbol}: {rows} 行")
    return 0 if all(result.values()) else 1


# --------------------------------------------------------------------------- #
# keygen / doctor / user
# --------------------------------------------------------------------------- #


def keygen(args: argparse.Namespace) -> int:
    from quant.security.crypto import generate_key_b64

    key = generate_key_b64()
    print("主密钥（32 字节，base64url）:\n")
    print(f"  {key}\n")
    print("用法：")
    print(f"  export QUANT_MASTER_KEY='{key}'")
    print("  或写入文件后： export QUANT_MASTER_KEY_FILE=/path/to/master.key\n")
    print("⚠ 请立即备份到密码管理器/KMS。密钥丢失 = 所有已加密的凭据与 TOTP 种子永久无法恢复。")
    if args.file:
        path = Path(args.file)
        path.write_text(key, encoding="utf-8")
        os.chmod(path, 0o600)
        print(f"已写入 {path}（权限 600）")
    return 0


def doctor(args: argparse.Namespace) -> int:
    _setup_logging(args.verbose)
    ok = True
    print("== 量化系统自检 ==\n")

    # Python 与依赖
    import platform

    print(f"Python          {platform.python_version()}")
    for module, label in [
        ("fastapi", "FastAPI"),
        ("sqlalchemy", "SQLAlchemy"),
        ("pandas", "pandas"),
        ("cryptography", "cryptography"),
        ("argon2", "argon2-cffi"),
        ("pyotp", "pyotp"),
        ("akshare", "akshare"),
    ]:
        try:
            __import__(module)
            print(f"{label:<15} OK")
        except Exception as exc:  # noqa: BLE001
            print(f"{label:<15} 缺失 ({exc})")
            ok = False

    # 密钥
    try:
        from quant.security.crypto import master_key

        mk = master_key()
        print(f"\n主密钥来源      {mk.source}")
        print(f"密钥指纹        {mk.fingerprint}")
        if mk.source.startswith("generated"):
            print("  ⚠ 当前为自动生成的开发密钥，生产环境请改用 Docker secret / KMS")
    except Exception as exc:  # noqa: BLE001
        print(f"主密钥          FAIL: {exc}")
        ok = False

    # 数据库
    try:
        from quant.config import get_settings
        from quant.storage.db import Database

        db = Database(get_settings().database_url)
        print(f"数据库          {'OK' if db.healthcheck() else 'FAIL'} ({db.url.split(':')[0]})")
        ok = ok and db.healthcheck()
        db.dispose()
    except Exception as exc:  # noqa: BLE001
        print(f"数据库          FAIL: {exc}")
        ok = False

    # 策略与数据源
    from quant.data.base import available_providers
    from quant.strategy.registry import strategy_ids

    print(f"策略            {', '.join(strategy_ids())}")
    print(f"数据源          {', '.join(available_providers())}")

    print("\n结果:", "✅ 全部通过" if ok else "❌ 存在问题，请检查上面的输出")
    return 0 if ok else 1


def user(args: argparse.Namespace) -> int:
    from quant.config import get_settings
    from quant.security.password import hash_password, validate_strength
    from quant.storage.db import Database
    from quant.storage.repositories import TokenRepository, UserRepository

    _setup_logging(args.verbose)
    try:
        validate_strength(args.password)
    except Exception as exc:  # noqa: BLE001
        print(f"密码强度不足: {exc}", file=sys.stderr)
        return 2

    # 本地库可能还没建表（全新检出），passwd 时建表无害：用户不存在会直接报错返回
    db = Database(get_settings().database_url)
    db.create_all()
    try:
        with db.session() as session:
            repo = UserRepository(session)
            existing = repo.get_by_username(args.username)

            if args.action == "create":
                if existing:
                    print("用户名已存在", file=sys.stderr)
                    return 1
                created = repo.create(args.username, hash_password(args.password), role=args.role)
                print(f"已创建用户 {created.username}（role={created.role}, id={created.id}）")
                return 0

            # passwd：忘记密码时的唯一自救通道（Web 端没有重置入口，改密要已登录的旧密码）
            if existing is None:
                print(f"用户 {args.username} 不存在", file=sys.stderr)
                return 1
            repo.update_password(existing, hash_password(args.password))
            cleared = ""
            if not args.keep_lock:
                existing.failed_attempts = 0
                existing.locked_until = None
                cleared = "，已清除失败计数与锁定"
            # 改密即失效所有会话：旧 refresh token 换不出新 access token
            revoked = TokenRepository(session).revoke_all(existing.id)
            print(f"已更新 {existing.username} 的密码{cleared}，作废 {revoked} 个刷新令牌")
            return 0
    finally:
        db.dispose()


def openapi(args) -> int:
    """导出 OpenAPI schema，供前端生成类型。"""
    import json
    from pathlib import Path

    from quant.config import Settings
    from quant.server.app import create_app

    schema = create_app(Settings(env="test", _env_file=None)).openapi()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"OpenAPI schema 已写入 {out}")
    return 0


# --------------------------------------------------------------------------- #
# 参数解析
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quant", description="A 股量化交易系统 CLI")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="启动 Web 服务")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--reload", action="store_true", help="代码热重载（开发用）")
    p.add_argument("--workers", type=int, default=1)
    p.set_defaults(func=serve)

    p = sub.add_parser("backtest", help="命令行回测")
    p.add_argument("--strategy", required=True)
    p.add_argument("--symbols", required=True, help="逗号分隔，如 600519,000001")
    p.add_argument("--start")
    p.add_argument("--end")
    p.add_argument("--cash", type=float, default=1_000_000)
    p.add_argument("--params", help='策略参数 JSON，如 \'{"fast":10,"slow":30}\'')
    p.add_argument("--benchmark", help="基准标的代码")
    p.add_argument("--no-risk", action="store_true")
    p.add_argument("--output", "-o", help="把完整结果写入 JSON 文件")
    p.set_defaults(func=backtest)

    p = sub.add_parser("fetch", help="预拉行情缓存")
    p.add_argument("--symbols", required=True)
    p.add_argument("--start")
    p.add_argument("--end")
    p.add_argument("--years", type=int, default=5)
    p.set_defaults(func=fetch)

    p = sub.add_parser("keygen", help="生成主密钥")
    p.add_argument("--file", help="同时写入文件")
    p.set_defaults(func=keygen)

    p = sub.add_parser("doctor", help="环境与安全自检")
    p.set_defaults(func=doctor)

    p = sub.add_parser("openapi", help="导出 OpenAPI schema（前端类型生成用）")
    p.add_argument("--out", default="frontend/src/api/openapi.json")
    p.set_defaults(func=openapi)

    p = sub.add_parser("user", help="用户管理")
    p.add_argument("action", choices=["create", "passwd"])
    p.add_argument("--username", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--role", choices=["user", "admin"], default="user", help="仅 create 使用")
    p.add_argument(
        "--keep-lock",
        action="store_true",
        help="passwd 时保留原有失败计数与锁定状态（默认一并清掉）",
    )
    p.set_defaults(func=user)

    p = sub.add_parser("news", help="新闻因子维护")
    p.add_argument("action", choices=["rescore"])
    p.add_argument("--dry-run", action="store_true", help="只打印将要发生的变更，不写库")
    p.set_defaults(func=news)

    p = sub.add_parser("data", help="数据维护：基本面 / 行情 / 估值股本 / 深度财务 / 成交额")
    p.add_argument(
        "action",
        choices=["sync", "prices", "valuation", "financial", "amount", "coverage"],
        help=(
            "sync=业绩报表；prices=全市场日线；valuation=月度估值/股本快照；"
            "financial=三张报表算深度指标；amount=成交额真值；coverage=覆盖度体检"
        ),
    )
    p.add_argument(
        "--freq",
        choices=["monthly", "weekly", "quarterly", "daily"],
        default="monthly",
        help="valuation 的快照频率（月度即可：股本一年才变几次）",
    )
    p.add_argument("--start-year", type=int, default=2018, help="基本面起始年份（按报告期）")
    p.add_argument("--end-year", type=int, help="基本面结束年份，默认今年")
    p.add_argument("--force", action="store_true", help="重拉已入库的期次（补录延迟披露的公司）")
    p.add_argument("--symbols", help="prices 时指定标的，逗号分隔")
    p.add_argument("--boards", help="prices 时按板块过滤，如 沪市主板,创业板")
    p.add_argument("--limit", type=int, help="prices 时只同步前 N 只（试跑用）")
    p.add_argument("--start", help="行情起始日 YYYY-MM-DD")
    p.add_argument("--end", help="行情结束日 YYYY-MM-DD")
    p.add_argument("--years", type=int, default=5, help="未给 --start 时回溯年数")
    p.add_argument("--workers", type=int, default=8, help="并发数")
    p.add_argument(
        "--source",
        choices=["sina", "tencent", "auto"],
        default="sina",
        help="prices 的行情源：sina（默认）/ tencent（更快但易触发限流）/ auto（完整降级链）",
    )
    p.set_defaults(func=data)

    p = sub.add_parser("factor", help="因子库：列表 / IC 与分层评估")
    p.add_argument("action", choices=["list", "ic"])
    p.add_argument("--factors", help="逗号分隔的因子名，默认全部")
    p.add_argument("--start", help="回测起始日 YYYY-MM-DD")
    p.add_argument("--end", help="回测结束日 YYYY-MM-DD")
    p.add_argument("--years", type=int, default=5)
    p.add_argument("--horizon", type=int, default=5, help="前瞻收益的天数")
    p.add_argument("--rebalance", type=int, default=5, help="每隔几个交易日取一次调仓日")
    p.add_argument("--groups", type=int, default=5, help="分层组数")
    p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="股票池上限（按最新营收取前 N），0 表示全部。内存紧张时设 2000 可显著降峰值",
    )
    p.add_argument("--json", help="把完整结果写入 JSON 文件")
    p.set_defaults(func=factor)

    return parser


def news(args: argparse.Namespace) -> int:
    """按当前打分器重算历史新闻的因子字段。

    词表或权重调整后，库里旧条目仍是旧分数，混着用会让因子聚合前后不一致。
    ``--dry-run`` 只看差异不写库。
    """
    from sqlalchemy import select

    from quant.config import get_settings
    from quant.news.classifier import classify
    from quant.storage.db import Database
    from quant.storage.models import NewsItem

    _setup_logging(args.verbose)
    if args.action != "rescore":
        print("目前仅支持 rescore", file=sys.stderr)
        return 2

    db = Database(get_settings().database_url)
    db.create_all()
    total = changed = 0
    try:
        with db.session() as session:
            rows = list(session.scalars(select(NewsItem).order_by(NewsItem.id)))
            for row in rows:
                total += 1
                text = f"{row.title} {row.summary}".strip()
                scored = classify(text, default_market=row.market or "", default_symbols=row.symbols or ())
                before = (row.sentiment, row.policy_risk, row.confidence, row.event_type)
                after = (
                    scored["sentiment"],
                    scored["policy_risk"],
                    scored["confidence"],
                    scored["event_type"],
                )
                if before == after:
                    continue
                changed += 1
                if args.verbose or args.dry_run:
                    print(f"#{row.id} {before} -> {after} | {row.title[:48]}")
                if not args.dry_run:
                    row.sentiment, row.policy_risk, row.confidence, row.event_type = after
    finally:
        db.dispose()

    suffix = "（dry-run，未写入）" if args.dry_run else ""
    print(f"共 {total} 条，需变更 {changed} 条{suffix}")
    return 0


# --------------------------------------------------------------------------- #
# data / factor
# --------------------------------------------------------------------------- #


def data(args: argparse.Namespace) -> int:
    """数据维护：基本面同步、全市场行情、覆盖度体检。"""
    _setup_logging(args.verbose)

    if args.action == "sync":
        from quant.data.fundamental_store import FundamentalStore

        store = FundamentalStore()
        print(f"同步基本面 {args.start_year}~{args.end_year or '今年'}（PIT 口径）")
        result = store.sync(args.start_year, args.end_year, force=args.force)
        print(
            f"完成：拉取 {result['periods_fetched']} 期，跳过 {result['periods_skipped']} 期，"
            f"新增 {result['rows_added']} 行，累计 {result['rows_total']} 行"
        )
        if result["failures"]:
            print(f"失败 {len(result['failures'])} 期：")
            for item in result["failures"][:10]:
                print(f"  {item['report_date']}: {item['error']}")
        cov = store.coverage()
        print(
            f"覆盖 {cov['symbols']} 只 × {cov['periods']} 期"
            f"（{cov.get('start')}~{cov.get('end')}），口径分布 {cov['pit_source']}"
        )
        return 0 if not result["failures"] else 1

    if args.action == "prices":
        from quant.config import get_settings
        from quant.data.fundamental_store import FundamentalStore
        from quant.data.universe import sync_prices, universe_from_fundamental
        from quant.server.context import build_data_service

        settings = get_settings()
        service = build_data_service(settings)
        if args.symbols:
            symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
        else:
            fund = FundamentalStore()
            boards = [b.strip() for b in args.boards.split(",")] if args.boards else None
            symbols = universe_from_fundamental(fund, board=boards)
        if not symbols:
            print("股票池为空。先跑 `quant data sync` 拉基本面，或用 --symbols 指定。", file=sys.stderr)
            return 2
        if args.limit:
            symbols = symbols[: args.limit]

        end = date.fromisoformat(args.end) if args.end else date.today()
        start = date.fromisoformat(args.start) if args.start else end - timedelta(days=365 * args.years)

        # 批量同步默认走新浪：主源（东财）在受限网络里会先重试 3 次再回退，
        # 几千只票累计要耗掉几十分钟在注定失败的请求上。腾讯单只 ~0.15s 最快，
        # 但连续几千次请求后会返回 501（IP 级限流，连正常的票也拒），
        # 所以默认新浪、腾讯作为备选手动切换。两者都不返回成交额，
        # 因子层会用 成交量×价格 估算并标记。
        fetcher = None
        if args.source == "tencent":
            from quant.data.providers.akshare_provider import tencent_daily

            fetcher = tencent_daily
        elif args.source == "sina":
            from quant.data.providers.akshare_provider import sina_daily_cn

            fetcher = sina_daily_cn

        print(f"同步 {len(symbols)} 只标的日线 {start} ~ {end}，并发 {args.workers}，源 {args.source}")
        result = sync_prices(service.store, symbols, start, end, workers=args.workers, fetcher=fetcher)
        print(
            f"完成：成功 {result['ok']}，跳过 {result['skipped']}，失败 {result['failed']}，"
            f"新增 {result['rows']} 行"
        )
        for item in result["failures"][:10]:
            print(f"  [FAIL] {item['symbol']}: {item['error']}")
        return 0 if result["failed"] == 0 else 1

    if args.action == "valuation":
        import pandas as pd

        from quant.config import get_settings
        from quant.data.universe import trading_days
        from quant.data.valuation_store import ValuationStore, period_ends
        from quant.server.context import build_data_service

        service = build_data_service(get_settings())
        days = trading_days(service.store)
        if not days:
            print("本地没有行情缓存。先跑 `quant data prices`。", file=sys.stderr)
            return 2
        dates = period_ends(days, args.freq)
        if args.start:
            dates = [d for d in dates if d >= pd.Timestamp(args.start)]
        if args.end:
            dates = [d for d in dates if d <= pd.Timestamp(args.end)]
        store = ValuationStore()
        print(
            f"同步估值/股本快照 {len(dates)} 期（{args.freq}），"
            f"{dates[0].date() if dates else '-'} ~ {dates[-1].date() if dates else '-'}"
        )
        result = store.sync(dates, force=args.force)
        print(
            f"完成：拉取 {result['fetched']} 期，跳过 {result['skipped']} 期，"
            f"新增 {result['rows_added']} 行，累计 {result['rows_total']} 行"
        )
        for item in result["failures"][:10]:
            print(f"  [FAIL] {item['date']}: {item['error']}")
        cov = store.coverage()
        print(
            f"覆盖 {cov['symbols']} 只 × {cov['dates']} 期（{cov.get('start')}~{cov.get('end')}），"
            f"每期约 {cov.get('rows_per_date_median')} 行，股本缺失 {cov.get('shares_null_ratio')}"
        )
        return 0 if not result["failures"] else 1

    if args.action == "financial":
        from quant.data.financial_store import FinancialStore
        from quant.data.fundamental_store import FundamentalStore

        fund = FundamentalStore()
        store = FinancialStore(announce_source=fund)
        print(f"同步深度财务（三张报表）{args.start_year}~{args.end_year or '今年'}")
        result = store.sync(args.start_year, args.end_year, force=args.force)
        print(
            f"完成：拉取 {result['periods_fetched']} 期，跳过 {result['periods_skipped']} 期，"
            f"新增 {result['rows_added']} 行，累计 {result['rows_total']} 行"
        )
        for item in result["failures"][:10]:
            print(f"  [FAIL] {item['report_date']}: {item['error']}")
        cov = store.coverage()
        print(
            f"覆盖 {cov['symbols']} 只 × {cov['periods']} 期（{cov.get('start')}~{cov.get('end')}），"
            f"口径 {cov['pit_source']}"
        )
        print("  缺失率：" + "，".join(f"{k} {v:.1%}" for k, v in cov["metric_null_ratio"].items()))
        return 0 if not result["failures"] else 1

    if args.action == "amount":
        from quant.config import get_settings
        from quant.data.amount_store import AmountStore
        from quant.data.universe import cached_symbols
        from quant.server.context import build_data_service

        service = build_data_service(get_settings())
        symbols = (
            [s.strip() for s in args.symbols.split(",") if s.strip()]
            if args.symbols
            else cached_symbols(service.store)
        )
        if not symbols:
            print("没有可取的目标。先跑 `quant data prices`。", file=sys.stderr)
            return 2
        if args.limit:
            symbols = symbols[: args.limit]
        end = date.fromisoformat(args.end) if args.end else date.today()
        start = date.fromisoformat(args.start) if args.start else end - timedelta(days=365 * args.years)
        store = AmountStore()
        print(f"同步成交额真值 {len(symbols)} 只 {start} ~ {end}，并发 {args.workers}")
        # 搜狐单只一次请求给全历史，并发 2 就够；再高会触发 503。
        result = store.sync(symbols, start, end, workers=min(args.workers, 4), force=args.force)
        print(
            f"完成：成功 {result['ok']}，跳过 {result['skipped']}，失败 {result['failed']}，"
            f"累计 {result['rows']} 行"
        )
        for item in result["failures"][:10]:
            print(f"  [FAIL] {item['symbol']}: {item['error']}")
        cov = store.coverage()
        print(
            f"覆盖 {cov['symbols']} 只 × {cov['dates']} 个交易日（{cov.get('start')}~{cov.get('end')}），"
            f"中位 {cov.get('rows_per_symbol_median')} 行/只"
        )
        return 0 if result["failed"] == 0 else 1

    if args.action == "coverage":
        from quant.config import get_settings
        from quant.data.amount_store import AmountStore
        from quant.data.financial_store import FinancialStore
        from quant.data.fundamental_store import FundamentalStore
        from quant.data.universe import cached_symbols
        from quant.data.valuation_store import ValuationStore
        from quant.server.context import build_data_service

        fund = FundamentalStore()
        cov = fund.coverage()
        print("== 基本面（业绩报表）==\n")
        if cov["rows"] == 0:
            print("  空。运行 `quant data sync` 拉取。")
            return 0
        print(f"  标的 {cov['symbols']} 只 / {cov['periods']} 期 / {cov['rows']} 行")
        print(f"  区间 {cov.get('start')} ~ {cov.get('end')}")
        print(f"  PIT 口径 {cov['pit_source']}")
        print("  指标缺失率：")
        for name, ratio in cov["metric_null_ratio"].items():
            print(f"    {name:<14} {ratio:.2%}")

        service = build_data_service(get_settings())
        cached = cached_symbols(service.store)
        print("\n== 行情缓存 ==\n")
        print(f"  本地 {len(cached)} 只标的")
        if cached:
            stats = service.store.stats()
            rows = sum(s["rows"] for s in stats)
            starts = [s["start"] for s in stats if s["start"]]
            ends = [s["end"] for s in stats if s["end"]]
            print(f"  合计 {rows} 行，区间 {min(starts) if starts else '-'} ~ {max(ends) if ends else '-'}")
        gap = universe_symbols_gap(fund, cached)
        if gap:
            print(f"  ⚠ 有 {len(gap)} 只标的在基本面库里但没有行情缓存，跑 `quant data prices` 补齐")

        print("\n== 估值/股本 ==\n")
        vcov = ValuationStore().coverage()
        if vcov["rows"] == 0:
            print("  空。运行 `quant data valuation` 拉取（月度快照约 5 分钟）。")
        else:
            print(
                f"  {vcov['symbols']} 只 × {vcov['dates']} 期 / {vcov['rows']} 行"
                f"（{vcov.get('start')}~{vcov.get('end')}）"
            )
            print(
                f"  每期约 {vcov.get('rows_per_date_median')} 行，股本缺失率 {vcov.get('shares_null_ratio'):.2%}"
            )

        print("\n== 深度财务（三张报表）==\n")
        fcov = FinancialStore(announce_source=None).coverage()
        if fcov["rows"] == 0:
            print("  空。运行 `quant data financial` 拉取（35 期约 7 分钟）。")
        else:
            print(
                f"  {fcov['symbols']} 只 × {fcov['periods']} 期 / {fcov['rows']} 行"
                f"（{fcov.get('start')}~{fcov.get('end')}）"
            )
            print(f"  口径 {fcov['pit_source']}")
            print("  缺失率：" + "，".join(f"{k} {v:.1%}" for k, v in fcov["metric_null_ratio"].items()))

        print("\n== 成交额真值 ==\n")
        acov = AmountStore().coverage()
        if acov["rows"] == 0:
            print("  空。运行 `quant data amount` 拉取（5000 只约 20 分钟）。")
        else:
            print(
                f"  {acov['symbols']} 只 × {acov['dates']} 个交易日 / {acov['rows']} 行"
                f"（{acov.get('start')}~{acov.get('end')}）"
            )
            print(
                f"  中位 {acov.get('rows_per_symbol_median')} 行/只，"
                f"累计成交额 {acov.get('amount_sum_yi', 0) / 1e4:.0f} 万亿元"
            )
            if acov["symbols"] < len(cached):
                print(
                    f"  ⚠ 还有 {len(cached) - acov['symbols']} 只没有成交额，重跑 `quant data amount` 增量补齐"
                )
        return 0

    print(f"未知操作 {args.action}", file=sys.stderr)
    return 2


def universe_symbols_gap(fund_store, cached: list[str]) -> list[str]:
    """基本面库里有、行情缓存里没有的标的。"""
    frame = fund_store.load()
    if frame is None or len(frame) == 0:
        return []
    known = set(cached)
    return [s for s in frame["symbol"].dropna().unique().tolist() if s not in known]


def factor(args: argparse.Namespace) -> int:
    """因子维护：列表与有效性评估。"""
    from quant.factors.library import all_factors

    if args.action == "list":
        items = all_factors()
        print(f"{'因子':<16}{'类别':<8}{'方向':<6}{'窗口':<6}说明")
        print("-" * 96)
        for spec in items:
            print(f"{spec.name:<16}{spec.category:<8}{spec.direction:<6}{spec.lookback:<6}{spec.description}")
        print(f"\n共 {len(items)} 个因子")
        return 0

    if args.action != "ic":
        print(f"未知操作 {args.action}", file=sys.stderr)
        return 2

    _setup_logging(args.verbose)
    import pandas as pd

    from quant.config import get_settings
    from quant.data.fundamental_store import FundamentalStore
    from quant.data.universe import cached_symbols, load_prices
    from quant.factors.analysis import factor_report
    from quant.factors.engine import build_context, compute, forward_returns, prepare_wide
    from quant.server.context import build_data_service

    end = date.fromisoformat(args.end) if args.end else date.today()
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=365 * args.years)

    fund = FundamentalStore()
    service = build_data_service(get_settings())
    symbols = cached_symbols(service.store)
    if not symbols:
        print("本地没有行情缓存。先跑 `quant data prices`。", file=sys.stderr)
        return 2

    # 股票池上限：5000 只 × 1000 天的矩阵在容器 4GB 地址空间里跑不动，
    # 而因子研究本来也不该把退市边缘的小票算进来（它们会污染尾部分组）。
    # 按最新一期营收排序取前 N 只——用营收而不是市值，是因为市值需要总股本，
    # 而业绩报表只给每股口径，反推股本在 EPS 接近 0 时会给出天文数字。
    if args.limit and len(symbols) > args.limit:
        latest = fund.cross_section(date.today())
        picked: list[str] = []
        if len(latest) and "revenue" in latest.columns:
            have = set(symbols)
            ranked = latest.dropna(subset=["revenue"]).sort_values("revenue", ascending=False)
            picked = [s for s in ranked["symbol"].tolist() if s in have][: args.limit]
        if len(picked) < args.limit:
            chosen = set(picked)
            picked += [s for s in symbols if s not in chosen][: args.limit - len(picked)]
        print(f"股票池按营收取前 {len(picked)} 只（共 {len(symbols)} 只有缓存）")
        symbols = picked

    from quant.data.amount_store import AmountStore

    amount_cov = AmountStore().coverage()
    prices, stat = load_prices(
        service.store, symbols, start, end, amount_store=AmountStore() if amount_cov["rows"] else None
    )
    print(
        f"行情：{stat['loaded']}/{stat['symbols']} 只可用，缺缓存 {stat['missing']}，样本不足 {stat['thin']}"
    )
    if len(prices) == 0:
        print("没有可用行情。", file=sys.stderr)
        return 2

    if amount_cov["rows"]:
        print(f"成交额：已用真值覆盖（{amount_cov['symbols']} 只 / {amount_cov['rows']} 行）")
    else:
        print("成交额：无真值库，流动性因子用估算口径（`quant data amount` 可补）")

    # 调仓日：每 rebalance 个交易日取一天，基本面面板只需要这些点
    trade_dates = pd.DatetimeIndex(sorted(prices["date"].unique()))
    rebalance_dates = trade_dates[:: max(1, args.rebalance)]
    # 只取因子真正要用的列：name/industry/period 这些字符串列在 200 个调仓日
    # × 5000 只的规模下会让面板多出几百 MB，而因子层一个都用不上。
    deep_panel = pd.DataFrame()
    fund_panel = (
        fund.panel(
            rebalance_dates,
            columns=["eps", "bps", "roe", "ocfps", "gross_margin", "revenue_yoy", "net_profit_yoy"],
        )
        if len(fund.load())
        else pd.DataFrame()
    )
    if len(fund_panel) == 0:
        print("基本面为空，估值/质量/成长因子会被跳过。跑 `quant data sync` 补。", file=sys.stderr)

    # 深度财务：与业绩报表同主键，直接拼成一张表，引擎只按列名取用。
    from quant.data.financial_store import FinancialStore

    fin_store = FinancialStore(announce_source=None)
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
            print(f"深度财务：{len(deep)} 行面板已就绪")
    else:
        print(
            "深度财务为空，ROA/负债率/周转/同比类因子会被跳过。跑 `quant data financial` 补。",
            file=sys.stderr,
        )

    # 估值/股本：市值、真实换手、交易所口径的 PE/PB/PS/PCF。
    from quant.data.valuation_store import ValuationStore

    val_store = ValuationStore()
    val_panel = (
        val_store.panel(
            rebalance_dates,
            columns=[
                "total_shares",
                "free_shares",
                "total_mcap",
                "free_mcap",
                "pe_ttm",
                "pb",
                "ps_ttm",
                "pcf_ttm",
            ],
        )
        if len(val_store.load())
        else pd.DataFrame()
    )
    if len(val_panel):
        print(f"估值/股本：{len(val_panel)} 行面板已拼入")
    else:
        print("估值/股本为空，规模与市值类因子会被跳过。跑 `quant data valuation` 补。", file=sys.stderr)

    ctx = build_context(prices, fund_panel, val_panel, deep=deep_panel)
    # 长表在 ctx 构造后就没用了：520 万行 × 5 列占 200MB+，后面 36 个因子矩阵
    # 还要再吃几百 MB，不主动释放就是"明明够用却报 Unable to allocate"。
    del prices
    gc.collect()
    computed = compute(
        ctx,
        names=args.factors.split(",") if args.factors else None,
        dates=rebalance_dates,
        as_wide=True,
    )
    assert isinstance(computed, dict)
    skipped = computed.pop("__skipped__", pd.DataFrame())
    if len(skipped) and args.verbose:
        for row in skipped.itertuples(index=False):
            print(f"跳过 {row.factor}: {row.error}", file=sys.stderr)
    if not computed:
        print("因子计算为空。", file=sys.stderr)
        return 2

    wide = prepare_wide(computed, method="rank")
    fwd = forward_returns(ctx.close, horizon=args.horizon)
    report = factor_report(wide, fwd, n_groups=args.groups)

    print(
        f"\n区间 {trade_dates[0].date()} ~ {trade_dates[-1].date()}，"
        f"前瞻 {args.horizon} 日，{len(wide)} 个因子\n"
    )
    header = f"{'因子':<16}{'IC':>8}{'ICIR':>8}{'t':>8}{'胜率':>8}{'多空年化':>10}{'单调性':>8}{'换手':>8}"
    print(header)
    print("-" * len(header) * 2)
    for item in report["factors"]:

        def fmt(value, spec=".4f", scale=1.0, suffix=""):
            return f"{value * scale:{spec}}{suffix}" if value is not None else "—"

        print(
            f"{item['factor']:<16}"
            f"{fmt(item['ic_mean'], '.4f'):>8}"
            f"{fmt(item['icir'], '.2f'):>8}"
            f"{fmt(item['t_stat'], '.2f'):>8}"
            f"{fmt(item['positive_ratio'], '.0%', 1.0):>8}"
            f"{fmt(item['long_short_annual'], '.1%', 1.0):>10}"
            f"{fmt(item['quantile_monotonicity'], '.2f'):>8}"
            f"{fmt(item['turnover_top'], '.0%', 1.0):>8}"
        )

    if args.json:
        Path(args.json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        print(f"\n明细已写入 {args.json}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
