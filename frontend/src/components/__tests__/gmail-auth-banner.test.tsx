/**
 * GmailAuthBanner 測試：
 * 1. 健康、未連線、查詢失敗時不渲染
 * 2. 永久性錯誤顯示重新授權警示與 /setup/gmail 連結
 * 3. 暫時性連續失敗顯示對應文案
 * 4. Testing 模式到期前提醒顯示到期時間與設定連結
 * 5. 有最後驗證與上次成功匯入時間時一併顯示
 */
import { screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { GmailAuthBanner } from '../gmail-auth-banner'
import type { ApiResponse, GmailAuthSummary, SystemStatus } from '@/lib/types'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
}))

import { apiGet } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)

function statusEnvelope(
  overrides: Partial<GmailAuthSummary> = {},
): ApiResponse<SystemStatus> {
  return {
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
        ...overrides,
      },
    },
  }
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('GmailAuthBanner', () => {
  it('renders nothing when Gmail authorization is healthy, not connected, or the request fails', async () => {
    for (const [setup, expectedStatus] of [
      [() => mockApiGet.mockResolvedValueOnce(statusEnvelope()), 'success'],
      [
        () =>
          mockApiGet.mockResolvedValueOnce(
            statusEnvelope({ connected: false, alert_active: true }),
          ),
        'success',
      ],
      [() => mockApiGet.mockRejectedValueOnce(new Error('network error')), 'error'],
    ] as const) {
      setup()
      const { container, queryClient, unmount } = renderWithProviders(
        <GmailAuthBanner />,
        { initialEntries: ['/overview'] },
      )
      await waitFor(() => {
        const state = queryClient.getQueryState(['system', 'status'])
        expect(state?.status).toBe(expectedStatus)
        expect(state?.fetchStatus).toBe('idle')
      })
      expect(container).toBeEmptyDOMElement()
      unmount()
      mockApiGet.mockClear()
    }
  })

  it('keeps showing a known alert when a subsequent refetch fails', async () => {
    mockApiGet
      .mockResolvedValueOnce(
        statusEnvelope({
          credential_valid: false,
          alert_active: true,
          last_auth_error: 'invalid_grant',
        }),
      )
      .mockRejectedValueOnce(new Error('temporary outage'))

    const { queryClient } = renderWithProviders(<GmailAuthBanner />, {
      initialEntries: ['/overview'],
    })

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Gmail 授權已失效，帳單匯入已停止',
    )

    await queryClient.refetchQueries({ queryKey: ['system', 'status'] })
    await waitFor(() => {
      const state = queryClient.getQueryState(['system', 'status'])
      expect(state?.status).toBe('error')
      expect(state?.fetchStatus).toBe('idle')
    })
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Gmail 授權已失效，帳單匯入已停止',
    )
  })

  it('shows the re-authorization alert with a link to /setup/gmail for invalid_grant', async () => {
    mockApiGet.mockResolvedValueOnce(
      statusEnvelope({
        credential_valid: false,
        alert_active: true,
        last_auth_error: 'invalid_grant',
        consecutive_failures: 1,
      }),
    )

    renderWithProviders(<GmailAuthBanner />, { initialEntries: ['/overview'] })

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Gmail 授權已失效，帳單匯入已停止')
    expect(alert).toHaveTextContent('請重新授權 Gmail，授權恢復後會自動繼續匯入帳單。')
    expect(screen.getByRole('link', { name: '前往 Gmail 設定' })).toHaveAttribute(
      'href',
      '/setup/gmail',
    )
  })

  it('shows the consecutive-failure wording for refresh_failed', async () => {
    mockApiGet.mockResolvedValueOnce(
      statusEnvelope({
        credential_valid: false,
        alert_active: true,
        last_auth_error: 'refresh_failed',
        consecutive_failures: 3,
      }),
    )

    renderWithProviders(<GmailAuthBanner />, { initialEntries: ['/overview'] })

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Gmail 授權連續驗證失敗，帳單匯入可能已停止')
    expect(alert).toHaveTextContent('請檢查網路連線，或重新驗證授權。')
    expect(screen.getByRole('link', { name: '前往 Gmail 設定' })).toHaveAttribute(
      'href',
      '/setup/gmail',
    )
  })

  it('shows the Testing-mode expiry reminder when expiry_reminder_active', async () => {
    mockApiGet.mockResolvedValueOnce(
      statusEnvelope({
        testing_mode: true,
        authorization_expires_at: '2027-01-06T08:00:00Z',
        expiry_reminder_active: true,
      }),
    )

    renderWithProviders(<GmailAuthBanner />, { initialEntries: ['/overview'] })

    const status = await screen.findByRole('status')
    expect(status).toHaveTextContent('Gmail 授權即將到期')
    expect(status).toHaveTextContent(
      'Google OAuth Testing 模式的授權 7 天後失效。請重新授權，或將 OAuth 應用程式改為 In production。',
    )
    expect(status).toHaveTextContent('預計失效時間：')
    expect(screen.getByRole('link', { name: '前往 Gmail 設定' })).toHaveAttribute(
      'href',
      '/setup/gmail',
    )
  })

  it('shows last verified and last successful ingestion times when present', async () => {
    mockApiGet.mockResolvedValueOnce(
      statusEnvelope({
        credential_valid: false,
        alert_active: true,
        last_auth_error: 'invalid_grant',
        last_verified_at: '2027-01-06T00:40:00Z',
        last_successful_ingest_at: '2027-01-05T00:01:12Z',
      }),
    )

    renderWithProviders(<GmailAuthBanner />, { initialEntries: ['/overview'] })

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('最後驗證：')
    expect(alert).toHaveTextContent('上次成功匯入：')
    expect(alert).not.toHaveTextContent('Invalid Date')
  })
})
