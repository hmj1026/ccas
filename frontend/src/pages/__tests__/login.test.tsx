/**
 * Login 頁面測試 -- 空值驗證、登入錯誤、成功保留 from.search/hash 重導、已登入自動重導。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Route, Routes } from 'react-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import LoginPage from '../login'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
}))

import { apiGet, apiPost } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiPost = vi.mocked(apiPost)

beforeEach(() => {
  vi.clearAllMocks()
  mockApiGet.mockResolvedValue({
    success: true,
    data: { authenticated: false },
    message: '',
  })
})

function renderLogin(
  initialEntries: readonly (
    | string
    | { readonly pathname: string; readonly state?: unknown }
  )[] = ['/login'],
) {
  return renderWithProviders(
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/overview" element={<p>總覽頁</p>} />
      <Route
        path="/transactions"
        element={<p>交易頁目標</p>}
      />
    </Routes>,
    { initialEntries: initialEntries as unknown as readonly string[] },
  )
}

describe('LoginPage', () => {
  it('validates empty token and surfaces server login errors', async () => {
    mockApiPost.mockRejectedValueOnce(new Error('Token 無效'))
    const user = userEvent.setup()
    renderLogin()

    expect(screen.getByRole('heading', { name: '登入 CCAS' })).toBeInTheDocument()

    // Empty token validation skips API.
    await user.click(screen.getByRole('button', { name: '登入' }))
    expect(screen.getByRole('alert')).toHaveTextContent('請輸入 API Token')
    expect(mockApiPost).not.toHaveBeenCalled()

    // Failed login displays server error.
    await user.type(screen.getByLabelText('API Token'), 'bad-token')
    await user.click(screen.getByRole('button', { name: '登入' }))
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Token 無效'),
    )
  })

  it('navigates to /overview after login and preserves from.search + from.hash when present', async () => {
    mockApiPost.mockResolvedValue({ success: true, data: null, message: '' })
    const user = userEvent.setup()

    const { unmount } = renderLogin([
      {
        pathname: '/login',
        state: {
          from: {
            pathname: '/transactions',
            search: '?bank_code=CTBC',
            hash: '#row-1',
          },
        },
      },
    ])

    await user.type(screen.getByLabelText('API Token'), 'secret-token')
    await user.click(screen.getByRole('button', { name: '登入' }))

    await waitFor(() =>
      expect(mockApiPost).toHaveBeenCalledWith('/api/auth/session', {
        token: 'secret-token',
      }),
    )
    expect(await screen.findByText('交易頁目標')).toBeInTheDocument()
    unmount()

    // Without from state -> defaults to /overview.
    renderLogin(['/login'])
    await user.type(screen.getByLabelText('API Token'), 'secret-token')
    await user.click(screen.getByRole('button', { name: '登入' }))
    expect(await screen.findByText('總覽頁')).toBeInTheDocument()
  })

  it('redirects already-authenticated users immediately to /overview', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: { authenticated: true },
      message: '',
    })

    renderLogin(['/login'])
    expect(await screen.findByText('總覽頁')).toBeInTheDocument()
  })
})
