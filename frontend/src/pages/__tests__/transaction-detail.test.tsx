/**
 * Transaction detail 頁測試（bills-management-and-insights §9.8）：
 * 狀態/錯誤/重試、安全返回導覽、分類/快取失效、note/alias debounce & blur、
 * 標籤增刪、手動覆寫重置。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import TransactionDetailPage from '../transaction-detail'
import type { CategoryKeywordItem, TransactionDetailItem } from '@/lib/types'

function renderDetail(initialEntries: readonly string[] = ['/transactions/42']) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  })
  const view = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[...initialEntries]}>
        <Routes>
          <Route path="transactions" element={<p>交易列表頁</p>} />
          <Route path="transactions/:id" element={<TransactionDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { ...view, queryClient }
}

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPatch: vi.fn(),
  apiDelete: vi.fn(),
}))

import { apiDelete, apiGet, apiPatch } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiPatch = vi.mocked(apiPatch)
const mockApiDelete = vi.mocked(apiDelete)

const BASE_DETAIL: TransactionDetailItem = {
  id: 42,
  bill_id: 7,
  trans_date: '2026-03-15',
  posting_date: '2026-03-17',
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
  note: null,
  manual_category_override: false,
  tags: [],
  merchant_alias: '',
  updated_at: '2026-03-16T10:00:00',
}

const CATEGORIES: CategoryKeywordItem[] = [
  { id: 1, keyword: '星巴克', category: '餐飲' },
  { id: 2, keyword: '購物-key', category: '購物' },
]

function setupApi(detailOverrides: Partial<TransactionDetailItem> = {}) {
  mockApiGet.mockImplementation((path: string) => {
    if (path === '/api/transactions/42') {
      return Promise.resolve({
        success: true,
        data: { ...BASE_DETAIL, ...detailOverrides },
        message: '',
      })
    }
    if (path === '/api/settings/categories') {
      return Promise.resolve({ success: true, data: CATEGORIES, message: '' })
    }
    return Promise.reject(new Error(`unexpected GET ${path}`))
  })
  mockApiPatch.mockImplementation((_path: string, body: unknown) => {
    void _path
    return Promise.resolve({
      success: true,
      data: { ...BASE_DETAIL, ...detailOverrides, ...(body as object) },
      message: '',
    })
  })
  mockApiDelete.mockResolvedValue({
    success: true,
    data: {
      ...BASE_DETAIL,
      ...detailOverrides,
      manual_category_override: false,
    },
    message: '',
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  setupApi()
  window.history.replaceState(null, '')
})

afterEach(() => {
  vi.useRealTimers()
  window.history.replaceState(null, '')
})

describe('TransactionDetailPage', () => {
  it('handles invalid id, loading, query error retry, and not-found retry states', async () => {
    const user = userEvent.setup()

    const { unmount: u1 } = renderDetail(['/transactions/abc'])
    expect(screen.getByText('無效的交易 ID')).toBeInTheDocument()
    u1()

    mockApiGet.mockReturnValue(new Promise(() => {}))
    const { unmount: u2 } = renderDetail()
    expect(screen.getByText('載入中...')).toBeInTheDocument()
    u2()

    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/settings/categories') {
        return Promise.resolve({ success: true, data: CATEGORIES, message: '' })
      }
      return Promise.reject(new Error('讀取失敗'))
    })
    const { unmount: u3 } = renderDetail()
    expect(await screen.findByText('讀取失敗')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '重試' }))
    await waitFor(() => {
      expect(
        mockApiGet.mock.calls.filter(([p]) => p === '/api/transactions/42')
          .length,
      ).toBeGreaterThanOrEqual(2)
    })
    u3()

    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/transactions/42') {
        return Promise.resolve({ success: true, data: null, message: '' })
      }
      return Promise.resolve({ success: true, data: CATEGORIES, message: '' })
    })
    renderDetail()
    expect(await screen.findByText('交易不存在')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '重試' }))
    await waitFor(() => {
      expect(
        mockApiGet.mock.calls.filter(([p]) => p === '/api/transactions/42')
          .length,
      ).toBeGreaterThanOrEqual(4)
    })
  })

  it('renders detail metadata (alias, installment, null category) and navigates safely back to /transactions', async () => {
    const user = userEvent.setup()
    setupApi({
      merchant_alias: '常用咖啡',
      installment_current: 3,
      installment_total: 12,
      category: null,
    })
    renderDetail()

    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    expect(screen.getByText('別名：常用咖啡')).toBeInTheDocument()
    expect(screen.getByText('分期 3/12')).toBeInTheDocument()
    expect(screen.getByText('自動分類')).toBeInTheDocument()
    expect(screen.getByText('未分類')).toBeInTheDocument()

    // Direct entry (no history idx > 0) falls back to /transactions instead of leaving site.
    await user.click(screen.getByRole('button', { name: '返回' }))
    expect(await screen.findByText('交易列表頁')).toBeInTheDocument()
  })

  it('uses browser back when history idx > 0', async () => {
    const user = userEvent.setup()
    window.history.replaceState({ idx: 2 }, '')
    renderDetail(['/transactions', '/transactions/42'])

    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    expect(screen.queryByText(/^分期 /)).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '返回' }))
    expect(await screen.findByText('交易列表頁')).toBeInTheDocument()
  })

  it('updates category via PATCH and invalidates related caches without losing detail', async () => {
    const user = userEvent.setup()
    const { queryClient } = renderDetail()
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')

    expect(await screen.findByText('Starbucks')).toBeInTheDocument()
    await user.click(screen.getByLabelText('分類'))
    await user.click(await screen.findByRole('option', { name: '購物' }))

    await waitFor(() => {
      expect(mockApiPatch).toHaveBeenCalledWith('/api/transactions/42', {
        category_id: 2,
      })
    })
    expect(invalidateSpy).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: ['transactions'] }),
    )
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ['bill-transactions'],
    })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['insights'] })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['analytics'] })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['overview'] })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['budgets'] })
  })

  it('handles manual override reset success and failure', async () => {
    setupApi({ manual_category_override: true, category: '購物' })
    const user = userEvent.setup()
    renderDetail()

    expect(await screen.findByText('手動覆寫')).toBeInTheDocument()
    await user.click(screen.getByLabelText('重置覆寫'))
    await waitFor(() => {
      expect(mockApiDelete).toHaveBeenCalledWith(
        '/api/transactions/42/manual-override',
      )
    })

    // Failure branch surfaces error alert.
    setupApi({ manual_category_override: true, category: '購物' })
    mockApiDelete.mockRejectedValueOnce(new Error('刪除失敗'))
    const { unmount } = renderDetail()
    const buttons = await screen.findAllByLabelText('重置覆寫')
    await user.click(buttons[buttons.length - 1])
    expect(await screen.findByRole('alert')).toHaveTextContent('刪除失敗')
    unmount()
  })

  it('debounces and flushes note and merchant alias, showing saved status reset', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    renderDetail()

    const note = await screen.findByLabelText('備註')
    await user.type(note, '公司聚餐')
    expect(mockApiPatch).not.toHaveBeenCalled()
    vi.advanceTimersByTime(600)
    await waitFor(() => {
      expect(mockApiPatch).toHaveBeenCalledWith('/api/transactions/42', {
        note: '公司聚餐',
      })
    })
    await waitFor(() => expect(screen.getByText(/已儲存/)).toBeInTheDocument())
    vi.advanceTimersByTime(2100)
    await waitFor(() =>
      expect(screen.getByText('自動儲存（500ms）')).toBeInTheDocument(),
    )

    // Blur flushes alias immediately without waiting for debounce.
    const alias = screen.getByLabelText('商家別名')
    await user.type(alias, '常用店')
    await user.tab()
    await waitFor(() => {
      expect(mockApiPatch).toHaveBeenCalledWith('/api/transactions/42', {
        merchant_alias: '常用店',
      })
    })
  })

  it('manages tags (add, remove, ignore duplicate/empty) and shows refresh action on save error', async () => {
    setupApi({ tags: ['業務', '出差'] })
    const user = userEvent.setup()
    renderDetail()

    expect(await screen.findByLabelText('移除標籤 業務')).toBeInTheDocument()

    // Duplicate & empty tags do not PATCH.
    await user.type(screen.getByLabelText('新增標籤'), '業務{Enter}')
    await user.click(screen.getByRole('button', { name: '新增' }))
    expect(mockApiPatch).not.toHaveBeenCalled()

    // Add a new tag.
    await user.type(screen.getByLabelText('新增標籤'), '報帳{Enter}')
    await waitFor(() => {
      expect(mockApiPatch).toHaveBeenCalledWith('/api/transactions/42', {
        tags: ['業務', '出差', '報帳'],
      })
    })

    // Remove a tag.
    await user.click(screen.getByLabelText('移除標籤 業務'))
    await waitFor(() => {
      expect(mockApiPatch).toHaveBeenCalledWith('/api/transactions/42', {
        tags: ['出差', '報帳'],
      })
    })

    // PATCH failure displays error alert with working refresh button.
    mockApiPatch.mockRejectedValueOnce(new Error('網路中斷'))
    await user.type(screen.getByLabelText('備註'), '失敗備註')
    await user.tab()
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('儲存失敗')
    expect(alert).toHaveTextContent('網路中斷')
    await user.click(screen.getByRole('button', { name: '重新整理' }))
    await waitFor(() => {
      expect(
        mockApiGet.mock.calls.filter(([p]) => p === '/api/transactions/42')
          .length,
      ).toBeGreaterThanOrEqual(2)
    })
  })
})
