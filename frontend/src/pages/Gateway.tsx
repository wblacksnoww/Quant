/** 交易网关：tick 级策略（网格 / 突破 / 动量，或策略库里的拼装策略），默认模拟模式。 */

import { useCallback, useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { credentialApi, gatewayApi, strategyApi } from '../api/client'
import type { Credential, CustomStrategy, GatewayStatus } from '../api/types'
import { usePolling } from '../hooks/usePolling'
import { notify } from '../store/toast'
import { Badge, Banner, Button, Card, Empty, Field, Loading, Segmented, Stat } from '../components/ui'
import { IconRefresh } from '../components/icons'
import { cx, displayCode, fmtDateTime, fmtNumber, priceDigits } from '../utils/format'
import { gatewayStrategyLabel } from '../utils/gateway'

type StrategyType = 'grid' | 'breakout' | 'tick_momentum' | 'bar_spec'

const STRATEGY_TYPES: Array<{ value: StrategyType; label: string; hint: string }> = [
  { value: 'grid', label: '网格交易', hint: '价格每跌一格买入、涨一格卖出，震荡市持续吃波动' },
  { value: 'breakout', label: '突破触发器', hint: '上破买入、下破清仓，冷却期防止反复触发' },
  { value: 'tick_momentum', label: 'tick 动量', hint: '窗口动量顺势开仓，反向或回撤时平仓' },
  {
    value: 'bar_spec',
    label: '拼装策略',
    hint: '运行策略库里拼装好的策略，与回测、模拟盘是同一套逻辑',
  },
]

interface ParamField {
  key: string
  label: string
  hint?: string
  step?: number
}

/** 每种策略的可调参数，键名与网关引擎读取的一致。
 *  没列在这里的策略类型退回 JSON 文本框，新增策略不必先改这里。 */
const PARAM_FIELDS: Record<string, ParamField[]> = {
  grid: [
    { key: 'step_pct', label: '格距', hint: '0.01 表示每格 1%', step: 0.001 },
    { key: 'order_qty', label: '每格数量', step: 0.001 },
    { key: 'max_inventory', label: '库存上限', hint: '0 表示不限制', step: 0.01 },
    { key: 'upper', label: '区间上限', hint: '价格高于此值不再交易；0 表示不限制' },
    { key: 'lower', label: '区间下限', hint: '价格低于此值不再交易；0 表示不限制' },
  ],
  breakout: [
    { key: 'upper', label: '上破买入价', hint: '0 表示不启用上破' },
    { key: 'lower', label: '下破卖出价', hint: '0 表示不启用下破' },
    { key: 'order_qty', label: '每次买入数量', step: 0.001 },
    { key: 'cooldown_s', label: '冷却时间（秒）', hint: '两次触发之间的最短间隔' },
  ],
  tick_momentum: [
    { key: 'window_s', label: '动量窗口（秒）' },
    { key: 'entry_threshold', label: '入场阈值', hint: '0.003 表示 0.3%', step: 0.0005 },
    { key: 'exit_threshold', label: '反向平仓阈值', hint: '0.0015 表示 0.15%', step: 0.0005 },
    { key: 'exit_drawdown', label: '回撤平仓', hint: '0.01 表示 1%', step: 0.001 },
    { key: 'order_qty', label: '每次开仓数量', step: 0.001 },
    { key: 'cooldown_s', label: '冷却时间（秒）' },
  ],
  bar_spec: [{ key: 'order_qty', label: '每次入场数量', step: 0.001 }],
}

const DEFAULT_PARAMS: Record<StrategyType, Record<string, number>> = {
  grid: { step_pct: 0.01, order_qty: 0.001, max_inventory: 0.01, upper: 0, lower: 0 },
  breakout: { upper: 0, lower: 0, order_qty: 0.001, cooldown_s: 60 },
  tick_momentum: {
    window_s: 30,
    entry_threshold: 0.003,
    exit_threshold: 0.0015,
    exit_drawdown: 0.01,
    order_qty: 0.001,
    cooldown_s: 30,
  },
  bar_spec: { order_qty: 0.001 },
}

const EVENT_LABELS: Record<string, string> = {
  fill: '成交',
  order: '委托',
  signal: '信号',
  log: '日志',
  tick: '行情',
  status: '状态',
  error: '错误',
}

/** 网关事件里的时间戳是纳秒 epoch。 */
function eventTime(value: unknown): string {
  const ns = Number(value)
  if (!Number.isFinite(ns) || ns <= 0) return '-'
  return fmtDateTime(new Date(ns / 1e6).toISOString())
}

/** 信号延迟：行情时间戳 → 订单意图生成，单位微秒。 */
function latencyText(value: unknown): string {
  const us = Number(value)
  if (!Number.isFinite(us) || us < 0) return ''
  return us >= 1000 ? `${(us / 1000).toFixed(1)} ms` : `${Math.round(us)} µs`
}

function qtyText(value: unknown): string {
  const num = Number(value)
  if (!Number.isFinite(num)) return '-'
  return fmtNumber(num, Math.abs(num) >= 1 ? 4 : 6)
}

/** 输入框里保留原始字符串：边输入边转数字会让「0.」被改写成「0」，小数点打不进去。 */
function toTextParams(source: Record<string, number>): Record<string, string> {
  return Object.fromEntries(Object.entries(source).map(([key, value]) => [key, String(value)]))
}

export function GatewayPage() {
  const [status, setStatus] = useState<GatewayStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState('')

  const [strategyType, setStrategyType] = useState<StrategyType>('grid')
  const [params, setParams] = useState<Record<string, string>>(() => toTextParams(DEFAULT_PARAMS.grid))
  const [spec, setSpec] = useState<CustomStrategy['spec']>(null)
  const [symbol, setSymbol] = useState('CRYPTO:BTC/USDT')
  const [barSec, setBarSec] = useState(60)
  const [sandbox, setSandbox] = useState(true)
  const [confirmLive, setConfirmLive] = useState(false)
  const [credentials, setCredentials] = useState<Credential[]>([])
  const [credentialId, setCredentialId] = useState<number | null>(null)
  const [customStrategies, setCustomStrategies] = useState<CustomStrategy[]>([])
  const [customId, setCustomId] = useState<number | null>(null)

  const load = useCallback(async () => {
    try {
      setStatus(await gatewayApi.status())
      setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取网关状态失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    void credentialApi
      .list()
      .then(setCredentials)
      .catch(() => undefined)
    void strategyApi
      .custom()
      .then(setCustomStrategies)
      .catch(() => undefined)
  }, [load])

  usePolling(load, { interval: 2000, enabled: status?.running ?? false, immediate: false })

  const changeStrategyType = (next: StrategyType) => {
    setStrategyType(next)
    setParams(toTextParams(DEFAULT_PARAMS[next]))
    setSpec(null)
    setCustomId(null)
  }

  const pickCustom = (id: number) => {
    setCustomId(id)
    const item = customStrategies.find((s) => s.id === id)
    if (!item?.spec) {
      setSpec(null)
      if (item) notify('warning', '这个策略还没有内容，请先到策略库编辑')
      return
    }
    setSpec(item.spec)
  }

  const setParam = (key: string, value: string) => {
    setParams((prev) => ({ ...prev, [key]: value }))
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setError('')
    const fields = PARAM_FIELDS[strategyType]
    const payload: Record<string, unknown> = {}
    for (const field of fields) {
      const raw = (params[field.key] ?? '').trim()
      const num = Number(raw)
      if (raw === '' || !Number.isFinite(num)) {
        setError(`「${field.label}」需要填写数字`)
        return
      }
      payload[field.key] = num
    }
    if (strategyType === 'bar_spec') {
      if (!spec) {
        setError('请先从策略库选择一个拼装策略')
        return
      }
      payload.spec = spec
    }
    const symbols = symbol
      .split(',')
      .map((s) => s.trim().toUpperCase())
      .filter(Boolean)
    if (symbols.length === 0) {
      setError('请至少填写一个标的，例如 CRYPTO:BTC/USDT')
      return
    }
    setStarting(true)
    try {
      await gatewayApi.start({
        strategy_type: strategyType,
        params: payload,
        symbols,
        bar_interval_sec: barSec,
        sandbox,
        confirm_live: confirmLive,
        credential_id: sandbox ? null : credentialId,
      })
      notify('success', '网关已启动')
      await load()
    } catch (err) {
      const message = err instanceof Error ? err.message : '启动失败'
      setError(message)
    } finally {
      setStarting(false)
    }
  }

  const stop = async () => {
    try {
      await gatewayApi.stop()
      notify('info', '网关已停止')
      await load()
    } catch (err) {
      notify('error', err instanceof Error ? err.message : '停止失败')
    }
  }

  if (loading) return <Loading text="正在读取网关状态…" />

  const running = status?.running ?? false
  // 只展示真正的事件；历史版本里混进过 IPC 应答（无 type），别再渲染成一行「undefined」
  const recentEvents = (status?.recent_events ?? []).filter(
    (event): event is Record<string, unknown> & { type: string } =>
      typeof (event as Record<string, unknown>)?.type === 'string',
  )
  const meta = STRATEGY_TYPES.find((s) => s.value === strategyType)
  const picked = customStrategies.find((item) => item.id === customId)

  // tick 采样不进事件流，只用来给持仓估值
  const lastPrices: Record<string, number> = {}
  for (const event of recentEvents) {
    if (event.type === 'tick_sample' && typeof event.price === 'number') {
      lastPrices[String(event.symbol ?? '')] = event.price
    }
  }
  const streamEvents = recentEvents.filter((event) => event.type !== 'tick_sample' && event.type !== 'status')
  const positions = Object.entries(status?.positions ?? {})
    .map(([symbol, quantity]) => ({ symbol, quantity: Number(quantity) }))
    .filter((position) => Number.isFinite(position.quantity) && position.quantity !== 0)

  return (
    <div className="col" style={{ gap: 18 }}>
      <Card
        title="交易网关"
        description="直连交易所的 tick 级策略：行情 → 策略与风控 → 下单。模拟模式下订单只写审计日志，不碰真实资金"
        actions={
          running ? (
            <Button size="sm" variant="danger" onClick={() => void stop()}>
              停止网关
            </Button>
          ) : (
            <Button size="sm" variant="ghost" icon aria-label="刷新网关状态" onClick={() => void load()}>
              <IconRefresh />
            </Button>
          )
        }
      >
        {error && <Banner kind="danger">{error}</Banner>}
        {running ? (
          <div className="grid grid-4">
            <Stat
              label="运行环境"
              value={status?.mode === 'live' ? '真实资金' : '模拟'}
              sub={gatewayStrategyLabel(status?.strategy)}
              tone={status?.mode === 'live' ? 'down' : undefined}
            />
            <Stat
              label="已收 ticks"
              value={Number(status?.stats?.ticks ?? 0).toLocaleString('zh-CN')}
              sub="累计"
            />
            <Stat
              label="委托 / 成交"
              value={`${Number(status?.stats?.orders ?? 0)} / ${Number(status?.stats?.fills ?? 0)}`}
              sub="本次运行"
            />
            <Stat
              label="策略"
              value={status?.strategy_running ? '运行中' : '空闲'}
              sub={(status?.symbols ?? []).join(', ')}
            />
          </div>
        ) : (
          <Empty title="网关未运行" hint="在下方选择策略与参数启动。默认模拟模式，不碰真实资金。" />
        )}
      </Card>

      {!running && (
        <Card title="启动网关">
          <form className="col" style={{ gap: 14 }} onSubmit={submit}>
            <div className="form-grid">
              <Field label="策略" hint={meta?.hint}>
                <select
                  className="select"
                  value={strategyType}
                  onChange={(event) => changeStrategyType(event.target.value as StrategyType)}
                >
                  {STRATEGY_TYPES.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="标的" hint="多个用逗号分隔；目前支持虚拟货币，例如 CRYPTO:BTC/USDT">
                <input
                  className="input mono"
                  value={symbol}
                  onChange={(event) => setSymbol(event.target.value)}
                  placeholder="CRYPTO:BTC/USDT, CRYPTO:ETH/USDT"
                />
              </Field>
            </div>

            {strategyType === 'bar_spec' && (
              <Field label="从策略库选择" hint={picked?.description || undefined}>
                <select
                  className="select"
                  value={customId ?? ''}
                  onChange={(event) => pickCustom(Number(event.target.value))}
                >
                  <option value="">请选择拼装策略</option>
                  {customStrategies.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name}
                      {item.version > 1 ? `（v${item.version}）` : ''}
                    </option>
                  ))}
                </select>
              </Field>
            )}

            <div className="form-grid-3">
              {PARAM_FIELDS[strategyType].map((field) => (
                <Field key={field.key} label={field.label} hint={field.hint}>
                  <input
                    className="input mono"
                    type="number"
                    step={field.step ?? 'any'}
                    value={params[field.key] ?? ''}
                    onChange={(event) => setParam(field.key, event.target.value)}
                  />
                </Field>
              ))}
            </div>

            <div className="form-grid">
              <Field label="K 线聚合周期（秒）" hint="仅用于指标统计；策略本身每个 tick 都会触发">
                <input
                  className="input mono"
                  type="number"
                  min={1}
                  max={86400}
                  value={barSec}
                  onChange={(event) => setBarSec(Number(event.target.value))}
                />
              </Field>
              <Field label="运行环境" hint={sandbox ? '订单只写审计日志' : '订单直接发往交易所'}>
                <Segmented<'sandbox' | 'live'>
                  label="运行环境"
                  value={sandbox ? 'sandbox' : 'live'}
                  onChange={(value) => {
                    setSandbox(value === 'sandbox')
                    if (value === 'sandbox') setConfirmLive(false)
                  }}
                  options={[
                    { value: 'sandbox', label: '模拟' },
                    { value: 'live', label: '真实资金' },
                  ]}
                />
              </Field>
            </div>

            {!sandbox && (
              <>
                <Banner kind="warn">
                  真实资金模式：订单会直接发往交易所。需要服务端已开启实盘交易（QUANT_ENABLE_LIVE_TRADING）、
                  选择交易所凭据并勾选确认。
                </Banner>
                <div className="form-grid">
                  <Field label="交易所凭据">
                    <select
                      className="select"
                      value={credentialId ?? ''}
                      onChange={(event) =>
                        setCredentialId(event.target.value ? Number(event.target.value) : null)
                      }
                    >
                      <option value="">请选择</option>
                      {credentials
                        .filter((item) => item.kind === 'broker')
                        .map((item) => (
                          <option key={item.id} value={item.id}>
                            {item.name}
                          </option>
                        ))}
                    </select>
                  </Field>
                  <Field label="确认">
                    <label className="row" style={{ gap: 8, paddingTop: 6 }}>
                      <input
                        type="checkbox"
                        checked={confirmLive}
                        onChange={(event) => setConfirmLive(event.target.checked)}
                      />
                      <span>我确认使用真实资金</span>
                    </label>
                  </Field>
                </div>
              </>
            )}

            <div className="row between">
              <span className="tiny faint">
                {sandbox ? '模拟模式下订单只写审计日志，不会发往交易所。' : '真实资金模式会实际下单。'}
              </span>
              <Button type="submit" variant="primary" loading={starting}>
                启动网关
              </Button>
            </div>
          </form>
        </Card>
      )}

      {running && (
        <div className="grid grid-sidebar">
          <Card title="委托与成交" description="最新的在前；延迟是行情时间戳到生成订单的耗时" flush>
            {streamEvents.length === 0 ? (
              <Empty title="还没有委托或成交" hint="策略触发后，订单与成交会实时出现在这里。" />
            ) : (
              <div className="table-wrap" style={{ maxHeight: 420 }}>
                <table>
                  <thead>
                    <tr>
                      <th>时间</th>
                      <th>类型</th>
                      <th>标的</th>
                      <th>方向</th>
                      <th className="right">数量</th>
                      <th className="right">价格</th>
                      <th>说明</th>
                    </tr>
                  </thead>
                  <tbody>
                    {[...streamEvents].reverse().map((event, index) => {
                      const isOrder = event.type === 'order'
                      const isFill = event.type === 'fill'
                      const side = String(event.side ?? '')
                      const reason = [
                        event.reason ?? event.message ?? '',
                        latencyText(event.signal_latency_us) &&
                          `延迟 ${latencyText(event.signal_latency_us)}`,
                      ]
                        .filter(Boolean)
                        .join(' · ')
                      return (
                        <tr key={index}>
                          <td className="tiny faint nowrap">{eventTime(event.ts)}</td>
                          <td>
                            <Badge
                              tone={
                                isFill
                                  ? 'success'
                                  : isOrder
                                    ? 'accent'
                                    : event.type === 'log'
                                      ? 'warn'
                                      : 'neutral'
                              }
                            >
                              {EVENT_LABELS[event.type] ?? event.type}
                            </Badge>
                          </td>
                          <td className="mono tiny">
                            {event.symbol ? displayCode(String(event.symbol)) : '-'}
                          </td>
                          <td className={cx(side === 'buy' && 'up', side === 'sell' && 'down')}>
                            {side === 'buy' ? '买入' : side === 'sell' ? '卖出' : '-'}
                          </td>
                          <td className="right num">{isOrder || isFill ? qtyText(event.qty) : '-'}</td>
                          <td className="right num">
                            {isFill
                              ? fmtNumber(Number(event.price), priceDigits('CRYPTO', Number(event.price)))
                              : '-'}
                          </td>
                          <td className="tiny">{reason}</td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Card>

          <Card title="持仓" description="网关本地账本；最新价来自行情采样" flush>
            {positions.length === 0 ? (
              <Empty title="当前空仓" hint="成交后持仓会显示在这里。" />
            ) : (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>标的</th>
                      <th className="right">数量</th>
                      <th className="right">最新价</th>
                      <th className="right">市值</th>
                    </tr>
                  </thead>
                  <tbody>
                    {positions.map((position) => {
                      const price = lastPrices[position.symbol]
                      const digits = priceDigits('CRYPTO', price)
                      return (
                        <tr key={position.symbol}>
                          <td className="strong mono">{displayCode(position.symbol)}</td>
                          <td className="right num">{qtyText(position.quantity)}</td>
                          <td className="right num">{price != null ? fmtNumber(price, digits) : '-'}</td>
                          <td className="right num">
                            {price != null ? fmtNumber(position.quantity * price, 2) : '-'}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Card>
        </div>
      )}
    </div>
  )
}
