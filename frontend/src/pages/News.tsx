/** 资讯：以新闻 / 政策流为主体，按发布时间倒序阅读，可按类型、情绪、关键词筛选。
 *  政策因子面板放在资讯流下方；手动录入表单默认收起，需要补录时再展开。 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import type { FormEvent } from 'react'
import { ApiError, newsApi } from '../api/client'
import type { NewsFactor, NewsFetchStatus, NewsItem } from '../api/types'
import { notify } from '../store/toast'
import { useAuth } from '../store/auth'
import { Banner, Button, Card, Empty, Field, Loading, Segmented, Stat } from '../components/ui'
import { IconPlus, IconRefresh, IconTrash } from '../components/icons'
import { cx, displayCode, fmtDateTime, fmtPct, fmtSignedPct, moveTone } from '../utils/format'
import { eventTypeLabel, policyRiskTag, sentimentTag } from '../utils/news'

const EVENT_TYPES = ['policy', 'regulation', 'macro', 'etf', 'security', 'exchange', 'other'] as const
type EventType = (typeof EVENT_TYPES)[number]

const FACTOR_WINDOWS = ['15m', '1h', '4h', '1d'] as const
type FactorWindow = (typeof FACTOR_WINDOWS)[number]

type SentimentFilter = 'all' | 'up' | 'down' | 'neutral'

// 列表接口只支持按标的过滤，类型 / 情绪 / 关键词在已拉取的范围内筛
const FEED_LIMIT = 200

/** 抓取间隔的人话：拿不到有效间隔（旧版本后端）就不提。 */
function fetchIntervalText(seconds: number | null | undefined): string {
  const num = Number(seconds)
  if (!Number.isFinite(num) || num <= 0) return ''
  if (num % 3600 === 0) return `，每 ${num / 3600} 小时一次`
  if (num % 60 === 0) return `，每 ${num / 60} 分钟一次`
  return `，每 ${Math.round(num)} 秒一次`
}

function newestFirst(list: NewsItem[]): NewsItem[] {
  return [...list].sort((a, b) =>
    (b.published_at ?? b.created_at ?? '').localeCompare(a.published_at ?? a.created_at ?? ''),
  )
}

function isoFromLocal(value: string): string | undefined {
  if (!value) return undefined
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString()
}

function nowLocal(): string {
  const date = new Date()
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function NewsPage() {
  // --- 资讯流 ---------------------------------------------------------------
  const [items, setItems] = useState<NewsItem[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [eventType, setEventType] = useState<EventType | 'all'>('all')
  const [sentiment, setSentiment] = useState<SentimentFilter>('all')
  const [query, setQuery] = useState('')

  // --- 抓取 -----------------------------------------------------------------
  const [fetching, setFetching] = useState(false)
  const [fetchStatus, setFetchStatus] = useState<NewsFetchStatus | null>(null)

  // --- 政策因子 -------------------------------------------------------------
  const [symbol, setSymbol] = useState('CRYPTO:BTC/USDT')
  const [symbolInput, setSymbolInput] = useState('CRYPTO:BTC/USDT')
  const [factorWindow, setFactorWindow] = useState<FactorWindow>('1h')
  const [factor, setFactor] = useState<NewsFactor | null>(null)
  const [factorLoading, setFactorLoading] = useState(false)

  // --- 手动录入 -------------------------------------------------------------
  const [entryOpen, setEntryOpen] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [title, setTitle] = useState('')
  const [summary, setSummary] = useState('')
  const [symbolsText, setSymbolsText] = useState('CRYPTO:BTC/USDT')
  const [entryType, setEntryType] = useState<EventType>('policy')
  const [entrySentiment, setEntrySentiment] = useState(0)
  const [policyRisk, setPolicyRisk] = useState(0)
  const [confidence, setConfidence] = useState(0.7)
  const [publishedAt, setPublishedAt] = useState(nowLocal)
  const [effectiveAt, setEffectiveAt] = useState('')
  const [url, setUrl] = useState('')

  const isAdmin = useAuth((state) => state.user?.role === 'admin')

  const loadItems = useCallback(async (showLoading = false) => {
    if (showLoading) setLoading(true)
    try {
      setItems(newestFirst(await newsApi.items(undefined, FEED_LIMIT)))
      setError('')
    } catch (err) {
      setError(err instanceof ApiError ? err.message : '读取资讯流失败')
    } finally {
      if (showLoading) setLoading(false)
    }
  }, [])

  const loadFactor = useCallback(
    async (target: string) => {
      if (!target.trim()) {
        setFactor(null)
        return
      }
      setFactorLoading(true)
      try {
        setFactor(await newsApi.factor(target.trim(), factorWindow))
      } catch (err) {
        notify('error', err instanceof ApiError ? err.message : '读取政策因子失败')
      } finally {
        setFactorLoading(false)
      }
    },
    [factorWindow],
  )

  useEffect(() => {
    void loadItems(true)
  }, [loadItems])

  useEffect(() => {
    void loadFactor(symbol)
  }, [symbol, loadFactor])

  useEffect(() => {
    void newsApi
      .status()
      .then(setFetchStatus)
      .catch(() => setFetchStatus(null))
  }, [])

  const triggerFetch = async () => {
    setFetching(true)
    try {
      const before = fetchStatus?.last_run_at
      await newsApi.fetch()
      for (let i = 0; i < 10; i += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, 2000))
        const next = await newsApi.status()
        setFetchStatus(next)
        if (next.last_run_at && next.last_run_at !== before) break
      }
      await loadItems()
      notify('success', '已抓取最新资讯')
    } catch (err) {
      notify('error', err instanceof ApiError ? err.message : '抓取失败')
    } finally {
      setFetching(false)
    }
  }

  const applySymbol = () => {
    const next = symbolInput.trim()
    if (!next) {
      notify('warning', '请输入标的代码')
      return
    }
    if (next === symbol) {
      void loadFactor(symbol)
    } else {
      setSymbol(next)
    }
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (!title.trim()) {
      notify('warning', '请填写新闻标题')
      return
    }
    setSubmitting(true)
    try {
      await newsApi.create({
        title: title.trim(),
        summary,
        url,
        market: '',
        symbols: symbolsText
          .split(',')
          .map((item) => item.trim())
          .filter(Boolean),
        event_type: entryType,
        sentiment: entrySentiment,
        policy_risk: policyRisk,
        confidence,
        published_at: isoFromLocal(publishedAt),
        effective_at: isoFromLocal(effectiveAt),
      })
      notify('success', '已录入，资讯流已更新')
      setTitle('')
      setSummary('')
      setUrl('')
      setEntryOpen(false)
      await loadItems()
    } catch (err) {
      notify('error', err instanceof ApiError ? err.message : '录入失败')
    } finally {
      setSubmitting(false)
    }
  }

  const remove = async (id: number) => {
    if (!window.confirm('确定删除这条资讯？')) return
    try {
      await newsApi.remove(id)
      notify('success', '已删除')
      await loadItems()
    } catch (err) {
      notify('error', err instanceof ApiError ? err.message : '删除失败')
    }
  }

  const scoped = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    return items.filter((item) => {
      if (eventType !== 'all' && item.event_type !== eventType) return false
      if (!keyword) return true
      const haystack =
        `${item.title} ${item.summary ?? ''} ${(item.symbols ?? []).join(' ')} ${item.source ?? ''}`.toLowerCase()
      return haystack.includes(keyword)
    })
  }, [items, eventType, query])

  const counts = useMemo(() => {
    const out = { up: 0, down: 0, neutral: 0 }
    for (const item of scoped) out[sentimentTag(item.sentiment).tone] += 1
    return out
  }, [scoped])

  const filtered = useMemo(
    () =>
      sentiment === 'all' ? scoped : scoped.filter((item) => sentimentTag(item.sentiment).tone === sentiment),
    [scoped, sentiment],
  )

  const factorItems = factor?.items ?? []

  return (
    <div className="col" style={{ gap: 18 }}>
      <Card
        title="资讯流"
        description={
          fetchStatus?.enabled
            ? `按发布时间倒序 · 自动抓取已开启${fetchIntervalText(fetchStatus.interval_seconds)}`
            : '按发布时间倒序 · 自动抓取未开启，可手动抓取'
        }
        actions={
          <>
            <Button
              size="sm"
              variant="ghost"
              icon
              aria-label="刷新资讯流"
              onClick={() => void loadItems(true)}
            >
              <IconRefresh />
            </Button>
            <Button size="sm" loading={fetching} onClick={() => void triggerFetch()}>
              <IconRefresh /> 抓取最新
            </Button>
          </>
        }
      >
        <div className="feed-toolbar">
          <select
            className="select"
            aria-label="按类型筛选"
            value={eventType}
            onChange={(e) => setEventType(e.target.value as EventType | 'all')}
          >
            <option value="all">全部类型</option>
            {EVENT_TYPES.map((value) => (
              <option key={value} value={value}>
                {eventTypeLabel(value)}
              </option>
            ))}
          </select>
          <Segmented<SentimentFilter>
            label="按情绪筛选"
            value={sentiment}
            onChange={setSentiment}
            options={[
              { value: 'all', label: `全部 ${scoped.length}` },
              { value: 'up', label: `利好 ${counts.up}` },
              { value: 'down', label: `利空 ${counts.down}` },
              { value: 'neutral', label: `中性 ${counts.neutral}` },
            ]}
          />
          <input
            className="input"
            placeholder="搜索标题、标的或来源"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            style={{ flex: '1 1 200px', maxWidth: 280 }}
          />
        </div>

        {error && <Banner kind="danger">{error}</Banner>}

        {loading ? (
          <Loading text="正在读取资讯流…" />
        ) : items.length === 0 ? (
          <Empty
            title="还没有资讯"
            hint="点「抓取最新」从新闻源拉取，或手动补录一条政策 / 市场消息。"
            action={
              <Button size="sm" onClick={() => setEntryOpen(true)}>
                <IconPlus /> 手动录入
              </Button>
            }
          />
        ) : filtered.length === 0 ? (
          <Empty title="没有符合条件的资讯" hint="换个类型、情绪或关键词再试。" />
        ) : (
          <div className="feed">
            {filtered.map((item) => {
              const tag = sentimentTag(item.sentiment)
              const risk = policyRiskTag(item.policy_risk)
              const symbols = item.symbols ?? []
              const deletable = item.created_by != null || isAdmin
              return (
                <div className="feed-item" key={item.id}>
                  <div className="feed-tags">
                    <span className="feed-tag type">{eventTypeLabel(item.event_type)}</span>
                    <span className={cx('feed-tag', tag.tone)}>{tag.text}</span>
                    {risk.tone === 'warn' && <span className="feed-tag warn">{risk.text}</span>}
                  </div>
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
                    {item.summary && <div className="feed-summary">{item.summary}</div>}
                    <div className="feed-meta">
                      {fmtDateTime(item.published_at)}
                      {item.effective_at &&
                        item.effective_at !== item.published_at &&
                        ` · 生效 ${fmtDateTime(item.effective_at)}`}
                      {` · ${item.source || '手动录入'}`}
                      {symbols.length > 0 &&
                        ` · ${symbols.slice(0, 4).map(displayCode).join(' / ')}${symbols.length > 4 ? ` 等 ${symbols.length} 个` : ''}`}
                      {` · 置信 ${fmtPct(item.confidence, 0)}`}
                    </div>
                  </div>
                  {deletable && (
                    <Button
                      size="sm"
                      variant="ghost"
                      icon
                      aria-label="删除这条资讯"
                      onClick={() => void remove(item.id)}
                    >
                      <IconTrash />
                    </Button>
                  )}
                </div>
              )
            })}
          </div>
        )}
      </Card>

      <Card
        title="政策因子"
        description="某个标的在窗口内的新闻情绪与政策风险。按发布时间对齐：回测时策略只能看到当时已发布的内容"
        actions={
          <Button
            size="sm"
            variant="ghost"
            icon
            aria-label="重新计算因子"
            loading={factorLoading}
            onClick={() => void loadFactor(symbol)}
          >
            <IconRefresh />
          </Button>
        }
      >
        <div className="row wrap" style={{ gap: 10, alignItems: 'flex-end' }}>
          <Field label="标的" style={{ flex: '1 1 220px', maxWidth: 320 }}>
            <input
              className="input mono"
              value={symbolInput}
              onChange={(e) => setSymbolInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault()
                  applySymbol()
                }
              }}
            />
          </Field>
          <Field label="聚合窗口">
            <Segmented<FactorWindow>
              label="聚合窗口"
              value={factorWindow}
              onChange={setFactorWindow}
              options={FACTOR_WINDOWS.map((value) => ({ value, label: value }))}
            />
          </Field>
          <Button onClick={applySymbol}>查询</Button>
        </div>

        <div className="grid grid-4" style={{ marginTop: 14 }}>
          <Stat
            label="情绪"
            value={fmtSignedPct(factor?.sentiment ?? 0)}
            sub="方向与强度，利好为正、利空为负"
            tone={moveTone(factor?.sentiment ?? 0)}
          />
          <Stat
            label="政策风险"
            value={fmtPct(factor?.policy_risk ?? 0)}
            sub="只有打压性政策才计入"
            tone={(factor?.policy_risk ?? 0) > 0.5 ? 'down' : undefined}
          />
          <Stat label="置信度" value={fmtPct(factor?.confidence ?? 0)} sub="窗口内最可信条目的置信度" />
          <Stat label="事件数" value={factor?.event_count ?? 0} sub={`${factorWindow} 窗口内`} />
        </div>

        {factorItems.length > 0 && (
          <>
            <div className="divider" />
            <div className="small faint" style={{ marginBottom: 4 }}>
              窗口内的条目
            </div>
            <div className="feed">
              {factorItems.slice(0, 8).map((item) => {
                const tag = sentimentTag(item.sentiment)
                return (
                  <div className="feed-item" key={item.id}>
                    <span className={cx('feed-tag', tag.tone)}>{tag.text}</span>
                    <div className="feed-main">
                      <div className="feed-title">{item.title}</div>
                      <div className="feed-meta">
                        {fmtDateTime(item.published_at ?? item.effective_at)} ·{' '}
                        {eventTypeLabel(item.event_type)} · 风险 {fmtPct(item.policy_risk)}
                      </div>
                    </div>
                  </div>
                )
              })}
            </div>
          </>
        )}
      </Card>

      <Card
        title="手动录入"
        description="自动抓取没覆盖到的政策、监管或市场消息，可以在这里补录"
        actions={
          <Button
            size="sm"
            variant={entryOpen ? 'ghost' : 'default'}
            aria-expanded={entryOpen}
            onClick={() => setEntryOpen((open) => !open)}
          >
            {entryOpen ? (
              '收起'
            ) : (
              <>
                <IconPlus /> 录入
              </>
            )}
          </Button>
        }
      >
        {entryOpen ? (
          <form className="col" style={{ gap: 12 }} onSubmit={submit}>
            <Field label="标题">
              <input className="input" value={title} onChange={(e) => setTitle(e.target.value)} />
            </Field>
            <Field label="摘要">
              <textarea
                className="input textarea"
                rows={3}
                value={summary}
                onChange={(e) => setSummary(e.target.value)}
              />
            </Field>
            <div className="form-grid">
              <Field label="影响标的" hint="逗号分隔；ALL 表示全市场">
                <input
                  className="input mono"
                  value={symbolsText}
                  onChange={(e) => setSymbolsText(e.target.value)}
                />
              </Field>
              <Field label="事件类型">
                <select
                  className="select"
                  value={entryType}
                  onChange={(e) => setEntryType(e.target.value as EventType)}
                >
                  {EVENT_TYPES.map((value) => (
                    <option key={value} value={value}>
                      {eventTypeLabel(value)}
                    </option>
                  ))}
                </select>
              </Field>
            </div>
            <div className="form-grid-3">
              <Field label="情绪 (-1 ~ 1)">
                <input
                  className="input mono"
                  type="number"
                  min={-1}
                  max={1}
                  step={0.05}
                  value={entrySentiment}
                  onChange={(e) => setEntrySentiment(Number(e.target.value))}
                />
              </Field>
              <Field label="政策风险 (0 ~ 1)">
                <input
                  className="input mono"
                  type="number"
                  min={0}
                  max={1}
                  step={0.05}
                  value={policyRisk}
                  onChange={(e) => setPolicyRisk(Number(e.target.value))}
                />
              </Field>
              <Field label="置信度 (0 ~ 1)">
                <input
                  className="input mono"
                  type="number"
                  min={0}
                  max={1}
                  step={0.05}
                  value={confidence}
                  onChange={(e) => setConfidence(Number(e.target.value))}
                />
              </Field>
            </div>
            <div className="form-grid">
              <Field label="发布时间">
                <input
                  className="input"
                  type="datetime-local"
                  value={publishedAt}
                  onChange={(e) => setPublishedAt(e.target.value)}
                />
              </Field>
              <Field label="生效时间" hint="留空则与发布时间相同；回测请填历史时间">
                <input
                  className="input"
                  type="datetime-local"
                  value={effectiveAt}
                  onChange={(e) => setEffectiveAt(e.target.value)}
                />
              </Field>
            </div>
            <Field label="原文链接">
              <input className="input" value={url} onChange={(e) => setUrl(e.target.value)} />
            </Field>
            <div className="row">
              <Button type="submit" variant="primary" loading={submitting}>
                录入
              </Button>
              <Button variant="ghost" onClick={() => setEntryOpen(false)}>
                取消
              </Button>
            </div>
          </form>
        ) : (
          <div className="small faint">表单已收起。需要补录时点右上角「录入」。</div>
        )}
      </Card>
    </div>
  )
}
