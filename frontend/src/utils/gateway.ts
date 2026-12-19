/** 网关策略类型的中文名：网关页、首页「运行中」共用，别让 grid / tick_momentum 直接露给用户。 */

const GATEWAY_STRATEGY_LABELS: Record<string, string> = {
  grid: '网格交易',
  breakout: '突破触发器',
  tick_momentum: 'tick 动量',
  bar_spec: '拼装策略',
}

export function gatewayStrategyLabel(type: string | null | undefined): string {
  if (!type) return '未选择策略'
  return GATEWAY_STRATEGY_LABELS[type] ?? type
}
