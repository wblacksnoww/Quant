/** 应用外壳：侧边导航 + 顶栏 + 内容区。 */

import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { NavLink, useLocation } from 'react-router-dom'
import { useAuth } from '../store/auth'
import { useTheme } from '../store/theme'
import {
  IconCandles,
  IconDashboard,
  IconFlask,
  IconGateway,
  IconLayers,
  IconLogout,
  IconMessage,
  IconNews,
  IconPie,
  IconPlay,
  IconSettings,
  IconShield,
  IconTarget,
  IconWallet,
  IconWifi,
} from './icons'

interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>
}

const PAGES: Record<string, { title: string; sub: string }> = {
  '/': { title: '总览', sub: '资金、运行中的策略与最新资讯' },
  '/market': { title: '行情研究', sub: '多市场行情、自选与本地数据缓存' },
  '/news': { title: '新闻政策', sub: '新闻与政策流：情绪、风险因子，按发布时点回测' },
  '/feedback': { title: '意见反馈', sub: '提建议、报问题；反馈列表仅管理员可见' },
  '/market/': { title: '标的详情', sub: 'K 线、交易规则与一键启动模拟/实盘' },
  '/strategies': { title: '策略库', sub: '内置策略与参数说明' },
  '/strategies/blueprint': { title: '蓝图编辑器', sub: '拖拽节点拼装策略，回测、模拟盘与网关直接运行' },
  '/backtest': { title: '回测', sub: '事件驱动引擎，下一根 K 线撮合，杜绝未来函数' },
  '/optimize': { title: '参数寻优', sub: 'walk-forward 滚动验证：只在没参与选参的区间上给结论' },
  '/portfolio': { title: '组合', sub: '权重优化 + 历史成分股：先解决买哪些，再解决买多少' },
  '/paper': { title: '模拟盘', sub: '在历史或实时行情上按时间推进，验证策略的实时行为' },
  '/live': { title: '实盘', sub: '真实券商/交易所下单：测试网默认，真实资金二次确认' },
  '/gateway': { title: '交易网关', sub: 'tick 级策略：网格 / 突破 / 动量，或直接运行策略库里的蓝图' },
  '/funds': { title: '基金', sub: '场外基金申赎记账、持仓与净值跟踪' },
  '/risk': { title: '风控', sub: '下单前逐条校验，拒绝原因全程留痕' },
  '/settings': { title: '设置', sub: '账户安全、审计与系统信息' },
}

/* 按工作流分组：找机会（研究）→ 做策略并验证（策略）→ 上场（交易）。
   十一个入口平铺在一组里，用户只能靠记忆找页面。 */
const NAV = [
  { section: '总览', items: [{ to: '/', label: '仪表盘', icon: IconDashboard, end: true }] },
  {
    section: '研究',
    items: [
      { to: '/market', label: '行情', icon: IconCandles },
      { to: '/news', label: '新闻', icon: IconNews },
      { to: '/portfolio', label: '组合', icon: IconPie },
    ],
  },
  {
    section: '策略',
    items: [
      { to: '/strategies', label: '策略库', icon: IconLayers },
      { to: '/backtest', label: '回测', icon: IconFlask },
      { to: '/optimize', label: '寻优', icon: IconTarget },
      { to: '/risk', label: '风控', icon: IconShield },
    ],
  },
  {
    section: '交易',
    items: [
      { to: '/paper', label: '模拟盘', icon: IconPlay },
      { to: '/live', label: '实盘', icon: IconWifi },
      { to: '/gateway', label: '网关', icon: IconGateway },
      { to: '/funds', label: '基金', icon: IconWallet },
    ],
  },
  {
    section: '系统',
    items: [
      { to: '/feedback', label: '反馈', icon: IconMessage },
      { to: '/settings', label: '设置', icon: IconSettings },
    ],
  },
]

/** 精确匹配优先；否则取最长前缀（如 /market/CN:600519 → /market/ 的详情页标题）。 */
function pageMeta(pathname: string): { title: string; sub: string } {
  const exact = PAGES[pathname]
  if (exact) return exact
  const prefix = Object.keys(PAGES)
    .filter((key) => key.endsWith('/') && pathname.startsWith(key))
    .sort((a, b) => b.length - a.length)[0]
  return prefix ? PAGES[prefix] : { title: 'Quant Terminal', sub: '' }
}

export function Layout({ children, wsConnected }: { children: ReactNode; wsConnected: boolean }) {
  const user = useAuth((state) => state.user)
  const logout = useAuth((state) => state.logout)
  const theme = useTheme((state) => state.theme)
  const toggleTheme = useTheme((state) => state.toggle)
  const location = useLocation()
  const meta = pageMeta(location.pathname)
  const initial = (user?.username ?? '?').slice(0, 1).toUpperCase()
  const [installEvent, setInstallEvent] = useState<BeforeInstallPromptEvent | null>(null)

  useEffect(() => {
    const onPrompt = (event: Event) => {
      event.preventDefault()
      setInstallEvent(event as BeforeInstallPromptEvent)
    }
    const onInstalled = () => setInstallEvent(null)
    window.addEventListener('beforeinstallprompt', onPrompt)
    window.addEventListener('appinstalled', onInstalled)
    return () => {
      window.removeEventListener('beforeinstallprompt', onPrompt)
      window.removeEventListener('appinstalled', onInstalled)
    }
  }, [])

  const installApp = async () => {
    if (!installEvent) return
    await installEvent.prompt()
    setInstallEvent(null)
  }

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">Q</div>
          <div className="brand-text">
            <div className="brand-name">Quant Terminal</div>
            <div className="brand-sub">Multi-Market Quant</div>
          </div>
        </div>

        <nav className="nav">
          {NAV.map((group) => (
            <div key={group.section}>
              <div className="nav-section">{group.section}</div>
              {group.items.map((item) => {
                const Icon = item.icon
                return (
                  <NavLink
                    key={item.to}
                    to={item.to}
                    end={'end' in item ? item.end : false}
                    className={({ isActive }) => `nav-item${isActive ? ' active' : ''}`}
                  >
                    <Icon />
                    <span>{item.label}</span>
                  </NavLink>
                )
              })}
            </div>
          ))}
        </nav>

        <div className="sidebar-foot">
          <div className="user-chip">
            <div className="avatar">{initial}</div>
            <div className="user-meta">
              <div className="user-name">{user?.username ?? '未登录'}</div>
              <div className="user-role">{user?.role ?? 'guest'}</div>
            </div>
            <button
              type="button"
              className="btn btn-ghost btn-sm btn-icon"
              title="退出登录"
              aria-label="退出登录"
              onClick={() => void logout()}
            >
              <IconLogout />
            </button>
          </div>
        </div>
      </aside>

      <div className="main">
        <header className="topbar">
          <div>
            <div className="page-title">{meta.title}</div>
            <div className="page-sub">{meta.sub}</div>
          </div>
          <div className="topbar-right">
            <button
              type="button"
              className="theme-toggle"
              onClick={toggleTheme}
              aria-label={theme === 'dark' ? '切换到亮色主题' : '切换到暗色主题'}
              title={theme === 'dark' ? '切换到亮色主题' : '切换到暗色主题'}
            >
              {theme === 'dark' ? (
                <svg
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.8"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <circle cx="12" cy="12" r="4" />
                  <path d="M12 2v2" />
                  <path d="M12 20v2" />
                  <path d="m4.93 4.93 1.41 1.41" />
                  <path d="m17.66 17.66 1.41 1.41" />
                  <path d="M2 12h2" />
                  <path d="M20 12h2" />
                  <path d="m6.34 17.66-1.41 1.41" />
                  <path d="m19.07 4.93-1.41 1.41" />
                </svg>
              ) : (
                <svg
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.8"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z" />
                </svg>
              )}
            </button>
            {installEvent && (
              <button type="button" className="btn btn-sm btn-ghost" onClick={() => void installApp()}>
                安装应用
              </button>
            )}
            <span className={`badge ${wsConnected ? 'badge-live' : 'badge-neutral'}`} title="实时事件连接">
              <IconWifi style={{ width: 12, height: 12 }} />
              {wsConnected ? '实时' : '离线'}
            </span>
            <span className={`badge ${user?.totp_enabled ? 'badge-success' : 'badge-warn'}`}>
              {user?.totp_enabled ? '2FA 已启用' : '2FA 未启用'}
            </span>
          </div>
        </header>
        <main className="content">{children}</main>
      </div>
    </div>
  )
}
