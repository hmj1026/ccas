/**
 * Pipeline 歷史執行紀錄表格、分頁控制與執行詳情對話框。
 */
import { ChevronLeft, ChevronRight, Info } from 'lucide-react'
import type { PipelineRunStatus, PipelineRunSummary } from '@/lib/types'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import {
  formatDateTime,
  formatDurationMs,
  formatEntryCounts,
  formatEntryErrors,
  formatPeriod,
  formatRunDuration,
  formatStageCounts,
  stageLabel,
  STATUS_LABELS,
} from './helpers'

export function HistoryBanner() {
  return (
    <div className="mb-3 flex items-center justify-between gap-2 rounded-md border border-blue-600/30 bg-blue-600/10 px-3 py-2 text-sm text-blue-800 dark:text-blue-200">
      <span>僅手動觸發紀錄；scheduler 自動排程結果請查看 logs</span>
      <Tooltip>
        <TooltipTrigger
          className="inline-flex size-7 items-center justify-center rounded-md hover:bg-blue-600/10"
          aria-label="scheduler 歷史說明"
        >
          <Info className="size-4" />
        </TooltipTrigger>
        <TooltipContent>
          scheduler 路徑刻意走 NoopProgressReporter，不寫入 pipeline_runs。
        </TooltipContent>
      </Tooltip>
    </div>
  )
}

export function HistoryTable({
  runs,
  page,
  totalPages,
  onPageChange,
}: {
  readonly runs: readonly PipelineRunSummary[]
  readonly page: number
  readonly totalPages: number
  readonly onPageChange: (nextPage: number) => void
}) {
  if (runs.length === 0) {
    return (
      <div className="rounded-md border border-dashed border-border bg-muted/30 p-6 text-sm text-muted-foreground">
        尚無手動觸發紀錄
      </div>
    )
  }

  return (
    <div className="space-y-3">
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="border-b border-border text-left text-xs text-muted-foreground">
            <tr>
              <th className="py-2 pr-3 font-medium">時間</th>
              <th className="py-2 pr-3 font-medium">銀行</th>
              <th className="py-2 pr-3 font-medium">期別</th>
              <th className="py-2 pr-3 font-medium">狀態</th>
              <th className="py-2 pr-3 font-medium">階段筆數</th>
              <th className="py-2 pr-3 font-medium">耗時</th>
              <th className="py-2 pr-3 font-medium">觸發者</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {runs.map((run) => (
              <tr key={run.id}>
                <td className="py-2 pr-3">
                  <RunDetailDialog run={run} />
                </td>
                <td className="py-2 pr-3">{run.params.bank_code ?? '全部'}</td>
                <td className="py-2 pr-3">{formatPeriod(run.params)}</td>
                <td className="py-2 pr-3">
                  <StatusBadge status={run.status} />
                </td>
                <td className="py-2 pr-3">{formatStageCounts(run)}</td>
                <td className="py-2 pr-3">{formatRunDuration(run)}</td>
                <td className="py-2 pr-3">{run.triggered_by}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {totalPages > 1 ? (
        <div className="flex items-center justify-end gap-2 text-sm">
          <Button
            variant="outline"
            size="sm"
            disabled={page <= 1}
            onClick={() => onPageChange(page - 1)}
            aria-label="上一頁"
          >
            <ChevronLeft className="size-4" />
          </Button>
          <span>
            {page} / {totalPages}
          </span>
          <Button
            variant="outline"
            size="sm"
            disabled={page >= totalPages}
            onClick={() => onPageChange(page + 1)}
            aria-label="下一頁"
          >
            <ChevronRight className="size-4" />
          </Button>
        </div>
      ) : null}
    </div>
  )
}

function RunDetailDialog({ run }: { readonly run: PipelineRunSummary }) {
  return (
    <Dialog>
      <DialogTrigger className="text-left text-primary underline-offset-4 hover:underline">
        {formatDateTime(run.created_at)}
      </DialogTrigger>
      <DialogContent className="sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>執行詳情</DialogTitle>
        </DialogHeader>
        <RunDetailContent run={run} />
      </DialogContent>
    </Dialog>
  )
}

export function RunDetailContent({ run }: { readonly run: PipelineRunSummary }) {
  return (
    <div className="space-y-4">
      <div className="grid gap-2 text-sm sm:grid-cols-2">
        <DetailRow label="Run ID" value={run.id} />
        <DetailRow label="Job ID" value={run.job_id} />
        <DetailRow label="狀態" value={STATUS_LABELS[run.status]} />
        <DetailRow label="觸發者" value={run.triggered_by} />
      </div>
      <table className="w-full text-sm">
        <thead className="border-b border-border text-left text-xs text-muted-foreground">
          <tr>
            <th className="py-2 pr-3 font-medium">階段</th>
            <th className="py-2 pr-3 font-medium">成功</th>
            <th className="py-2 pr-3 font-medium">失敗</th>
            <th className="py-2 pr-3 font-medium">耗時</th>
            <th className="py-2 pr-3 font-medium">明細</th>
            <th className="py-2 font-medium">錯誤</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {run.stage_summary.map((entry) => (
            <tr key={entry.stage} className="align-top">
              <td className="py-2 pr-3">{stageLabel(entry.stage)}</td>
              <td className="py-2 pr-3">{entry.ok}</td>
              <td className="py-2 pr-3">{entry.fail}</td>
              <td className="py-2 pr-3">{formatDurationMs(entry.elapsed_ms)}</td>
              <td className="max-w-48 py-2 pr-3 text-xs text-muted-foreground">
                {formatEntryCounts(entry.counts)}
              </td>
              <td className="max-w-56 py-2 text-xs text-destructive">
                {formatEntryErrors(entry.errors)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {run.error_message ? (
        <p className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
          {run.error_message}
        </p>
      ) : null}
    </div>
  )
}

function DetailRow({
  label,
  value,
}: {
  readonly label: string
  readonly value: string
}) {
  return (
    <div>
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="break-all font-mono text-xs">{value}</p>
    </div>
  )
}

export function StatusBadge({ status }: { readonly status: PipelineRunStatus }) {
  const variant =
    status === 'succeeded'
      ? 'success'
      : status === 'failed'
        ? 'destructive'
        : status === 'running'
          ? 'info'
          : 'outline'

  return <Badge variant={variant}>{STATUS_LABELS[status]}</Badge>
}
