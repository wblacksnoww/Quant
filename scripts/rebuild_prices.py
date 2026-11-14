"""用雪球全量重建 A 股行情缓存（修复「拼盘口径」污染）。

背景：旧缓存是不同时间、不同源（新浪 raw / 腾讯 qfq / 各时期锚点）的片段
拼成的——同一文件里混着两种复权基准，25% 的文件出现超涨跌停的假跳变，
动量/波动/反转类因子在除权日附近被系统性污染。新浪源没有复权参数
（datalen 还限 1023 根 ≈ 4 年），这是根因。

本脚本用雪球 kline（同源同口径、带真值成交额、一次请求全历史）重建
backend/data/store/ 下全部 CN_*.parquet：

    cd backend && MALLOC_ARENA_MAX=2 ../.venv/bin/python \
        ../scripts/rebuild_prices.py [--start 2021-11-01]

- 断点续传：完成的标的记录在 data/store/.xq_rebuild_done，重跑自动跳过。
- 单只失败不落盘、不中断（文件保持原样），结束时写失败清单。
- 雪球按 IP 限流：全局节流 + 400/429 重建会话由 XueqiuProvider 自带。
  连续 20 只失败视为整段被限流，暂停两分钟后换会话续跑。
- 收尾把**无法从雪球重建**的旧文件（多为退市股）移入
  data/store_quarantine/：拼盘口径的脏数据留在原地只会继续污染研究。
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from datetime import date
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))



def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--start", type=str, default="2021-11-01")
    ap.add_argument("--pause-on-flood", type=float, default=120.0, help="疑似整段限流时的暂停秒数")
    ap.add_argument("--keep-quarantine", action="store_true", help="不隔离无法重建的旧文件")
    args = ap.parse_args()
    start = date.fromisoformat(args.start)
    end = date.today()

    from quant.config import get_settings
    from quant.core.markets import parse_instrument
    from quant.data.providers.xueqiu_provider import XueqiuProvider
    from quant.data.universe import cached_symbols
    from quant.server.context import build_data_service

    service = build_data_service(get_settings())
    store = service.store
    store_dir = Path(store.path_for("CN:000001").parent)
    symbols = cached_symbols(store)
    print(f"重建 {len(symbols)} 只（雪球口径，{start} ~ {end}）")

    marker_path = store_dir / ".xq_rebuild_done"
    done: set[str] = set()
    if marker_path.exists():
        done = {s.strip() for s in marker_path.read_text(encoding="utf-8").splitlines() if s.strip()}
    print(f"已完成 {len(done)} 只（断点续传）")

    prov = XueqiuProvider(pause=0.3, retries=3)
    ok = fail = 0
    rebuilt: set[str] = set(done)  # 本次运行中新增的也计入，收尾隔离要用**实时**集合
    failures: list[tuple[str, str]] = []
    consec_fail = 0
    todo = [s for s in symbols if s not in done]
    t0 = time.monotonic()
    with marker_path.open("a", encoding="utf-8") as marker:
        for i, symbol in enumerate(todo, 1):
            if consec_fail >= 20:
                print(f"连续 {consec_fail} 只失败——疑似整段限流，暂停 {args.pause_on_flood}s", flush=True)
                time.sleep(args.pause_on_flood)
                prov._reset_session()
                consec_fail = 0
            try:
                frame = prov.daily_ohlc(symbol, start, end)
                if len(frame) == 0:
                    raise ValueError("空表")
                store._save(parse_instrument(symbol), frame)
                ok += 1
                consec_fail = 0
                rebuilt.add(symbol)
                marker.write(symbol + "\n")
                marker.flush()
            except Exception as exc:  # noqa: BLE001 - 单只失败不中断
                fail += 1
                consec_fail += 1
                failures.append((symbol, str(exc)[:120]))
            if i % 100 == 0:
                rate = i / max(time.monotonic() - t0, 1e-9)
                eta = (len(todo) - i) / max(rate, 1e-9) / 60
                print(f"进度 {i}/{len(todo)}（ok {ok} / fail {fail}），{rate:.1f} 只/秒，剩余约 {eta:.0f} 分钟", flush=True)

    print(f"\n重建完成：成功 {ok}，失败 {fail}（含此前累计 {len(done)} 只）")
    for sym, err in failures[:15]:
        print(f"  [FAIL] {sym}: {err}")
    if failures:
        (store_dir / "rebuild_failures.txt").write_text(
            "\n".join(f"{s}\t{e}" for s, e in failures), encoding="utf-8"
        )
        print("失败清单已写入 data/store/rebuild_failures.txt（重跑本脚本可续传重试）")

    # 隔离：无法重建的旧文件留在原地会继续以拼盘口径污染研究
    if not args.keep_quarantine:
        quarantined = 0
        qdir = store_dir.parent / "store_quarantine"
        for symbol in symbols:
            # 用**实时**的 rebuilt 集合判断：done 只在启动时读了一次，
            # 不更新的话会把本次刚重建完的文件全部误隔离（真踩过）
            if symbol in rebuilt:
                continue
            src = store.path_for(symbol)
            if src is None or not Path(src).exists():
                continue
            qdir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(qdir / Path(src).name))
            quarantined += 1
        if quarantined:
            print(f"已隔离 {quarantined} 个无法重建的旧文件 → data/store_quarantine/")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
