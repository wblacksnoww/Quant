/** 标的选择器：优先从账号自选勾选，支持补搜（搜索仅兜底）。 */

import { useMemo, useState } from 'react'
import { marketApi } from '../api/client'
import type { SymbolInfo } from '../api/types'
import { Badge, Button, Segmented } from './ui'
import { cx, displayCode, marketCodeOf, marketLabel, normalizeInstrumentId } from '../utils/format'

export function SymbolPicker({
  watchlist,
  selected,
  onChange,
  max = 30,
}: {
  watchlist: string[]
  selected: string[]
  onChange: (next: string[]) => void
  max?: number
}) {
  const [mode, setMode] = useState<'watch' | 'search'>('watch')
  const [keyword, setKeyword] = useState('')
  const [results, setResults] = useState<SymbolInfo[]>([])
  const [searching, setSearching] = useState(false)

  const toggle = (symbol: string) => {
    if (selected.includes(symbol)) {
      onChange(selected.filter((item) => item !== symbol))
    } else if (selected.length < max) {
      onChange([...selected, symbol])
    }
  }

  const search = async () => {
    const text = keyword.trim()
    if (!text) return
    setSearching(true)
    try {
      const items = await marketApi.search(text, 12, null)
      setResults(items.filter((item) => !selected.includes(item.symbol)))
    } catch {
      setResults([])
    } finally {
      setSearching(false)
    }
  }

  const addManual = () => {
    const normalized = normalizeInstrumentId(keyword.trim()) ?? keyword.trim().toUpperCase()
    if (normalized && !selected.includes(normalized) && selected.length < max) {
      onChange([...selected, normalized])
      setKeyword('')
    }
  }

  const watchRemaining = useMemo(
    () => watchlist.filter((item) => !selected.includes(item)),
    [watchlist, selected],
  )

  // 后端只接受单一市场的组合（交易时段、T+0/T+1、手数、手续费都不同）。
  // 选择阶段就点出来，别让人配完参数、点了运行才被拒。
  const marketCodes = useMemo(
    () => Array.from(new Set(selected.map((item) => marketCodeOf(item)).filter(Boolean))),
    [selected],
  )

  return (
    <div className="col" style={{ gap: 8 }}>
      <div className="row wrap" style={{ gap: 8 }}>
        <Segmented
          label="标的选择方式"
          value={mode}
          options={[
            { value: 'watch', label: '从自选选择' },
            { value: 'search', label: '搜索添加' },
          ]}
          onChange={setMode}
        />
        <Badge tone={selected.length >= max ? 'warn' : 'neutral'}>
          已选 {selected.length} / {max}
        </Badge>
      </div>

      {mode === 'watch' ? (
        watchlist.length === 0 ? (
          <span className="tiny faint">自选为空：先到「行情」页添加自选，或切换到「搜索添加」。</span>
        ) : (
          <div className="col" style={{ gap: 6 }}>
            <div className="seg" style={{ flexWrap: 'wrap' }} role="group" aria-label="自选标的">
              {watchlist.map((symbol) => {
                const on = selected.includes(symbol)
                return (
                  <button
                    key={symbol}
                    type="button"
                    className={cx('seg-item', on && 'active')}
                    aria-pressed={on}
                    onClick={() => toggle(symbol)}
                  >
                    {displayCode(symbol)}
                  </button>
                )
              })}
            </div>
            {watchRemaining.length === 0 && <span className="tiny faint">自选已全部加入</span>}
          </div>
        )
      ) : (
        <div className="col" style={{ gap: 6 }}>
          <div className="row" style={{ gap: 6 }}>
            <input
              className="input mono"
              value={keyword}
              onChange={(event) => setKeyword(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') {
                  event.preventDefault()
                  void search()
                }
              }}
              placeholder="代码 / 名称 / CRYPTO:BTC/USDT"
              style={{ flex: 1, minWidth: 180 }}
            />
            <Button size="sm" onClick={() => void search()} loading={searching}>
              搜索
            </Button>
            <Button size="sm" variant="ghost" onClick={addManual} title="按代码直接加入">
              直接加入
            </Button>
          </div>
          {results.length > 0 && (
            <div className="col" style={{ gap: 4 }}>
              {results.map((item) => (
                <button
                  key={item.symbol}
                  type="button"
                  className="btn btn-sm btn-ghost"
                  style={{ justifyContent: 'flex-start' }}
                  onClick={() => {
                    toggle(item.symbol)
                    setResults((prev) => prev.filter((r) => r.symbol !== item.symbol))
                  }}
                >
                  <span className="mono">{displayCode(item.symbol)}</span>
                  <span className="tiny faint">{item.name}</span>
                  <span className="tiny faint" style={{ marginLeft: 'auto' }}>
                    {marketLabel(item.market)}
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      {selected.length > 0 && (
        <div className="row wrap" style={{ gap: 6 }}>
          {selected.map((symbol) => (
            <span key={symbol} className="badge badge-accent" style={{ gap: 6 }}>
              <span className="mono">{displayCode(symbol)}</span>
              <button
                type="button"
                onClick={() => toggle(symbol)}
                style={{ cursor: 'pointer', lineHeight: 1, padding: '0 4px' }}
                title="移除"
                aria-label={`移除 ${displayCode(symbol)}`}
              >
                ✕
              </button>
            </span>
          ))}
        </div>
      )}

      {marketCodes.length > 1 && (
        <span className="tiny" style={{ color: 'var(--warn)' }}>
          跨市场不能放在同一次运行里（当前混用了 {marketCodes.map((code) => marketLabel(code)).join(' / ')}
          ），请只保留一个市场的标的
        </span>
      )}
    </div>
  )
}
