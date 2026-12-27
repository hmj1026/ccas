/**
 * Vitest for SettingsBudgetsPage (bills-management-and-insights §12.6)。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiDelete: vi.fn(),
}))

import { apiDelete, apiGet, apiPost, apiPut } from '@/lib/api-client'
import SettingsBudgetsPage from '@/pages/settings-budgets'
import type { BudgetItem } from '@/lib/types'

const mockedGet = vi.mocked(apiGet)
const mockedPost = vi.mocked(apiPost)
const mockedPut = vi.mocked(apiPut)
const mockedDelete = vi.mocked(apiDelete)

const sampleBudget: BudgetItem = {
  id: 1,
  scope: 'monthly_total',
  scope_ref: null,
  amount_ntd: 30000,
  alert_threshold_percent: 80,
  enabled: true,
  created_at: '2026-05-01T00:00:00Z',
  updated_at: '2026-05-01T00:00:00Z',
}

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <SettingsBudgetsPage />
    </QueryClientProvider>,
  )
}

/** 依路徑回應：預算清單、類別與銀行參考資料。 */
function setupRoutes(budgets: readonly BudgetItem[]) {
  mockedGet.mockImplementation((path: string) => {
    const data: Record<string, unknown> = {
      '/api/budgets?include_current_period=true': budgets,
      '/api/settings/categories': [
        { id: 1, keyword: '星巴克', category: '餐飲' },
        { id: 2, keyword: '麥當勞', category: '餐飲' },
      ],
      '/api/settings/banks': [
        { id: 1, bank_code: 'CTBC', bank_name: '中國信託' },
      ],
    }
    return Promise.resolve({ success: true, data: data[path], message: '' })
  })
}

async function pickOption(label: string, option: string) {
  await userEvent.click(screen.getByLabelText(label))
  const listbox = await screen.findByRole('listbox')
  await userEvent.click(within(listbox).getByRole('option', { name: option }))
  await waitFor(() => {
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
  })
}

describe('SettingsBudgetsPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders progress and scope labels, the empty state, and a load error', async () => {
    setupRoutes([
      {
        ...sampleBudget,
        // current_period 由列表端點內聯回傳（不再逐筆呼叫 /current-period）。
        current_period: {
          budget_id: 1,
          period_year_month: '2026-05',
          amount_ntd: 30000,
          current_amount_ntd: 24000,
          percent: 80.0,
          threshold_breached: true,
          alert_threshold_percent: 80,
        },
      },
      { ...sampleBudget, id: 2, scope: 'monthly_category', scope_ref: '餐飲' },
      { ...sampleBudget, id: 3, scope: 'monthly_bank', scope_ref: 'CTBC' },
    ])
    const list = renderPage()
    expect(await screen.findByText('整月支出')).toBeInTheDocument()
    expect(screen.getByText(/80\.0%/)).toBeInTheDocument()
    expect(screen.getByText(/已花 \$24,000/)).toBeInTheDocument()
    for (const label of ['整月支出', '類別 餐飲', '銀行 CTBC']) {
      expect(screen.getByLabelText(`啟用 ${label} 預算`)).toBeChecked()
    }
    list.unmount()

    setupRoutes([])
    const empty = renderPage()
    expect(await screen.findByText(/尚未設定任何預算/)).toBeInTheDocument()
    empty.unmount()

    mockedGet.mockRejectedValue(new Error('預算載入失敗'))
    renderPage()
    expect(await screen.findByText('預算載入失敗')).toBeInTheDocument()
  })

  it('creates a monthly total, keeping the form and its input when the API fails', async () => {
    setupRoutes([])
    mockedPost
      .mockRejectedValueOnce(new Error('建立預算失敗'))
      .mockResolvedValueOnce({ success: true, data: sampleBudget, message: '' })
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: /新增預算/ }))
    await userEvent.type(screen.getByLabelText(/月度上限金額/), '30000')
    await userEvent.click(screen.getByRole('button', { name: '建立' }))
    // 表單內另有常駐的驗證 live region，故以文字定位 API 錯誤橫幅。
    expect(await screen.findByText('建立預算失敗')).toHaveAttribute('role', 'alert')
    expect(screen.getByLabelText(/月度上限金額/)).toHaveValue(30000)

    await userEvent.click(screen.getByRole('button', { name: '建立' }))
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /新增預算/ })).toBeInTheDocument()
    })
    expect(screen.queryByText('建立預算失敗')).not.toBeInTheDocument()
    expect(mockedPost).toHaveBeenLastCalledWith('/api/budgets', {
      scope: 'monthly_total',
      scope_ref: null,
      amount_ntd: 30000,
      alert_threshold_percent: 80,
      enabled: true,
    })
  })

  it('requires a category or bank picked from reference data', async () => {
    setupRoutes([])
    mockedPost.mockResolvedValue({ success: true, data: sampleBudget, message: '' })
    renderPage()

    for (const [scope, field, option, value, error] of [
      ['單一類別', '類別名稱', '餐飲', '餐飲', '請選擇消費類別'],
      ['單一銀行', '銀行代碼', '中國信託 (CTBC)', 'CTBC', '請選擇銀行'],
    ] as const) {
      mockedPost.mockClear()
      await userEvent.click(await screen.findByRole('button', { name: /新增預算/ }))
      await pickOption('範圍', scope)
      await userEvent.type(screen.getByLabelText(/月度上限金額/), '5000')
      await userEvent.click(screen.getByRole('button', { name: '建立' }))
      expect(screen.getByText(error)).toBeInTheDocument()
      expect(mockedPost).not.toHaveBeenCalled()

      await pickOption(field, option)
      await userEvent.click(screen.getByRole('button', { name: '建立' }))
      await waitFor(() => {
        expect(mockedPost, scope).toHaveBeenCalledWith(
          '/api/budgets',
          expect.objectContaining({ scope_ref: value, amount_ntd: 5000 }),
        )
      })
    }
  })

  it('edits amount and threshold, and toggles enabled', async () => {
    setupRoutes([sampleBudget])
    mockedPut
      .mockRejectedValueOnce(new Error('更新預算失敗'))
      .mockResolvedValue({ success: true, data: sampleBudget, message: '' })
    renderPage()

    await userEvent.click(await screen.findByLabelText('啟用 整月支出 預算'))
    expect(await screen.findByRole('alert')).toHaveTextContent('更新預算失敗')
    expect(mockedPut).toHaveBeenCalledWith('/api/budgets/1', { enabled: false })

    await userEvent.click(screen.getByLabelText('編輯 整月支出 預算'))
    await userEvent.click(screen.getByRole('button', { name: '取消' }))
    await userEvent.click(screen.getByLabelText('編輯 整月支出 預算'))
    const amount = screen.getByLabelText('整月支出 預算金額')
    const threshold = screen.getByLabelText('整月支出 警示閾值')
    expect(amount).toHaveValue(30000)
    await userEvent.clear(amount)
    await userEvent.type(amount, '45000')
    await userEvent.clear(threshold)
    await userEvent.type(threshold, '90')
    await userEvent.click(screen.getByRole('button', { name: '儲存' }))

    await waitFor(() => {
      expect(screen.queryByLabelText('整月支出 預算金額')).not.toBeInTheDocument()
    })
    expect(mockedPut).toHaveBeenLastCalledWith('/api/budgets/1', {
      amount_ntd: 45000,
      alert_threshold_percent: 90,
    })
  })

  it('rejects out-of-range numbers before calling the API', async () => {
    setupRoutes([sampleBudget])
    renderPage()
    await userEvent.click(await screen.findByLabelText('編輯 整月支出 預算'))
    const amount = screen.getByLabelText('整月支出 預算金額')
    const threshold = screen.getByLabelText('整月支出 警示閾值')
    const form = amount.closest('form') as HTMLFormElement

    // 直接 submit 以略過瀏覽器原生 min/max，驗證元件自身的檢查。
    for (const [amountValue, thresholdValue, error] of [
      ['0', '80', '金額必須為正整數'],
      ['100', '101', '閾值必須在 1-100 之間'],
    ] as const) {
      fireEvent.change(amount, { target: { value: amountValue } })
      fireEvent.change(threshold, { target: { value: thresholdValue } })
      fireEvent.submit(form)
      expect(screen.getByRole('alert')).toHaveTextContent(error)
    }
    expect(mockedPut).not.toHaveBeenCalled()
  })

  it('deletes after confirmation and clears the error once a retry succeeds', async () => {
    setupRoutes([sampleBudget])
    mockedDelete
      .mockRejectedValueOnce(new Error('刪除預算失敗'))
      .mockResolvedValueOnce({ success: true, data: { deleted_id: 1 }, message: '' })
    renderPage()

    const deleteButton = await screen.findByLabelText('刪除 整月支出 預算')
    await userEvent.click(deleteButton)
    expect(await screen.findByRole('dialog')).toHaveTextContent(
      '超支警示將停止觸發',
    )
    await userEvent.click(screen.getByRole('button', { name: '取消' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })
    expect(mockedDelete).not.toHaveBeenCalled()

    await userEvent.click(deleteButton)
    await userEvent.click(await screen.findByRole('button', { name: '確認刪除' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('刪除預算失敗')

    await userEvent.click(deleteButton)
    await userEvent.click(await screen.findByRole('button', { name: '確認刪除' }))
    await waitFor(() => {
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })
    expect(mockedDelete).toHaveBeenLastCalledWith('/api/budgets/1')
  })
})
