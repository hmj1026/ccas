/**
 * Setup admin token rotate 頁測試（oauth-onboarding-ui §11.4）。
 *
 * 覆蓋：
 * - 渲染 last4 / 建立時間 / version
 * - 點 rotate → 顯示確認 dialog
 * - confirm → 顯示新 token + 複製按鈕
 * - 「登出此 session」呼叫 DELETE /api/auth/session 並導去 /login
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import SetupAdminPage from '../admin'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiDelete: vi.fn(),
}))

const navigateMock = vi.fn()
vi.mock('react-router', async (importOriginal) => {
  const actual =
    await importOriginal<typeof import('react-router')>()
  return {
    ...actual,
    useNavigate: () => navigateMock,
  }
})

import { apiDelete, apiGet, apiPost } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiPost = vi.mocked(apiPost)
const mockApiDelete = vi.mocked(apiDelete)

const baseTokenInfo = {
  last4: 'abcd',
  created_at: '2026-05-02T03:00:00Z',
  version: 1,
}

beforeEach(() => {
  vi.clearAllMocks()
  navigateMock.mockClear()
})

describe('SetupAdminPage', () => {
  it('renders last4 / created_at / version from token-info', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: baseTokenInfo,
      message: '',
    })

    renderWithProviders(<SetupAdminPage />)

    await waitFor(() =>
      expect(screen.getByText(/abcd/)).toBeInTheDocument(),
    )
    expect(screen.getByText('v1')).toBeInTheDocument()
  })

  it('keeps the one-time token on screen after rotate and forgets it on close', async () => {
    // rotate 後舊 session 立即失效：任何 token-info refetch 都會得到 401。
    mockApiGet
      .mockResolvedValueOnce({ success: true, data: baseTokenInfo, message: '' })
      .mockRejectedValue(new Error('401'))
    mockApiPost
      .mockRejectedValueOnce(new Error('寫入 token 失敗'))
      .mockResolvedValueOnce({
        success: true,
        data: {
          token: 'NEWTOKEN123456789012345678901234',
          version: 2,
          last4: '1234',
        },
        message: '',
      })

    const user = userEvent.setup()
    renderWithProviders(<SetupAdminPage />)
    const writeText = vi.spyOn(navigator.clipboard, 'writeText')

    await user.click(
      await screen.findByRole('button', { name: '產生新 token' }),
    )
    // 確認前不得顯示明文。
    expect(screen.queryByLabelText('新 token 明文')).not.toBeInTheDocument()
    const confirm = screen.getByRole('button', { name: '確認產生新 token' })
    await user.click(confirm)
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('寫入 token 失敗')
    expect(screen.getByRole('dialog')).toContainElement(alert)

    await user.click(confirm)
    const token = await screen.findByLabelText('新 token 明文')
    expect(token).toHaveTextContent('NEWTOKEN123456789012345678901234')
    expect(mockApiPost).toHaveBeenLastCalledWith(
      '/api/setup/admin/token-rotate',
      {},
    )

    writeText.mockRejectedValueOnce(new Error('denied'))
    const copy = screen.getByRole('button', { name: '複製到剪貼簿' })
    await user.click(copy)
    expect(await screen.findByText('複製失敗，請手動選取')).toBeInTheDocument()
    await user.click(copy)
    expect(await screen.findByText('已複製')).toBeInTheDocument()
    expect(writeText).toHaveBeenLastCalledWith('NEWTOKEN123456789012345678901234')

    // 沒有 refetch，摘要改由 rotate 回應更新，對話框仍在。
    expect(mockApiGet).toHaveBeenCalledTimes(1)
    expect(token).toBeInTheDocument()
    expect(screen.getByText('v2')).toBeInTheDocument()

    await user.keyboard('{Escape}')
    await waitFor(() =>
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument(),
    )
    await user.click(screen.getByRole('button', { name: '產生新 token' }))
    expect(
      await screen.findByRole('button', { name: '確認產生新 token' }),
    ).toBeInTheDocument()
    expect(screen.queryByLabelText('新 token 明文')).not.toBeInTheDocument()
  })

  it('calls logout API and navigates to /login on logout button click', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: baseTokenInfo,
      message: '',
    })
    mockApiPost.mockResolvedValue({
      success: true,
      data: {
        token: 'NEWTOKEN123456789012345678901234',
        version: 2,
        last4: '1234',
      },
      message: '',
    })
    mockApiDelete.mockResolvedValue(null)

    const user = userEvent.setup()
    renderWithProviders(<SetupAdminPage />)

    await user.click(
      await screen.findByRole('button', { name: '產生新 token' }),
    )
    await user.click(
      screen.getByRole('button', { name: '確認產生新 token' }),
    )
    await user.click(
      await screen.findByRole('button', {
        name: '登出 session 並回登入頁',
      }),
    )

    await waitFor(() =>
      expect(mockApiDelete).toHaveBeenCalledWith('/api/auth/session'),
    )
    await waitFor(() =>
      expect(navigateMock).toHaveBeenCalledWith('/login', { replace: true }),
    )
  })
})
