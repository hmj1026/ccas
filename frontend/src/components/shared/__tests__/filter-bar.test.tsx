/**
 * FilterBar 測試 -- 條件渲染與條件查詢、year/month 互斥批次更新、各維度 onChange、
 * 延遲提交搜尋與過短字數提示。
 */
import { fireEvent, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { FilterBar, type FilterBarParams } from '../filter-bar'
import { renderWithProviders } from '@/test-utils'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
}))

import { apiGet } from '@/lib/api-client'

const mockApiGet = vi.mocked(apiGet)

const EMPTY_VALUES: FilterBarParams = {
  year: '',
  month: '',
  bank: '',
  status: '',
  category: '',
  q: '',
}

const YEARS_RESPONSE = { success: true, data: [2025, 2024], message: '' }

const BANKS_RESPONSE = {
  success: true,
  data: [
    {
      id: 1,
      bank_code: 'CTBC',
      bank_name: '中國信託',
      gmail_filter: 'from:ctbc',
      active_parser_version: 'v1',
      is_active: true,
    },
  ],
  message: '',
}

const CATEGORIES_RESPONSE = {
  success: true,
  data: [
    { id: 1, keyword: 'starbucks', category: '餐飲' },
    { id: 2, keyword: 'mrt', category: '交通' },
    { id: 3, keyword: 'mcd', category: '餐飲' },
  ],
  message: '',
}

beforeEach(() => {
  vi.clearAllMocks()
  mockApiGet.mockImplementation((path: string) => {
    if (path === '/api/analytics/years') return Promise.resolve(YEARS_RESPONSE)
    if (path === '/api/settings/banks') return Promise.resolve(BANKS_RESPONSE)
    if (path === '/api/settings/categories')
      return Promise.resolve(CATEGORIES_RESPONSE)
    return Promise.reject(new Error(`unexpected path: ${path}`))
  })
})

async function pickOption(
  user: ReturnType<typeof userEvent.setup>,
  triggerLabel: string,
  optionName: string,
) {
  await user.click(screen.getByLabelText(triggerLabel))
  const listbox = await screen.findByRole('listbox')
  await user.click(await within(listbox).findByRole('option', { name: optionName }))
}

describe('FilterBar', () => {
  it('renders only configured controls and conditionally fetches reference queries', () => {
    const { rerender } = renderWithProviders(
      <FilterBar
        show={['month']}
        values={EMPTY_VALUES}
        onChange={vi.fn()}
        extra={<button type="button">匯出</button>}
      />,
    )
    expect(screen.getByLabelText('月份篩選')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '匯出' })).toBeInTheDocument()
    expect(screen.queryByLabelText('年度篩選')).not.toBeInTheDocument()
    // show=['month'] should fire zero reference-data queries.
    expect(mockApiGet).not.toHaveBeenCalled()

    rerender(
      <FilterBar
        show={['year', 'month', 'bank', 'status', 'category', 'q']}
        values={EMPTY_VALUES}
        onChange={vi.fn()}
      />,
    )
    expect(screen.getByLabelText('年度篩選')).toBeInTheDocument()
    expect(screen.getByLabelText('銀行篩選')).toBeInTheDocument()
    expect(screen.getByLabelText('付款狀態篩選')).toBeInTheDocument()
    expect(screen.getByLabelText('分類篩選')).toBeInTheDocument()
    expect(screen.getByLabelText('商家搜尋')).toBeInTheDocument()
    expect(mockApiGet).toHaveBeenCalledWith('/api/analytics/years', undefined, expect.any(Object))
    expect(mockApiGet).toHaveBeenCalledWith('/api/settings/banks', undefined, expect.any(Object))
    expect(mockApiGet).toHaveBeenCalledWith('/api/settings/categories', undefined, expect.any(Object))
  })

  it('batches year/month mutual exclusion into one onChange call and clears individually', async () => {
    const onChange = vi.fn()
    const user = userEvent.setup()
    const { rerender } = renderWithProviders(
      <FilterBar show={['year', 'month']} values={EMPTY_VALUES} onChange={onChange} />,
    )

    await pickOption(user, '年度篩選', '2025 年')
    expect(onChange).toHaveBeenCalledTimes(1)
    expect(onChange).toHaveBeenCalledWith({ month: '', year: '2025' })

    onChange.mockClear()
    rerender(
      <FilterBar
        show={['year', 'month']}
        values={{ ...EMPTY_VALUES, year: '2025' }}
        onChange={onChange}
      />,
    )
    await pickOption(user, '年度篩選', '全部年度')
    expect(onChange).toHaveBeenCalledWith('year', '')

    onChange.mockClear()
    fireEvent.change(screen.getByLabelText('月份篩選'), {
      target: { value: '2025-03' },
    })
    expect(onChange).toHaveBeenCalledTimes(1)
    expect(onChange).toHaveBeenCalledWith({ year: '', month: '2025-03' })

    onChange.mockClear()
    rerender(
      <FilterBar
        show={['year', 'month']}
        values={{ ...EMPTY_VALUES, month: '2025-03' }}
        onChange={onChange}
      />,
    )
    fireEvent.change(screen.getByLabelText('月份篩選'), { target: { value: '' } })
    expect(onChange).toHaveBeenCalledWith('month', '')
  })

  it('fires onChange for bank, status, and de-duplicated categories', async () => {
    const onChange = vi.fn()
    const user = userEvent.setup()
    renderWithProviders(
      <FilterBar
        show={['bank', 'status', 'category']}
        values={EMPTY_VALUES}
        onChange={onChange}
      />,
    )

    await pickOption(user, '銀行篩選', '中國信託')
    expect(onChange).toHaveBeenCalledWith('bank', 'CTBC')

    await pickOption(user, '付款狀態篩選', '已繳')
    expect(onChange).toHaveBeenCalledWith('status', 'paid')

    await user.click(screen.getByLabelText('分類篩選'))
    const listbox = await screen.findByRole('listbox')
    expect(within(listbox).getAllByRole('option').map((o) => o.textContent)).toEqual([
      '全部分類',
      '餐飲',
      '交通',
    ])
    await user.click(within(listbox).getByRole('option', { name: '餐飲' }))
    expect(onChange).toHaveBeenCalledWith('category', '餐飲')
  })

  it('commits debounced search on Enter/blur, skips unchanged re-commits, and syncs external value', async () => {
    const onChange = vi.fn()
    const user = userEvent.setup()
    const { rerender } = renderWithProviders(
      <FilterBar show={['q']} values={EMPTY_VALUES} onChange={onChange} />,
    )

    const input = screen.getByLabelText('商家搜尋') as HTMLInputElement
    await user.type(input, 'cafe{Enter}')
    expect(onChange).toHaveBeenCalledTimes(1)
    expect(onChange).toHaveBeenCalledWith('q', 'cafe')

    // Blur with unchanged committed value skips duplicate onChange.
    await user.tab()
    expect(onChange).toHaveBeenCalledTimes(1)

    await user.clear(input)
    await user.type(input, 'sta')
    await user.tab()
    expect(onChange).toHaveBeenCalledWith('q', 'sta')

    rerender(
      <FilterBar
        show={['q']}
        values={{ ...EMPTY_VALUES, q: '外部值' }}
        onChange={onChange}
      />,
    )
    expect((screen.getByLabelText('商家搜尋') as HTMLInputElement).value).toBe('外部值')
  })

  it('shows minimum-length hint for 1-char search without committing and allows clearing', async () => {
    const onChange = vi.fn()
    const user = userEvent.setup()
    renderWithProviders(
      <FilterBar show={['q']} values={{ ...EMPTY_VALUES, q: 'cafe' }} onChange={onChange} />,
    )

    const input = screen.getByLabelText('商家搜尋')
    await user.clear(input)
    await user.type(input, 'a')
    expect(screen.getByRole('status')).toHaveTextContent('請輸入至少 2 個字')
    expect(input).toHaveAttribute('aria-describedby')
    await user.tab()
    expect(onChange).not.toHaveBeenCalled()

    await user.clear(input)
    expect(screen.queryByText('請輸入至少 2 個字')).not.toBeInTheDocument()
    await user.tab()
    expect(onChange).toHaveBeenCalledWith('q', '')
  })
})
