/**
 * Bills 頁面測試 -- 載入、篩選、分頁、付款狀態切換與手風琴展開明細。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, it, expect, vi, beforeEach } from 'vitest'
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
      due_date: '2026-04-15',
      is_paid: false,
      pdf_url: 'https://example.com/bill.pdf',
      created_at: '2026-03-20T10:00:00Z',
    },
  ],
  message: '',
  pagination: {
    page: 1,
    page_size: 20,
    total: 1,
    total_pages: 1,
  },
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
  data: [{ id: 1, bank_code: 'CTBC', bank_name: '中國信託', gmail_filter: '', active_parser_version: 'v1', is_active: true }],
  message: '',
}
const MOCK_STAGED_EMPTY = {
  success: true,
  data: [],
  message: '',
  pagination: { page: 1, page_size: 100, total: 0, total_pages: 0 },
}

beforeEach(() => {
  vi.clearAllMocks()
  mockApiGet.mockImplementation((path: string) => {
    if (path === '/api/analytics/years') return Promise.resolve(MOCK_YEARS)
    if (path === '/api/settings/banks') return Promise.resolve(MOCK_BANKS)
    if (path === '/api/staged-attachments') return Promise.resolve(MOCK_STAGED_EMPTY)
    if (path === '/api/bills/1/transactions') return Promise.resolve(MOCK_TRANSACTIONS_RESPONSE)
    return Promise.resolve(MOCK_BILLS_RESPONSE)
  })
})

describe('BillsPage', () => {
  it('shows loading state initially', () => {
    mockApiGet.mockReturnValue(new Promise(() => {}))
    renderWithProviders(<BillsPage />)
    expect(screen.getByText('載入中...')).toBeInTheDocument()
  })

  it('renders bill list', async () => {
    renderWithProviders(<BillsPage />)

    await waitFor(() => {
      expect(screen.getByText('中國信託')).toBeInTheDocument()
    })
    expect(screen.getByText('$25,000')).toBeInTheDocument()
    expect(screen.getByText('PDF')).toBeInTheDocument()
  })

  it('shows total count', async () => {
    renderWithProviders(<BillsPage />)
    await waitFor(() => {
      expect(screen.getByText('共 1 筆')).toBeInTheDocument()
    })
  })

  it('shows empty state when no bills', async () => {
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/analytics/years') return Promise.resolve(MOCK_YEARS)
      if (path === '/api/settings/banks') return Promise.resolve(MOCK_BANKS)
      if (path === '/api/staged-attachments') return Promise.resolve(MOCK_STAGED_EMPTY)
      return Promise.resolve({ ...MOCK_BILLS_RESPONSE, data: [], pagination: { ...MOCK_BILLS_RESPONSE.pagination, total: 0 } })
    })

    renderWithProviders(<BillsPage />)

    await waitFor(() => {
      expect(screen.getByText('沒有符合條件的帳單')).toBeInTheDocument()
    })
  })

  it('passes status filter to API', async () => {
    renderWithProviders(<BillsPage />, {
      initialEntries: ['/bills?status=unpaid'],
    })

    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/bills',
        expect.objectContaining({ status: 'unpaid' }),
      )
    })
  })

  it('passes year filter to API', async () => {
    renderWithProviders(<BillsPage />, {
      initialEntries: ['/bills?year=2025'],
    })

    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/bills',
        expect.objectContaining({ year: 2025 }),
      )
    })
  })

  it('shows pagination controls when multiple pages', async () => {
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/analytics/years') return Promise.resolve(MOCK_YEARS)
      if (path === '/api/settings/banks') return Promise.resolve(MOCK_BANKS)
      if (path === '/api/staged-attachments') return Promise.resolve(MOCK_STAGED_EMPTY)
      return Promise.resolve({ ...MOCK_BILLS_RESPONSE, pagination: { page: 1, page_size: 20, total: 50, total_pages: 3 } })
    })

    renderWithProviders(<BillsPage />)

    await waitFor(() => {
      expect(screen.getByText('1 / 3')).toBeInTheDocument()
    })
    expect(screen.getByLabelText('上一頁')).toBeDisabled()
    expect(screen.getByLabelText('下一頁')).not.toBeDisabled()
  })

  it('toggles paid status on button click', async () => {
    const user = userEvent.setup()
    mockApiPatch.mockResolvedValue({
      success: true,
      data: { ...MOCK_BILLS_RESPONSE.data[0], is_paid: true },
      message: '',
    })

    renderWithProviders(<BillsPage />)

    await waitFor(() => {
      expect(screen.getByText('中國信託')).toBeInTheDocument()
    })

    const toggleButton = screen.getByLabelText('標記為已繳')
    await user.click(toggleButton)

    expect(mockApiPatch).toHaveBeenCalledWith('/api/bills/1', { is_paid: true })
  })

  it('shows error banner when toggling paid status fails', async () => {
    const user = userEvent.setup()
    mockApiPatch.mockRejectedValue(new Error('更新付款狀態失敗'))

    renderWithProviders(<BillsPage />)

    await waitFor(() => {
      expect(screen.getByText('中國信託')).toBeInTheDocument()
    })

    await user.click(screen.getByLabelText('標記為已繳'))

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('更新付款狀態失敗')
  })

  it('does not fetch transactions until expanded', async () => {
    renderWithProviders(<BillsPage />)

    await waitFor(() => expect(screen.getByText('中國信託')).toBeInTheDocument())

    expect(mockApiGet).not.toHaveBeenCalledWith('/api/bills/1/transactions')
  })

  it('expands bill row and shows transactions on chevron click', async () => {
    const user = userEvent.setup()
    renderWithProviders(<BillsPage />)

    await waitFor(() => expect(screen.getByText('中國信託')).toBeInTheDocument())

    const expandButton = screen.getByLabelText('展開 中國信託 帳單明細')
    await user.click(expandButton)

    await waitFor(() => {
      expect(screen.getByText('Starbucks')).toBeInTheDocument()
    })
    expect(screen.getByText('餐飲')).toBeInTheDocument()
    expect(mockApiGet).toHaveBeenCalledWith('/api/bills/1/transactions')
  })

  it('collapses bill row on second chevron click', async () => {
    const user = userEvent.setup()
    renderWithProviders(<BillsPage />)

    await waitFor(() => expect(screen.getByText('中國信託')).toBeInTheDocument())

    await user.click(screen.getByLabelText('展開 中國信託 帳單明細'))
    await waitFor(() => expect(screen.getByText('Starbucks')).toBeInTheDocument())

    await user.click(screen.getByLabelText('收起 中國信託 帳單明細'))

    await waitFor(() => {
      expect(screen.getByLabelText('展開 中國信託 帳單明細')).toBeInTheDocument()
    })
  })

  it('shows empty state when bill has no transactions', async () => {
    const user = userEvent.setup()
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/analytics/years') return Promise.resolve(MOCK_YEARS)
      if (path === '/api/settings/banks') return Promise.resolve(MOCK_BANKS)
      if (path === '/api/staged-attachments') return Promise.resolve(MOCK_STAGED_EMPTY)
      if (path === '/api/bills/1/transactions')
        return Promise.resolve({ success: true, data: [], message: '' })
      return Promise.resolve(MOCK_BILLS_RESPONSE)
    })

    renderWithProviders(<BillsPage />)
    await waitFor(() => expect(screen.getByText('中國信託')).toBeInTheDocument())

    await user.click(screen.getByLabelText('展開 中國信託 帳單明細'))

    await waitFor(() => {
      expect(screen.getByText('此帳單無交易明細')).toBeInTheDocument()
    })
  })

  it('renders multi-currency foreign balances in list row and expanded detail view', async () => {
    const user = userEvent.setup()
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/analytics/years') return Promise.resolve(MOCK_YEARS)
      if (path === '/api/settings/banks') return Promise.resolve(MOCK_BANKS)
      if (path === '/api/staged-attachments') return Promise.resolve(MOCK_STAGED_EMPTY)
      if (path === '/api/bills/2/transactions')
        return Promise.resolve({ success: true, data: [], message: '' })
      return Promise.resolve({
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
              {
                currency: 'JPY',
                total_amount: '6000.00',
                min_payment: '3500.00',
              },
            ],
          },
        ],
      })
    })

    renderWithProviders(<BillsPage />)

    await waitFor(() => {
      expect(screen.getByText('玉山銀行')).toBeInTheDocument()
    })
    expect(screen.getByText('$-63')).toBeInTheDocument()
    expect(screen.getByText('JPY 6,000.00')).toBeInTheDocument()

    await user.click(screen.getByLabelText('展開 玉山銀行 帳單明細'))

    await waitFor(() => {
      expect(screen.getByText('外幣應繳（JPY）')).toBeInTheDocument()
    })
    expect(screen.getByText('最低應繳（JPY）')).toBeInTheDocument()
    expect(screen.getByText('JPY 3,500.00')).toBeInTheDocument()
  })

  it('renders TWD-only bill with empty foreign_balances without foreign balance labels', async () => {
    const user = userEvent.setup()
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/analytics/years') return Promise.resolve(MOCK_YEARS)
      if (path === '/api/settings/banks') return Promise.resolve(MOCK_BANKS)
      if (path === '/api/staged-attachments') return Promise.resolve(MOCK_STAGED_EMPTY)
      if (path === '/api/bills/1/transactions') return Promise.resolve(MOCK_TRANSACTIONS_RESPONSE)
      return Promise.resolve({
        ...MOCK_BILLS_RESPONSE,
        data: [
          {
            ...MOCK_BILLS_RESPONSE.data[0],
            foreign_balances: [],
          },
        ],
      })
    })

    renderWithProviders(<BillsPage />)

    await waitFor(() => {
      expect(screen.getByText('中國信託')).toBeInTheDocument()
    })
    expect(screen.getByText('$25,000')).toBeInTheDocument()

    await user.click(screen.getByLabelText('展開 中國信託 帳單明細'))

    await waitFor(() => {
      expect(screen.getByText('Starbucks')).toBeInTheDocument()
    })
    expect(screen.queryByText(/外幣應繳/)).not.toBeInTheDocument()
    expect(screen.queryByText(/最低應繳/)).not.toBeInTheDocument()
  })

  it('shows 無需繳款 for a bill without a due date and keeps it settled', async () => {
    const user = userEvent.setup()
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/analytics/years') return Promise.resolve(MOCK_YEARS)
      if (path === '/api/settings/banks') return Promise.resolve(MOCK_BANKS)
      if (path === '/api/staged-attachments') return Promise.resolve(MOCK_STAGED_EMPTY)
      if (path === '/api/bills/1/transactions') return Promise.resolve(MOCK_TRANSACTIONS_RESPONSE)
      return Promise.resolve({
        ...MOCK_BILLS_RESPONSE,
        data: [
          {
            ...MOCK_BILLS_RESPONSE.data[0],
            total_amount: 0,
            due_date: null,
            is_paid: true,
          },
        ],
      })
    })

    renderWithProviders(<BillsPage />)

    await waitFor(() => expect(screen.getByText('中國信託')).toBeInTheDocument())
    expect(screen.getByText(/到期日: 無需繳款/)).toBeInTheDocument()
    const toggle = screen.getByLabelText('無需繳款的帳單維持已繳')
    expect(toggle).toBeDisabled()

    await user.click(screen.getByLabelText('展開 中國信託 帳單明細'))
    await waitFor(() => expect(screen.getByText('Starbucks')).toBeInTheDocument())
    const dueTerm = screen.getByText('繳費截止日')
    expect(dueTerm.nextElementSibling).toHaveTextContent('無需繳款')
    expect(document.body).not.toHaveTextContent(/Invalid Date|null/)
    expect(mockApiPatch).not.toHaveBeenCalled()
  })
})
