/** 轻量通知队列，替代 alert()。
 *
 * 去重：同一种类、同一段文字的提示在屏幕上只保留一条。页面上多个组件同时
 * 因同一个原因失败（例如自选为空时三块行情各自报错）不该叠出三条一样的横幅。
 */

import { create } from 'zustand'

export type ToastKind = 'success' | 'error' | 'info' | 'warning'

export interface Toast {
  id: number
  kind: ToastKind
  message: string
  /** 同一条提示被重复触发的次数（≥2 时界面显示「× N」） */
  repeat: number
}

interface ToastState {
  items: Toast[]
  push: (kind: ToastKind, message: string) => void
  dismiss: (id: number) => void
}

const TTL_MS: Record<ToastKind, number> = {
  error: 6000,
  warning: 5200,
  info: 3200,
  success: 3200,
}
const MAX_ITEMS = 4

let nextId = 1
/** 每条通知的自动消失计时器；重复触发时重置，保证用户有时间看到 */
const timers = new Map<number, number>()

function scheduleDismiss(id: number, kind: ToastKind) {
  window.clearTimeout(timers.get(id))
  timers.set(
    id,
    window.setTimeout(() => {
      timers.delete(id)
      useToast.getState().dismiss(id)
    }, TTL_MS[kind]),
  )
}

export const useToast = create<ToastState>((set) => ({
  items: [],
  push: (kind, message) => {
    const existing = useToast.getState().items.find((item) => item.kind === kind && item.message === message)
    if (existing) {
      set((state) => ({
        items: state.items.map((item) =>
          item.id === existing.id ? { ...item, repeat: item.repeat + 1 } : item,
        ),
      }))
      scheduleDismiss(existing.id, kind)
      return
    }
    const id = nextId++
    set((state) => ({ items: [...state.items.slice(-(MAX_ITEMS - 1)), { id, kind, message, repeat: 1 }] }))
    scheduleDismiss(id, kind)
  },
  dismiss: (id) => {
    window.clearTimeout(timers.get(id))
    timers.delete(id)
    set((state) => ({ items: state.items.filter((item) => item.id !== id) }))
  },
}))

export function notify(kind: ToastKind, message: string): void {
  useToast.getState().push(kind, message)
}
