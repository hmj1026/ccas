/**
 * Vitest for SettingsMerchantCorrectionsPage（商家名稱更正，ADR-0006）。
 *
 * 覆蓋：
 * - 解析商家文字列表（筆數、目前更正）與空狀態
 * - 關鍵字至少 2 字才送出搜尋
 * - 套用並記住：確認對話框顯示筆數，確認後才 POST，成功後保留搜尋條件
 * - 已有更正時改用 PUT
 * - 刪除：對話框說明交易會還原，確認後 DELETE
 * - API 失敗顯示錯誤
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiDelete: vi.fn(),
}))

import { apiDelete, apiGet, apiPost, apiPut } from '@/lib/api-client'
import SettingsMerchantCorrectionsPage from '@/pages/settings-merchant-corrections'
import type { MerchantCorrectionItem, MerchantTextItem } from '@/lib/types'

const mockedGet = vi.mocked(apiGet)
const mockedPost = vi.mocked(apiPost)
const mockedPut = vi.mocked(apiPut)
const mockedDelete = vi.mocked(apiDelete)

const GARBLED: MerchantTextItem = {
  bank_code: 'CTBC',
  parsed_text: '測試殘字店',
  transaction_count: 3,
  corrected_text: null,
  correction_id: null,
}

const CORRECTED_TEXT: MerchantTextItem = {
  bank_code: 'CTBC',
  parsed_text: '另一段殘字',
  transaction_count: 2,
  corrected_text: '另一家店',
  correction_id: 7,
}

const STORED: MerchantCorrectionItem = {
  id: 7,
  bank_code: 'CTBC',
  parsed_text: '另一段殘字',
  corrected_text: '另一家店',
  transaction_count: 2,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
}

function setupRoutes(
  texts: MerchantTextItem[],
  corrections: MerchantCorrectionItem[] = [],
) {
  mockedGet.mockImplementation((path: string) => {
    if (path === '/api/merchant-corrections/texts') {
      return Promise.resolve({
        success: true,
        data: texts,
        message: '',
        pagination: {
          page: 1,
          page_size: 20,
          total: texts.length,
          total_pages: 1,
        },
      })
    }
    if (path === '/api/merchant-corrections') {
      return Promise.resolve({ success: true, data: corrections, message: '' })
    }
    if (path === '/api/settings/banks') {
      return Promise.resolve({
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
      })
    }
    return Promise.resolve({ success: true, data: null, message: '' })
  })
}

function textsCalls() {
  return mockedGet.mock.calls.filter(
    ([path]) => path === '/api/merchant-corrections/texts',
  )
}

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const invalidate = vi.spyOn(client, 'invalidateQueries')
  render(
    <QueryClientProvider client={client}>
      <SettingsMerchantCorrectionsPage />
    </QueryClientProvider>,
  )
  return { invalidate }
}

describe('SettingsMerchantCorrectionsPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('lists parsed texts with their count and current correction', async () => {
    setupRoutes([GARBLED, CORRECTED_TEXT], [STORED])
    renderPage()

    expect(await screen.findByText('測試殘字店')).toBeInTheDocument()
    expect(screen.getByTestId('merchant-text-CTBC-測試殘字店')).toHaveTextContent(
      '3',
    )
    expect(
      screen.getByTestId('merchant-text-CTBC-另一段殘字'),
    ).toHaveTextContent('另一家店')
  })

  it('shows empty states when nothing is found', async () => {
    setupRoutes([], [])
    renderPage()

    expect(
      await screen.findByText('找不到符合條件的解析商家文字'),
    ).toBeInTheDocument()
    expect(await screen.findByText(/尚未保存商家名稱更正/)).toBeInTheDocument()
  })

  it('searches only once the keyword has two characters', async () => {
    const user = userEvent.setup()
    setupRoutes([GARBLED])
    renderPage()
    await screen.findByText('測試殘字店')

    await user.type(screen.getByLabelText('搜尋解析商家文字'), '殘')
    expect(textsCalls().every(([, params]) => params?.q === undefined)).toBe(
      true,
    )

    await user.type(screen.getByLabelText('搜尋解析商家文字'), '字')
    await waitFor(() => {
      expect(textsCalls().some(([, params]) => params?.q === '殘字')).toBe(true)
    })
  })

  it('applies a correction after confirming the row count and keeps the search', async () => {
    const user = userEvent.setup()
    setupRoutes([GARBLED])
    mockedPost.mockResolvedValue({
      success: true,
      data: {
        correction: { ...STORED, id: 8, parsed_text: '測試殘字店' },
        updated_count: 3,
        manual_category_kept_count: 1,
      },
      message: '',
    })
    const { invalidate } = renderPage()
    await screen.findByText('測試殘字店')
    await user.type(screen.getByLabelText('搜尋解析商家文字'), '殘字')

    await user.type(
      screen.getByLabelText('CTBC 測試殘字店 的商家名稱'),
      '測試商店',
    )
    await user.click(screen.getByRole('button', { name: '套用並記住' }))

    expect(mockedPost).not.toHaveBeenCalled()
    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent('3 筆')
    await user.click(screen.getByRole('button', { name: '確認套用' }))

    await waitFor(() => {
      expect(mockedPost).toHaveBeenCalledWith('/api/merchant-corrections', {
        bank_code: 'CTBC',
        parsed_text: '測試殘字店',
        corrected_text: '測試商店',
      })
    })
    await waitFor(() => {
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ['merchant-corrections'],
      })
    })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['transactions'] })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['insights'] })
    // Every other screen that shows a merchant name or a category total.
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['bill-transactions'] })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['overview'] })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['analytics'] })
    expect(screen.getByLabelText('搜尋解析商家文字')).toHaveValue('殘字')
    expect(
      await screen.findByText('已更新 3 筆交易，其中 1 筆保留手動指定的類別'),
    ).toBeInTheDocument()
  })

  it('re-targets an existing correction with PUT', async () => {
    const user = userEvent.setup()
    setupRoutes([CORRECTED_TEXT], [STORED])
    mockedPut.mockResolvedValue({
      success: true,
      data: { correction: STORED, updated_count: 2, manual_category_kept_count: 0 },
      message: '',
    })
    renderPage()

    await user.type(
      await screen.findByLabelText('CTBC 另一段殘字 的商家名稱'),
      '第三商店',
    )
    await user.click(screen.getByRole('button', { name: '套用並記住' }))
    await user.click(await screen.findByRole('button', { name: '確認套用' }))

    await waitFor(() => {
      expect(mockedPut).toHaveBeenCalledWith('/api/merchant-corrections/7', {
        corrected_text: '第三商店',
      })
    })
    expect(mockedPost).not.toHaveBeenCalled()
  })

  it('deletes a correction after a dialog saying the rows revert', async () => {
    const user = userEvent.setup()
    setupRoutes([], [STORED])
    mockedDelete.mockResolvedValue({
      success: true,
      data: { id: 7, reverted_count: 2 },
      message: '',
    })
    renderPage()

    await user.click(await screen.findByLabelText('刪除 另一段殘字 的更正'))
    expect(mockedDelete).not.toHaveBeenCalled()
    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent('2 筆交易會還原為解析商家文字「另一段殘字」')
    await user.click(screen.getByRole('button', { name: '確認刪除' }))

    await waitFor(() => {
      expect(mockedDelete).toHaveBeenCalledWith('/api/merchant-corrections/7')
    })
  })

  it('shows the API error when applying fails', async () => {
    const user = userEvent.setup()
    setupRoutes([GARBLED])
    mockedPost.mockRejectedValue(new Error('更正後的商家名稱與解析商家文字相同'))
    renderPage()

    await user.type(
      await screen.findByLabelText('CTBC 測試殘字店 的商家名稱'),
      '測試商店',
    )
    await user.click(screen.getByRole('button', { name: '套用並記住' }))
    await user.click(await screen.findByRole('button', { name: '確認套用' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(
      '更正後的商家名稱與解析商家文字相同',
    )
  })
})
