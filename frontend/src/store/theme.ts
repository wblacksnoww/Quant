/** 亮暗主题：单一主题锁，只切换 data-theme 属性，配色仍全部来自 tokens.css。
 *  默认浅色（Kraken 与 Apple 的设计都以白底为准），深色是可选的一套。 */

import { create } from 'zustand'

export type Theme = 'dark' | 'light'

const STORAGE_KEY = 'quant-theme'

function readInitial(): Theme {
  if (typeof document === 'undefined') return 'light'
  // 优先用已落地的属性（避免首屏闪烁），其次读本地偏好
  const attr = document.documentElement.getAttribute('data-theme')
  if (attr === 'light' || attr === 'dark') return attr
  try {
    return localStorage.getItem(STORAGE_KEY) === 'dark' ? 'dark' : 'light'
  } catch {
    return 'light'
  }
}

function apply(theme: Theme) {
  if (typeof document === 'undefined') return
  document.documentElement.setAttribute('data-theme', theme)
  const meta = document.querySelector('meta[name="theme-color"]')
  if (meta) meta.setAttribute('content', theme === 'dark' ? '#0E0E10' : '#F5F5F7')
  try {
    localStorage.setItem(STORAGE_KEY, theme)
  } catch {
    // 隐私模式下 localStorage 不可写，主题仍在本次会话生效
  }
}

// 模块加载即应用一次：CSP 是 script-src 'self'，不能靠 index.html 里的内联脚本初始化
const initial = readInitial()
apply(initial)

export const useTheme = create<{ theme: Theme; toggle: () => void }>((set) => ({
  theme: initial,
  toggle: () =>
    set((state) => {
      const next: Theme = state.theme === 'dark' ? 'light' : 'dark'
      apply(next)
      return { theme: next }
    }),
}))
