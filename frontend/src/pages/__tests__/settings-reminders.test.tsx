/**
 * Vitest for SettingsRemindersPage (bills-management-and-insights §11.3)。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPut: vi.fn(),
  apiPost: vi.fn(),
}))

import { apiGet, apiPost, apiPut } from '@/lib/api-client'
import SettingsRemindersPage from '@/pages/settings-reminders'

const mockedGet = vi.mocked(apiGet)
const mockedPut = vi.mocked(apiPut)
const mockedPost = vi.mocked(apiPost)

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const invalidate = vi.spyOn(client, 'invalidateQueries')
  const view = render(
    <QueryClientProvider client={client}>
      <SettingsRemindersPage />
    </QueryClientProvider>,
  )
  return { ...view, invalidate }
}

const sampleItem = {
  bill_id: 1,
  bank_code: 'CTBC',
  bank_name: '中國信託',
  billing_month: '2026-05',
  due_date: '2026-05-15',
  is_paid: false,
  enabled: true,
  days_before: [3, 1] as readonly number[],
  channel: 'telegram' as const,
  has_setting: false,
}

function mockItem(overrides: Partial<typeof sampleItem> = {}) {
  mockedGet.mockResolvedValue({
    success: true,
    data: [{ ...sampleItem, ...overrides }],
    message: '',
  })
}

describe('SettingsRemindersPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockedPut.mockResolvedValue({ success: true, data: sampleItem, message: '' })
  })

  it('renders bills with default hints, the empty state, and a load error', async () => {
    mockItem()
    const list = renderPage()
    expect(await screen.findByText(/中國信託/)).toBeInTheDocument()
    expect(screen.getByText(/尚未自訂/)).toBeInTheDocument()
    expect(screen.getByText('目前：3 天、1 天')).toBeInTheDocument()
    list.unmount()

    mockedGet.mockResolvedValue({ success: true, data: [], message: '' })
    const empty = renderPage()
    expect(
      await screen.findByText('目前沒有未付帳單需要設定提醒'),
    ).toBeInTheDocument()
    empty.unmount()

    mockedGet.mockRejectedValue(new Error('提醒載入失敗'))
    renderPage()
    expect(await screen.findByText('提醒載入失敗')).toBeInTheDocument()
  })

  it('sends PUT for the enabled toggle and each channel choice', async () => {
    mockItem()
    renderPage()

    await userEvent.click(await screen.findByLabelText('啟用'))
    await waitFor(() => {
      expect(mockedPut).toHaveBeenCalledWith('/api/reminders/1/settings', {
        enabled: false,
      })
    })

    for (const [option, channel] of [
      ['Telegram + Banner', 'both'],
      ['停用', 'none'],
    ] as const) {
      await waitFor(() => expect(screen.getByLabelText('通知管道')).toBeEnabled())
      await userEvent.click(screen.getByLabelText('通知管道'))
      const listbox = await screen.findByRole('listbox')
      await userEvent.click(within(listbox).getByRole('option', { name: option }))
      await waitFor(() => {
        expect(mockedPut).toHaveBeenCalledWith('/api/reminders/1/settings', {
          channel,
        })
      })
    }
  })

  it('validates days_before on blur instead of silently dropping bad input', async () => {
    mockItem()
    renderPage()
    const input = await screen.findByDisplayValue('3,1')

    async function commit(value: string) {
      await waitFor(() => expect(input).toBeEnabled())
      await userEvent.clear(input)
      if (value) await userEvent.type(input, value)
      await userEvent.tab()
    }

    for (const [value, error] of [
      ['5,0,31', '天數須介於 0 至 30 之間'],
      ['3,abc', '請輸入 0 至 30 的整數'],
    ] as const) {
      await commit(value)
      expect(screen.getByRole('alert')).toHaveTextContent(error)
    }
    // 與伺服器值相同時不送出。
    await commit('3,1')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(mockedPut).not.toHaveBeenCalled()

    for (const [value, days] of [
      ['7, 3 0,7', [7, 3, 0]],
      ['', []],
    ] as const) {
      await commit(value)
      await waitFor(() => {
        expect(mockedPut, value).toHaveBeenCalledWith('/api/reminders/1/settings', {
          days_before: days,
        })
      })
    }
  })

  it('shows update failures and re-syncs the input with the server value', async () => {
    mockItem()
    mockedPut.mockRejectedValueOnce(new Error('更新提醒失敗'))
    renderPage()

    await userEvent.click(await screen.findByLabelText('啟用'))
    expect(await screen.findByRole('alert')).toHaveTextContent('更新提醒失敗')

    mockItem({ days_before: [0], has_setting: true })
    await userEvent.click(screen.getByLabelText('啟用'))
    expect(await screen.findByDisplayValue('0')).toBeInTheDocument()
    expect(screen.getByText('目前：到期當天')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('reports test pushes and refreshes the overview banner', async () => {
    mockItem()
    mockedPost
      .mockResolvedValueOnce({
        success: true,
        data: {
          sent: true,
          channel: 'telegram',
          detail: '已送出 Telegram 測試訊息',
        },
        message: '',
      })
      .mockRejectedValueOnce(new Error('Telegram 未設定'))
    const { invalidate } = renderPage()

    await userEvent.click(await screen.findByRole('button', { name: /測試發送/ }))
    expect(await screen.findByText(/已送出 Telegram/)).toBeInTheDocument()
    expect(mockedPost).toHaveBeenCalledWith('/api/reminders/1/test', {})
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['overview'] })

    await userEvent.click(screen.getByRole('button', { name: /測試發送/ }))
    expect(await screen.findByText('Telegram 未設定')).toBeInTheDocument()
  })
})
