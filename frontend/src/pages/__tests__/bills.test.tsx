/**
 * Bills 頁面測試 -- 載入/空態/錯誤重試、篩選與無效 page 防護、付款切換（含 reminders 快取失效）、
 * 手風琴明細（結帳日、最低應繳金額、交易商家連結、明細查詢錯誤與重試）、外幣餘額與無需繳款。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import BillsPage from '../bills'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPatch: vi.fn(),
}))

import { apiGet, apiPatch } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiPatch = vi.mocked(apiPatch)

const MOCK_BILLS_RESPONSE = {
  success: true,
  data: [
    {
      id: 1,
      bank_code: 'CTBC',
      bank_name: '中國信託',
      billing_month: '2026-03',
      total_amount: 25000,
      min_payment: 2500,
      closing_date: '2026-03-31',
      due_date: '2026-04-15',
      is_paid: false,
      pdf_url: 'https://example.com/bill.pdf',
      created_at: '2026-03-20T10:00:00Z',
    },
  ],
  message: '',
  pagination: { page: 1, page_size: 20, total: 1, total_pages: 1 },
}

const MOCK_TRANSACTIONS_RESPONSE = {
  success: true,
  data: [
    {
      id: 101,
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
    },
  ],
  message: '',
}

const MOCK_YEARS = { success: true, data: [2026, 2025], message: '' }
const MOCK_BANKS = {
  success: true,
  data: [
    {
      id: 1,
      bank_code: 'CTBC',
      bank_name: '中國信託',
      gmail_filter: '',
      active_parser_version: 'v1',
      is_active: true,
    },
  ],
  message: '',
}
const MOCK_STAGED_EMPTY = {
  success: true,
  data: [],
  message: '',
  pagination: { page: 1, page_size: 100, total: 0, total_pages: 0 },
}

function setupMocks(overrides?: {
  readonly bills?: unknown
  readonly transactions?: () => Promise<unknown>
}) {
  mockApiGet.mockImplementation((path: string) => {
    if (path === '/api/analytics/years') return Promise.resolve(MOCK_YEARS)
    if (path === '/api/settings/banks') return Promise.resolve(MOCK_BANKS)
    if (path === '/api/staged-attachments') return Promise.resolve(MOCK_STAGED_EMPTY)
    if (path.endsWith('/transactions')) {
      return overrides?.transactions
        ? overrides.transactions()
        : Promise.resolve(MOCK_TRANSACTIONS_RESPONSE)
    }
    return Promise.resolve(overrides?.bills ?? MOCK_BILLS_RESPONSE)
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  setupMocks()
})

describe('BillsPage', () => {
  it('renders loading, bill list with total count & PDF link, and empty state', async () => {
    mockApiGet.mockReturnValueOnce(new Promise(() => {}))
    const { unmount: u1 } = renderWithProviders(<BillsPage />)
    expect(screen.getByText('載入中...')).toBeInTheDocument()
    u1()

    setupMocks()
    const { unmount: u2 } = renderWithProviders(<BillsPage />)
    expect(await screen.findByText('中國信託')).toBeInTheDocument()
    expect(screen.getByText('$25,000')).toBeInTheDocument()
    expect(screen.getByText('PDF')).toBeInTheDocument()
    expect(screen.getByText('共 1 筆')).toBeInTheDocument()
    expect(mockApiGet).not.toHaveBeenCalledWith(
      '/api/bills/1/transactions',
      undefined,
      expect.any(Object),
    )
    u2()

    setupMocks({
      bills: {
        ...MOCK_BILLS_RESPONSE,
        data: [],
        pagination: { ...MOCK_BILLS_RESPONSE.pagination, total: 0 },
      },
    })
    renderWithProviders(<BillsPage />)
    expect(await screen.findByText('沒有符合條件的帳單')).toBeInTheDocument()
  })

  it('forwards status/year filters, guards invalid URL page, and paginates multi-page results', async () => {
    const user = userEvent.setup()
    setupMocks({
      bills: {
        ...MOCK_BILLS_RESPONSE,
        pagination: { page: 1, page_size: 20, total: 50, total_pages: 3 },
      },
    })
    renderWithProviders(<BillsPage />, {
      initialEntries: ['/bills?status=unpaid&year=2025&page=-2'],
    })

    expect(await screen.findByText('1 / 3')).toBeInTheDocument()
    expect(mockApiGet).toHaveBeenCalledWith(
      '/api/bills',
      expect.objectContaining({ status: 'unpaid', year: 2025, page: 1 }),
      expect.any(Object),
    )
    expect(screen.getByLabelText('上一頁')).toBeDisabled()

    await user.click(screen.getByLabelText('下一頁'))
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/bills',
        expect.objectContaining({ page: 2 }),
        expect.any(Object),
      )
    })
  })

  it('toggles paid status, invalidates bills/overview/reminders caches, and surfaces errors', async () => {
    const user = userEvent.setup()
    mockApiPatch
      .mockResolvedValueOnce({
        success: true,
        data: { ...MOCK_BILLS_RESPONSE.data[0], is_paid: true },
        message: '',
      })
      .mockRejectedValueOnce(new Error('更新付款狀態失敗'))

    const { queryClient } = renderWithProviders(<BillsPage />)
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')

    expect(await screen.findByText('中國信託')).toBeInTheDocument()
    await user.click(screen.getByLabelText('標記為已繳'))

    await waitFor(() => {
      expect(mockApiPatch).toHaveBeenCalledWith('/api/bills/1', { is_paid: true })
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['bills'] })
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['overview'] })
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ['reminders', 'settings'],
      })
    })

    await user.click(screen.getByLabelText('標記為已繳'))
    expect(await screen.findByRole('alert')).toHaveTextContent('更新付款狀態失敗')
  })

  it('expands bill row with closing_date, min_payment, merchant detail links, and collapses cleanly', async () => {
    const user = userEvent.setup()
    renderWithProviders(<BillsPage />)

    expect(await screen.findByText('中國信託')).toBeInTheDocument()
    await user.click(screen.getByLabelText('展開 中國信託 帳單明細'))

    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    expect(screen.getByText('結帳日')).toBeInTheDocument()
    expect(screen.getByText('2026/03/31')).toBeInTheDocument()
    expect(screen.getByText('最低應繳金額')).toBeInTheDocument()
    expect(screen.getByText('$2,500')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Starbucks' })).toHaveAttribute(
      'href',
      '/transactions/101',
    )
    expect(screen.getByText('餐飲')).toBeInTheDocument()

    await user.click(screen.getByLabelText('收起 中國信託 帳單明細'))
    expect(screen.getByLabelText('展開 中國信託 帳單明細')).toBeInTheDocument()
  })

  it('shows error state with retry when bill transactions query fails, and empty copy when empty', async () => {
    const user = userEvent.setup()
    let failFirst = true
    setupMocks({
      transactions: () => {
        if (failFirst) {
          failFirst = false
          return Promise.reject(new Error('明細查詢失敗'))
        }
        return Promise.resolve({ success: true, data: [], message: '' })
      },
    })

    renderWithProviders(<BillsPage />)
    expect(await screen.findByText('中國信託')).toBeInTheDocument()
    await user.click(screen.getByLabelText('展開 中國信託 帳單明細'))

    // Must render ErrorState instead of misleading "此帳單無交易明細".
    expect(await screen.findByText('明細查詢失敗')).toBeInTheDocument()
    expect(screen.queryByText('此帳單無交易明細')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '重試' }))
    expect(await screen.findByText('此帳單無交易明細')).toBeInTheDocument()
  })

  it('renders multi-currency foreign balances when present and omits them for TWD-only bills', async () => {
    const user = userEvent.setup()
    setupMocks({
      bills: {
        ...MOCK_BILLS_RESPONSE,
        data: [
          {
            id: 2,
            bank_code: 'ESUN',
            bank_name: '玉山銀行',
            billing_month: '2026-03',
            total_amount: -63,
            due_date: '2026-04-15',
            is_paid: false,
            pdf_url: null,
            created_at: '2026-03-20T10:00:00Z',
            foreign_balances: [
              { currency: 'JPY', total_amount: '6000.00', min_payment: '3500.00' },
            ],
          },
        ],
      },
    })

    const { unmount } = renderWithProviders(<BillsPage />)
    expect(await screen.findByText('玉山銀行')).toBeInTheDocument()
    expect(screen.getByText('$-63')).toBeInTheDocument()
    expect(screen.getByText('JPY 6,000.00')).toBeInTheDocument()

    await user.click(screen.getByLabelText('展開 玉山銀行 帳單明細'))
    expect(await screen.findByText('外幣應繳（JPY）')).toBeInTheDocument()
    expect(screen.getByText('最低應繳（JPY）')).toBeInTheDocument()
    expect(screen.getByText('JPY 3,500.00')).toBeInTheDocument()
    unmount()

    // TWD-only bill with empty foreign_balances hides foreign labels.
    setupMocks({
      bills: {
        ...MOCK_BILLS_RESPONSE,
        data: [{ ...MOCK_BILLS_RESPONSE.data[0], foreign_balances: [] }],
      },
    })
    renderWithProviders(<BillsPage />)
    expect(await screen.findByText('中國信託')).toBeInTheDocument()
    await user.click(screen.getByLabelText('展開 中國信託 帳單明細'))
    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    expect(screen.queryByText(/外幣應繳/)).not.toBeInTheDocument()
  })

  it('shows 無需繳款 and disables paid toggle for bills without a due date', async () => {
    const user = userEvent.setup()
    setupMocks({
      bills: {
        ...MOCK_BILLS_RESPONSE,
        data: [
          {
            ...MOCK_BILLS_RESPONSE.data[0],
            total_amount: 0,
            due_date: null,
            is_paid: true,
          },
        ],
      },
    })

    renderWithProviders(<BillsPage />)
    expect(await screen.findByText(/到期日: 無需繳款/)).toBeInTheDocument()
    expect(screen.getByLabelText('無需繳款的帳單維持已繳')).toBeDisabled()

    await user.click(screen.getByLabelText('展開 中國信託 帳單明細'))
    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    expect(screen.getByText('繳費截止日').nextElementSibling).toHaveTextContent(
      '無需繳款',
    )
    expect(document.body).not.toHaveTextContent(/Invalid Date|null/)
    expect(mockApiPatch).not.toHaveBeenCalled()
  })
})
