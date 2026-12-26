/**
 * Gmail OAuth 設定頁測試（oauth-onboarding-ui §8.8）。
 *
 * Mock fetch 與 apiGet/apiPost；覆蓋三條主路徑：
 * - 未連線時顯示三步驟 step card
 * - 已連線時顯示 connected view + revoke
 * - revoke 後 invalidate status
 *
 * Authorize 按鈕不在此測試實際跳轉（會觸發 window.location.href，由 Playwright 覆蓋）。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import GmailSetupPage from '../gmail'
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
})

describe('GmailSetupPage', () => {
  it('shows the backend redirect URI when browser origin is different', async () => {
    const browserOrigin = 'http://browser.example.test'
    const redirectUri = 'https://public.example.test/setup/gmail/callback'
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      writable: true,
      value: { origin: browserOrigin, href: `${browserOrigin}/setup/gmail` },
    })

    try {
      mockApiGet.mockResolvedValue({
        success: true,
        data: {
          connected: false,
          email: null,
          granted_scopes: [],
          redirect_uri: redirectUri,
          credential_valid: false,
          last_auth_error: null,
          last_auth_error_at: null,
        },
        message: '',
      })

      renderWithProviders(<GmailSetupPage />, {
        initialEntries: ['/setup/gmail'],
      })

      await waitFor(() => {
        expect(screen.getByText(redirectUri)).toBeInTheDocument()
      })
      expect(
        screen.queryByText(`${browserOrigin}/setup/gmail/callback`),
      ).not.toBeInTheDocument()
    } finally {
      Object.defineProperty(window, 'location', {
        configurable: true,
        writable: true,
        value: originalLocation,
      })
    }
  })

  it('shows three-step setup when not connected', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: {
        connected: false,
        email: null,
        granted_scopes: [],
        redirect_uri: 'http://localhost:8080/setup/gmail/callback',
        credential_valid: false,
        last_auth_error: null,
        last_auth_error_at: null,
      },
      message: '',
    })

    renderWithProviders(<GmailSetupPage />, { initialEntries: ['/setup/gmail'] })

    await waitFor(() => {
      expect(screen.getByText('上傳 credentials.json')).toBeInTheDocument()
    })
    expect(screen.getByText('確認 redirect URI')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '授權 Google' })).toBeDisabled()
  })

  it('renders connected view with scopes when connected', async () => {
    mockApiGet.mockResolvedValue({
      success: true,
      data: {
        connected: true,
        email: 'paul@example.com',
        granted_scopes: ['https://www.googleapis.com/auth/gmail.readonly'],
        redirect_uri: 'http://localhost:8080/setup/gmail/callback',
        credential_valid: true,
        last_auth_error: null,
        last_auth_error_at: null,
      },
      message: '',
    })

    renderWithProviders(<GmailSetupPage />, { initialEntries: ['/setup/gmail'] })

    await waitFor(() => {
      expect(screen.getByText('Gmail 已連線')).toBeInTheDocument()
    })
    expect(screen.getByText('paul@example.com')).toBeInTheDocument()
    expect(
      screen.getByText('https://www.googleapis.com/auth/gmail.readonly'),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: '驗證授權' }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: '解除 Gmail 連線' }),
    ).toBeInTheDocument()
  })

  it('calls verify endpoint when clicking verify button while connected', async () => {
    const user = userEvent.setup()
    mockApiGet
      .mockResolvedValueOnce({
        success: true,
        data: {
          connected: true,
          email: 'paul@example.com',
          granted_scopes: ['https://www.googleapis.com/auth/gmail.readonly'],
          redirect_uri: 'http://localhost:8080/setup/gmail/callback',
          credential_valid: true,
          last_auth_error: null,
          last_auth_error_at: null,
        },
        message: '',
      })
      .mockResolvedValueOnce({
        success: true,
        data: {
          connected: true,
          email: 'paul@example.com',
          granted_scopes: ['https://www.googleapis.com/auth/gmail.readonly'],
          redirect_uri: 'http://localhost:8080/setup/gmail/callback',
          credential_valid: false,
          last_auth_error: 'invalid_grant',
          last_auth_error_at: '2026-04-10T09:15:00Z',
        },
        message: '',
      })

    renderWithProviders(<GmailSetupPage />, { initialEntries: ['/setup/gmail'] })

    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: '驗證授權' }),
      ).toBeInTheDocument(),
    )

    await user.click(screen.getByRole('button', { name: '驗證授權' }))

    await waitFor(() =>
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/setup/gmail/status?verify=true',
      ),
    )
    await waitFor(() =>
      expect(
        screen.getByText('Gmail 授權已失效，請重新授權'),
      ).toBeInTheDocument(),
    )
    expect(screen.getByText(/invalid_grant/)).toBeInTheDocument()
  })

  it('shows invalid credential alert with re-authorize and verify buttons', async () => {
    const user = userEvent.setup()
    mockApiGet.mockImplementation(((path: string) => {
      if (path === '/api/setup/gmail/authorize') {
        return Promise.reject(new Error('credentials.json 不存在'))
      }
      if (path === '/api/setup/gmail/status?verify=true') {
        return Promise.resolve({
          success: true,
          data: {
            connected: true,
            email: 'paul@example.com',
            granted_scopes: ['https://www.googleapis.com/auth/gmail.readonly'],
            redirect_uri: 'http://localhost:8080/setup/gmail/callback',
            credential_valid: true,
            last_auth_error: null,
            last_auth_error_at: null,
          },
          message: '',
        })
      }
      return Promise.resolve({
        success: true,
        data: {
          connected: true,
          email: 'paul@example.com',
          granted_scopes: ['https://www.googleapis.com/auth/gmail.readonly'],
          redirect_uri: 'http://localhost:8080/setup/gmail/callback',
          credential_valid: false,
          last_auth_error: 'invalid_grant',
          last_auth_error_at: '2026-04-10T09:15:00Z',
        },
        message: '',
      })
    }) as typeof apiGet)

    renderWithProviders(<GmailSetupPage />, { initialEntries: ['/setup/gmail'] })

    await waitFor(() =>
      expect(
        screen.getByText('Gmail 授權已失效，請重新授權'),
      ).toBeInTheDocument(),
    )
    expect(screen.getByRole('alert')).toHaveTextContent('invalid_grant')
    expect(
      screen.getByRole('button', { name: '重新授權' }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: '立即驗證' }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: '解除 Gmail 連線' }),
    ).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '重新授權' }))
    await waitFor(() =>
      expect(mockApiGet).toHaveBeenCalledWith('/api/setup/gmail/authorize'),
    )
    expect(
      await screen.findByText('credentials.json 不存在'),
    ).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '立即驗證' }))
    await waitFor(() =>
      expect(screen.getByText('Gmail 已連線')).toBeInTheDocument(),
    )
  })

  it('calls revoke API when user confirms in dialog', async () => {
    const user = userEvent.setup()
    mockApiGet.mockResolvedValue({
      success: true,
      data: {
        connected: true,
        email: 'paul@example.com',
        granted_scopes: [],
        redirect_uri: 'http://localhost:8080/setup/gmail/callback',
        credential_valid: true,
        last_auth_error: null,
        last_auth_error_at: null,
      },
      message: '',
    })
    mockApiPost.mockResolvedValue({
      success: true,
      data: {
        connected: false,
        email: null,
        granted_scopes: [],
        redirect_uri: 'http://localhost:8080/setup/gmail/callback',
        credential_valid: false,
        last_auth_error: null,
        last_auth_error_at: null,
      },
      message: '',
    })

    renderWithProviders(<GmailSetupPage />, { initialEntries: ['/setup/gmail'] })

    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: '解除 Gmail 連線' }),
      ).toBeInTheDocument(),
    )

    await user.click(screen.getByRole('button', { name: '解除 Gmail 連線' }))
    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: '確認解除連線' }),
      ).toBeInTheDocument(),
    )

    await user.click(screen.getByRole('button', { name: '確認解除連線' }))
    await waitFor(() =>
      expect(mockApiPost).toHaveBeenCalledWith('/api/setup/gmail/revoke', {}),
    )
  })
})
