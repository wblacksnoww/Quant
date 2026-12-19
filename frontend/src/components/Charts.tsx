/** ECharts 封装：只暴露声明式 option，生命周期与 resize 在这里处理。 */

import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import { useEffect, useMemo, useRef } from 'react'
import type { Bar, EquityPoint } from '../api/types'
import { fmtCompact, fmtMoney, fmtPct } from '../utils/format'
import { useTheme, type Theme } from '../store/theme'

/**
 * 图表配色一律从设计令牌读取，不写死色值。
 *
 * ECharts 画在 canvas 上，CSS 变量对它是不可见的：写死的结果就是换肤后
 * 全站变黑白、图里还留着旧的蓝紫，成为最扎眼的不一致。这里在每次构建
 * option 时读一次当前主题，拿不到才回落到硬编码值。
 */
function token(name: string, fallback: string): string {
  if (typeof document === 'undefined') return fallback
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return value || fallback
}

/**
 * 主题切换后 CSS 变量会变，这里不能像以前那样在模块加载时缓存一次。
 * 每次构建 option 时重新读，配合 useTheme 订阅保证图表跟随亮暗主题。
 */
function palette(theme: Theme) {
  const dark = theme === 'dark'
  return {
    axis: token('--text-faint', dark ? 'rgba(235, 235, 245, 0.55)' : '#686b82'),
    grid: token('--hair', dark ? 'rgba(255, 255, 255, 0.1)' : 'rgba(0, 0, 0, 0.09)'),
    up: token('--up', dark ? '#ff6961' : '#d92d20'),
    down: token('--down', dark ? '#30d158' : '#0c8047'),
    // 主线用品牌紫，第二条线用同色系的浅紫，系统状态用蓝
    accent: token('--brand', '#7132f5'),
    alt: token('--alt', dark ? '#b39dff' : '#a385ff'),
    info: token('--info', dark ? '#0a84ff' : '#0071e3'),
    muted: token('--text-faint', dark ? 'rgba(235, 235, 245, 0.55)' : '#686b82'),
    text: token('--text', dark ? '#f5f5f7' : '#101114'),
    surface: token('--surface-solid', dark ? '#1c1c1e' : '#ffffff'),
    tooltipBg: token('--surface-solid', dark ? '#1c1c1e' : '#ffffff'),
    borderStrong: token('--border-strong', dark ? 'rgba(255, 255, 255, 0.3)' : 'rgba(0, 0, 0, 0.26)'),
    brand30: token('--chart-brand-30', 'rgba(113, 50, 245, 0.28)'),
    brand0: token('--chart-brand-0', 'rgba(113, 50, 245, 0)'),
    alt04: token('--chart-alt-04', 'rgba(163, 133, 255, 0.05)'),
    alt26: token('--chart-alt-26', 'rgba(163, 133, 255, 0.26)'),
    upVol: token('--chart-up-vol', 'rgba(217, 45, 32, 0.5)'),
    downVol: token('--chart-down-vol', 'rgba(20, 158, 97, 0.5)'),
    sliderTrack: token('--chart-slider-track', 'rgba(120, 120, 128, 0.08)'),
    sliderFill: token('--chart-slider-fill', 'rgba(113, 50, 245, 0.16)'),
    info14: token('--chart-info-14', 'rgba(0, 113, 227, 0.14)'),
  }
}

/**
 * ECharts 画在 canvas 上，拿不到 CSS 的 font-family，默认回落到浏览器的 sans-serif
 * （Linux 上往往是另一套字体）。显式给和应用一致的字体栈，图上的数字才和表格对得上。
 */
const CHART_FONT =
  "-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Inter', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', 'Noto Sans SC', sans-serif"

interface ChartProps {
  option: EChartsOption
  height?: number
  className?: string
  /** 缩到最左端仍继续缩小时触发（加载更长时间范围）。 */
  onZoomOut?: () => void
  /** 缩放状态变化（百分比），用于刷新数据后保留用户的可视窗口。 */
  onZoomChange?: (startPct: number, endPct: number) => void
}

export function Chart({ option, height = 300, className, onZoomOut, onZoomChange }: ChartProps) {
  const hostRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<ECharts | null>(null)
  const zoomOutRef = useRef(onZoomOut)
  const zoomChangeRef = useRef(onZoomChange)
  zoomOutRef.current = onZoomOut
  zoomChangeRef.current = onZoomChange
  const zoomState = useRef({ start: 100, end: 100 })

  useEffect(() => {
    const host = hostRef.current
    if (!host) return
    const chart = echarts.init(host, undefined, { renderer: 'canvas' })
    chartRef.current = chart
    const zoomHandler = (event: unknown) => {
      const payload = event as {
        start?: number
        end?: number
        batch?: Array<{ start?: number; end?: number }>
      }
      const item = payload.batch?.[0] ?? payload
      const start = item.start ?? 0
      const end = item.end ?? 100
      zoomState.current = { start, end }
      zoomChangeRef.current?.(start, end)
      if (start <= 0.5 && end >= 99.5) zoomOutRef.current?.()
    }
    chart.on('datazoom', zoomHandler)
    // 已在最左端仍继续向下滚轮（缩小）→ 交给上层加载更长时间范围
    const wheelHandler = (event: WheelEvent) => {
      if (event.deltaY > 0 && zoomState.current.start <= 0.5) zoomOutRef.current?.()
    }
    host.addEventListener('wheel', wheelHandler, { passive: true })
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(host)
    return () => {
      chart.off('datazoom', zoomHandler)
      host.removeEventListener('wheel', wheelHandler)
      observer.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, [])

  useEffect(() => {
    chartRef.current?.setOption({ textStyle: { fontFamily: CHART_FONT }, ...option }, true)
  }, [option])

  return <div ref={hostRef} className={className ?? 'chart'} style={{ height }} />
}

// --------------------------------------------------------------------------- //
// 权益曲线 + 回撤
// --------------------------------------------------------------------------- //

export function EquityChart({
  points,
  height = 320,
  showDrawdown = true,
}: {
  points: EquityPoint[]
  height?: number
  showDrawdown?: boolean
}) {
  const theme = useTheme((state) => state.theme)
  const option = useMemo<EChartsOption>(() => {
    const P = palette(theme)
    const dates = points.map((point) => point.dt.slice(0, 10))
    const equity = points.map((point) => point.total_equity)
    let peak = -Infinity
    const drawdown = points.map((point) => {
      peak = Math.max(peak, point.total_equity)
      return peak > 0 ? point.total_equity / peak - 1 : 0
    })

    return {
      backgroundColor: 'transparent',
      animation: false,
      tooltip: {
        trigger: 'axis',
        backgroundColor: P.tooltipBg,
        borderColor: P.grid,
        textStyle: { color: P.text, fontSize: 12 },
        axisPointer: { type: 'cross', label: { backgroundColor: P.surface } },
        valueFormatter: (value) => fmtMoney(Number(value)),
      },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: showDrawdown
        ? [
            { left: 8, right: 16, top: 18, height: '56%', containLabel: true },
            { left: 8, right: 16, top: '72%', bottom: 8, containLabel: true },
          ]
        : [{ left: 8, right: 16, top: 18, bottom: 10, containLabel: true }],
      xAxis: showDrawdown
        ? [
            {
              type: 'category',
              data: dates,
              boundaryGap: false,
              axisLine: { lineStyle: { color: P.grid } },
              axisLabel: { color: P.axis, fontSize: 10 },
              axisTick: { show: false },
            },
            {
              type: 'category',
              gridIndex: 1,
              data: dates,
              boundaryGap: false,
              axisLine: { lineStyle: { color: P.grid } },
              axisLabel: { color: P.axis, fontSize: 10 },
              axisTick: { show: false },
            },
          ]
        : [
            {
              type: 'category',
              data: dates,
              boundaryGap: false,
              axisLine: { lineStyle: { color: P.grid } },
              axisLabel: { color: P.axis, fontSize: 10 },
              axisTick: { show: false },
            },
          ],
      yAxis: showDrawdown
        ? [
            {
              type: 'value',
              scale: true,
              axisLabel: {
                color: P.axis,
                fontSize: 10,
                formatter: (value: number) => fmtCompact(value),
              },
              splitLine: { lineStyle: { color: P.grid } },
            },
            {
              type: 'value',
              gridIndex: 1,
              max: 0,
              axisLabel: {
                color: P.axis,
                fontSize: 10,
                formatter: (value: number) => `${(value * 100).toFixed(0)}%`,
              },
              splitLine: { lineStyle: { color: P.grid } },
            },
          ]
        : [
            {
              type: 'value',
              scale: true,
              axisLabel: {
                color: P.axis,
                fontSize: 10,
                formatter: (value: number) => fmtCompact(value),
              },
              splitLine: { lineStyle: { color: P.grid } },
            },
          ],
      dataZoom: [{ type: 'inside', xAxisIndex: showDrawdown ? [0, 1] : [0] }],
      series: [
        {
          name: '总权益',
          type: 'line',
          data: equity,
          showSymbol: false,
          smooth: false,
          lineStyle: { width: 1.6, color: P.accent },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: P.brand30 },
              { offset: 1, color: P.brand0 },
            ]),
          },
        },
        ...(showDrawdown
          ? [
              {
                name: '回撤',
                type: 'line' as const,
                xAxisIndex: 1,
                yAxisIndex: 1,
                data: drawdown,
                showSymbol: false,
                lineStyle: { width: 1, color: P.alt },
                areaStyle: {
                  color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                    { offset: 0, color: P.alt04 },
                    { offset: 1, color: P.alt26 },
                  ]),
                },
              },
            ]
          : []),
      ],
    }
  }, [points, showDrawdown, theme])

  if (points.length === 0) {
    return <div className="empty">暂无权益数据</div>
  }
  return <Chart option={option} height={height} />
}

// --------------------------------------------------------------------------- //
// K 线 + 均线 + 成交量
// --------------------------------------------------------------------------- //

function movingAverage(values: number[], window: number): Array<number | null> {
  const result: Array<number | null> = []
  let sum = 0
  for (let i = 0; i < values.length; i += 1) {
    sum += values[i]
    if (i >= window) sum -= values[i - window]
    result.push(i >= window - 1 ? Number((sum / window).toFixed(3)) : null)
  }
  return result
}

export function KLineChart({
  bars,
  height = 480,
  onZoomOut,
  onZoomState,
  defaultVisible,
}: {
  bars: Bar[]
  height?: number
  onZoomOut?: () => void
  /** 缩放状态变化（可视根数与百分比），用于按跨度自动切换周期。 */
  onZoomState?: (info: { visibleCount: number; start: number; end: number }) => void
  /** 初始显示最近多少根（默认 120），用于"今日/本周"默认窗口。 */
  defaultVisible?: number
}) {
  const zoomRef = useRef<{ start: number; end: number } | null>(null)
  const lastDefault = useRef<number | undefined>(defaultVisible)
  if (lastDefault.current !== defaultVisible) {
    lastDefault.current = defaultVisible
    zoomRef.current = null // 切换范围时重置缩放
  }

  const theme = useTheme((state) => state.theme)
  const option = useMemo<EChartsOption>(() => {
    const P = palette(theme)
    const defaultCount = defaultVisible ?? 120
    const fallbackStart = Math.max(0, 100 - (defaultCount * 100) / Math.max(bars.length, 1))
    const zoomStart = zoomRef.current?.start ?? fallbackStart
    const zoomEnd = zoomRef.current?.end ?? 100
    const dates = bars.map((bar) =>
      bar.date.length > 10 ? bar.date.slice(5, 16).replace('T', ' ') : bar.date,
    )
    const candle = bars.map((bar) => [bar.open, bar.close, bar.low, bar.high])
    const closes = bars.map((bar) => bar.close)
    const volumes = bars.map((bar, index) => ({
      value: bar.volume,
      itemStyle: { color: bar.close >= bar.open ? P.upVol : P.downVol },
      name: dates[index],
    }))

    return {
      backgroundColor: 'transparent',
      animation: false,
      tooltip: {
        trigger: 'axis',
        backgroundColor: P.tooltipBg,
        borderColor: P.grid,
        textStyle: { color: P.text, fontSize: 12 },
        axisPointer: { type: 'cross', label: { backgroundColor: P.surface } },
      },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      legend: {
        top: 0,
        left: 0,
        textStyle: { color: P.axis, fontSize: 11 },
        itemWidth: 14,
        itemHeight: 2,
        data: ['MA5', 'MA20', 'MA60'],
      },
      grid: [
        { left: 8, right: 52, top: 24, height: '62%', containLabel: true },
        { left: 8, right: 52, top: '76%', bottom: 26, containLabel: true },
      ],
      xAxis: [
        {
          type: 'category',
          data: dates,
          boundaryGap: true,
          axisLine: { lineStyle: { color: P.grid } },
          axisLabel: { color: P.axis, fontSize: 10 },
          axisTick: { show: false },
        },
        {
          type: 'category',
          gridIndex: 1,
          data: dates,
          axisLine: { lineStyle: { color: P.grid } },
          axisLabel: { show: false },
          axisTick: { show: false },
        },
      ],
      yAxis: [
        {
          scale: true,
          position: 'right',
          axisLabel: { color: P.axis, fontSize: 10 },
          splitLine: { lineStyle: { color: P.grid } },
        },
        {
          gridIndex: 1,
          scale: true,
          position: 'right',
          axisLabel: {
            color: P.axis,
            fontSize: 10,
            formatter: (value: number) => fmtCompact(value),
          },
          splitLine: { lineStyle: { color: P.grid } },
        },
      ],
      dataZoom: [
        { type: 'inside', xAxisIndex: [0, 1], start: zoomStart, end: zoomEnd },
        {
          type: 'slider',
          xAxisIndex: [0, 1],
          start: zoomStart,
          end: zoomEnd,
          bottom: 0,
          height: 16,
          borderColor: 'transparent',
          backgroundColor: P.sliderTrack,
          fillerColor: P.sliderFill,
          handleStyle: { color: P.borderStrong },
          textStyle: { color: P.axis, fontSize: 10 },
        },
      ],
      series: [
        {
          name: 'K线',
          type: 'candlestick',
          data: candle,
          itemStyle: {
            color: P.up,
            color0: P.down,
            borderColor: P.up,
            borderColor0: P.down,
          },
        },
        {
          name: 'MA5',
          type: 'line',
          data: movingAverage(closes, 5),
          showSymbol: false,
          smooth: true,
          lineStyle: { width: 1.2, color: P.accent },
        },
        {
          name: 'MA20',
          type: 'line',
          data: movingAverage(closes, 20),
          showSymbol: false,
          smooth: true,
          lineStyle: { width: 1.2, color: P.info },
        },
        {
          name: 'MA60',
          type: 'line',
          data: movingAverage(closes, 60),
          showSymbol: false,
          smooth: true,
          lineStyle: { width: 1.2, color: P.muted },
        },
        {
          name: '成交量',
          type: 'bar',
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: volumes,
          barMaxWidth: 8,
        },
      ],
    }
  }, [bars, defaultVisible, theme])

  if (bars.length === 0) return <div className="empty">暂无行情数据</div>
  return (
    <Chart
      option={option}
      height={height}
      onZoomOut={onZoomOut}
      onZoomChange={(start, end) => {
        zoomRef.current = { start, end }
        onZoomState?.({
          visibleCount: Math.max(1, ((end - start) / 100) * bars.length),
          start,
          end,
        })
      }}
    />
  )
}

// --------------------------------------------------------------------------- //
// 小型收益柱状图（月度收益）
// --------------------------------------------------------------------------- //

export function MonthlyReturnChart({
  returns,
  height = 180,
}: {
  returns: Record<string, number>
  height?: number
}) {
  const theme = useTheme((state) => state.theme)
  const option = useMemo<EChartsOption>(() => {
    const P = palette(theme)
    const entries = Object.entries(returns).sort(([a], [b]) => a.localeCompare(b))
    return {
      backgroundColor: 'transparent',
      animation: false,
      tooltip: {
        trigger: 'axis',
        backgroundColor: P.tooltipBg,
        borderColor: P.grid,
        textStyle: { color: P.text, fontSize: 12 },
        valueFormatter: (value) => fmtPct(Number(value)),
      },
      grid: { left: 8, right: 8, top: 12, bottom: 8, containLabel: true },
      xAxis: {
        type: 'category',
        data: entries.map(([key]) => key),
        axisLine: { lineStyle: { color: P.grid } },
        axisLabel: { color: P.axis, fontSize: 10, rotate: 40 },
        axisTick: { show: false },
      },
      yAxis: {
        type: 'value',
        axisLabel: {
          color: P.axis,
          fontSize: 10,
          formatter: (value: number) => `${(value * 100).toFixed(0)}%`,
        },
        splitLine: { lineStyle: { color: P.grid } },
      },
      series: [
        {
          type: 'bar',
          data: entries.map(([, value]) => ({
            value,
            itemStyle: { color: value >= 0 ? P.up : P.down, borderRadius: 2 },
          })),
          barMaxWidth: 22,
        },
      ],
    }
  }, [returns, theme])

  if (Object.keys(returns).length === 0) return <div className="empty">暂无月度数据</div>
  return <Chart option={option} height={height} />
}

// --------------------------------------------------------------------------- //
// 基金净值折线
// --------------------------------------------------------------------------- //

export function NavChart({
  points,
  height = 320,
}: {
  points: { date: string; nav: number }[]
  height?: number
}) {
  const theme = useTheme((state) => state.theme)
  const option = useMemo<EChartsOption>(() => {
    const P = palette(theme)
    const dates = points.map((point) => point.date)
    const values = points.map((point) => point.nav)
    return {
      backgroundColor: 'transparent',
      animation: false,
      tooltip: {
        trigger: 'axis',
        backgroundColor: P.tooltipBg,
        borderColor: P.grid,
        textStyle: { color: P.text, fontSize: 12 },
        valueFormatter: (value) => Number(value).toFixed(4),
      },
      grid: { left: 8, right: 16, top: 16, bottom: 10, containLabel: true },
      xAxis: {
        type: 'category',
        data: dates,
        boundaryGap: false,
        axisLine: { lineStyle: { color: P.grid } },
        axisLabel: { color: P.axis, fontSize: 10 },
        axisTick: { show: false },
      },
      yAxis: {
        type: 'value',
        scale: true,
        axisLabel: { color: P.axis, fontSize: 10, formatter: (value: number) => value.toFixed(3) },
        splitLine: { lineStyle: { color: P.grid } },
      },
      series: [
        {
          type: 'line',
          data: values,
          showSymbol: false,
          lineStyle: { color: P.accent, width: 1.6 },
          areaStyle: { color: P.info14 },
        },
      ],
    }
  }, [points, theme])

  if (points.length === 0) return <div className="empty">暂无净值数据</div>
  return <Chart option={option} height={height} />
}
