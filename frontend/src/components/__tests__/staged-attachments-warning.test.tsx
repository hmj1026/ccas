/**
 * StagedAttachmentsWarning 測試 -- 空/載入不渲染、pagination.total 總數、
 * 全警示狀態（含 decrypt_failed / manual_review_needed）與路由 <Link> 提示。
 */
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { StagedAttachmentsWarning } from '../staged-attachments-warning'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
}))

import { apiGet } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)

const EMPTY_RESPONSE = {
  success: true,
  data: [],
  message: '',
  pagination: { page: 1, page_size: 100, total: 0, total_pages: 0 },
}

const WARN_RESPONSE = {
  success: true,
  data: [
    {
      id: 1,
      bank_code: 'FUBON',
      bank_name: '富邦',
      status: 'fetch_expired',
      original_filename: 'fubon-2026-03.pdf',
      message_date: '2026-03-15T00:00:00',
      error_reason: 'fetch_expired: serial_key expired',
      source_type: 'web_fetch',
      created_at: '2026-03-16T00:00:00',
    },
    {
      id: 2,
      bank_code: 'FUBON',
      bank_name: '富邦',
      status: 'fetch_credentials_missing',
      original_filename: 'fubon-2026-04.pdf',
      message_date: '2026-04-15T00:00:00',
      error_reason: 'fetch_credentials_missing',
      source_type: 'web_fetch',
      created_at: '2026-04-16T00:00:00',
    },
    {
      id: 3,
      bank_code: 'CTBC',
      bank_name: '中國信託',
      status: 'decrypt_failed',
      original_filename: 'ctbc-2026-02.pdf',
      message_date: '2026-02-20T00:00:00',
      error_reason: 'wrong password',
      source_type: 'attachment',
      created_at: '2026-02-21T00:00:00',
    },
    {
      id: 4,
      bank_code: 'ESUN',
      bank_name: '玉山',
      status: 'failed',
      original_filename: 'esun-2026-02.pdf',
      message_date: '2026-02-20T00:00:00',
      error_reason: 'download_error',
      source_type: 'attachment',
      created_at: '2026-02-21T00:00:00',
    },
    {
      id: 5,
      bank_code: 'CATHAY',
      bank_name: '國泰',
      status: 'parse_failed',
      original_filename: 'cathay-2026-02.pdf',
      message_date: '2026-02-20T00:00:00',
      error_reason: null,
      source_type: 'attachment',
      created_at: '2026-02-21T00:00:00',
    },
    {
      id: 6,
      bank_code: 'TAISHIN',
      bank_name: '台新',
      status: 'manual_review_needed',
      original_filename: 'taishin-2026-02.pdf',
      message_date: '2026-02-20T00:00:00',
      error_reason: 'balance mismatch',
      source_type: 'attachment',
      created_at: '2026-02-21T00:00:00',
    },
  ],
  message: '',
  // total intentionally exceeds data.length to verify pagination.total is used.
  pagination: { page: 1, page_size: 100, total: 12, total_pages: 1 },
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('StagedAttachmentsWarning', () => {
  it('renders nothing while loading or when empty and requests all warning statuses', async () => {
    mockApiGet.mockReturnValueOnce(new Promise(() => {}))
    const { container: loadingContainer, unmount } = renderWithProviders(
      <StagedAttachmentsWarning />,
    )
    expect(loadingContainer.firstChild).toBeNull()
    unmount()

    mockApiGet.mockResolvedValueOnce(EMPTY_RESPONSE)
    const { container } = renderWithProviders(<StagedAttachmentsWarning />)
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/staged-attachments',
        expect.objectContaining({
          status:
            'fetch_expired,fetch_credentials_missing,decrypt_failed,failed,parse_failed,manual_review_needed',
          page_size: 100,
        }),
        expect.any(Object),
      )
    })
    expect(container.firstChild).toBeNull()
  })

  it('displays pagination.total count, expands details with links and per-status hints', async () => {
    const user = userEvent.setup()
    mockApiGet.mockResolvedValue(WARN_RESPONSE)
    renderWithProviders(<StagedAttachmentsWarning />)

    const toggle = await screen.findByRole('button', {
      name: /需要注意的附件（12 筆）/,
    })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(toggle).toHaveAttribute('aria-controls', 'staged-attachments-panel')
    expect(document.getElementById('staged-attachments-panel')).toHaveAttribute(
      'hidden',
    )

    expect(screen.getByText(/連結已失效 1/)).toBeInTheDocument()
    expect(screen.getByText(/未設定 FUBON 登入資料 1/)).toBeInTheDocument()
    expect(screen.getByText(/解密失敗 1/)).toBeInTheDocument()
    expect(screen.getByText(/需人工確認 1/)).toBeInTheDocument()

    await user.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(
      document.getElementById('staged-attachments-panel'),
    ).not.toHaveAttribute('hidden')

    // Actionable hints use React Router <Link> elements.
    expect(
      screen.getByRole('link', { name: '設定 → 登入憑證' }),
    ).toHaveAttribute('href', '/setup/login-credentials')
    expect(screen.getByRole('link', { name: '設定 → PDF 密碼' })).toHaveAttribute(
      'href',
      '/setup/secrets',
    )
    expect(screen.getByText(/下載連結已一次性使用過期/)).toBeInTheDocument()
    expect(screen.getByText(/系統嘗試下載失敗/)).toBeInTheDocument()
    expect(screen.getByText(/PDF 解析失敗/)).toBeInTheDocument()
    expect(screen.getByText(/帳單解析結果需人工確認/)).toBeInTheDocument()
  })
})
