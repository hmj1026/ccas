/**
 * Operations 頁面共用的常數、狀態判斷、輪詢退避與格式化函式。
 */
import type {
  PipelineRunStatus,
  PipelineRunSummary,
  PipelineStage,
  PipelineTriggerRequest,
} from '@/lib/types'

export const STAGES: readonly PipelineStage[] = [
  'ingest',
  'decrypt',
  'parse',
  'classify',
  'notify',
]

export const STAGE_LABELS: Record<PipelineStage, string> = {
  ingest: '擷取',
  decrypt: '解密',
  parse: '解析',
  classify: '分類',
  notify: '通知',
}

export const STATUS_LABELS: Record<PipelineRunStatus, string> = {
  queued: '排隊中',
  running: '執行中',
  succeeded: '成功',
  failed: '失敗',
  cancelled: '已取消',
}

export const HISTORY_PAGE_SIZE = 20

/** Pipeline 執行結束後須同步失效的前端資料快取 key 前綴清單。 */
export const COMPLETED_RUN_INVALIDATION_KEYS: readonly (readonly string[])[] = [
  ['pipeline-runs'],
  ['overview'],
  ['bills'],
  ['bill-transactions'],
  ['transactions'],
  ['analytics'],
  ['insights'],
  ['budgets'],
  ['staged-attachments'],
  ['reminders'],
]

/**
 * 輪詢退避策略：前 1 分鐘維持 baseMs，1–5 分鐘改為 5s，超過 5 分鐘降為 15s。
 */
export function pollInterval(startedAt: string | null, baseMs: number): number {
  const elapsedMs = startedAt
    ? Date.now() - new Date(startedAt).getTime()
    : 0
  if (elapsedMs < 60_000) return baseMs
  if (elapsedMs < 5 * 60_000) return 5_000
  return 15_000
}

export function isActiveStatus(status: PipelineRunStatus): boolean {
  return status === 'queued' || status === 'running'
}

export function isKnownStage(stage: string | null): stage is PipelineStage {
  return Boolean(stage && STAGES.includes(stage as PipelineStage))
}

/** 將階段代碼映射為中文標籤；若為未知階段則回退原始字串。 */
export function stageLabel(stage: PipelineStage | string): string {
  return isKnownStage(stage) ? STAGE_LABELS[stage] : stage
}

export function formatDateTime(value: string): string {
  return new Date(value).toLocaleString('zh-TW')
}

export function formatDuration(seconds: number): string {
  const minutes = Math.floor(seconds / 60)
  const remaining = seconds % 60
  return minutes > 0 ? `${minutes}m ${remaining}s` : `${remaining}s`
}

export function formatDurationMs(ms: number): string {
  return formatDuration(Math.round(ms / 1000))
}

export function formatRunDuration(run: PipelineRunSummary): string {
  if (!run.started_at || !run.completed_at) return '-'
  const seconds = Math.max(
    0,
    Math.round(
      (new Date(run.completed_at).getTime() - new Date(run.started_at).getTime()) /
        1000,
    ),
  )
  return formatDuration(seconds)
}

export function formatPeriod(params: PipelineTriggerRequest): string {
  if (params.year && params.month) {
    return `${params.year}-${String(params.month).padStart(2, '0')}`
  }
  if (params.year) return String(params.year)
  return '全部'
}

export function formatStageCounts(run: PipelineRunSummary): string {
  if (run.stage_summary.length === 0) return '-'
  const ok = run.stage_summary.reduce((sum, entry) => sum + entry.ok, 0)
  const fail = run.stage_summary.reduce((sum, entry) => sum + entry.fail, 0)
  return `${ok} / ${fail}`
}

export function formatEntryCounts(
  counts: Readonly<Record<string, number>> | undefined,
): string {
  if (!counts || Object.keys(counts).length === 0) return '-'
  return Object.entries(counts)
    .map(([name, value]) => `${name}: ${value}`)
    .join(', ')
}

export function formatEntryErrors(
  errors: readonly string[] | undefined,
): string {
  if (!errors || errors.length === 0) return '-'
  return errors.join('；')
}
