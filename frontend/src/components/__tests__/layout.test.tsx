/**
 * Layout 測試 -- 導覽連結、active 路由標記（含 /settings end 精準比對）、
 * 行動選單無障礙操作（Esc、inert、aria-expanded/controls、zh-TW 標籤）與登出清快取。
 */
import { fireEvent, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import Layout from '../layout'
import { logoutAndClearCache } from '@/lib/auth'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiDelete: vi.fn(),
  apiGet: vi.fn(),
}))

import { apiDelete, apiGet } from '@/lib/api-client'

const mockApiDelete = vi.mocked(apiDelete)
const mockApiGet = vi.mocked(apiGet)

const HEALTHY_SYSTEM_STATUS = {
  success: true,
  message: '',
  data: {
    gmail: {
      connected: true,
      credential_valid: true,
      alert_active: false,
      last_auth_error: null,
      last_auth_error_at: null,
      consecutive_failures: 0,
      last_verified_at: null,
      authorized_at: null,
      testing_mode: false,
      authorization_expires_at: null,
      expiry_reminder_active: false,
      last_successful_ingest_at: null,
    },
  },
}

beforeEach(() => {
  vi.clearAllMocks()
  mockApiGet.mockResolvedValue(HEALTHY_SYSTEM_STATUS)
})

describe('Layout', () => {
  it('renders navigation groups and marks only the exact active route including /settings/* sub-pages', () => {
    const { unmount } = renderWithProviders(<Layout />, {
      initialEntries: ['/overview'],
    })

    expect(screen.getByText('主要功能')).toBeInTheDocument()
    expect(screen.getByText('操作')).toBeInTheDocument()
    expect(screen.getByText('設定')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '總覽' })).toHaveAttribute(
      'aria-current',
      'page',
    )
    expect(screen.getByRole('link', { name: '交易' })).not.toHaveAttribute(
      'aria-current',
    )
    expect(screen.getByRole('button', { name: '登出' })).toBeInTheDocument()
    unmount()

    // On /settings/budgets, 分類關鍵字 (/settings with end=true) must NOT be active.
    renderWithProviders(<Layout />, { initialEntries: ['/settings/budgets'] })
    expect(screen.getByRole('link', { name: '預算' })).toHaveAttribute(
      'aria-current',
      'page',
    )
    expect(screen.getByRole('link', { name: '分類關鍵字' })).not.toHaveAttribute(
      'aria-current',
    )
  })

  it('handles mobile drawer open/close via Escape, close button, overlay, and nav click with proper a11y', async () => {
    const user = userEvent.setup()
    const { container } = renderWithProviders(<Layout />, {
      initialEntries: ['/overview'],
    })

    const openBtn = screen.getByRole('button', { name: '開啟導覽選單' })
    expect(openBtn).toHaveAttribute('aria-expanded', 'false')
    expect(openBtn).toHaveAttribute('aria-controls', 'main-sidebar')

    // Open -> document Escape closes and restores focus to open button.
    await user.click(openBtn)
    expect(openBtn).toHaveAttribute('aria-expanded', 'true')
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(openBtn).toHaveAttribute('aria-expanded', 'false')
    expect(document.activeElement).toBe(openBtn)

    // Open -> Tab wrap inside sidebar + close via sidebar X button.
    await user.click(openBtn)
    const closeBtn = screen.getByRole('button', { name: '關閉導覽選單' })
    expect(document.activeElement).toBe(closeBtn)
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true })
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '登出' }))
    fireEvent.keyDown(document, { key: 'Tab' })
    expect(document.activeElement).toBe(closeBtn)
    await user.click(closeBtn)
    expect(openBtn).toHaveAttribute('aria-expanded', 'false')

    // Open -> overlay click closes.
    await user.click(openBtn)
    const overlay = container.querySelector('[aria-hidden="true"].fixed') as HTMLElement
    expect(overlay).not.toBeNull()
    await user.click(overlay)
    expect(openBtn).toHaveAttribute('aria-expanded', 'false')

    // Open -> clicking a nav link closes.
    await user.click(openBtn)
    await user.click(screen.getByRole('link', { name: '交易' }))
    expect(openBtn).toHaveAttribute('aria-expanded', 'false')
  })

  it('marks collapsed sidebar inert on mobile viewports via matchMedia', async () => {
    const listeners: Array<(e: MediaQueryListEvent) => void> = []
    vi.stubGlobal(
      'matchMedia',
      vi.fn().mockReturnValue({
        matches: false,
        addEventListener: (_: string, fn: (e: MediaQueryListEvent) => void) =>
          listeners.push(fn),
        removeEventListener: vi.fn(),
      }),
    )

    try {
      const user = userEvent.setup()
      renderWithProviders(<Layout />, { initialEntries: ['/overview'] })

      const sidebar = document.getElementById('main-sidebar') as HTMLElement
      expect(sidebar.hasAttribute('inert')).toBe(true)

      await user.click(screen.getByRole('button', { name: '開啟導覽選單' }))
      expect(sidebar.hasAttribute('inert')).toBe(false)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('logs out via /api/auth/session DELETE and clears sensitive React Query cache', async () => {
    mockApiDelete.mockResolvedValue({ success: true, data: null, message: '' })
    const user = userEvent.setup()
    const { queryClient } = renderWithProviders(<Layout />, {
      initialEntries: ['/overview'],
    })

    // Seed sensitive cached data before logout.
    queryClient.setQueryData(['overview', '2026-03'], { total_spending: 99999 })
    queryClient.setQueryData(['auth', 'session'], true)
    const clearSpy = vi.spyOn(queryClient, 'clear')
    const setDataSpy = vi.spyOn(queryClient, 'setQueryData')

    await user.click(screen.getByRole('button', { name: '登出' }))
    await waitFor(() => {
      expect(mockApiDelete).toHaveBeenCalledWith('/api/auth/session')
    })
    await waitFor(() => {
      expect(clearSpy).toHaveBeenCalledTimes(1)
      expect(setDataSpy).toHaveBeenCalledWith(['auth', 'session'], false)
      expect(queryClient.getQueryData(['overview', '2026-03'])).toBeUndefined()
    })

    // Direct helper logoutAndClearCache also clears cache even if API rejects.
    mockApiDelete.mockRejectedValueOnce(new Error('network'))
    queryClient.setQueryData(['bills'], [{ id: 1 }])
    await expect(logoutAndClearCache(queryClient)).rejects.toThrow('network')
    expect(queryClient.getQueryData(['bills'])).toBeUndefined()
  })

  it('renders the Gmail authorization banner above page content on main routes', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      message: '',
      data: {
        gmail: {
          connected: true,
          credential_valid: false,
          alert_active: true,
          last_auth_error: 'invalid_grant',
          last_auth_error_at: '2027-01-06T00:40:00Z',
          consecutive_failures: 1,
          last_verified_at: '2027-01-06T00:40:00Z',
          authorized_at: null,
          testing_mode: false,
          authorization_expires_at: null,
          expiry_reminder_active: false,
          last_successful_ingest_at: null,
        },
      },
    })

    for (const route of ['/overview', '/transactions', '/bills', '/operations']) {
      const { unmount } = renderWithProviders(<Layout />, {
        initialEntries: [route],
      })
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('Gmail 授權已失效')
      expect(screen.getByRole('link', { name: '前往 Gmail 設定' })).toHaveAttribute(
        'href',
        '/setup/gmail',
      )
      unmount()
    }
  })
})
