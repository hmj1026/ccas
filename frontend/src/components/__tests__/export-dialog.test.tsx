/**
 * ExportDialog 測試 -- 關閉時不請求參考資料（enabled: isOpen）、下拉選單/失敗 fallback、
 * 日期區間驗證、重開清空錯誤與下載送出。
 */
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ExportDialog } from '../export-dialog'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiFetchBlob: vi.fn(),
}))

import { apiFetchBlob, apiGet } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)
const mockApiFetchBlob = vi.mocked(apiFetchBlob)

const BANKS_RESPONSE = {
  success: true,
  message: '',
  data: [
    {
      id: 1,
      bank_code: 'CTBC',
      bank_name: '中國信託',
      gmail_filter: 'from:ctbc',
      active_parser_version: 'v1',
      is_active: true,
    },
    {
      id: 2,
      bank_code: 'ESUN',
      bank_name: '玉山',
      gmail_filter: 'from:esun',
      active_parser_version: 'v1',
      is_active: true,
    },
  ],
}

describe('ExportDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockApiGet.mockResolvedValue(BANKS_RESPONSE)
  })

  it('defers reference queries until open, populates bank dropdown, and submits export params', async () => {
    const onClose = vi.fn()
    mockApiFetchBlob.mockResolvedValue(new Blob(['x']))
    const user = userEvent.setup()

    const { rerender } = renderWithProviders(
      <ExportDialog isOpen={false} onClose={onClose} />,
    )
    // Closed dialog fires zero reference queries.
    expect(mockApiGet).not.toHaveBeenCalled()

    rerender(<ExportDialog isOpen onClose={onClose} />)

    await user.click(await screen.findByRole('combobox', { name: '銀行' }))
    const listbox = await screen.findByRole('listbox')
    const options = within(listbox)
      .getAllByRole('option')
      .map((o) => o.textContent)
    expect(options[0]).toBe('全部銀行')
    expect(options).toContain('中國信託（CTBC）')
    expect(options).toContain('玉山（ESUN）')
    expect(mockApiGet).toHaveBeenCalledWith(
      '/api/settings/banks',
      undefined,
      expect.any(Object),
    )

    await user.click(within(listbox).getByRole('option', { name: '中國信託（CTBC）' }))
    await user.click(screen.getByRole('combobox', { name: '格式' }))
    await user.click(await screen.findByRole('option', { name: 'Excel (xlsx)' }))
    await user.click(screen.getByRole('checkbox'))
    await user.click(screen.getByRole('button', { name: /下載/ }))

    await waitFor(() => {
      expect(mockApiFetchBlob).toHaveBeenCalledWith(
        '/api/transactions/export',
        expect.objectContaining({
          bank: 'CTBC',
          format: 'xlsx',
          include_user_fields: true,
        }),
      )
    })
    expect(onClose).toHaveBeenCalled()
  })

  it('falls back to manual text inputs when reference queries fail', async () => {
    mockApiGet.mockRejectedValue(new Error('boom'))
    renderWithProviders(<ExportDialog isOpen onClose={() => {}} />)

    expect(await screen.findByPlaceholderText('例：CTBC')).toBeInTheDocument()
    expect(await screen.findByPlaceholderText('例：餐飲')).toBeInTheDocument()
  })

  it('validates date range, enforces end min attr, and clears previous error on reopen', async () => {
    const { rerender } = renderWithProviders(
      <ExportDialog isOpen onClose={() => {}} />,
    )
    const startInput = await screen.findByLabelText('起始日期')
    const endInput = screen.getByLabelText('結束日期')
    expect(endInput).not.toHaveAttribute('min')

    fireEvent.change(startInput, { target: { value: '2026-05-10' } })
    expect(endInput).toHaveAttribute('min', '2026-05-10')
    fireEvent.change(endInput, { target: { value: '2026-05-01' } })
    fireEvent.submit(endInput.closest('form') as HTMLFormElement)

    expect(
      await screen.findByText('結束日期不能早於起始日期'),
    ).toBeInTheDocument()
    expect(mockApiFetchBlob).not.toHaveBeenCalled()

    // Close and reopen -> stale error is cleared.
    rerender(<ExportDialog isOpen={false} onClose={() => {}} />)
    rerender(<ExportDialog isOpen onClose={() => {}} />)
    expect(
      screen.queryByText('結束日期不能早於起始日期'),
    ).not.toBeInTheDocument()
  })
})
