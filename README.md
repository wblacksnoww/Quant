# Quant Terminal

多市场（**A股 / 美股 / 港股 / 虚拟货币 / 场外基金**）量化研究平台：
**事件驱动回测 + 模拟盘 + 实盘 + 风控 + Web 终端**。
一套撮合与会话代码同时服务回测、纸盘和实盘，差异只在时间驱动与订单去向，
避免"回测一套、实盘一套"的漂移。

> 仅用于研究与教学，不构成投资建议。**实盘功能默认关闭**，需显式开启环境变量并
> 二次确认；开启后程序会向交易所/券商发送真实委托，请自行承担交易结果与合规责任。
> A 股程序化交易需券商开通权限并按规定报备。详见 [docs/LIVE_TRADING.md](docs/LIVE_TRADING.md)。

## 特性

- **多市场行情与研究**：统一符号 `MARKET:CODE`（`CN:600519` / `US:AAPL` / `HK:00700` /
  `CRYPTO:BTC/USDT` / `FUND:007005`），日线与实时快照开箱可用；检索联想支持代码/名称并可按市场过滤；
  价格按币种显示（¥ / $ / HK$ / USDT），成交量统一以"股/币"计。
- **虚拟货币**：ccxt 对接 OKX/Binance/Gate 等交易所现货行情（交易所可配置），
  7×24 全周日历、T+0、无涨跌停、小数数量；回测/纸盘/蓝图全链路可用。
- **热门推荐与排行榜**：行情页搜索框下方按成交量推荐热门标的；排行榜支持
  A股/美股/港股/虚拟货币 × 今日/本周/本月 × 涨幅/跌幅/成交额（今日榜 5 秒刷新，
  周/月榜 30 秒；周/月为活跃榜单样本的窗口涨幅）。
- **指数卡片**：行情页顶部展示 12 个常用指数（A股/港股/美股）实时点数与涨跌，
  可编辑显示哪些、调整顺序（配置存浏览器），5 秒刷新。
- **可拖拽卡片布局**：行情页与仪表盘都是卡片网格，点「编辑布局」可拖动排序、
  切换宽/窄、隐藏卡片，布局存浏览器；刷新页面不会丢失。
- **账号级自选**：自选保存在服务端 `watchlist_items`，同一账号跨浏览器/设备同步；
  旧版浏览器 localStorage 自选首次登录会自动迁移。
- **实时行情**：自选表可选 1 秒刷新（后端快照 TTL 可配 `QUANT_QUOTE_TTL`），
  轮询为静默更新（不闪 loading）；标的详情页现价 3 秒刷新，虚拟货币直接取交易所实时价。
- **分钟级（高频）回测与模拟盘**：虚拟货币支持 1m/5m/15m/30m/60m K 线，回测按时间戳
  逐 bar 推进、模拟盘实时模式按分钟对齐更新活 bar；分钟历史按 (标的, 周期) Parquet 缓存
  并增量补齐。频率完全由用户选择：日线策略不受影响，要做分钟级就选 1m + 1 秒轮询。
- **K 线周期递进**：详情页支持今日（5 分钟）/本周（30 分钟）/本月/1-5 年，
  持续缩小会自动升级到更长周期（分钟 → 日线 → 周线 → 月线），刷新时保留缩放位置。
- **标的详情与一键启动**：行情页点击代码/名称进入详情页——K 线、交易规则
  （涨跌停/整手/T+0-T+1）、策略选择与参数，直接对这只标的启动模拟盘或实盘。
- **场外基金**：申购/赎回按净值确认份额，流水聚合持仓与收益，净值曲线、费率与
  补录修正；场内 ETF 走 A 股链路，搜索带 ETF 徽标。
- **事件驱动引擎**：策略在第 t 根 K 线收到行情，订单在 t+1 撮合，从机制上杜绝未来函数。
- **C++ 交易网关（完整）**：独立 `quant-gateway` 进程——策略层全部 C++：OKX 公共/私有 WS、
  tick→bar 聚合、网格/突破/动量三个纯 tick 策略、风控前置、WS 下单（clOrdId 幂等）、
  启动恢复（REST 拉余额/持仓）与 JSONL 审计。Python 业务层管生命周期/密钥/事件
  （GatewayManager + /api/gateway/*），前端「网关」页启停与实时事件流；
  策略可选网格/突破/tick 动量，或**直接从策略库挑你拼的蓝图**（`bar_spec`）。
- **C++ 加速核心**：回测热路径（撮合、账本、指标、拼装策略解释器、主循环）用 C++17 实现
  （`backend/cpp/`，pybind11 编译为 `quant._core`），与 Python 引擎逐点等价
  （等价性测试把门）；回测提速约 10~70 倍。无编译器环境自动回退 Python，功能无损。
- **持久化回测队列**：提交先落库（`queued`），worker 原子认领执行；进程重启后
  `queued` 任务保留、失联的 `running` 任务自动重新入队。多副本部署时不会重复执行。
- **多实例安全**：纸盘/实盘会话用数据库租约确保同一会话只由一个实例持有；
  stop/pause/resume/switch 通过数据库命令跨实例下发，状态快照让任意实例都能
  返回 `/sessions`（需共享 PostgreSQL；WebSocket 事件为实例本地，状态轮询为准）。
- **同一套交易组件**：按市场取规则与成本预设——A股整手/涨跌停/T+1/佣金/印花税/过户费，
  场内债券·货币·跨境·黄金 ETF 支持 T+0 回转；美股 lot=1、T+0 回转、T+1 交收、无涨跌停、低佣金，
  保证金账户可做空；港股每手 100 股、T+0 回转、T+2 交收、双边印花，做空仅限指定可空名单；
  虚拟货币小数数量、T+0、无交收周期、可做空。回测、纸盘与实盘完全一致。
- **实盘对接**：`LiveBroker + BrokerAdapter`——ccxt（虚拟货币，测试网可验证）与
  miniQMT（A股骨架，需 Windows + QMT 权限）。默认测试网、真实资金二次确认、
  服务端总开关三道闸门；启动对账、逐单撤单、全链路审计。
  **同一券商凭证同时只允许一个会话**（避免两套策略争抢同一笔真实资金），
  不同凭证（不同资金账户）可以并行。
- **模拟盘双模式**：`replay` 按倍速回放历史行情；`live` 盘中轮询快照（数据源不支持时回退最新收盘价并告警）。**同一账号可同时运行多个会话**（每个会话独立虚拟资金，默认上限 5 个）；支持**暂停/继续**，暂停保留账户、持仓与策略进度，「停止」后也能在历史会话里点「继续」从停止处接着跑（恢复现金、持仓与回放进度，沿用同一运行 ID）；历史会话可查看完整详情（指标、权益曲线、成交/委托/持仓/日志/配置）。
- **新闻/政策自动抓取**：默认抓取华尔街见闻（区块链/宏观，国内直连）与
  Cointelegraph/CoinDesk（RSS，走代理）；规则型分类器输出情绪、政策风险、事件类型，
  按**发布时间**（`min(published_at, effective_at)`）做 Point-in-Time 聚合，补录的历史
  新闻也能在回测里正常参与。也支持手工录入历史新闻用于回测补录。
- **新闻/政策因子**：录入新闻/政策条目（标题、情绪、政策风险、置信度、生效时间），
  后端按 Point-in-Time 聚合成 `sentiment` / `policy_risk` / `confidence` 因子；回测只使用
  当时可见的新闻，策略通过 `StrategyContext.news_factor()` 读取，不在 bar 内调外部 API。
  `sentiment` 同时携带**方向与量级**（事件强度 × 幅度，如「降息 50bp」强于「上涨 1%」），
  `policy_risk` 只统计打压性政策动作、`confidence` 衡量文本可判断程度。词表调整后可用
  `quant news rescore` 重算历史条目（`--dry-run` 先看差异）。
  内置「双均线 + 新闻政策」策略：金叉叠加新闻门槛，政策风险/负面情绪触发统一退出。
- **统一退出决策**：`ExitPolicy` 把止损、止盈、信号、新闻、政策风险收敛成唯一动作，
  订单携带结构化退出原因（`stop_loss` / `policy_risk` / `news_risk` / `signal` …），
  避免多个卖出接口和重复下单。
- **策略可插拔**：`ParamSpec` 自描述参数，前端自动渲染表单；新增策略无需改 API 或前端。
  另有「条件拼装策略」：网页下拉框拼买卖规则（spec v1）或 **蓝图编辑器**拖节点连线
  （spec v2 节点数据流图，React Flow 画布 + 三模板），免代码创建、存库、直接回测/纸盘；
  新闻情绪、政策风险、置信度、事件数也可作为字段直接拼进条件和蓝图节点。
- **策略共享与版本**：拼装策略默认私有；所有者可**完全共享**到公共库或**点对点**共享给指定用户。
  接收方可将共享策略加入自己的策略库（fork），源策略更新后显示「有更新」，可选择手动同步，
  不更新则保留旧版本；管理员可查看、停用、删除所有用户的拼装策略。
- **多用户与注册审核**：`admin` / `user` 角色；管理员创建账号、调整角色、停用与重置密码。
  登录页支持自助注册：图形验证码 + 管理员审核（pending → approved/rejected），审核通过前不能登录。
- **意见反馈**：登录用户可提交建议/问题，列表与处理状态仅管理员可见；反馈写入审计。
- **数据隔离**：回测、纸盘会话、自选与加密凭据按用户隔离（WebSocket 事件也按用户投递），管理员可查看全部记录。
- **风控前置**：单票仓位、单笔金额、持仓数、日内亏损、最大回撤、下单频率、黑名单、整手校验，拒绝原因落库。
- **完整指标**：总/年化收益、波动率、夏普、索提诺、最大回撤与持续期、卡玛、胜率、盈亏比、费用、换手、暴露、月度收益、基准超额。
- **Web 终端**：React + TypeScript + Vite + ECharts，覆盖行情、策略、回测、模拟盘、风控与安全设置。
- **安全默认值**：Argon2id 密码、JWT 轮换、TOTP 两步验证、AES-256-GCM 字段加密、SHA-256 审计哈希链、登录锁定与限流。
- **可安装 PWA**：内置 `manifest.webmanifest` + service worker，安卓 Chrome/桌面
  Chrome/Edge 可安装到主屏幕/桌面；只缓存应用外壳，不缓存 API/WebSocket；HTTPS 部署后
  浏览器菜单或顶部「安装应用」即可。开发模式不注册 service worker，避免热更新被缓存。
- **可部署**：多阶段 Docker 构建、Nginx 同源反代、Caddy 自动 HTTPS、SQLite/PostgreSQL、
  健康检查与非 root 运行；依赖锁定（pip/npm lock）+ alembic 迁移，CI 构建镜像、
  服务器一条命令更新（见 docs/DEPLOY.md §11）。

## 架构

Python 业务层 + C++ 策略层的混合架构（策略热路径已 C++ 化）：

```
┌────────────────────────────────────────────────────────────────┐
│  前端 SPA（React / ECharts，可安装 PWA）                         │
│  行情 · 新闻 · 策略 · 回测 · 模拟盘 · 实盘 · 网关 · 基金 · 风控  │
└────────────────┬───────────────────────────────┬───────────────┘
                 │ REST /api                     │ WebSocket /ws
┌────────────────▼───────────────────────────────▼───────────────┐
│  业务层 —— Python（FastAPI：认证 · 限流 · 审计 · 任务 · 凭据）    │
│                                                                │
│  BacktestManager 持久化队列 ──► BacktestEngine                  │
│                                  │ 分发：受支持策略走 C++        │
│  PaperManager / LiveManager ──► PaperEngine / LiveEngine        │
│                                （Python TradingSession 轮询）    │
│  GatewayManager ──子进程/TCP──► quant-gateway（C++，见下）        │
│  新闻抓取/因子 · 自选 · 反馈 · 策略共享 · 基金流水（Python）       │
└──────────────┬──────────────────────────────┬───────────────────┘
               │ quant._core（pybind11）       │ 子进程 + TCP JSON
┌──────────────▼──────────────┐  ┌─────────────▼─────────────────┐
│  C++ 回测核心 quant._core     │  │  C++ 交易网关 quant-gateway    │
│  账本 · 撮合 · 8 风控规则      │  │  OKX WS 公共行情(tick) + 私有  │
│  14 指标增量状态机            │  │  登录/下单(clOrdId 幂等)       │
│  拼装策略 v1/v2 解释器        │  │  TickEngine tick→bar 聚合     │
│  内置策略直译 · 回测主循环     │  │  网格/突破/动量(纯tick策略)     │
│  （与 Python 逐点等价，        │  │  qcore 风控 · 启动恢复(REST)   │
│   等价性测试把门，~70× 提速）   │  │  JSONL 审计 · 专职写线程(µs)   │
└─────────────────────────────┘  └───────────────────────────────┘
               │                                │
┌──────────────▼────────────────────────────────▼───────────────┐
│  数据层：DataStore(Parquet 缓存) · 分钟线增量缓存               │
│  akshare / csv / synthetic / crypto(ccxt) / fund(净值)         │
│  SQLAlchemy → SQLite / PostgreSQL · HKDF+AES-GCM · 审计链      │
└────────────────────────────────────────────────────────────────┘
```

### 策略执行路径（哪个策略在哪一层跑）

| 场景 | 拼装策略（蓝图/条件 spec v1/v2） | 内置策略（dual_ma 等） | 指标算子 | tick 策略 |
| --- | --- | --- | --- | --- |
| 回测 | **C++**（`_core` 主循环+解释器） | **C++**（直译版） | **C++**（增量状态机） | — |
| 模拟盘 / 实盘（Python 引擎） | **C++**（SpecEvaluator 信号计算；撮合/记账仍 Python） | Python（builtin/*.py） | **C++**（拼装）/ Python（内置） | — |
| C++ 交易网关 | **C++**（`bar_spec` 类型，bar 收盘触发） | 尚未接入 | **C++** | **C++**（网格/突破/动量，每 tick） |

- **拼装策略（你在前端拼的）在所有场景的信号计算都走 C++**：回测走 C++ 主循环，
  模拟盘/实盘走 `_core.SpecEvaluator`（窗口重喂，与 Python `history(n)` 滑窗口径一致，
  支持新闻因子列），网关用 `bar_spec` 类型。
- **没有 Python 回退**：拼装策略与已移植的内置策略缺失 C++ 扩展时直接报错，
  不会静默降级到解释器（Docker/CI 构建保证扩展存在）。
- 仍在 Python 引擎路径的只有：`news_dual_ma`（新闻策略尚未移植）与带 benchmark 的回测。
- 引擎级等价性由测试保证：内置策略「Python 引擎 vs 全 C++ 引擎」成交序列与权益曲线逐点一致。

更详细的分层、事件顺序与扩展点见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)；
框架目录地图与结构审查清单见 [`docs/PROJECT_MAP.md`](docs/PROJECT_MAP.md)；
可渲染的框架图（Mermaid）见 [`docs/FRAMEWORK.md`](docs/FRAMEWORK.md)；
实盘接入步骤与安全边界见 [`docs/LIVE_TRADING.md`](docs/LIVE_TRADING.md)；
部署与持续更新见 [`docs/DEPLOY.md`](docs/DEPLOY.md)（含 §11 云端部署）。

## 快速开始（Docker，推荐）

前置：Docker 24+ 与 Compose v2.24+。

```bash
git clone <repo> quant-trading && cd quant-trading

# 生成 .env：随机主密钥、管理员口令、域名
./scripts/init-secrets.sh localhost

# 构建并启动（首次会拉取镜像与依赖）
docker compose up -d --build

# 打开 http://localhost:8080
# 用户名 admin，密码见 .env 的 QUANT_ADMIN_PASSWORD
```

数据源默认为 `akshare`。容器内置了 `data/cache` 的 CSV 历史行情作为离线兜底；
首次启动若外网不可达，可在 `.env` 中改为：

```dotenv
QUANT_DATA_PROVIDER=csv
QUANT_FALLBACK_PROVIDERS=["synthetic"]
```

### 虚拟货币 / 实盘

```dotenv
# 虚拟货币行情：默认 okx；国外交易所直连不畅时配代理
QUANT_CRYPTO_EXCHANGE=okx
#QUANT_CRYPTO_PROXY=http://127.0.0.1:10808

# 实盘总开关（默认 false）：开启后在「实盘」页创建/选择 broker 凭据，
# 默认走测试网；真实资金需再勾选确认。详见 docs/LIVE_TRADING.md
#QUANT_ENABLE_LIVE_TRADING=true
```

用 Docker 跑虚拟货币回测时，把 `QUANT_DATA_PROVIDER` 设为 `crypto`
（或把它加进 `QUANT_FALLBACK_PROVIDERS`），标的写 `CRYPTO:BTC/USDT`。
场外基金的数据源是 `fund`（akshare），通过「基金」页直接使用，不影响主数据链。

登录后建议立即：修改密码 → 启用两步验证 → 保存恢复码。

## 生产部署（云端）

推荐用一键脚本部署：直接拉 CI 构建好的镜像，**不在服务器编译**。

```bash
git clone --depth 1 <repo> quant-trading && cd quant-trading
./scripts/quick-deploy.sh quant.example.com
```

脚本会生成 `.env`（随机主密钥/管理员口令）、拉取 GHCR 镜像、启动 PostgreSQL 栈，
并自检后打印登录账号。**默认不启用内置 Caddy**：

- 适合服务器上**已有 nginx / 反向代理**：前端只监听 `127.0.0.1:8080`，
  由宿主机 nginx 把域名反代过去（WebSocket 头配置见
  [docs/DEPLOY.md](docs/DEPLOY.md) §11.2）；
- 需要内置 Caddy 自动 HTTPS（占用 80/443）时加参数：
  `./scripts/quick-deploy.sh quant.example.com --caddy`；
- 从 Caddy 切回 nginx 共存：`--no-caddy`；
- 服务器本地构建（不走 GHCR）：`--build`。

首次启动会自动完成：PostgreSQL 初始化 → alembic 建表 → 创建管理员。
生产模式不再使用 `create_all`，模型改动需提交迁移（流程见 DEPLOY §7）。

### 持续更新

```bash
./scripts/quick-deploy.sh quant.example.com          # 拉最新镜像并重启
./scripts/quick-deploy.sh quant.example.com <sha>    # 固定版本 / 回滚
```

也可以在服务器上 `git pull` 后本地构建更新：`./scripts/update.sh main`
（自动备份 → 拉取 → 构建 → 迁移 → 自检）。

更新注意事项：

- 只支持单实例（纸盘/实盘会话与 WebSocket 在进程内存），重启会有数秒中断；
- **不要** `docker compose down -v`（会删除数据库卷）；
- **不要** 重新运行 `init-secrets.sh --force`（主密钥变化后 TOTP/凭据无法解密）；
- 更新前建议 `./scripts/backup.sh` + `pg_dump`，并离线备份 `.env`。

### 运维

```bash
docker compose logs -f backend     # 日志
./scripts/verify.sh                # 容器/API/审计自检
./scripts/backup.sh                # 备份 /app/data（行情缓存、SQLite）
./scripts/migrate.sh               # 手动执行数据库迁移（幂等，通常不需要）
```

**务必备份 `QUANT_MASTER_KEY`**：丢失后所有加密凭据与 TOTP 种子不可恢复。

## 本地开发

```bash
# 后端 + 前端（本机需 Python 3.11+；前端需 Node 20+）
./scripts/dev.sh
```

脚本会创建 `.venv`、安装依赖并启动：

- 后端 <http://127.0.0.1:8000>，交互式 API 文档 `/docs`
- 前端 <http://localhost:5173>，Vite 代理 `/api` 与 `/ws`

也可以只跑后端：

```bash
cd backend
QUANT_ENV=development QUANT_DATA_PROVIDER=csv ../.venv/bin/python -m quant.cli serve --reload
```

首次启动自动生成开发主密钥 `data/master.key`，并创建管理员（未配置 `QUANT_ADMIN_PASSWORD` 时随机生成，见日志）。

### 参与开发前先读

| 文档 | 内容 |
|---|---|
| [CONTRIBUTING.md](CONTRIBUTING.md) | 分支命名、提交规范、PR 流程、测试门槛、C++ 改动的特别要求 |
| [docs/COLLABORATION.md](docs/COLLABORATION.md) | 分支保护、required checks、标签体系、权限（这些只能网页/API 配） |
| [docs/COMPUTE_BOUNDARY.md](docs/COMPUTE_BOUNDARY.md) | 哪些在 C++、哪些在 Python，改什么需要碰 C++ |

一次装好本地质量门（提交时自动 lint + 校验提交信息）：

```bash
pip install pre-commit
pre-commit install --install-hooks
pre-commit install --hook-type commit-msg
```

> 编译 C++ 核心后务必确认真的用上了新产物：
> `cd backend && python setup.py build_ext --inplace && python -c "from quant import core_native; print(core_native.native_status())"`
> ABI 不匹配时 `ImportError` 会被捕获并**静默回退 Python 路径**——测试照样全绿，但测的是另一条腿。

## 常用 CLI

```bash
quant serve --host 0.0.0.0 --port 8000     # 启动 Web 服务
quant backtest --strategy dual_ma --symbols 600519,000001 \
               --start 2024-01-02 --end 2024-06-28 --cash 1000000 \
               --output report.json         # 命令行回测（默认 data provider=csv 时，
                                            # 区间需落在 data/cache 种子内，见目录结构说明）
quant fetch --symbols 600519,000001 --years 5   # 预拉行情
quant data sync --start-year 2018           # 同步基本面（PIT 口径的业绩报表 + 披露日历）
quant data prices --years 5                 # 批量拉全市场日线（腾讯 qfq 源；约 15 分钟/5000 只，
                                            #   超量限流 501 时等几分钟重跑即可续传）
quant data valuation --freq monthly         # 月度估值/股本快照（总股本、流通股本、PE/PB/PS）
quant data financial --start-year 2018      # 深度财务：三张报表 → ROA/负债率/周转/同比
quant data amount --years 5                 # 成交额真值（搜狐，一次请求给全历史）
quant data coverage                         # 数据覆盖度体检：五张表的口径与缺失率
quant factor list                           # 列出 36 个因子及其方向、窗口
quant factor ic --horizon 5 --groups 5      # 因子 IC / 分层 / 多空 / 换手评估
quant doctor                                # 环境、密钥、数据库自检
quant keygen --file master.key              # 生成主密钥
quant user create --username alice --password '...' --role user
quant user passwd --username admin --password '...'   # 忘记密码时重置（并解除锁定）
quant news rescore                          # 按当前打分器重算历史新闻因子（--dry-run 先看）
```

### 基本面与因子的使用顺序

```bash
quant data prices --years 5         # 1. 行情：全市场日线落盘（5000 只 ≈ 212 MB）
quant data sync --start-year 2018   # 2. 业绩报表：35 期 × 5500 只 ≈ 16 万行
quant data valuation --freq monthly # 3. 股本/市值：61 期 × 5200 只 ≈ 30 万行
quant data financial --start-year 2018  # 4. 深度财务：35 期 × 5600 只 ≈ 18 万行
quant data amount --years 5         # 5. 成交额真值：600 万行（20 分钟，可中断续跑）
quant data coverage                 # 6. 确认覆盖（会提示还差哪些标的）
quant factor ic                     # 7. 评估因子有效性（36 个因子，全市场约 6 分钟）
```

**跑全市场 IC 时要设 `MALLOC_ARENA_MAX=2`**。容器里 `ulimit -v` 常被限到 4 GB，
glibc 会按线程数各预留 64 MB 的 arena，几十个线程光"预留"就能把地址空间占满，
表现为「明明只用了几百 MB 却报 `Unable to allocate 39.8 MiB`」：

```bash
MALLOC_ARENA_MAX=2 quant factor ic --rebalance 5
```

**行情缓存必须单一复权口径**。曾经的默认源（新浪）没有复权参数，返回的是
不复权价，却写进了 `_qfq` 缓存——与其它时段拉的片段拼在一起，同一文件里
混着两种复权基准，25% 的文件在除权日附近出现「超涨跌停」的假收益，动量/
波动/反转因子被系统性污染。现在的约束：日线同步只用腾讯 qfq（CLI 已挡掉
sina），雪球用于全量重建（`scripts/rebuild_prices.py`，带断点续传）。判断
缓存是否被污染的快办法：连续收盘自比出现超过涨跌停的单日收益，就是除权
没被平滑掉的信号。

基本面数据带 **PIT（point-in-time）口径**：每行同时记录报告期
``report_date`` 与真实公告日 ``announce_date``，可用日 ``available_at``
= 公告日 + 1 天。回测在 2025 年 1 月读到的最新年报，一定是 2024 年 4 月前
就已经公告的那一份——不会出现"用两个月后才公开的财报做当时的决策"。

披露日历整批缺失时退到法定截止日（一季报 4/30、半年报 8/31、三季报 10/31、
年报次年 4/30）并标记 ``pit_source=statutory``；有余力的期次会全部走真实
公告日（``actual``）。股票池以披露表为准，自动排除新三板与「报告期之后才上市」
的标的——后者是标准的 listing bias，不剔除会让回测选中一只当时买不到的股票。


容器内执行：`docker compose exec backend quant doctor`。

## 目录结构

```
quant-trading/
├── backend/
│   ├── quant/
│   │   ├── core/         # 类型、事件、时钟、账户与持仓
│   │   ├── data/         # 数据源、交易日历、parquet 缓存、PIT 基本面、股票池
│   │   ├── factors/      # 因子定义库、截面引擎、IC/分层有效性分析
│   │   ├── execution/    # 费用、交易规则、撮合、模拟券商
│   │   ├── strategy/     # 策略基类/注册表/指标/内置策略
│   │   ├── risk/         # 8 条风控规则与 RiskManager
│   │   ├── engine/       # 统一会话、回测、纸盘
│   │   ├── metrics/      # 绩效指标
│   │   ├── security/     # 加密、密码、JWT、TOTP、审计链
│   │   ├── storage/      # SQLAlchemy 模型/仓储
│   │   ├── server/       # FastAPI、路由、WS、任务管理
│   │   └── cli.py
│   ├── alembic/        # 数据库迁移（生产启动自动 upgrade）
│   └── tests/
├── frontend/             # React + TypeScript + Vite + ECharts
├── deploy/               # Dockerfile、Nginx、Caddy
├── docs/                 # 架构、安全、部署
├── scripts/              # 密钥初始化、开发、更新、备份、自检、迁移、依赖锁
├── legacy/               # 重写前的 backtrader 学习版（归档，不参与构建）
├── data/cache/           # 旧版 CSV 行情种子
├── docker-compose*.yml
└── .env.example
```

## 配置

所有后端配置使用 `QUANT_` 前缀，既可用环境变量，也可用 `.env`。常用项：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `QUANT_ENV` | `development` | `production` 下拒绝自动生成主密钥 |
| `QUANT_MASTER_KEY` | — | 32 字节 base64/hex 根密钥 |
| `QUANT_MASTER_KEY_FILE` | — | 从文件读取根密钥 |
| `QUANT_DATABASE_URL` | `sqlite:///data/quant.db` | 支持 `postgresql+psycopg://...` |
| `QUANT_DATA_PROVIDER` | `akshare` | `akshare` / `csv` / `synthetic` |
| `QUANT_FALLBACK_PROVIDERS` | `["csv"]` | 主源失败后的降级链 |
| `QUANT_DEFAULT_SYMBOLS` | `600519,000001,300059` | 默认股票池（裸代码按 A 股解析） |
| `QUANT_ACCESS_TOKEN_TTL` | `900` | access token 秒数 |
| `QUANT_REFRESH_TOKEN_TTL` | `604800` | refresh token 秒数（轮换） |
| `QUANT_REQUIRE_TOTP` | `false` | 是否强制所有账号启用 2FA |
| `QUANT_MAX_CONCURRENT_BACKTESTS` | `2` | 并发回测上限 |
| `QUANT_MAX_QUEUED_BACKTESTS` | `200` | 回测队列上限（含排队与运行中） |
| `QUANT_NEWS_AUTO_FETCH` | `true` | 新闻/政策自动抓取总开关 |
| `QUANT_NEWS_FETCH_INTERVAL` | `120` | 自动抓取间隔（秒） |
| `QUANT_NEWS_PROXY` | — | RSS 代理，留空复用 `QUANT_CRYPTO_PROXY` |
| `QUANT_NEWS_FEEDS` | 内置源 | 自定义源 JSON 数组 |
| `QUANT_ALLOWED_ORIGINS` | localhost | CORS 白名单（JSON 数组） |

完整模板见 [`.env.example`](.env.example)。

## 安全

- 密码：Argon2id（自动升级旧 scrypt 哈希），登录失败锁定。
- 会话：HS256 JWT；access 15 分钟、refresh 7 天且每次刷新轮换、可吊销；access token 只存前端内存。
- 两步验证：TOTP + 一次性恢复码；种子用字段密钥加密。
- 字段加密：HKDF-SHA256 派生子密钥，AES-256-GCM，AAD 绑定字段上下文，密文带版本。
- 审计：SHA-256 哈希链，提供完整性校验接口。
- 传输：TLS 由内置 Caddy 或宿主机 nginx 终结；前端 Nginx 注入 CSP、X-Frame-Options 等响应头。
- 容器：非 root、无源码热挂载、主密钥不写入镜像。

细节与威胁模型见 [`docs/SECURITY.md`](docs/SECURITY.md)。

## API

启动后访问 `/docs`（Swagger）或 `/redoc`。主要资源：

```
POST /api/auth/login             登录（可带 TOTP）
GET  /api/auth/captcha           注册图形验证码
POST /api/auth/register          自助注册（待管理员审核）
POST /api/feedback               提交意见/建议（仅管理员可查看列表）
POST /api/backtests              提交回测（异步，202；symbols 用 MARKET:CODE，混市场 422）
GET  /api/backtests/{id}         结果：指标、权益曲线、成交、委托
GET  /api/market/markets         市场元信息（CN/US/HK：名称、币种、货币符号）
GET  /api/market/bars            日线（symbol=MARKET:CODE）
GET  /api/market/klines          任意周期 K 线（1m/5m/15m/30m/60m/1d/1w/1M）
GET  /api/market/indices         指数快照（12 个常用指数）
GET  /api/market/ranking         排行榜（今日/本周/本月 × 涨幅/成交额）
GET  /api/news/items             新闻/政策条目（可按标的过滤）
POST /api/news/items             录入新闻/政策（情绪、政策风险、生效时间）
GET  /api/news/factors           Point-in-Time 新闻因子（情绪/政策风险/置信度）
POST /api/news/fetch             立即抓取一次新闻源
GET  /api/news/status            自动抓取状态与上次结果
DELETE /api/news/items/{id}      删除新闻条目
GET  /api/market/quote           实时快照（多源聚合，含名称/涨跌/量额/market/currency）
GET  /api/market/search          标的检索（代码/名称，可带 market=CN|US|HK）
POST /api/paper/start            启动模拟盘（同账号可多开）
POST /api/paper/pause            暂停（保留账户/持仓/策略进度）
POST /api/paper/resume           从暂停处继续（运行中会话）
POST /api/paper/continue         从停止处继续（历史会话，恢复账户与进度）
POST /api/paper/stop             停止（按 run_id，结束会话）
DELETE /api/paper/runs/{run_id}  删除历史纸盘记录
GET  /api/paper/sessions         运行中的会话列表
POST /api/paper/switch           运行中切换策略
GET  /api/paper/state            实时状态
GET  /api/watchlist              我的自选（账号级）
PUT  /api/watchlist              覆盖保存自选（最多 30 个）
POST /api/live/start             启动实盘（测试网默认，三重闸门）
POST /api/live/pause             暂停实盘（保留持仓，可继续）
POST /api/live/resume            继续实盘
GET  /api/funds/holdings         场外基金持仓与收益
GET  /api/risk/rules             风控规则目录
GET  /api/strategies/custom      我的拼装策略（免代码策略 CRUD，仅本人可见）
POST /api/strategies/custom      创建拼装策略（spec 白名单校验）
GET  /api/strategies/shared      共享给我的策略（完全共享 + 点对点）
POST /api/strategies/shared/{id}/fork  加入共享策略到我的策略库
POST /api/strategies/custom/{id}/sync  同步共享副本到最新版本
POST /api/strategies/custom/{id}/shares 完全/点对点共享
GET  /api/admin/users            用户管理（仅管理员）
PATCH /api/admin/users/{id}/approval  审核注册（通过/拒绝）
GET  /api/admin/feedback         用户反馈列表（仅管理员）
GET  /api/system/info            系统与加密信息
WS   /ws?token=<access_token>    进度、成交、状态事件
```

## 测试

```bash
cd backend
../.venv/bin/python -m pytest -q
```

C++ 加速核心在 `pip install` 时自动编译（需要 g++/clang 与 Python 头文件，如
`apt install python3.12-dev`）；无编译器时用 `QUANT_SKIP_NATIVE=1` 跳过，
回测自动回退 Python 路径，功能完全一致只是变慢。

覆盖：加密 AAD 防篡改、密码哈希、JWT 类型隔离、撮合与费用（含港美预设）、回测确定性、
风控规则、多市场符号解析与 API 契约、实时快照三市场解析、API 认证、
条件拼装策略（spec 白名单 + 用户隔离 + 引擎端到端；v1 条件与 v2 蓝图节点图）、
虚拟货币数据源与 T+0/TIF、场外基金申赎聚合、实盘适配器与 LiveBroker 状态机、
运行中策略切换、指数/排行榜/分钟线契约。
后端 pytest 全套 **279 项**（`pytest --collect-only` 与 README/文档口径一致）。

## 许可

MIT。历史学习版代码保留在 `legacy/`，仅作参考。
