/**
 * Gmail OAuth 設定頁測試（oauth-onboarding-ui §8.8）。
 *
 * 覆蓋三步驟設定、credentials 上傳、授權失敗、狀態輪詢、已連線檢視（驗證、
 * 失效重新授權、解除連線）與載入錯誤。上傳的 HTTP 錯誤解析由
 * `lib/__tests__/api-client.test.ts` 覆蓋。
 *
 * 授權成功的跳轉不在此觸發（會操作 window.location.href，由 Playwright 覆蓋）。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import GmailSetupPage from '../gmail'
import { renderWithProviders } from '@/test-utils'
import type { ApiResponse, GmailConnectionStatus } from '@/lib/types'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPostFormData: vi.fn(),
}))

import { apiGet, apiPost, apiPostFormData } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiPost = vi.mocked(apiPost)
const mockUpload = vi.mocked(apiPostFormData)

const SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'

/** GET /status 的回應信封，預設為「未連線」。 */
function statusResponse(
  overrides: Partial<GmailConnectionStatus> = {},
): ApiResponse<GmailConnectionStatus> {
  return {
    success: true,
    message: '',
    data: {
      connected: false,
      email: null,
      granted_scopes: [],
      redirect_uri: 'https://public.example.test/setup/gmail/callback',
      credential_valid: false,
      last_auth_error: null,
      last_auth_error_at: null,
      ...overrides,
    },
  }
}

const CONNECTED = {
  connected: true,
  email: 'paul@example.com',
  granted_scopes: [SCOPE],
  credential_valid: true,
} as const

const UPLOAD_OK = {
  success: true,
  message: '',
  data: { saved_path: '/data/credentials.json', client_id_last8: 'ab12cd34' },
}

function renderPage(entry = '/setup/gmail') {
  return renderWithProviders(<GmailSetupPage />, { initialEntries: [entry] })
}

function credentialsFile() {
  return new File(['{}'], 'credentials.json', { type: 'application/json' })
}

beforeEach(() => {
  vi.resetAllMocks()
})

describe('GmailSetupPage', () => {
  it('shows a loading state, then a retryable error', async () => {
    const user = userEvent.setup()
    mockApiGet.mockReturnValueOnce(new Promise<never>(() => {}))
    const pending = renderPage()
    expect(await screen.findByText('讀取 Gmail 連線狀態...')).toBeInTheDocument()
    pending.unmount()

    mockApiGet.mockRejectedValueOnce(new Error('狀態讀取失敗'))
    renderPage()
    expect(await screen.findByText('狀態讀取失敗')).toBeInTheDocument()
    mockApiGet.mockResolvedValue(statusResponse())
    await user.click(screen.getByRole('button', { name: /重試/ }))
    expect(await screen.findByText('確認 redirect URI')).toBeInTheDocument()
  })

  it('shows the three steps with the redirect URI reported by the backend', async () => {
    mockApiGet.mockResolvedValue(statusResponse())
    renderPage()

    expect(await screen.findByText('上傳 credentials.json')).toBeInTheDocument()
    // 以後端值為準，而非瀏覽器 origin。
    expect(
      screen.getByText('https://public.example.test/setup/gmail/callback'),
    ).toBeInTheDocument()
    expect(
      screen.queryByText(`${window.location.origin}/setup/gmail/callback`),
    ).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '授權 Google' })).toBeDisabled()
  })

  it('resets the file input after a failed upload, then unlocks authorization', async () => {
    const user = userEvent.setup()
    mockApiGet.mockImplementation(((path: string) =>
      path === '/api/setup/gmail/authorize'
        ? Promise.reject(new Error('尚未設定 OAuth client'))
        : Promise.resolve(statusResponse())) as typeof apiGet)
    mockUpload
      .mockRejectedValueOnce(new Error('credentials.json 格式不正確'))
      .mockResolvedValueOnce(UPLOAD_OK)
    renderPage()

    const input = await screen.findByLabelText<HTMLInputElement>(
      '上傳 credentials.json',
    )
    const authorize = screen.getByRole('button', { name: '授權 Google' })
    await user.upload(input, credentialsFile())
    expect(
      await screen.findByText('credentials.json 格式不正確'),
    ).toBeInTheDocument()
    expect(authorize).toBeDisabled()
    // 清空 value 後，重選同一檔案才會再次觸發 change。
    expect(input.files).toHaveLength(0)

    await waitFor(() => expect(input).toBeEnabled())
    await user.upload(input, credentialsFile())
    expect(
      await screen.findByText(/client_id 末 8 字：ab12cd34/),
    ).toBeInTheDocument()
    expect(
      screen.queryByText('credentials.json 格式不正確'),
    ).not.toBeInTheDocument()
    const [path, form] = mockUpload.mock.lastCall ?? []
    expect(path).toBe('/api/setup/gmail/credentials')
    expect((form as FormData).get('file')).toBeInstanceOf(File)

    await user.click(authorize)
    expect(await screen.findByText('尚未設定 OAuth client')).toBeInTheDocument()
  })

  it('polls every 5s while disconnected and stops on success or error', async () => {
    vi.useFakeTimers()
    try {
      for (const outcome of ['connected', 'error'] as const) {
        mockApiGet.mockReset()
        mockApiGet.mockResolvedValueOnce(statusResponse())
        if (outcome === 'connected') {
          mockApiGet.mockResolvedValue(statusResponse(CONNECTED))
        } else {
          mockApiGet.mockRejectedValue(new Error('連線中斷'))
        }
        const view = renderPage()
        await vi.waitFor(() => expect(mockApiGet).toHaveBeenCalledTimes(1))
        await vi.advanceTimersByTimeAsync(5000)
        await vi.waitFor(() =>
          expect(
            screen.getByText(outcome === 'connected' ? 'Gmail 已連線' : '連線中斷'),
          ).toBeInTheDocument(),
        )
        await vi.advanceTimersByTimeAsync(15000)
        expect(mockApiGet, outcome).toHaveBeenCalledTimes(2)
        view.unmount()
      }
    } finally {
      vi.useRealTimers()
    }
  })

  it('renders the connected view after the OAuth callback', async () => {
    mockApiGet.mockResolvedValue(statusResponse(CONNECTED))
    const view = renderPage('/setup/gmail?status=connected')
    expect(await screen.findByText('Gmail 已連線')).toBeInTheDocument()
    expect(screen.getByText('paul@example.com')).toBeInTheDocument()
    expect(screen.getByText(SCOPE)).toBeInTheDocument()
    view.unmount()

    mockApiGet.mockResolvedValue(
      statusResponse({ ...CONNECTED, email: null, granted_scopes: [] }),
    )
    renderPage()
    expect(await screen.findByText('（未取得使用者資訊）')).toBeInTheDocument()
    expect(screen.getByText('（無）')).toBeInTheDocument()
  })

  it('verifies the grant and surfaces both failures and an invalid result', async () => {
    const user = userEvent.setup()
    mockApiGet.mockResolvedValue(statusResponse(CONNECTED))
    mockApiPost
      .mockRejectedValueOnce(new Error('驗證連線逾時'))
      .mockResolvedValueOnce(
        statusResponse({
          ...CONNECTED,
          credential_valid: false,
          last_auth_error: 'invalid_grant',
          last_auth_error_at: '2026-04-10T09:15:00Z',
        }),
      )
    renderPage()

    const verify = await screen.findByRole('button', { name: '驗證授權' })
    await user.click(verify)
    expect(await screen.findByText('驗證連線逾時')).toBeInTheDocument()
    await user.click(verify)
    expect(
      await screen.findByText('Gmail 授權已失效，請重新授權'),
    ).toBeInTheDocument()
    expect(mockApiPost).toHaveBeenLastCalledWith('/api/setup/gmail/verify', {})
    expect(screen.getByRole('alert')).toHaveTextContent(/invalid_grant.*2026/)
  })

  it('offers re-authorization when the grant is invalid and recovers on verify', async () => {
    const user = userEvent.setup()
    for (const [last_auth_error, last_auth_error_at] of [
      ['token_invalid', null],
      ['token_invalid', 'not-a-date'],
      [null, null],
    ] as const) {
      mockApiGet.mockResolvedValue(
        statusResponse({
          ...CONNECTED,
          credential_valid: false,
          last_auth_error,
          last_auth_error_at,
        }),
      )
      const view = renderPage()
      const alert = await screen.findByRole('alert')
      // 無有效時間時不得顯示括號或 Invalid Date。
      expect(alert).not.toHaveTextContent(/（|Invalid/)
      if (last_auth_error) expect(alert).toHaveTextContent(last_auth_error)
      view.unmount()
    }

    mockApiGet.mockImplementation(((path: string) =>
      path === '/api/setup/gmail/authorize'
        ? Promise.reject(new Error('credentials.json 不存在'))
        : Promise.resolve(
            statusResponse({ ...CONNECTED, credential_valid: false }),
          )) as typeof apiGet)
    mockApiPost.mockResolvedValueOnce(statusResponse(CONNECTED))
    renderPage()
    await user.click(await screen.findByRole('button', { name: '重新授權' }))
    expect(await screen.findByText('credentials.json 不存在')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '立即驗證' }))
    expect(await screen.findByText('Gmail 已連線')).toBeInTheDocument()
  })

  it('keeps the revoke dialog open with the error until a retry succeeds', async () => {
    const user = userEvent.setup()
    mockApiGet.mockResolvedValue(statusResponse(CONNECTED))
    mockApiPost
      .mockRejectedValueOnce(new Error('撤銷失敗'))
      .mockResolvedValueOnce(statusResponse())
    renderPage()

    const trigger = await screen.findByRole('button', { name: '解除 Gmail 連線' })
    await user.click(trigger)
    await user.click(await screen.findByRole('button', { name: '確認解除連線' }))
    expect(await screen.findByText('撤銷失敗')).toBeInTheDocument()

    // 關閉後重開，舊錯誤須清除。
    await user.click(screen.getByRole('button', { name: '取消' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })
    await user.click(trigger)
    const confirm = await screen.findByRole('button', { name: '確認解除連線' })
    expect(screen.queryByText('撤銷失敗')).not.toBeInTheDocument()

    mockApiGet.mockResolvedValue(statusResponse())
    await user.click(confirm)
    expect(await screen.findByText('確認 redirect URI')).toBeInTheDocument()
    expect(mockApiPost).toHaveBeenLastCalledWith('/api/setup/gmail/revoke', {})
  })

  it('invalidates the system status query after verify succeeds', async () => {
    const user = userEvent.setup()
    mockApiGet.mockResolvedValue(statusResponse(CONNECTED))
    mockApiPost.mockResolvedValueOnce(statusResponse(CONNECTED))
    const { queryClient } = renderPage()
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')

    await user.click(await screen.findByRole('button', { name: '驗證授權' }))
    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ['system', 'status'],
      })
    })
  })

  it('shows a neutral retry message for transient refresh_failed below threshold without re-auth prompt', async () => {
    mockApiGet.mockResolvedValue(
      statusResponse({
        ...CONNECTED,
        credential_valid: true,
        last_auth_error: 'refresh_failed',
        last_auth_error_at: '2026-04-10T09:15:00Z',
      }),
    )
    renderPage()

    expect(await screen.findByText('Gmail 已連線')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent(
      '暫時無法驗證 Gmail 授權，系統會自動再試',
    )
    expect(
      screen.queryByRole('button', { name: '重新授權' }),
    ).not.toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('shows the invalid alert for refresh_failed once threshold is reached', async () => {
    mockApiGet.mockResolvedValue(
      statusResponse({
        ...CONNECTED,
        credential_valid: false,
        last_auth_error: 'refresh_failed',
        last_auth_error_at: '2026-04-10T09:15:00Z',
      }),
    )
    renderPage()

    expect(
      await screen.findByText('Gmail 授權連續驗證失敗'),
    ).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent(
      '請檢查網路連線，或重新驗證授權。',
    )
    expect(screen.getByRole('button', { name: '重新授權' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '立即驗證' })).toBeInTheDocument()
  })
})
