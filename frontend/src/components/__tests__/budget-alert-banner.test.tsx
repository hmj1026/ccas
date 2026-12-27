/**
 * BudgetAlertBanner 測試 -- 空陣列不渲染、警示描述、單筆按鈕停用與確認失敗錯誤呈現。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { BudgetAlertBanner } from '../budget-alert-banner'
import { renderWithProviders } from '@/test-utils'
import type { BudgetAlertItem } from '@/lib/types'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
}))

import { apiGet, apiPost } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiPost = vi.mocked(apiPost)

const CATEGORY_ALERT: BudgetAlertItem = {
  id: 1,
  budget_id: 10,
  scope: 'monthly_category',
  scope_ref: '餐飲',
  period_year_month: '2026-03',
  threshold_breached_percent: 125,
  current_amount_ntd: 5000,
  amount_ntd: 4000,
  triggered_at: '2026-03-20T08:00:00',
  acknowledged_at: null,
}

const TOTAL_ALERT: BudgetAlertItem = {
  id: 2,
  budget_id: 11,
  scope: 'monthly_total',
  scope_ref: null,
  period_year_month: '2026-03',
  threshold_breached_percent: 120,
  current_amount_ntd: 12000,
  amount_ntd: 10000,
  triggered_at: '2026-03-20T08:00:00',
  acknowledged_at: null,
}

function envelope(data: readonly BudgetAlertItem[]) {
  return { success: true, data, message: '' }
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('BudgetAlertBanner', () => {
  it('renders nothing when empty and renders both scope_ref and total alert descriptions when present', async () => {
    mockApiGet.mockResolvedValueOnce(envelope([]))
    const { container, unmount } = renderWithProviders(<BudgetAlertBanner />)
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/budgets/alerts/active',
        undefined,
        expect.any(Object),
      )
    })
    expect(container.firstChild).toBeNull()
    unmount()

    mockApiGet.mockResolvedValueOnce(envelope([CATEGORY_ALERT, TOTAL_ALERT]))
    renderWithProviders(<BudgetAlertBanner />)
    expect(await screen.findByText('預算超支警示')).toBeInTheDocument()
    expect(
      screen.getByText('類別「餐飲」：$5,000 / $4,000（125% 已達）'),
    ).toBeInTheDocument()
    expect(
      screen.getByText('整月支出：$12,000 / $10,000（120% 已達）'),
    ).toBeInTheDocument()
  })

  it('disables only the active alert button while acknowledging', async () => {
    let resolveAck!: (v: unknown) => void
    mockApiGet.mockResolvedValue(envelope([CATEGORY_ALERT, TOTAL_ALERT]))
    mockApiPost.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveAck = resolve
      }),
    )

    const user = userEvent.setup()
    renderWithProviders(<BudgetAlertBanner />)
    const buttons = await screen.findAllByRole('button', { name: /確認已知曉/ })
    expect(buttons).toHaveLength(2)

    await user.click(buttons[0])
    await waitFor(() => {
      expect(buttons[0]).toBeDisabled()
      expect(buttons[1]).toBeEnabled()
    })
    expect(mockApiPost).toHaveBeenCalledWith(
      '/api/budgets/alerts/1/acknowledge',
      {},
    )

    resolveAck({ success: true, data: { acknowledged_id: 1 }, message: '' })
    await waitFor(() => {
      expect(buttons[0]).toBeEnabled()
    })
  })

  it('surfaces error message when acknowledge fails', async () => {
    mockApiGet.mockResolvedValue(envelope([CATEGORY_ALERT]))
    mockApiPost.mockRejectedValueOnce(new Error('確認失敗'))
    const user = userEvent.setup()

    renderWithProviders(<BudgetAlertBanner />)
    await user.click(
      await screen.findByRole('button', { name: /確認已知曉/ }),
    )

    expect(await screen.findByRole('status')).toHaveTextContent('確認失敗')
  })
})
