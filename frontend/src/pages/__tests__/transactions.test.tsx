/**
 * Transactions 頁面測試 -- 載入/空態/錯誤重試、篩選與分頁（含無效 page 防護）
 * 與 CSV 匯出參數映射（year/month -> start/end、bank_code -> bank、q）。
 */
import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import TransactionsPage from '../transactions'
import { renderWithProviders } from '@/test-utils'
import type {
  BankConfigItem,
  CategoryKeywordItem,
  PaginatedResponse,
  TransactionItem,
} from '@/lib/types'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiFetchBlob: vi.fn(),
}))

import { apiFetchBlob, apiGet } from '@/lib/api-client'
import * as downloadModule from '@/lib/download'

const mockApiGet = vi.mocked(apiGet)
const mockApiFetchBlob = vi.mocked(apiFetchBlob)

const MOCK_RESPONSE: PaginatedResponse<TransactionItem> = {
  success: true,
  data: [
    {
      id: 1,
      bill_id: 1,
      trans_date: '2026-03-15',
      posting_date: null,
      merchant: 'Starbucks',
      amount: 150,
      currency: 'TWD',
      original_amount: null,
      card_last4: '1234',
      category: '餐飲',
      bank_code: 'CTBC',
      billing_month: '2026-03',
      installment_current: null,
      installment_total: null,
    },
  ],
  message: '',
  pagination: { page: 1, page_size: 20, total: 1, total_pages: 1 },
}

const MULTI_PAGE: PaginatedResponse<TransactionItem> = {
  ...MOCK_RESPONSE,
  pagination: { page: 1, page_size: 20, total: 50, total_pages: 3 },
}

const MOCK_BANKS: BankConfigItem[] = [
  {
    id: 1,
    bank_code: 'CTBC',
    bank_name: '中信',
    gmail_filter: '',
    active_parser_version: 'v1',
    is_active: true,
  },
]

const MOCK_CATEGORIES: CategoryKeywordItem[] = [
  { id: 1, keyword: '星巴克', category: '餐飲' },
  { id: 2, keyword: '台電', category: '居家' },
]

function setupMocks(
  txResponse: PaginatedResponse<TransactionItem> = MOCK_RESPONSE,
) {
  mockApiGet.mockImplementation((path: string) => {
    if (path === '/api/analytics/years') {
      return Promise.resolve({ success: true, data: [2026], message: '' })
    }
    if (path === '/api/settings/banks') {
      return Promise.resolve({ success: true, data: MOCK_BANKS, message: '' })
    }
    if (path === '/api/settings/categories') {
      return Promise.resolve({ success: true, data: MOCK_CATEGORIES, message: '' })
    }
    return Promise.resolve(txResponse)
  })
}

let downloadSpy: ReturnType<typeof vi.spyOn>

beforeEach(() => {
  vi.clearAllMocks()
  setupMocks()
  downloadSpy = vi.spyOn(downloadModule, 'downloadBlob').mockImplementation(() => {})
})

afterEach(() => {
  downloadSpy.mockRestore()
})

describe('TransactionsPage', () => {
  it('shows loading, renders transaction rows with detail links, and handles empty state', async () => {
    mockApiGet.mockReturnValueOnce(new Promise(() => {}))
    const { unmount } = renderWithProviders(<TransactionsPage />)
    expect(screen.getByText('載入中...')).toBeInTheDocument()
    unmount()

    setupMocks()
    const { unmount: unmountList } = renderWithProviders(<TransactionsPage />)
    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    const row = screen.getByText('Starbucks').closest('tr') as HTMLElement
    expect(within(row).getByText('餐飲')).toBeInTheDocument()
    expect(screen.getByText('$150')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Starbucks' })).toHaveAttribute(
      'href',
      '/transactions/1',
    )
    unmountList()

    setupMocks({ ...MOCK_RESPONSE, data: [] })
    renderWithProviders(<TransactionsPage />)
    expect(await screen.findByText('找不到符合條件的交易')).toBeInTheDocument()
  })

  it('passes URL filters to API, guards invalid page params, and updates bank/search/category filters', async () => {
    const user = userEvent.setup()
    const { unmount } = renderWithProviders(<TransactionsPage />, {
      initialEntries: [
        '/transactions?year=2026&month=2026-03&bank_code=CTBC&category=%E9%A4%90%E9%A3%B2&q=star&page=abc',
      ],
    })

    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/transactions',
        expect.objectContaining({
          year: 2026,
          month: '2026-03',
          bank_code: 'CTBC',
          category: '餐飲',
          q: 'star',
          page: 1,
        }),
        expect.any(Object),
      )
    })
    unmount()

    renderWithProviders(<TransactionsPage />, {
      initialEntries: ['/transactions?page=2'],
    })
    expect(await screen.findByText('Starbucks')).toBeInTheDocument()

    // Bank filter maps to bank_code (never raw `bank`) and resets page to 1.
    await user.click(screen.getByLabelText('銀行篩選'))
    await user.click(await screen.findByRole('option', { name: '中信' }))
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/transactions',
        expect.objectContaining({ bank_code: 'CTBC', page: 1 }),
        expect.any(Object),
      )
    })
    expect(
      mockApiGet.mock.calls.some(
        ([path, params]) =>
          path === '/api/transactions' &&
          params != null &&
          Object.prototype.hasOwnProperty.call(params, 'bank'),
      ),
    ).toBe(false)

    // Search filter submits q.
    await user.type(screen.getByLabelText('商家搜尋'), 'star{Enter}')
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/transactions',
        expect.objectContaining({ q: 'star' }),
        expect.any(Object),
      )
    })
  })

  it('navigates pagination next and prev', async () => {
    setupMocks(MULTI_PAGE)
    const user = userEvent.setup()
    renderWithProviders(<TransactionsPage />)

    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '上一頁' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: '下一頁' }))

    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/transactions',
        expect.objectContaining({ page: 2 }),
        expect.any(Object),
      )
    })

    await user.click(screen.getByRole('button', { name: '上一頁' }))
    await waitFor(() => {
      const page1Calls = mockApiGet.mock.calls.filter(
        ([path, params]) =>
          path === '/api/transactions' &&
          (params as { page?: number } | undefined)?.page === 1,
      )
      expect(page1Calls.length).toBeGreaterThanOrEqual(2)
    })
  })

  it('maps export filters to backend /api/transactions/export params (year/month/bank/category/q)', async () => {
    mockApiFetchBlob.mockResolvedValue(new Blob(['csv']))
    const user = userEvent.setup()

    // Month filter -> billing month + bank + category + q
    const { unmount: unmountMonth } = renderWithProviders(<TransactionsPage />, {
      initialEntries: [
        '/transactions?month=2024-02&bank_code=CTBC&category=%E9%A4%90%E9%A3%B2&q=star',
      ],
    })
    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /匯出 CSV/ }))

    await waitFor(() => {
      expect(mockApiFetchBlob).toHaveBeenCalledWith('/api/transactions/export', {
        format: 'csv',
        year: undefined,
        month: '2024-02',
        bank: 'CTBC',
        category: '餐飲',
        q: 'star',
      })
      expect(downloadSpy).toHaveBeenCalledWith(
        expect.any(Blob),
        'transactions-2024-02.csv',
      )
    })
    unmountMonth()

    // Year filter -> billing year
    const { unmount: unmountYear } = renderWithProviders(<TransactionsPage />, {
      initialEntries: ['/transactions?year=2026'],
    })
    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /匯出 CSV/ }))

    await waitFor(() => {
      expect(mockApiFetchBlob).toHaveBeenCalledWith('/api/transactions/export', {
        format: 'csv',
        year: 2026,
        month: undefined,
        bank: undefined,
        category: undefined,
        q: undefined,
      })
      expect(downloadSpy).toHaveBeenCalledWith(
        expect.any(Blob),
        'transactions-2026.csv',
      )
    })
    unmountYear()

    // Unfiltered -> transactions.csv
    renderWithProviders(<TransactionsPage />, { initialEntries: ['/transactions'] })
    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /匯出 CSV/ }))
    await waitFor(() => {
      expect(downloadSpy).toHaveBeenCalledWith(
        expect.any(Blob),
        'transactions.csv',
      )
    })
  })

  it('surfaces CSV export errors for both Error and non-Error rejections', async () => {
    const user = userEvent.setup()
    mockApiFetchBlob
      .mockRejectedValueOnce(new Error('匯出爆炸'))
      .mockRejectedValueOnce('plain string failure')
    renderWithProviders(<TransactionsPage />)

    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /匯出 CSV/ }))
    expect(await screen.findByRole('alert')).toHaveTextContent('匯出爆炸')

    await user.click(screen.getByRole('button', { name: /匯出 CSV/ }))
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'CSV 匯出失敗，請稍後再試',
    )
  })

  it('renders query error state and refetches on retry click', async () => {
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/transactions') return Promise.reject(new Error('讀取失敗'))
      return Promise.resolve({ success: true, data: [], message: '' })
    })
    const user = userEvent.setup()
    renderWithProviders(<TransactionsPage />)

    expect(await screen.findByText('讀取失敗')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '重試' }))
    await waitFor(() => {
      const txCalls = mockApiGet.mock.calls.filter(
        ([path]) => path === '/api/transactions',
      )
      expect(txCalls.length).toBeGreaterThanOrEqual(2)
    })
  })
})
