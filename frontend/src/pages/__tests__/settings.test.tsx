/**
 * Settings 頁面測試 -- 銀行設定、分類關鍵字 CRUD 與 mutation/refetch。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import SettingsPage from '../settings'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiDelete: vi.fn(),
}))

import { apiGet, apiPost, apiDelete } from '@/lib/api-client'
const mockApiGet = vi.mocked(apiGet)
const mockApiPost = vi.mocked(apiPost)
const mockApiDelete = vi.mocked(apiDelete)

const MOCK_CATEGORIES = {
  success: true,
  data: [
    { id: 1, keyword: 'starbucks', category: '餐飲' },
  ],
  message: '',
}

beforeEach(() => {
  vi.clearAllMocks()
  mockApiGet.mockResolvedValue(MOCK_CATEGORIES)
})

describe('SettingsPage', () => {
  it('renders the category keyword section', async () => {
    renderWithProviders(<SettingsPage />)

    await waitFor(() => {
      expect(screen.getByText('starbucks')).toBeInTheDocument()
    })
    expect(screen.getByText('餐飲')).toBeInTheDocument()
  })

  it('creates a keyword with Enter and rejects blank fields', async () => {
    const user = userEvent.setup()
    mockApiPost
      .mockRejectedValueOnce(new Error('關鍵字已存在'))
      .mockResolvedValueOnce({
        success: true,
        data: { id: 2, keyword: 'uber', category: '交通' },
        message: '',
      })
    renderWithProviders(<SettingsPage />)

    const keyword = await screen.findByLabelText('新增關鍵字')
    await user.type(keyword, 'uber{Enter}')
    expect(screen.getByRole('alert')).toHaveTextContent('請輸入關鍵字與分類名稱')
    expect(mockApiPost).not.toHaveBeenCalled()

    await user.type(screen.getByLabelText('新增分類'), '交通{Enter}')
    expect(await screen.findByText('關鍵字已存在')).toBeInTheDocument()
    expect(keyword).toHaveValue('uber')

    await user.click(screen.getByLabelText('新增分類規則'))
    await waitFor(() => expect(keyword).toHaveValue(''))
    expect(mockApiPost).toHaveBeenLastCalledWith('/api/settings/categories', {
      keyword: 'uber',
      category: '交通',
    })
  })

  it('deletes only after confirmation and shows API failures', async () => {
    const user = userEvent.setup()
    mockApiDelete
      .mockRejectedValueOnce(new Error('刪除分類失敗'))
      .mockResolvedValueOnce({ success: true, data: null, message: '' })
    renderWithProviders(<SettingsPage />)

    const deleteButton = await screen.findByLabelText('刪除 starbucks')
    await user.click(deleteButton)
    expect(await screen.findByRole('dialog')).toHaveTextContent(
      '不影響歷史交易分類',
    )
    await user.click(screen.getByRole('button', { name: '取消' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })
    expect(mockApiDelete).not.toHaveBeenCalled()

    await user.click(deleteButton)
    await user.click(await screen.findByRole('button', { name: '確認刪除' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('刪除分類失敗')

    await user.click(deleteButton)
    await user.click(await screen.findByRole('button', { name: '確認刪除' }))
    await waitFor(() => {
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })
    expect(mockApiDelete).toHaveBeenLastCalledWith('/api/settings/categories/1')
  })

  it('shows empty state when no categories', async () => {
    mockApiGet.mockResolvedValue({ success: true, data: [], message: '' })

    renderWithProviders(<SettingsPage />)

    await waitFor(() => {
      expect(screen.getByText('尚無分類關鍵字')).toBeInTheDocument()
    })
  })
})
