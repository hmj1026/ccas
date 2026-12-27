/**
 * InsightsPage 測試 -- 各區塊渲染、移除無效銀行篩選、指標切換、月對月比較、匯出與單區錯誤重試。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiFetchBlob: vi.fn(),
}))

import { apiFetchBlob, apiGet } from '@/lib/api-client'
import InsightsPage from '@/pages/insights'

const mockedGet = vi.mocked(apiGet)
const mockedBlob = vi.mocked(apiFetchBlob)

function defaultMockResponses() {
  mockedGet.mockImplementation((path: string) => {
    if (path === '/api/analytics/trend') {
      return Promise.resolve({
        success: true,
        message: '',
        data: [
          { month: '2026-04', total: 5000 },
          { month: '2026-05', total: 7500 },
        ],
      })
    }
    if (path === '/api/analytics/compare/banks') {
      return Promise.resolve({
        success: true,
        message: '',
        data: [
          { bank_code: 'CTBC', bank_name: '中國信託', total: 12000 },
          { bank_code: 'ESUN', bank_name: '玉山', total: 8000 },
        ],
      })
    }
    if (path === '/api/analytics/compare/years') {
      return Promise.resolve({
        success: true,
        message: '',
        data: [
          { year: 2025, value: 100000 },
          { year: 2026, value: 50000 },
        ],
      })
    }
    if (path === '/api/analytics/top-merchants') {
      return Promise.resolve({
        success: true,
        message: '',
        data: [
          { merchant: 'STARBUCKS', total: 5000, count: 12 },
          { merchant: 'UBER', total: 3000, count: 8 },
        ],
      })
    }
    if (path === '/api/analytics/categories/compare') {
      return Promise.resolve({
        success: true,
        message: '',
        data: [
          { category: '餐飲', total: 1500, previous_total: 1000, change_percent: 50.0 },
          { category: '交通', total: 800, previous_total: 1000, change_percent: -20.0 },
          { category: '其他', total: 500, previous_total: null, change_percent: null },
        ],
      })
    }
    return Promise.resolve({ success: true, message: '', data: [] })
  })
}

describe('InsightsPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders all sections without a broken bank filter and prompts when month is unset', async () => {
    defaultMockResponses()
    renderWithProviders(<InsightsPage />, { initialEntries: ['/insights'] })

    expect(screen.getByRole('heading', { name: '消費分析' })).toBeInTheDocument()
    expect(screen.getByText('銀行對比')).toBeInTheDocument()
    expect(screen.getByText('年度對比')).toBeInTheDocument()
    expect(screen.getByText('商家排行')).toBeInTheDocument()
    expect(screen.getByText('類別 vs 上月')).toBeInTheDocument()
    expect(screen.queryByLabelText('銀行篩選')).not.toBeInTheDocument()
    expect(await screen.findByText('STARBUCKS')).toBeInTheDocument()
    expect(
      screen.getByText('請先於上方選擇月份以比較類別'),
    ).toBeInTheDocument()
  })

  it('switches year metric and renders month-over-month category changes when month is set', async () => {
    defaultMockResponses()
    const user = userEvent.setup()
    renderWithProviders(<InsightsPage />, {
      initialEntries: ['/insights?month=2026-05'],
    })

    expect(await screen.findByText('餐飲')).toBeInTheDocument()
    expect(screen.getByText('▲50.0%')).toBeInTheDocument()
    expect(screen.getByText('▼20.0%')).toBeInTheDocument()
    expect(screen.getByText('—')).toBeInTheDocument()

    await user.click(screen.getByLabelText('年度對比指標'))
    await user.click(await screen.findByRole('option', { name: '筆數' }))
    await user.click(screen.getByLabelText('趨勢回溯月數'))
    await user.click(await screen.findByRole('option', { name: '近 6 個月' }))
    await user.click(screen.getByLabelText('商家排行期間'))
    await user.click(await screen.findByRole('option', { name: '當年' }))
    await user.click(screen.getByLabelText('商家排行筆數'))
    await user.click(await screen.findByRole('option', { name: '前 20' }))
    await waitFor(() => {
      expect(mockedGet).toHaveBeenCalledWith('/api/analytics/compare/years', {
        metric: 'count',
      })
      expect(mockedGet).toHaveBeenCalledWith('/api/analytics/trend', {
        months: 6,
      })
      expect(mockedGet).toHaveBeenCalledWith('/api/analytics/top-merchants', {
        limit: 20,
        period: 'year',
      })
    })
  })

  it('opens ExportDialog, downloads blob, and closes on Escape', async () => {
    defaultMockResponses()
    mockedBlob.mockResolvedValueOnce(new Blob(['hello'], { type: 'text/csv' }))
    const user = userEvent.setup()
    renderWithProviders(<InsightsPage />, { initialEntries: ['/insights'] })

    await user.click(await screen.findByRole('button', { name: /匯出/ }))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()

    await user.keyboard('{Escape}')
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })

    await user.click(screen.getByRole('button', { name: /匯出/ }))
    await user.click(await screen.findByRole('button', { name: /下載/ }))
    await waitFor(() => {
      expect(mockedBlob).toHaveBeenCalledWith(
        '/api/transactions/export',
        expect.objectContaining({ format: 'csv', include_user_fields: false }),
      )
    })
  })

  it('isolates a failed section with retry while other sections remain rendered', async () => {
    let banksCalls = 0
    mockedGet.mockImplementation((path: string) => {
      if (path === '/api/analytics/compare/banks') {
        banksCalls += 1
        if (banksCalls === 1) {
          return Promise.reject(new Error('銀行對比載入失敗'))
        }
        return Promise.resolve({
          success: true,
          message: '',
          data: [{ bank_code: 'CTBC', bank_name: '中國信託', total: 12000 }],
        })
      }
      if (path === '/api/analytics/top-merchants') {
        return Promise.resolve({
          success: true,
          message: '',
          data: [{ merchant: 'STARBUCKS', total: 5000, count: 12 }],
        })
      }
      return Promise.resolve({ success: true, message: '', data: [] })
    })

    const user = userEvent.setup()
    renderWithProviders(<InsightsPage />, { initialEntries: ['/insights'] })

    expect(await screen.findByText('STARBUCKS')).toBeInTheDocument()
    expect(await screen.findByText('銀行對比載入失敗')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /重試/ }))
    await waitFor(() => {
      expect(banksCalls).toBeGreaterThanOrEqual(2)
      expect(screen.queryByRole('button', { name: /重試/ })).not.toBeInTheDocument()
    })
  })
})
