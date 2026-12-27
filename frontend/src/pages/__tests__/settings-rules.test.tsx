/**
 * Vitest for SettingsRulesPage (bills-management-and-insights §10.5)。
 *
 * 覆蓋列表與空狀態、inline 更新（含 debounce 與離頁清理）、刪除確認、
 * mutation 錯誤橫幅、regex 警示，以及對話框的測試與建立流程。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/** Choose a SelectField (base-ui) option by trigger label + option text. */
async function pickOption(
  user: ReturnType<typeof userEvent.setup>,
  triggerLabel: string,
  optionName: string,
) {
  await user.click(screen.getByLabelText(triggerLabel))
  const listbox = await screen.findByRole('listbox')
  await user.click(await within(listbox).findByRole('option', { name: optionName }))
}

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiDelete: vi.fn(),
}))

import { apiDelete, apiGet, apiPost, apiPut } from '@/lib/api-client'
import SettingsRulesPage from '@/pages/settings-rules'
import type {
  CategoryKeywordItem,
  ClassificationRuleItem,
} from '@/lib/types'

const mockedGet = vi.mocked(apiGet)
const mockedPost = vi.mocked(apiPost)
const mockedPut = vi.mocked(apiPut)
const mockedDelete = vi.mocked(apiDelete)

const RULE_A: ClassificationRuleItem = {
  id: 1,
  pattern: '星巴克',
  pattern_type: 'keyword',
  category_id: 10,
  category_name: '餐飲',
  priority: 20,
  enabled: true,
  created_at: '2026-05-01T00:00:00Z',
  updated_at: '2026-05-01T00:00:00Z',
}

const RULE_B: ClassificationRuleItem = {
  id: 2,
  pattern: 'UBER',
  pattern_type: 'exact',
  category_id: 11,
  category_name: '交通',
  priority: 10,
  enabled: false,
  created_at: '2026-05-01T00:00:00Z',
  updated_at: '2026-05-01T00:00:00Z',
}

const CATEGORIES: CategoryKeywordItem[] = [
  { id: 10, keyword: '星巴克', category: '餐飲' },
  { id: 11, keyword: 'UBER', category: '交通' },
  { id: 12, keyword: '蝦皮', category: '購物' },
]

function setupRoutes(rules: ClassificationRuleItem[]) {
  mockedGet.mockImplementation((path: string) => {
    if (path === '/api/rules') {
      return Promise.resolve({ success: true, data: rules, message: '' })
    }
    if (path === '/api/settings/categories') {
      return Promise.resolve({
        success: true,
        data: CATEGORIES,
        message: '',
      })
    }
    return Promise.resolve({ success: true, data: null, message: '' })
  })
}

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <SettingsRulesPage />
    </QueryClientProvider>,
  )
}

describe('SettingsRulesPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.useFakeTimers({ shouldAdvanceTime: true })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  function setupUser() {
    return userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
  }

  it('renders rules, the empty state, and a retryable load error', async () => {
    setupRoutes([RULE_A, RULE_B])
    const list = renderPage()
    expect(await screen.findByText('星巴克')).toBeInTheDocument()
    for (const text of ['UBER', '餐飲', '交通', '關鍵字', '完全相符']) {
      expect(screen.getByText(text)).toBeInTheDocument()
    }
    list.unmount()

    setupRoutes([])
    const empty = renderPage()
    expect(await screen.findByText(/尚未建立規則/)).toBeInTheDocument()
    empty.unmount()

    mockedGet.mockRejectedValue(new Error('規則載入失敗'))
    renderPage()
    expect(await screen.findByText('規則載入失敗')).toBeInTheDocument()
    setupRoutes([RULE_A])
    await setupUser().click(screen.getByRole('button', { name: /重試/ }))
    expect(await screen.findByText('星巴克')).toBeInTheDocument()
  })

  it('sends PUT for the enabled toggle and a debounced priority edit', async () => {
    const user = setupUser()
    setupRoutes([RULE_A])
    mockedPut.mockResolvedValue({ success: true, data: RULE_A, message: '' })
    renderPage()

    await user.click(await screen.findByLabelText('切換 星巴克 啟用狀態'))
    await waitFor(() => {
      expect(mockedPut).toHaveBeenCalledWith('/api/rules/1', { enabled: false })
    })

    mockedPut.mockClear()
    const input = screen.getByLabelText('調整 星巴克 優先序')
    await waitFor(() => expect(input).toBeEnabled())
    await user.clear(input)
    await user.type(input, '35')
    expect(mockedPut).not.toHaveBeenCalled()
    vi.advanceTimersByTime(500)
    await waitFor(() => {
      expect(mockedPut).toHaveBeenCalledWith('/api/rules/1', { priority: 35 })
    })
  })

  it('drops a pending priority edit when the page unmounts', async () => {
    const user = setupUser()
    setupRoutes([RULE_A])
    const { unmount } = renderPage()

    await user.type(await screen.findByLabelText('調整 星巴克 優先序'), '5')
    unmount()
    vi.advanceTimersByTime(1000)
    expect(mockedPut).not.toHaveBeenCalled()
  })

  it('deletes only after confirmation', async () => {
    const user = setupUser()
    setupRoutes([RULE_A])
    mockedDelete.mockResolvedValue({
      success: true,
      data: { deleted_id: 1 },
      message: '',
    })
    renderPage()

    const deleteButton = await screen.findByLabelText('刪除規則 星巴克')
    await user.click(deleteButton)
    expect(await screen.findByRole('dialog')).toHaveTextContent(
      '確定要刪除規則「星巴克」？',
    )
    await user.click(screen.getByRole('button', { name: '取消' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })
    expect(mockedDelete).not.toHaveBeenCalled()

    await user.click(deleteButton)
    await user.click(await screen.findByRole('button', { name: '確認刪除' }))
    await waitFor(() => {
      expect(mockedDelete).toHaveBeenCalledWith('/api/rules/1')
    })
  })

  it('shows an error banner when an update or a delete fails', async () => {
    const user = setupUser()
    setupRoutes([RULE_A])
    mockedPut.mockRejectedValue(new Error('更新規則失敗'))
    mockedDelete.mockRejectedValue(new Error('刪除規則失敗'))
    renderPage()

    await user.click(await screen.findByLabelText('切換 星巴克 啟用狀態'))
    expect(await screen.findByRole('alert')).toHaveTextContent('更新規則失敗')

    await user.click(screen.getByLabelText('刪除規則 星巴克'))
    await user.click(await screen.findByRole('button', { name: '確認刪除' }))
    expect(await screen.findByText('刪除規則失敗')).toBeInTheDocument()
  })

  it('warns on ReDoS-prone regex shapes only (SSOT with backend)', async () => {
    const user = setupUser()
    setupRoutes([])
    renderPage()

    await user.click(await screen.findByRole('button', { name: '新增規則' }))
    await pickOption(user, '類型', '正規表達式')
    const input = screen.getByLabelText('比對條件')
    // (a|b|ab)+ has no inner quantifier but still backtracks catastrophically.
    for (const [pattern, risky] of [
      ['(a+)+', true],
      ['(a|b|ab)+', true],
      ['^abc.*', false],
    ] as const) {
      await user.clear(input)
      await user.type(input, pattern)
      const warning = screen.queryByText(/nested quantifier/i)
      if (risky) expect(warning, pattern).toBeInTheDocument()
      else expect(warning, pattern).not.toBeInTheDocument()
    }
  })

  it('tests then creates a rule, keeping the dialog open on failure', async () => {
    const user = setupUser()
    setupRoutes([])
    mockedPost
      .mockResolvedValueOnce({ success: true, data: { matches: true }, message: '' })
      .mockResolvedValueOnce({ success: true, data: { matches: false }, message: '' })
      .mockRejectedValueOnce(new Error('測試逾時'))
      .mockRejectedValueOnce(new Error('規則重複'))
      .mockResolvedValueOnce({ success: true, data: RULE_A, message: '' })
    renderPage()

    await user.click(await screen.findByRole('button', { name: '新增規則' }))
    await user.type(screen.getByLabelText('比對條件'), '蝦皮')
    await user.type(screen.getByLabelText('測試商家名稱'), '蝦皮 #1234')
    const testButton = screen.getByRole('button', { name: '測試' })
    await user.click(testButton)
    expect(await screen.findByText('✓ 命中')).toBeInTheDocument()
    expect(mockedPost).toHaveBeenCalledWith('/api/rules/test', {
      pattern: '蝦皮',
      pattern_type: 'keyword',
      sample_text: '蝦皮 #1234',
    })
    await user.click(testButton)
    expect(await screen.findByText('✗ 未命中')).toBeInTheDocument()
    await user.click(testButton)
    expect(await screen.findByText('測試逾時')).toBeInTheDocument()

    await pickOption(user, '類別', '購物（蝦皮）')
    const priority = screen.getByLabelText('優先序')
    await user.clear(priority)
    await user.type(priority, '15')
    const submit = screen.getByRole('button', { name: '建立規則' })
    await user.click(submit)
    expect(await screen.findByText('規則重複')).toBeInTheDocument()
    expect(screen.getByLabelText('比對條件')).toHaveValue('蝦皮')

    await user.click(submit)
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })
    expect(mockedPost).toHaveBeenLastCalledWith('/api/rules', {
      pattern: '蝦皮',
      pattern_type: 'keyword',
      category_id: 12,
      priority: 15,
      enabled: true,
    })
  })
})
