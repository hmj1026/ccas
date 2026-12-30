/**
 * App 元件測試 -- 驗證 session 守衛、404 頁面、智慧重試（4xx 不重試）與全域 401 session 失效。
 */
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'

vi.mock('@/lib/api-client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api-client')>()
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() }
})

import { ApiError, apiGet, apiPost } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiPost = vi.mocked(apiPost)

beforeEach(() => {
  vi.clearAllMocks()
  window.history.replaceState({}, '', '/')
})

afterEach(() => {
  window.history.replaceState({}, '', '/')
})

describe('App', () => {
  it('renders sidebar navigation for authenticated session and shows 404 for unknown routes', async () => {
    window.history.replaceState({}, '', '/non-existent-route')
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/auth/session') {
        return Promise.resolve({
          success: true,
          data: { authenticated: true },
          message: '',
        })
      }
      if (path === '/api/system/status') {
        return Promise.resolve({
          success: true,
          message: '',
          data: {
            gmail: {
              connected: true,
              credential_valid: true,
              alert_active: false,
              last_auth_error: null,
              last_auth_error_at: null,
              consecutive_failures: 0,
              last_verified_at: null,
              authorized_at: null,
              testing_mode: false,
              authorization_expires_at: null,
              expiry_reminder_active: false,
              last_successful_ingest_at: null,
            },
          },
        })
      }
      return new Promise(() => {})
    })

    render(<App />)

    expect(await screen.findByText('找不到頁面')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '返回總覽' })).toHaveAttribute(
      'href',
      '/overview',
    )
    expect(screen.getByText('主要功能')).toBeInTheDocument()
    expect(screen.getAllByRole('separator')).toHaveLength(2)
  })

  it('redirects to login on 401 session and submits token to create session', async () => {
    const user = userEvent.setup()
    mockApiGet.mockRejectedValue(new ApiError('HTTP 401', 401))
    mockApiPost.mockResolvedValue({ success: true, data: null, message: '' })

    render(<App />)

    expect(
      await screen.findByRole('heading', { name: '登入 CCAS' }),
    ).toBeInTheDocument()

    await user.type(screen.getByLabelText('API Token'), 'test-token')
    await user.click(screen.getByRole('button', { name: '登入' }))

    expect(mockApiPost).toHaveBeenCalledWith('/api/auth/session', {
      token: 'test-token',
    })
  })

  it('skips retries on 4xx and globally invalidates session on 401 from data queries', async () => {
    window.history.replaceState({}, '', '/overview')
    let overviewCalls = 0
    mockApiGet.mockImplementation((path: string) => {
      if (path === '/api/auth/session') {
        return Promise.resolve({
          success: true,
          data: { authenticated: true },
          message: '',
        })
      }
      if (path === '/api/overview') {
        overviewCalls += 1
        return Promise.reject(new ApiError('Session expired', 401))
      }
      if (path === '/api/system/status') {
        return Promise.resolve({
          success: true,
          message: '',
          data: {
            gmail: {
              connected: true,
              credential_valid: true,
              alert_active: false,
              last_auth_error: null,
              last_auth_error_at: null,
              consecutive_failures: 0,
              last_verified_at: null,
              authorized_at: null,
              testing_mode: false,
              authorization_expires_at: null,
              expiry_reminder_active: false,
              last_successful_ingest_at: null,
            },
          },
        })
      }
      return Promise.resolve({ success: true, data: [], message: '' })
    })

    render(<App />)

    // Global 401 handler sets ['auth', 'session'] = false -> AuthGuard redirects to /login,
    // and smart retry skips retrying 4xx (only 1 call to /api/overview).
    expect(
      await screen.findByRole('heading', { name: '登入 CCAS' }),
    ).toBeInTheDocument()
    await waitFor(() => {
      expect(overviewCalls).toBe(1)
    })
  })
})
