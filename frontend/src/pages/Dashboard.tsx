/** 仪表盘：以交易为主线的总览。
 *
 * 自上而下按「钱 → 正在跑的任务 → 研究 → 信息」排列：
 * 1. 交易总览：模拟盘 / 实盘 / 网关 / 回测四个最关键的数字；
 * 2. 运行中：模拟盘、实盘、网关的全部会话汇成一张表，点「查看」直达对应页面；
 * 3. 最近回测；
 * 4. 最新资讯 + 自选异动；
 * 5. 系统状态。
 *
 * 运维细节不在首页铺开：行情缓存明细默认隐藏（「编辑布局」可打开），
 * 加密与认证配置在设置页。 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  backtestApi,
  gatewayApi,
  liveApi,
  marketApi,
  newsApi,
  paperApi,
  systemApi,
  watchlistApi,
} from '../api/client'
import type {
  DataCacheItem,
  GatewayStatus,
  Health,
  LiveState,
  NewsItem,
  PaperState,
  QuoteItem,
  RunSummary,
} from '../api/types'
import { CardBoard } from '../components/CardBoard'
import { Badge, Banner, Card, Empty, Loading, Stat, StatusBadge } from '../components/ui'
import { IconFlask, IconPlay, IconRefresh } from '../components/icons'
import { usePolling } from '../hooks/usePolling'
import {
  cx,
  displayCode,
  fmtDateTime,
  fmtMoney,
  fmtPct,
  fmtPrice,
  fmtSignedPct,
  moveTone,
} from '../utils/format'
import { eventTypeLabel, sentimentTag } from '../utils/news'
import { gatewayStrategyLabel } from '../utils/gateway'
import { symbolToSegment } from '../utils/symbolPath'

function uptimeText(seconds: number): string {
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  if (days > 0) return `${days} 天 ${hours} 小时`
  if (hours > 0) return `${hours} 小时 ${minutes} 分`
  return `${minutes} 分`
}

/** 「运行中」表的一行：模拟盘、实盘、网关三种来源拍平成同一形状。 */
interface SessionRow {
  key: string
  kind: string
  tone: 'neutral' | 'accent' | 'warn'
  to: string
  strategy: string
  symbols: string[]
  equity?: number
  totalReturn?: number
  status: string
  startedAt: string | null
  note: string
}

function sessionRows(paper: PaperState[], live: LiveState[], gateway: GatewayStatus | null): SessionRow[] {
  const rows: SessionRow[] = []
  for (const item of paper) {
    rows.push({
      key: `paper:${item.run_id}`,
      kind: '模拟盘',
      tone: 'neutral',
      to: '/paper',
      strategy: item.strategy_id,
      symbols: item.symbols ?? [],
      equity: item.equity,
      totalReturn: item.total_return,
      status: item.status,
      startedAt: item.started_at ?? null,
      note: item.mode === 'replay' ? '历史回放' : '实时行情',
    })
  }
  for (const item of live) {
    rows.push({
      key: `live:${item.run_id}`,
      kind: '实盘',
      tone: item.sandbox ? 'neutral' : 'warn',
      to: '/live',
      strategy: item.strategy_id,
      symbols: item.symbols ?? [],
      equity: item.equity,
      totalReturn: item.total_return,
      status: item.status,
      startedAt: item.started_at ?? null,
      note: `${item.adapter}${item.sandbox ? ' · 沙盒' : ' · 真实资金'}`,
    })
  }
  if (gateway?.running) {
    rows.push({
      key: 'gateway',
      kind: '网关',
      tone: gateway.mode === 'live' ? 'warn' : 'neutral',
      to: '/gateway',
      strategy: gatewayStrategyLabel(gateway.strategy),
      symbols: gateway.symbols ?? [],
      status: gateway.strategy_running ? 'running' : 'idle',
      startedAt: null,
      note: gateway.mode === 'live' ? '直连交易所 · 真实资金' : '直连交易所 · 模拟',
    })
  }
  return rows
}

/** 权益合计与累计收益率：多个会话的收益率不能相加，只在单会话时给出。 */
function accountSummary(sessions: Array<{ equity: number; total_return: number }>) {
  if (sessions.length === 0) return null
  return {
    count: sessions.length,
    equity: sessions.reduce((sum, item) => sum + (item.equity ?? 0), 0),
    totalReturn: sessions.length === 1 ? sessions[0].total_return : null,
  }
}

function accountSub(summary: ReturnType<typeof accountSummary>, prefix: string): string {
  if (!summary) return '暂无运行中的会话'
  const parts = [`${summary.count} 个会话`]
  if (summary.totalReturn != null) parts.unshift(`${fmtSignedPct(summary.totalReturn)} 累计收益`)
  return [prefix, ...parts].filter(Boolean).join(' · ')
}

// 首页是信息的入口，布局沿用旧版本会得到「系统概览在上、模拟盘在第四行」的旧顺序，
// 所以换一个存储键：所有人第一次打开都按新的信息流排。
const LAYOUT_KEY = 'quant.layout.dashboard.v2'

export function DashboardPage() {
  const [health, setHealth] = useState<Health | null>(null)
  const [runs, setRuns] = useState<RunSummary[]>([])
  const [cache, setCache] = useState<DataCacheItem[]>([])
  const [news, setNews] = useState<NewsItem[]>([])
  const [paper, setPaper] = useState<PaperState[]>([])
  const [live, setLive] = useState<LiveState[]>([])
  const [gateway, setGateway] = useState<GatewayStatus | null>(null)
  const [watchlist, setWatchlist] = useState<string[]>([])
  const [quotes, setQuotes] = useState<Record<string, QuoteItem>>({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  // 研究/资讯类数据：变化慢，低频刷新
  const loadResearch = useCallback(async () => {
    const [healthResult, runsResult, cacheResult, newsResult] = await Promise.allSettled([
      systemApi.health(),
      backtestApi.list(8),
      marketApi.cache(),
      newsApi.items(undefined, 12),
    ])
    if (healthResult.status === 'fulfilled') setHealth(healthResult.value)
    if (runsResult.status === 'fulfilled') setRuns(runsResult.value)
    if (cacheResult.status === 'fulfilled') setCache(cacheResult.value)
    if (newsResult.status === 'fulfilled') setNews(newsResult.value)
    // 不先清空再置位：同值赋值不触发重渲染，轮询时横幅不会每 30 秒闪一下
    const failed = [healthResult, runsResult, newsResult].some((item) => item.status === 'rejected')
    setError(failed ? '部分数据加载失败，请检查后端服务' : '')
  }, [])

  // 交易类数据：权益、会话、自选报价，高频刷新
  const watchlistRef = useRef<string[]>([])
  const loadTrading = useCallback(async () => {
    const [paperResult, liveResult, gatewayResult, watchResult] = await Promise.allSettled([
      paperApi.sessions(),
      liveApi.sessions(),
      gatewayApi.status(),
      watchlistApi.list(),
    ])
    if (paperResult.status === 'fulfilled') setPaper(paperResult.value)
    if (liveResult.status === 'fulfilled') setLive(liveResult.value)
    if (gatewayResult.status === 'fulfilled') setGateway(gatewayResult.value)
    if (watchResult.status === 'fulfilled') {
      watchlistRef.current = watchResult.value
      setWatchlist(watchResult.value)
    }
    const symbols = watchlistRef.current
    if (symbols.length === 0) {
      setQuotes({})
      return
    }
    try {
      const result = await marketApi.quote(symbols)
      setQuotes(result.quotes)
    } catch {
      // 行情源暂时不可用时保留上一次的报价，不影响其余板块
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    void Promise.all([loadResearch(), loadTrading()]).then(() => {
      if (!cancelled) setLoading(false)
    })
    return () => {
      cancelled = true
    }
  }, [loadResearch, loadTrading])

  usePolling(loadTrading, { interval: 8000, immediate: false })
  usePolling(loadResearch, { interval: 30000, immediate: false })

  const runningCount = runs.filter((run) => run.status === 'running' || run.status === 'pending').length
  const finished = runs.filter((run) => run.status === 'finished' && run.metrics)
  const best = finished.reduce<RunSummary | null>((acc, run) => {
    const sharpe = Number(run.metrics.sharpe ?? -Infinity)
    const bestSharpe = acc ? Number(acc.metrics.sharpe ?? -Infinity) : -Infinity
    return sharpe > bestSharpe ? run : acc
  }, null)
  const cachedRows = cache.reduce((sum, item) => sum + item.rows, 0)

  const paperSummary = accountSummary(paper)
  const liveSummary = accountSummary(live)
  const liveReal = live.some((item) => !item.sandbox)
  const gatewayPositions = Object.keys(gateway?.positions ?? {}).length
  const gatewayTicks = Number(gateway?.stats?.ticks ?? 0)
  const gatewaySymbols = gateway?.symbols ?? []

  const rows = useMemo(() => sessionRows(paper, live, gateway), [paper, live, gateway])

  const latestNews = useMemo(
    () =>
      [...news]
        .sort((a, b) =>
          (b.published_at ?? b.created_at ?? '').localeCompare(a.published_at ?? a.created_at ?? ''),
        )
        .slice(0, 6),
    [news],
  )

  const movers = useMemo(
    () =>
      Object.values(quotes)
        .filter((quote) => quote.change_pct != null)
        .sort((a, b) => Math.abs(b.change_pct ?? 0) - Math.abs(a.change_pct ?? 0))
        .slice(0, 8),
    [quotes],
  )

  if (loading) {
    return <Loading text="正在加载仪表盘…" />
  }

  return (
    <div className="col" style={{ gap: 0 }}>
      {error && <Banner kind="warn">{error}</Banner>}
      <CardBoard
        storageKey={LAYOUT_KEY}
        items={[
          {
            id: 'overview',
            title: '交易总览',
            wide: true,
            render: () => (
              <Card flush>
                <div className="stat-strip">
                  <Stat
                    label="模拟盘权益"
                    value={paperSummary ? fmtMoney(paperSummary.equity) : '-'}
                    sub={accountSub(paperSummary, '')}
                    tone={paperSummary?.totalReturn != null ? moveTone(paperSummary.totalReturn) : undefined}
                  />
                  <Stat
                    label="实盘权益"
                    value={liveSummary ? fmtMoney(liveSummary.equity) : '-'}
                    sub={accountSub(liveSummary, liveReal ? '真实资金' : liveSummary ? '沙盒' : '')}
                    tone={liveSummary?.totalReturn != null ? moveTone(liveSummary.totalReturn) : undefined}
                  />
                  <Stat
                    label="网关"
                    value={gateway?.running ? (gateway.strategy_running ? '策略运行中' : '已连接') : '未启动'}
                    sub={
                      gateway?.running
                        ? [
                            gatewayStrategyLabel(gateway.strategy),
                            `${gatewaySymbols.length} 个标的`,
                            `${gatewayTicks.toLocaleString('zh-CN')} ticks`,
                            `${gatewayPositions} 笔持仓`,
                            gateway.mode === 'live' ? '真实资金' : '模拟',
                          ]
                            .filter(Boolean)
                            .join(' · ')
                        : 'tick 级策略直连交易所'
                    }
                  />
                  <Stat
                    label="回测任务"
                    value={runningCount > 0 ? `${runningCount} 个进行中` : '当前空闲'}
                    sub={
                      best && best.metrics.total_return !== undefined
                        ? `最佳夏普 ${Number(best.metrics.sharpe ?? 0).toFixed(2)} · ${fmtSignedPct(best.metrics.total_return)}`
                        : `${runs.length} 条近期记录`
                    }
                    tone={runningCount > 0 ? 'accent' : undefined}
                  />
                </div>
              </Card>
            ),
          },
          {
            id: 'sessions',
            title: '运行中',
            wide: true,
            render: () => (
              <Card title="运行中" description="模拟盘、实盘与网关的全部会话" flush>
                {rows.length === 0 ? (
                  <Empty
                    title="当前没有运行中的会话"
                    hint="先用模拟盘在历史行情上验证策略，再交给网关直连交易所。"
                    action={
                      <Link to="/paper" className="btn btn-sm">
                        <IconPlay /> 启动模拟盘
                      </Link>
                    }
                  />
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>类型</th>
                          <th>策略</th>
                          <th>标的</th>
                          <th className="right">权益</th>
                          <th className="right">累计收益</th>
                          <th>状态</th>
                          <th>开始时间</th>
                          <th />
                        </tr>
                      </thead>
                      <tbody>
                        {rows.map((row) => (
                          <tr key={row.key}>
                            <td>
                              <Badge tone={row.tone}>{row.kind}</Badge>
                            </td>
                            <td className="strong">{row.strategy}</td>
                            <td className="tiny nowrap">
                              {row.symbols.slice(0, 3).map(displayCode).join(' · ')}
                              {row.symbols.length > 3 && ` +${row.symbols.length - 3}`}
                            </td>
                            <td className="right num">{row.equity != null ? fmtMoney(row.equity) : '-'}</td>
                            <td
                              className={cx(
                                'right num',
                                row.totalReturn != null && moveTone(row.totalReturn),
                              )}
                            >
                              {row.totalReturn != null ? fmtSignedPct(row.totalReturn) : '-'}
                            </td>
                            <td>
                              <StatusBadge status={row.status} />
                            </td>
                            <td className="tiny faint nowrap">
                              {row.note}
                              {row.startedAt ? ` · ${fmtDateTime(row.startedAt)}` : ''}
                            </td>
                            <td className="right">
                              <Link to={row.to} className="btn btn-sm btn-ghost">
                                查看
                              </Link>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </Card>
            ),
          },
          {
            id: 'runs',
            title: '最近回测',
            wide: true,
            render: () => (
              <Card
                title="最近回测"
                description="点击策略名打开完整结果"
                actions={
                  <>
                    <Link to="/backtest" className="btn btn-sm btn-primary">
                      <IconFlask /> 新建回测
                    </Link>
                    <button
                      type="button"
                      className="btn btn-sm btn-ghost btn-icon"
                      aria-label="刷新最近回测"
                      onClick={() => void loadResearch()}
                    >
                      <IconRefresh />
                    </button>
                  </>
                }
                flush
              >
                {runs.length === 0 ? (
                  <Empty title="还没有回测记录" hint="从策略库选一个策略，提交第一次回测。" />
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>策略</th>
                          <th>标的</th>
                          <th>状态</th>
                          <th className="right">收益率</th>
                          <th className="right">夏普</th>
                          <th className="right">最大回撤</th>
                          <th>提交时间</th>
                        </tr>
                      </thead>
                      <tbody>
                        {runs.map((run) => (
                          <tr key={run.run_id}>
                            <td className="strong">
                              <Link
                                to={`/backtest?run=${run.run_id}`}
                                className="truncate"
                                style={{ display: 'block', maxWidth: 170 }}
                              >
                                {run.strategy_id}
                              </Link>
                            </td>
                            <td className="mono tiny">{run.symbols.join(' · ')}</td>
                            <td>
                              <StatusBadge status={run.status} />
                            </td>
                            <td
                              className={cx(
                                'right num',
                                run.status === 'finished' && moveTone(Number(run.metrics?.total_return ?? 0)),
                              )}
                            >
                              {run.status === 'finished' ? fmtSignedPct(run.metrics?.total_return) : '-'}
                            </td>
                            <td className="right num">
                              {run.status === 'finished' ? Number(run.metrics?.sharpe ?? 0).toFixed(2) : '-'}
                            </td>
                            <td className="right num down">
                              {run.status === 'finished' ? fmtPct(run.metrics?.max_drawdown) : '-'}
                            </td>
                            <td className="tiny faint nowrap">{fmtDateTime(run.created_at)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </Card>
            ),
          },
          {
            id: 'news',
            title: '最新资讯',
            wide: false,
            render: () => (
              <Card
                title="最新资讯"
                actions={
                  <Link to="/news" className="btn btn-sm btn-ghost">
                    全部资讯
                  </Link>
                }
                flush
              >
                {latestNews.length === 0 ? (
                  <Empty title="暂无资讯" hint="资讯页可以抓取或手动录入政策与市场新闻。" />
                ) : (
                  <div className="feed">
                    {latestNews.map((item) => {
                      const tag = sentimentTag(item.sentiment)
                      return (
                        <div className="feed-item" key={item.id}>
                          <span className={cx('feed-tag', tag.tone)}>{tag.text}</span>
                          <div className="feed-main">
                            <div className="feed-title">
                              {item.url ? (
                                <a href={item.url} target="_blank" rel="noreferrer">
                                  {item.title}
                                </a>
                              ) : (
                                item.title
                              )}
                            </div>
                            <div className="feed-meta">
                              {eventTypeLabel(item.event_type)} · {item.source || '手动录入'} ·{' '}
                              {fmtDateTime(item.published_at)}
                            </div>
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )}
              </Card>
            ),
          },
          {
            id: 'watchlist',
            title: '自选异动',
            wide: false,
            render: () => (
              <Card
                title="自选异动"
                description="按涨跌幅绝对值排序"
                actions={
                  <Link to="/market" className="btn btn-sm btn-ghost">
                    行情
                  </Link>
                }
                flush
              >
                {watchlist.length === 0 ? (
                  <Empty title="自选列表为空" hint="在行情页点「+」把关注的标的加入自选。" />
                ) : movers.length === 0 ? (
                  <Empty title="暂无报价" hint="行情源暂时没有返回自选标的的报价。" />
                ) : (
                  <div className="feed">
                    {movers.map((quote) => (
                      <Link
                        key={quote.symbol}
                        to={`/market/${symbolToSegment(quote.symbol)}`}
                        className="feed-item"
                      >
                        <div className="feed-main">
                          <div className="feed-title">{quote.name || displayCode(quote.symbol)}</div>
                          <div className="feed-meta">
                            {displayCode(quote.symbol)}
                            {quote.stale ? ' · 延迟行情' : ''}
                          </div>
                        </div>
                        <div className="feed-quote">
                          <div className="num">{fmtPrice(quote.price, quote.currency)}</div>
                          <div className={cx('num', moveTone(quote.change_pct))}>
                            {/* 报价接口的涨跌幅是百分数（2.5 = 2.5%），格式化前换回小数 */}
                            {fmtSignedPct((quote.change_pct ?? 0) / 100)}
                          </div>
                        </div>
                      </Link>
                    ))}
                  </div>
                )}
              </Card>
            ),
          },
          {
            id: 'system',
            title: '系统状态',
            wide: true,
            render: () => (
              <Card
                title="系统状态"
                actions={
                  <Link to="/settings" className="btn btn-sm btn-ghost">
                    系统设置
                  </Link>
                }
                flush
              >
                <dl className="status-strip">
                  <div>
                    <dt>后端</dt>
                    <dd className={health?.status === 'ok' ? 'down' : 'warn'}>
                      {health?.status === 'ok' ? '正常' : '异常'}
                    </dd>
                  </div>
                  <div>
                    <dt>数据库</dt>
                    <dd className={health?.database ? 'down' : 'warn'}>
                      {health?.database ? '已连接' : '不可用'}
                    </dd>
                  </div>
                  <div>
                    <dt>版本</dt>
                    <dd>
                      v{health?.version ?? '-'}
                      {health?.env ? ` · ${health.env}` : ''}
                    </dd>
                  </div>
                  <div>
                    <dt>已运行</dt>
                    <dd>{health ? uptimeText(health.uptime_seconds) : '-'}</dd>
                  </div>
                  <div>
                    <dt>行情缓存</dt>
                    <dd>
                      <Link to="/market">
                        {cache.length} 只标的 · {cachedRows.toLocaleString('zh-CN')} 根 K 线
                      </Link>
                    </dd>
                  </div>
                </dl>
              </Card>
            ),
          },
          {
            id: 'cache',
            title: '行情缓存',
            wide: true,
            hidden: true,
            render: () => (
              <Card
                title="行情缓存"
                description="本地缓存，回测优先读取，避免重复拉取"
                actions={
                  <Link to="/market" className="btn btn-sm btn-ghost">
                    打开行情
                  </Link>
                }
                flush
              >
                {cache.length === 0 ? (
                  <Empty title="缓存为空" hint="在行情页加载并刷新任意标的即可生成缓存。" />
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>代码</th>
                          <th className="right">行数</th>
                          <th>起始</th>
                          <th>结束</th>
                          <th className="right">大小</th>
                        </tr>
                      </thead>
                      <tbody>
                        {cache.map((item) => (
                          <tr key={item.file ?? item.symbol}>
                            <td className="strong mono">{item.symbol}</td>
                            <td className="right num">{item.rows.toLocaleString('zh-CN')}</td>
                            <td className="tiny faint">{item.start ?? '-'}</td>
                            <td className="tiny faint">{item.end ?? '-'}</td>
                            <td className="right num tiny">{item.size_kb.toFixed(1)} KB</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </Card>
            ),
          },
        ]}
      />
    </div>
  )
}
