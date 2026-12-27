/**
 * Operations page tests -- pipeline 觸發、進行中 / 失敗 run、歷史與分頁、
 * 銀行清單降級、輪詢退避，以及 run 完成後的快取失效。
 */
import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import OperationsPage from '../operations'
import { pollInterval } from '../operations/helpers'
import { renderWithProviders } from '@/test-utils'
import type {
  PipelineRunDetail,
  PipelineRunStatus,
  PipelineRunSummary,
} from '@/lib/types'

vi.mock('@/lib/api-client', () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
}))

import { apiGet, apiPost } from '@/lib/api-client'
const mockApiGet = vi.mocked(apiGet)
const mockApiPost = vi.mocked(apiPost)

/**
 * Pick an option from a SelectField (base-ui) by its trigger label and the
 * visible option text. Replaces native `selectOptions`, which only works on
 * <select>.
 */
async function pickOption(
  user: ReturnType<typeof userEvent.setup>,
  triggerLabel: string,
  optionName: string,
) {
  await user.click(screen.getByLabelText(triggerLabel))
  const listboxes = await screen.findAllByRole('listbox')
  const listbox = listboxes.at(-1)
  if (!listbox) {
    throw new Error(`No listbox open for ${triggerLabel}`)
  }
  await user.click(await within(listbox).findByRole('option', { name: optionName }))
}

const BANKS = {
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

/** Build an active (queued/running) run detail with a given start time. */
function activeScenario(
  startedAt: string | null,
  status: PipelineRunStatus = 'running',
): PipelineRunDetail {
  return {
    id: 'run-1',
    job_id: 'job-1',
    status,
    triggered_by: 'api',
    params: { force: false, bank_code: 'CTBC' },
    current_stage: 'parse',
    current_stage_processed: 47,
    current_stage_total: 120,
    stage_summary: [{ stage: 'ingest', ok: 2, fail: 0, elapsed_ms: 1000 }],
    error_message: null,
    started_at: startedAt,
    completed_at: null,
    created_at: '2026-05-01T12:00:00Z',
    updated_at: '2026-05-01T12:00:03Z',
  }
}

const RUNNING_SUMMARY: PipelineRunSummary = activeScenario(
  new Date(Date.now() - 2000).toISOString(),
)

const FAILED_DETAIL: PipelineRunDetail = {
  id: 'run-1',
  job_id: 'job-1',
  status: 'failed',
  triggered_by: 'api',
  params: { force: false, bank_code: 'CTBC' },
  current_stage: 'parse',
  current_stage_processed: 0,
  current_stage_total: 0,
  stage_summary: [
    {
      stage: 'ingest',
      ok: 2,
      fail: 0,
      elapsed_ms: 1500,
      counts: { mails: 4, pdfs: 3 },
      errors: ['mail timeout'],
    },
    { stage: 'mystery-stage', ok: 0, fail: 1, elapsed_ms: 0 },
  ],
  error_message: 'boom failure',
  started_at: new Date(Date.now() - 2000).toISOString(),
  completed_at: '2026-05-01T12:01:00Z',
  created_at: '2026-05-01T12:00:00Z',
  updated_at: '2026-05-01T12:01:00Z',
}

/** Active run reported as queued with no stage / start info yet. */
const QUEUED_DETAIL: PipelineRunDetail = {
  id: 'run-1',
  job_id: 'job-1',
  status: 'queued',
  triggered_by: 'api',
  params: { force: false },
  current_stage: null,
  current_stage_processed: 0,
  current_stage_total: 0,
  stage_summary: [],
  error_message: null,
  started_at: null,
  completed_at: null,
  created_at: '2026-05-01T12:00:00Z',
  updated_at: '2026-05-01T12:00:00Z',
}

const SUCCEEDED_RUN: PipelineRunSummary = {
  id: 'h-success',
  job_id: 'jb-success',
  status: 'succeeded',
  triggered_by: 'manual',
  params: { force: false, year: 2026, month: 5 },
  current_stage: 'notify',
  current_stage_processed: 10,
  current_stage_total: 10,
  stage_summary: [{ stage: 'ingest', ok: 3, fail: 1, elapsed_ms: 2000 }],
  error_message: null,
  started_at: '2026-05-01T12:00:00Z',
  completed_at: '2026-05-01T12:01:30Z',
  created_at: '2026-05-01T12:00:00Z',
  updated_at: '2026-05-01T12:01:30Z',
}

const CANCELLED_RUN: PipelineRunSummary = {
  id: 'h-cancel',
  job_id: 'jb-cancel',
  status: 'cancelled',
  triggered_by: 'scheduler',
  params: { force: true, year: 2026 },
  current_stage: null,
  current_stage_processed: 0,
  current_stage_total: 0,
  stage_summary: [],
  error_message: null,
  started_at: null,
  completed_at: null,
  created_at: '2026-05-02T08:00:00Z',
  updated_at: '2026-05-02T08:00:00Z',
}

function setupMocks({
  runs = [] as readonly unknown[],
  detail = null as unknown,
  runsPending = false,
  totalPages = 1,
}: {
  readonly runs?: readonly unknown[]
  readonly detail?: unknown
  readonly runsPending?: boolean
  readonly totalPages?: number
} = {}) {
  mockApiGet.mockImplementation((path: string) => {
    if (path === '/api/settings/banks') return Promise.resolve(BANKS)
    if (path === '/api/pipeline/runs') {
      if (runsPending) return new Promise(() => {})
      return Promise.resolve({
        success: true,
        data: runs,
        message: '',
        pagination: { page: 1, page_size: 20, total: 0, total_pages: totalPages },
      })
    }
    if (path === '/api/pipeline/runs/run-1' && detail) {
      return Promise.resolve({ success: true, data: detail, message: '' })
    }
    return Promise.reject(new Error(`Unhandled GET ${path}`))
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  Element.prototype.scrollIntoView = vi.fn()
  mockApiPost.mockResolvedValue({
    success: true,
    data: { job_id: 'job-new', run_id: 'run-new' },
    message: '',
  })
})

describe('OperationsPage', () => {
  it('submits the trigger payload and scrolls to the active section', async () => {
    const user = userEvent.setup()
    setupMocks()
    renderWithProviders(<OperationsPage />)
    await screen.findByLabelText('銀行')

    await waitFor(() => expect(screen.getByLabelText('銀行')).toBeEnabled())
    await pickOption(user, '銀行', '中國信託')
    await pickOption(user, '年度', String(new Date().getFullYear()))
    await pickOption(user, '月份', '3')
    await pickOption(user, '起始階段', '解析')
    await pickOption(user, '結束階段', '分類')
    await user.click(screen.getByLabelText('強制重跑'))
    await user.click(screen.getByRole('button', { name: '開始執行' }))

    await waitFor(() => {
      expect(mockApiPost).toHaveBeenCalledWith('/api/pipeline/trigger', {
        force: true,
        bank_code: 'CTBC',
        year: new Date().getFullYear(),
        month: 3,
        from_stage: 'parse',
        to_stage: 'classify',
      })
    })
    await waitFor(() => {
      expect(Element.prototype.scrollIntoView).toHaveBeenCalled()
    })
  })

  it('blocks a reversed stage range, then disables submit while in flight', async () => {
    const user = userEvent.setup()
    setupMocks()
    mockApiPost.mockImplementation(() => new Promise(() => {}))
    renderWithProviders(<OperationsPage />)
    await screen.findByLabelText('銀行')

    await pickOption(user, '起始階段', '分類')
    await pickOption(user, '結束階段', '解析')
    await user.click(screen.getByRole('button', { name: '開始執行' }))
    expect(screen.getByRole('alert')).toHaveTextContent(
      'from_stage 必須在 to_stage 之前或相同',
    )
    expect(mockApiPost).not.toHaveBeenCalled()

    await pickOption(user, '結束階段', '通知')
    await user.click(screen.getByRole('button', { name: '開始執行' }))
    expect(await screen.findByRole('button', { name: '送出中' })).toBeDisabled()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('degrades only the bank picker when the banks query fails', async () => {
    const user = userEvent.setup()
    setupMocks({ runs: [SUCCEEDED_RUN] })
    const routes = mockApiGet.getMockImplementation()!
    let banksDown = true
    mockApiGet.mockImplementation((path, ...rest) =>
      path === '/api/settings/banks' && banksDown
        ? Promise.reject(new Error('銀行載入失敗'))
        : routes(path, ...rest),
    )
    renderWithProviders(<OperationsPage />)

    expect(await screen.findByRole('alert')).toHaveTextContent('銀行載入失敗')
    // 其餘區塊與「全部銀行」觸發仍可用。
    expect(await screen.findByText('成功')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '開始執行' })).toBeEnabled()

    banksDown = false
    await user.click(screen.getByRole('button', { name: '重試載入銀行清單' }))
    await waitFor(() => {
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })
    await pickOption(user, '銀行', '中國信託')
  })

  it('shows history loading, error with retry, and empty states', async () => {
    const user = userEvent.setup()
    setupMocks({ runsPending: true })
    const pending = renderWithProviders(<OperationsPage />)
    expect(await screen.findByText('讀取歷史紀錄...')).toBeInTheDocument()
    expect(screen.getByText('尚無進行中的 pipeline')).toBeInTheDocument()
    pending.unmount()

    mockApiGet.mockImplementation((path: string) =>
      path === '/api/settings/banks'
        ? Promise.resolve(BANKS)
        : Promise.reject(new Error('歷史載入失敗')),
    )
    renderWithProviders(<OperationsPage />)
    expect(await screen.findByText('歷史載入失敗')).toBeInTheDocument()
    setupMocks()
    await user.click(screen.getByRole('button', { name: /重試/ }))
    expect(await screen.findByText('尚無手動觸發紀錄')).toBeInTheDocument()
  })

  it('renders active and queued run progress', async () => {
    setupMocks({ runs: [RUNNING_SUMMARY], detail: RUNNING_SUMMARY })
    const running = renderWithProviders(<OperationsPage />)
    expect(await screen.findByText('解析 47 / 120 (39%)')).toBeInTheDocument()
    running.unmount()

    setupMocks({ runs: [QUEUED_DETAIL], detail: QUEUED_DETAIL })
    renderWithProviders(<OperationsPage />)
    expect(await screen.findByText('等待中')).toBeInTheDocument()
    expect(screen.getByText('排隊中 0 / 0 (0%)')).toBeInTheDocument()
    expect(screen.getAllByText('全部銀行').length).toBeGreaterThan(0)
  })

  it('surfaces a run detail error with retry', async () => {
    const user = userEvent.setup()
    setupMocks({ runs: [RUNNING_SUMMARY] })
    renderWithProviders(<OperationsPage />)
    expect(
      await screen.findByText('Unhandled GET /api/pipeline/runs/run-1'),
    ).toBeInTheDocument()
    setupMocks({ runs: [RUNNING_SUMMARY], detail: RUNNING_SUMMARY })
    await user.click(screen.getByRole('button', { name: /重試/ }))
    expect(await screen.findByText('解析 47 / 120 (39%)')).toBeInTheDocument()
  })

  it('keeps a run that fails on screen and refreshes financial caches once', async () => {
    const user = userEvent.setup()
    setupMocks({ runs: [RUNNING_SUMMARY], detail: RUNNING_SUMMARY })
    const { queryClient } = renderWithProviders(<OperationsPage />)
    expect(await screen.findByText('解析 47 / 120 (39%)')).toBeInTheDocument()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')

    // run 結束：清單不再含進行中 run，詳情轉為 failed。
    setupMocks({ runs: [FAILED_DETAIL], detail: FAILED_DETAIL })
    expect(
      await screen.findByRole('alert', undefined, { timeout: 4000 }),
    ).toHaveTextContent('boom failure')
    for (const key of ['overview', 'bills', 'transactions', 'staged-attachments']) {
      const calls = invalidate.mock.calls.filter(
        ([filters]) => filters?.queryKey?.[0] === key,
      )
      expect(calls, key).toHaveLength(1)
    }

    await user.click(screen.getByRole('button', { name: '查看詳情' }))
    const dialog = await screen.findByRole('dialog')
    for (const text of [
      'Run ID',
      '擷取',
      'mystery-stage',
      'mails: 4, pdfs: 3',
      'mail timeout',
      'boom failure',
    ]) {
      expect(within(dialog).getByText(text)).toBeInTheDocument()
    }
    // 空的 counts / errors 欄位顯示 '-'。
    expect(within(dialog).getAllByText('-').length).toBeGreaterThanOrEqual(2)
  })

  it('renders history rows, run detail, and pagination', async () => {
    const user = userEvent.setup()
    setupMocks({ runs: [SUCCEEDED_RUN, CANCELLED_RUN], totalPages: 2 })
    renderWithProviders(<OperationsPage />)

    const successRow = (await screen.findByText('成功')).closest('tr')!
    const cancelRow = screen.getByText('已取消').closest('tr')!
    for (const text of ['全部', '2026-05', '3 / 1', '1m 30s', 'manual']) {
      expect(within(successRow).getByText(text)).toBeInTheDocument()
    }
    expect(within(cancelRow).getByText('2026')).toBeInTheDocument()
    expect(within(cancelRow).getAllByText('-').length).toBeGreaterThanOrEqual(2)
    expect(
      screen.getByText('僅手動觸發紀錄；scheduler 自動排程結果請查看 logs'),
    ).toBeInTheDocument()

    await user.click(within(successRow).getByRole('button'))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('h-success')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    })

    expect(screen.getByRole('button', { name: '上一頁' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: '下一頁' }))
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/pipeline/runs',
        { page: 2, page_size: 20 },
        expect.anything(),
      )
    })
    await user.click(await screen.findByRole('button', { name: '上一頁' }))
    expect(await screen.findByText('1 / 2')).toBeInTheDocument()
  })

  it('keeps the elapsed timer ticking while a run stays active', async () => {
    const scenario = activeScenario(new Date(Date.now() - 1000).toISOString())
    setupMocks({ runs: [scenario], detail: scenario })
    renderWithProviders(<OperationsPage />)

    const first = (await screen.findByText(/^已過 \d+s$/)).textContent
    await waitFor(
      () => expect(screen.getByText(/^已過/).textContent).not.toBe(first),
      { timeout: 4000 },
    )
  })

  it('backs off polling as a run gets older', () => {
    const ago = (ms: number) => new Date(Date.now() - ms).toISOString()
    expect(pollInterval(null, 1_000)).toBe(1_000)
    expect(pollInterval(ago(2_000), 1_000)).toBe(1_000)
    expect(pollInterval(ago(120_000), 1_000)).toBe(5_000)
    expect(pollInterval(ago(360_000), 1_000)).toBe(15_000)
  })
})
