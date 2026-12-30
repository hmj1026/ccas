/**
 * Dashboard 主版面配置。
 *
 * 左側導覽列 + 右側內容區。支援 responsive 與行動側欄無障礙操作
 * （Esc 關閉、focus trap、aria-expanded/aria-controls、收合時 inert）。
 */
import {
  LayoutDashboard,
  Receipt,
  Sparkles,
  FileText,
  Workflow,
  Settings,
  Settings2,
  Bell,
  Wallet,
  Tags,
  Store,
  Menu,
  X,
  LogOut,
  type LucideIcon,
} from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Outlet } from 'react-router'
import { useLogout } from '@/lib/auth'
import { Button } from '@/components/ui/button'
import { PrefetchLink } from '@/components/prefetch-link'
import { GmailAuthBanner } from '@/components/gmail-auth-banner'
import {
  importBills,
  importInsights,
  importOperations,
  importOverview,
  importSettings,
  importSettingsBudgets,
  importSettingsMerchantCorrections,
  importSettingsReminders,
  importSettingsRules,
  importSetupGmail,
  importTransactions,
} from '@/lib/route-imports'

const SIDEBAR_ID = 'main-sidebar'
const DESKTOP_MEDIA_QUERY = '(min-width: 1024px)'
const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

interface NavItem {
  readonly to: string
  readonly label: string
  readonly icon: LucideIcon
  readonly prefetch: () => Promise<unknown>
  readonly end?: boolean
}

interface NavGroup {
  readonly group: string
  readonly items: readonly NavItem[]
}

const NAV_GROUPS: readonly NavGroup[] = [
  {
    group: '主要功能',
    items: [
      { to: '/overview', label: '總覽', icon: LayoutDashboard, prefetch: importOverview },
      { to: '/transactions', label: '交易', icon: Receipt, prefetch: importTransactions },
      { to: '/insights', label: '消費分析', icon: Sparkles, prefetch: importInsights },
      { to: '/bills', label: '帳單', icon: FileText, prefetch: importBills },
    ],
  },
  {
    group: '操作',
    items: [
      { to: '/operations', label: '操作中心', icon: Workflow, prefetch: importOperations },
    ],
  },
  {
    group: '設定',
    items: [
      { to: '/settings/reminders', label: '提醒', icon: Bell, prefetch: importSettingsReminders },
      { to: '/settings/budgets', label: '預算', icon: Wallet, prefetch: importSettingsBudgets },
      { to: '/settings/rules', label: '分類規則', icon: Tags, prefetch: importSettingsRules },
      {
        to: '/settings/merchant-corrections',
        label: '商家名稱更正',
        icon: Store,
        prefetch: importSettingsMerchantCorrections,
      },
      { to: '/settings', label: '分類關鍵字', icon: Settings, prefetch: importSettings, end: true },
      { to: '/setup', label: '設定中心', icon: Settings2, prefetch: importSetupGmail },
    ],
  },
]

/** 追蹤是否為桌面斷點（lg: >= 1024px），以便只在行動版收合側欄時套用 `inert`。 */
function useIsDesktop(): boolean {
  const [isDesktop, setIsDesktop] = useState(() =>
    typeof window.matchMedia === 'function'
      ? window.matchMedia(DESKTOP_MEDIA_QUERY).matches
      : true,
  )

  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return
    const mql = window.matchMedia(DESKTOP_MEDIA_QUERY)
    const onChange = (event: MediaQueryListEvent) => setIsDesktop(event.matches)
    mql.addEventListener('change', onChange)
    return () => mql.removeEventListener('change', onChange)
  }, [])

  return isDesktop
}

function Layout() {
  const [mobileOpen, setMobileOpen] = useState(false)
  const isDesktop = useIsDesktop()
  const sidebarRef = useRef<HTMLElement>(null)
  const menuButtonRef = useRef<HTMLButtonElement>(null)
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  const logout = useLogout()

  const closeMobile = useCallback((restoreFocus = false) => {
    setMobileOpen(false)
    if (restoreFocus) {
      menuButtonRef.current?.focus()
    }
  }, [])

  useEffect(() => {
    if (!mobileOpen) return

    closeButtonRef.current?.focus()

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        event.preventDefault()
        closeMobile(true)
        return
      }
      if (event.key !== 'Tab' || !sidebarRef.current) return
      const focusables = sidebarRef.current.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)
      if (focusables.length === 0) return
      const first = focusables[0]
      const last = focusables[focusables.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault()
        first.focus()
      }
    }

    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [mobileOpen, closeMobile])

  const sidebarInert = !isDesktop && !mobileOpen

  return (
    <div className="flex min-h-screen bg-background">
      {/* Skip link：鍵盤使用者可跳過側欄導覽直接到主內容（R24） */}
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-[100] focus:rounded focus:bg-background focus:px-4 focus:py-2 focus:text-sm focus:font-medium focus:shadow"
      >
        跳至主要內容
      </a>
      {/* Mobile overlay */}
      {mobileOpen && (
        <div
          className="fixed inset-0 z-40 bg-black/50 lg:hidden"
          onClick={() => closeMobile(true)}
          aria-hidden="true"
        />
      )}

      {/* Sidebar */}
      <aside
        id={SIDEBAR_ID}
        ref={sidebarRef}
        inert={sidebarInert || undefined}
        className={`fixed inset-y-0 left-0 z-50 flex w-56 flex-col border-r border-border bg-sidebar transition-transform lg:static lg:translate-x-0 ${
          mobileOpen ? 'translate-x-0' : '-translate-x-full'
        }`}
      >
        <div className="flex h-14 items-center justify-between border-b border-border px-4">
          <span className="text-lg font-bold text-foreground">CCAS</span>
          <button
            ref={closeButtonRef}
            type="button"
            className="lg:hidden"
            onClick={() => closeMobile(true)}
            aria-label="關閉導覽選單"
          >
            <X className="size-5" />
          </button>
        </div>
        <nav aria-label="主導覽" className="flex-1 space-y-3 overflow-y-auto p-2">
          {NAV_GROUPS.map(({ group, items }, groupIndex) => (
            <div key={group}>
              {groupIndex > 0 && (
                <div
                  role="separator"
                  className="mb-3 border-t border-border"
                />
              )}
              <p className="px-3 pb-1 text-xs font-medium text-muted-foreground">
                {group}
              </p>
              <div className="space-y-1">
                {items.map(({ to, label, icon: Icon, prefetch, end }) => (
                  <PrefetchLink
                    key={to}
                    to={to}
                    end={end}
                    onPrefetch={prefetch}
                    onClick={() => closeMobile(false)}
                    className={({ isActive }) =>
                      `flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium transition-colors ${
                        isActive
                          ? 'bg-sidebar-accent text-sidebar-accent-foreground'
                          : 'text-sidebar-foreground hover:bg-sidebar-accent/50'
                      }`
                    }
                  >
                    <Icon className="size-4" />
                    {label}
                  </PrefetchLink>
                ))}
              </div>
            </div>
          ))}
        </nav>
        <div className="border-t border-border p-3">
          <Button
            variant="ghost"
            className="w-full justify-start"
            onClick={() => logout.mutate()}
            disabled={logout.isPending}
          >
            <LogOut className="size-4" data-icon="inline-start" />
            登出
          </Button>
        </div>
      </aside>

      {/* Main content */}
      <div className="flex flex-1 flex-col">
        <header className="flex h-14 items-center border-b border-border px-4 lg:hidden">
          <button
            ref={menuButtonRef}
            type="button"
            onClick={() => setMobileOpen(true)}
            aria-label="開啟導覽選單"
            aria-expanded={mobileOpen}
            aria-controls={SIDEBAR_ID}
          >
            <Menu className="size-5" />
          </button>
          <span className="ml-3 text-lg font-bold">CCAS</span>
        </header>
        <main id="main-content" tabIndex={-1} className="flex-1 p-4 lg:p-6">
          <GmailAuthBanner />
          <Outlet />
        </main>
      </div>
    </div>
  )
}

export default Layout
