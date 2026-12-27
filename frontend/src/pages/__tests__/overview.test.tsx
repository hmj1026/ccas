/**
 * Overview 頁面測試 -- 並行掛載 BudgetAlertBanner（無 waterfall）、資料與提醒橫幅、空狀態與錯誤重試。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import OverviewPage from '../overview'
import { renderWithProviders } from '@/test-utils'
import type { ReminderBannerItem } from '@/lib/types'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
}))

import { apiGet } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)

const MOCK_OVERVIEW = {
  success: true,
  data: {
    month: '2026-03',
    total_spending: 50000,
    total_paid: 30000,
    total_unpaid: 20000,
    upcoming_bills: [
      {
        id: 1,
        bank_code: 'CTBC',
        bank_name: '中國信託',
        billing_month: '2026-03',
        total_amount: 20000,
        due_date: '2026-04-15',
        is_paid: false,
      },
    ],
    reminder_banners: [
      {
        bill_id: 1,
        bank_code: 'CTBC',
        bank_name: '中國信託',
        total_amount: 20000,
        due_date: '2026-04-15',
        kind: '1day',
        days_before: 1,
        is_test: false,
      },
    ] as readonly ReminderBannerItem[],
  },
  message: '',
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('OverviewPage', () => {
  it('mounts BudgetAlertBanner in parallel during loading and renders overview cards + reminder banners', async () => {
    let resolveOverview!: (val: unknown) => void
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/budgets/alerts/active') {
        return Promise.resolve({ success: true, data: [], message: '' })
      }
      if (path === '/api/overview') {
        return new Promise((resolve) => {
          resolveOverview = resolve
        })
      }
      return Promise.resolve({ success: true, data: [], message: '' })
    })

    renderWithProviders(<OverviewPage />)
    expect(screen.getByText('載入中...')).toBeInTheDocument()
    // Budget alerts query fires immediately while overview is still pending (no waterfall).
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/budgets/alerts/active',
        undefined,
        expect.any(Object),
      )
    })

    resolveOverview(MOCK_OVERVIEW)

    expect(await screen.findByText('2026/03 總覽')).toBeInTheDocument()
    expect(screen.getByText('$50,000')).toBeInTheDocument()
    expect(screen.getByText('$30,000')).toBeInTheDocument()
    expect(screen.getAllByText('$20,000')).toHaveLength(2)
    expect(screen.getByText('中國信託')).toBeInTheDocument()
    expect(screen.getByRole('status', { name: '付款提醒' })).toHaveTextContent(
      '中國信託 應繳 $20,000，到期日 2026-04-15（1 天後到期）',
    )
  })

  it('renders empty states when overview data or upcoming bills are empty', async () => {
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/budgets/alerts/active') {
        return Promise.resolve({ success: true, data: [], message: '' })
      }
      return Promise.resolve({ success: true, data: null as never, message: '' })
    })
    renderWithProviders(<OverviewPage />)
    expect(await screen.findByText('尚無本月資料')).toBeInTheDocument()
  })

  it('shows error state and recovers on retry', async () => {
    let shouldFail = true
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/budgets/alerts/active') {
        return Promise.resolve({ success: true, data: [], message: '' })
      }
      if (path === '/api/overview') {
        if (shouldFail) return Promise.reject(new Error('Network error'))
        return Promise.resolve(MOCK_OVERVIEW)
      }
      return Promise.resolve({ success: true, data: [], message: '' })
    })

    const user = userEvent.setup()
    renderWithProviders(<OverviewPage />)

    expect(await screen.findByText('Network error')).toBeInTheDocument()
    shouldFail = false
    await user.click(screen.getByRole('button', { name: '重試' }))
    expect(await screen.findByText('2026/03 總覽')).toBeInTheDocument()
  })
})
