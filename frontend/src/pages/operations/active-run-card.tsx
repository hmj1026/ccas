/**
 * 進行中 / 最近追蹤的 Pipeline 執行進度卡片。
 *
 * 當執行狀態結束（含 `failed`）時仍保留卡片呈現最終狀態與錯誤詳情對話框，
 * 讓使用者可直接查看失敗原因，不因輪詢結束而瞬間消失。
 */
import { CheckCircle2, Circle, LoaderCircle } from 'lucide-react'
import { useEffect, useState } from 'react'
import type { PipelineRunDetail, PipelineStage } from '@/lib/types'
import { Progress } from '@/components/ui/progress'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import {
  formatDuration,
  isActiveStatus,
  isKnownStage,
  STAGE_LABELS,
  STAGES,
  STATUS_LABELS,
} from './helpers'
import { RunDetailContent, StatusBadge } from './history-table'

export function ActiveRunCard({ run }: { readonly run: PipelineRunDetail }) {
  const active = isActiveStatus(run.status)
  const elapsedSeconds = useElapsedSeconds(
    run.started_at,
    run.completed_at,
    active,
  )
  const processed = run.current_stage_processed
  const total = run.current_stage_total
  const progress = total > 0 ? Math.round((processed / total) * 100) : 0
  const currentStage = isKnownStage(run.current_stage) ? run.current_stage : null

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <StatusBadge status={run.status} />
          <span className="text-sm text-muted-foreground">
            {run.params.bank_code ?? '全部銀行'}
          </span>
        </div>
        <span className="text-sm text-muted-foreground">
          已過 {formatDuration(elapsedSeconds)}
        </span>
      </div>

      <ol className="grid grid-cols-5 gap-2" aria-label="pipeline 階段">
        {STAGES.map((stage) => (
          <StageStep key={stage} stage={stage} run={run} />
        ))}
      </ol>

      <div className="space-y-2">
        <div className="flex justify-between text-sm">
          <span>{currentStage ? STAGE_LABELS[currentStage] : '等待中'}</span>
          <span>
            {currentStage ? STAGE_LABELS[currentStage] : STATUS_LABELS.queued}{' '}
            {processed} / {total} ({progress}%)
          </span>
        </div>
        <Progress value={progress} />
      </div>

      {run.status === 'failed' && run.error_message ? (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          <span>{run.error_message}</span>
          <Dialog>
            <DialogTrigger className="font-medium underline underline-offset-4">
              查看詳情
            </DialogTrigger>
            <DialogContent className="sm:max-w-2xl">
              <DialogHeader>
                <DialogTitle>執行詳情</DialogTitle>
              </DialogHeader>
              <RunDetailContent run={run} />
            </DialogContent>
          </Dialog>
        </div>
      ) : null}
    </div>
  )
}

function StageStep({
  stage,
  run,
}: {
  readonly stage: PipelineStage
  readonly run: PipelineRunDetail
}) {
  const done = run.stage_summary.some((entry) => entry.stage === stage)
  const active = run.current_stage === stage && isActiveStatus(run.status)

  return (
    <li className="flex min-w-0 flex-col items-center gap-1 rounded-md border border-border px-2 py-3 text-center">
      {done ? (
        <CheckCircle2 className="size-4 text-green-600" />
      ) : active ? (
        <LoaderCircle className="size-4 animate-spin text-blue-600" />
      ) : (
        <Circle className="size-4 text-muted-foreground" />
      )}
      <span className="max-w-full truncate text-xs">{STAGE_LABELS[stage]}</span>
    </li>
  )
}

function useElapsedSeconds(
  startedAt: string | null,
  completedAt: string | null,
  enabled: boolean,
): number {
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    if (!enabled) return undefined
    const id = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(id)
  }, [enabled])

  if (!startedAt) return 0
  const endMs = !enabled && completedAt ? new Date(completedAt).getTime() : now
  return Math.max(
    0,
    Math.floor((endMs - new Date(startedAt).getTime()) / 1000),
  )
}
