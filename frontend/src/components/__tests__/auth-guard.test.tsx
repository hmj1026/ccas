/**
 * AuthGuard 測試 -- 載入態、已驗證渲染 children、401/未驗證重導 /login、
 * 網路/5xx 錯誤顯示 ErrorState 並可重試。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import AuthGuard from '../auth-guard'

vi.mock('@/lib/api-client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api-client')>()
  return { ...actual, apiGet: vi.fn() }
})

import { ApiError, apiGet } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)

function LoginSpy() {
  const location = useLocation()
  const from = (location.state as { from?: { pathname?: string; search?: string } } | null)?.from
  return (
    <p>
      登入頁 {from?.pathname}
      {from?.search}
    </p>
  )
}

function renderGuard(initialEntry = '/transactions?page=2') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route
            path="/transactions"
            element={
              <AuthGuard>
                <p>受保護內容</p>
              </AuthGuard>
            }
          />
          <Route path="/login" element={<LoginSpy />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('AuthGuard', () => {
  it('shows loading state while pending and renders children when authenticated', async () => {
    let resolveSession!: (value: unknown) => void
    mockApiGet.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveSession = resolve
      }),
    )

    renderGuard()
    expect(screen.getByText('驗證登入狀態...')).toBeInTheDocument()

    resolveSession({ success: true, data: { authenticated: true }, message: '' })
    expect(await screen.findByText('受保護內容')).toBeInTheDocument()
  })

  it('redirects to /login with from location on 401 or authenticated=false', async () => {
    mockApiGet.mockRejectedValueOnce(new ApiError('Unauthorized', 401))
    const { unmount } = renderGuard('/transactions?page=2')

    expect(await screen.findByText('登入頁 /transactions?page=2')).toBeInTheDocument()
    expect(screen.queryByText('受保護內容')).not.toBeInTheDocument()
    unmount()

    mockApiGet.mockResolvedValueOnce({
      success: true,
      data: { authenticated: false },
      message: '',
    })
    renderGuard('/transactions')
    expect(await screen.findByText('登入頁 /transactions')).toBeInTheDocument()
  })

  it('shows ErrorState with retry on network or 5xx error instead of redirecting to /login', async () => {
    const user = userEvent.setup()
    mockApiGet
      .mockRejectedValueOnce(new ApiError('HTTP 503', 503))
      .mockResolvedValueOnce({
        success: true,
        data: { authenticated: true },
        message: '',
      })

    renderGuard()
    expect(await screen.findByRole('alert')).toHaveTextContent('HTTP 503')
    expect(screen.queryByText(/登入頁/)).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '重試' }))
    await waitFor(() => {
      expect(screen.getByText('受保護內容')).toBeInTheDocument()
    })
  })
})
