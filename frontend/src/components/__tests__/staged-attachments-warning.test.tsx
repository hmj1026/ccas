/**
 * StagedAttachmentsWarning 測試 -- 空/載入不渲染、pagination.total 總數、
 * 全警示狀態（含 decrypt_failed / manual_review_needed）與路由 <Link> 提示。
 */
import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { StagedAttachmentsWarning } from '../staged-attachments-warning'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api-client')>()),
  apiPost: vi.fn(),
  apiGet: vi.fn(),
}))

import { apiGet, apiPost, ApiError } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)

const EMPTY_RESPONSE = {
  success: true,
  data: [],
  message: '',
  pagination: { page: 1, page_size: 100, total: 0, total_pages: 0 },
}

const active = {
  ignored_at: null,
  attention: 'active',
  superseded_by: null,
  outside_lookback: false,
  retryable: true,
}

const WARN_RESPONSE = {
  success: true,
  data: [
    {
      ...active,
      id: 1,
      retryable: false,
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
      ...active,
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
      ...active,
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
      ...active,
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
      ...active,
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
      ...active,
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

  it('displays active count and pagination.total, expands details with links and per-status hints', async () => {
    const user = userEvent.setup()
    mockApiGet.mockResolvedValue(WARN_RESPONSE)
    renderWithProviders(<StagedAttachmentsWarning />)

    const toggle = await screen.findByRole('button', {
      name: /需要注意的附件（6 筆）/,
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

    expect(
      screen.getByText('僅顯示 100 筆（共 12 筆），待處理項目優先'),
    ).toBeVisible()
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

const ignored = { ...WARN_RESPONSE.data[0], attention: 'ignored', ignored_at: '2026-12-30', retryable: false }
const superseded = {
  ...WARN_RESPONSE.data[1],
  attention: 'superseded',
  superseded_by: { bill_id: 4, billing_month: '2026-03' },
}
const mixed = [ignored, superseded, ...WARN_RESPONSE.data.slice(2)]
const single = { ...WARN_RESPONSE.data[4], id: 7 }

async function openPanel(data: object[]) {
  const user = userEvent.setup()
  mockApiGet.mockResolvedValue({
    ...WARN_RESPONSE, data, pagination: { ...WARN_RESPONSE.pagination, total: data.length },
  })
  vi.mocked(apiPost).mockResolvedValue({ success: true, data: { updated: 1 } })
  renderWithProviders(<StagedAttachmentsWarning />)
  await user.click(await screen.findByRole('button', { name: /附件（/ }))
  return user
}

it('counts only active items in the header', async () => {
  await openPanel(mixed)
  expect(screen.getByText('需要注意的附件（4 筆）')).toBeVisible()
  expect(screen.queryByText(/連結已失效 1/)).toBeNull()
})

it('ignores the selected items in one request', async () => {
  const user = await openPanel(WARN_RESPONSE.data)
  const boxes = screen.getAllByRole('checkbox')
  await user.click(boxes[0])
  await user.click(boxes[1])
  await user.click(screen.getByText('忽略所選（2）'))
  expect(apiPost).toHaveBeenCalledExactlyOnceWith('/api/staged-attachments/ignore', { ids: [1, 2] })
  await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2))
})

it('ignores one item from its row button', async () => {
  const user = await openPanel([single])
  await user.click(screen.getByRole('button', { name: '忽略' }))
  expect(apiPost).toHaveBeenCalledExactlyOnceWith('/api/staged-attachments/ignore', { ids: [7] })
})

it('restores ignored items', async () => {
  const user = await openPanel([...mixed, { ...ignored, id: 8, original_filename: 'other.pdf' }])
  await user.click(screen.getByText('已忽略或已被取代（3 筆）'))
  await user.click(screen.getAllByRole('button', { name: '還原' })[0])
  expect(apiPost).toHaveBeenCalledWith('/api/staged-attachments/restore', { ids: [1] })
  await user.click(screen.getByLabelText('選取 fubon-2026-03.pdf'))
  await user.click(screen.getByLabelText('選取 other.pdf'))
  await user.click(screen.getByText('還原所選（2）'))
  expect(apiPost).toHaveBeenLastCalledWith('/api/staged-attachments/restore', { ids: [1, 8] })
})

it('shows a superseded item with its billing month and no actions', async () => {
  await openPanel([superseded])
  const row = within(screen.getByRole('article'))
  expect(row.getByText('已由 2026-03 帳單取代，不需處理')).toBeVisible()
  expect(row.queryByRole('button')).toBeNull()
  expect(row.queryByRole('checkbox')).toBeNull()
})

it('shows the lookback hint instead of the automatic retry promise', async () => {
  await openPanel([1, 3].map(i => ({
    ...WARN_RESPONSE.data[i], outside_lookback: true, message_date: '2026-05-01T00:00:00',
  })))
  for (const row of screen.getAllByRole('article')) {
    expect(row).toHaveTextContent('已超出匯入回溯期')
    expect(row).toHaveTextContent('指定 2026 年 5 月')
    expect(row).not.toHaveTextContent('下一次 Ingestion 會自動重試')
  }
})

it('keeps the automatic retry hint within the lookback', async () => {
  await openPanel([WARN_RESPONSE.data[1]])
  expect(screen.getByRole('article')).toHaveTextContent('下一次 Ingestion 會自動重試')
})

it('retries one item and links to the operations center', async () => {
  const user = await openPanel([single])
  await user.click(screen.getByRole('button', { name: '重試' }))
  expect(apiPost).toHaveBeenCalledExactlyOnceWith('/api/staged-attachments/7/retry', {})
  expect(await screen.findByRole('link', { name: '操作中心' })).toHaveAttribute('href', '/operations')
  expect(screen.getByRole('article')).toHaveTextContent('已排入重試，可到操作中心查看進度')
})

it('shows the API error when a retry is rejected', async () => {
  const user = await openPanel([single])
  vi.mocked(apiPost).mockRejectedValueOnce(new ApiError('已有 pipeline 正在執行', 409))
  await user.click(screen.getByRole('button', { name: '重試' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('已有 pipeline 正在執行')
})

it('hides the retry button when the item is not retryable', async () => {
  await openPanel([WARN_RESPONSE.data[0]])
  expect(screen.queryByRole('button', { name: '重試' })).toBeNull()
})

it('renders a neutral bar when only ignored or superseded items remain', async () => {
  await openPanel([ignored, superseded])
  expect(screen.getByText('已忽略或已被取代的附件（2 筆）')).toBeVisible()
  expect(screen.queryByText(/需要注意的附件/)).toBeNull()
})
