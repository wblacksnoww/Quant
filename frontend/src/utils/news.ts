/** 新闻/政策条目的展示辅助：事件类型中文名与情绪标签，资讯流与新闻页共用。 */

const EVENT_LABELS: Record<string, string> = {
  policy: '政策',
  regulation: '监管',
  macro: '宏观',
  etf: 'ETF',
  security: '公告',
  exchange: '交易所',
  other: '其他',
}

export function eventTypeLabel(type: string | null | undefined): string {
  const key = type ?? ''
  return EVENT_LABELS[key] ?? (key || '其他')
}

/** 情绪 [-1, 1] → 三档标签；|情绪| < 0.15 视为中性。 */
export function sentimentTag(value: number | null | undefined): {
  text: string
  tone: 'up' | 'down' | 'neutral'
} {
  const num = Number(value ?? 0)
  if (num >= 0.15) return { text: '利好', tone: 'up' }
  if (num <= -0.15) return { text: '利空', tone: 'down' }
  return { text: '中性', tone: 'neutral' }
}

/** 政策风险 [0, 1] → 三档标签。 */
export function policyRiskTag(value: number | null | undefined): { text: string; tone: 'warn' | 'neutral' } {
  const num = Number(value ?? 0)
  if (num >= 0.6) return { text: '高风险', tone: 'warn' }
  if (num >= 0.25) return { text: '关注', tone: 'warn' }
  return { text: '无风险', tone: 'neutral' }
}
