/**
 * Pipeline 操作中心頁面。
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, History, Play } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { apiGet, apiPost } from '@/lib/api-client'
import { useBanksQuery } from '@/hooks/use-reference-data'
import type {
  ApiResponse,
  PaginatedResponse,
  PipelineRunDetail,
  PipelineRunSummary,
  PipelineTriggerData,
  PipelineTriggerRequest,
} from '@/lib/types'
import { ErrorState, LoadingState } from '@/components/shared/states'
import { ActiveRunCard } from './operations/active-run-card'
import {
  COMPLETED_RUN_INVALIDATION_KEYS,
  HISTORY_PAGE_SIZE,
  isActiveStatus,
  pollInterval,
  STAGES,
} from './operations/helpers'
import { HistoryBanner, HistoryTable } from './operations/history-table'
import { TriggerForm } from './operations/trigger-form'

function OperationsPage() {
  const activeRunRef = useRef<HTMLElement>(null)
  const observedActiveRunIdsRef = useRef<Set<string>>(new Set())
  const invalidatedRunsRef = useRef<Set<string>>(new Set())
  const [submitError, setSubmitError] = useState('')
  const [page, setPage] = useState(1)
  const [trackedRunId, setTrackedRunId] = useState<string | null>(null)
  const queryClient = useQueryClient()

  const banksQuery = useBanksQuery()

  const runsQuery = useQuery({
    queryKey: ['pipeline-runs', page],
    queryFn: ({ signal }) =>
      apiGet<PaginatedResponse<PipelineRunSummary>>(
        '/api/pipeline/runs',
        page > 1 ? { page, page_size: HISTORY_PAGE_SIZE } : undefined,
        { signal },
      ),
    staleTime: 30_000,
    refetchInterval: (query) => {
      const active = query.state.data?.data.find((run) =>
        isActiveStatus(run.status),
      )
      return active ? pollInterval(active.started_at, 3_000) : false
    },
    refetchIntervalInBackground: false,
  })

  const runningRunId =
    runsQuery.data?.data.find((run) => isActiveStatus(run.status))?.id ?? null

  // 追蹤最新進行中 run：run 結束（包含 failed）後保留顯示卡片，
  // 讓使用者能看見失敗訊息與「查看詳情」對話框。
  if (runningRunId && runningRunId !== trackedRunId) {
    setTrackedRunId(runningRunId)
  }
  const displayRunId = runningRunId ?? trackedRunId

  const activeRunQuery = useQuery({
    queryKey: ['pipeline-runs', 'detail', displayRunId],
    enabled: Boolean(displayRunId),
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<PipelineRunDetail>>(
        `/api/pipeline/runs/${displayRunId}`,
        undefined,
        { signal },
      ),
    refetchInterval: (query) => {
      const run = query.state.data?.data
      return run && isActiveStatus(run.status)
        ? pollInterval(run.started_at, 1_000)
        : false
    },
    refetchIntervalInBackground: false,
  })

  const activeRun = activeRunQuery.data?.data ?? null

  // 監測追蹤中的 pipeline 從執行態進入終止態，統一失效財務與待處理附件快取。
  useEffect(() => {
    if (!activeRun) return
    if (isActiveStatus(activeRun.status)) {
      observedActiveRunIdsRef.current.add(activeRun.id)
      return
    }
    if (!observedActiveRunIdsRef.current.has(activeRun.id)) return
    const completionKey = `${activeRun.id}:${activeRun.status}`
    if (invalidatedRunsRef.current.has(completionKey)) return
    invalidatedRunsRef.current.add(completionKey)
    for (const queryKey of COMPLETED_RUN_INVALIDATION_KEYS) {
      void queryClient.invalidateQueries({ queryKey })
    }
  }, [activeRun, queryClient])

  const triggerMutation = useMutation({
    mutationFn: (payload: PipelineTriggerRequest) =>
      apiPost<ApiResponse<PipelineTriggerData>>(
        '/api/pipeline/trigger',
        payload,
      ),
    onSuccess: async (resp) => {
      observedActiveRunIdsRef.current.add(resp.data.run_id)
      setTrackedRunId(resp.data.run_id)
      setPage(1)
      await queryClient.invalidateQueries({ queryKey: ['pipeline-runs'] })
      activeRunRef.current?.scrollIntoView({
        behavior: 'smooth',
        block: 'start',
      })
    },
  })

  const runs = runsQuery.data?.data ?? []
  const totalPages = runsQuery.data?.pagination?.total_pages ?? 1

  return (
    <div className="space-y-6">
      <header>
        <h1 className="text-2xl font-bold">操作中心</h1>
      </header>

      <section className="grid gap-4 xl:grid-cols-[minmax(0,380px)_minmax(0,1fr)]">
        <Panel
          icon={<Play className="size-4 text-muted-foreground" />}
          title="觸發 pipeline"
        >
          <TriggerForm
            banks={banksQuery.data?.data ?? []}
            banksLoading={banksQuery.isLoading || banksQuery.isRefetching}
            banksError={
              banksQuery.isError ? (banksQuery.error as Error).message : ''
            }
            onRetryBanks={() => void banksQuery.refetch()}
            isPending={triggerMutation.isPending}
            error={submitError || triggerMutation.error?.message || ''}
            onSubmit={(payload) => {
              setSubmitError('')
              const fromIndex = payload.from_stage
                ? STAGES.indexOf(payload.from_stage)
                : 0
              const toIndex = payload.to_stage
                ? STAGES.indexOf(payload.to_stage)
                : STAGES.length - 1
              if (fromIndex > toIndex) {
                setSubmitError('from_stage 必須在 to_stage 之前或相同')
                return
              }
              triggerMutation.mutate(payload)
            }}
          />
        </Panel>

        <Panel
          ref={activeRunRef}
          icon={<Activity className="size-4 text-muted-foreground" />}
          title="進行中"
        >
          {activeRunQuery.isLoading && displayRunId ? (
            <LoadingState message="讀取執行狀態..." />
          ) : activeRunQuery.isError ? (
            <ErrorState
              message={(activeRunQuery.error as Error).message}
              onRetry={() => void activeRunQuery.refetch()}
              isRetrying={activeRunQuery.isRefetching}
            />
          ) : activeRun ? (
            <ActiveRunCard run={activeRun} />
          ) : (
            <div className="rounded-md border border-dashed border-border bg-muted/30 p-6 text-sm text-muted-foreground">
              尚無進行中的 pipeline
            </div>
          )}
        </Panel>
      </section>

      <Panel
        icon={<History className="size-4 text-muted-foreground" />}
        title="歷史紀錄"
      >
        <HistoryBanner />
        {runsQuery.isLoading ? (
          <LoadingState message="讀取歷史紀錄..." />
        ) : runsQuery.isError ? (
          <ErrorState
            message={(runsQuery.error as Error).message}
            onRetry={() => void runsQuery.refetch()}
            isRetrying={runsQuery.isRefetching}
          />
        ) : (
          <HistoryTable
            runs={runs}
            page={page}
            totalPages={totalPages}
            onPageChange={setPage}
          />
        )}
      </Panel>
    </div>
  )
}

function Panel({
  ref,
  icon,
  title,
  children,
}: {
  readonly ref?: React.Ref<HTMLElement>
  readonly icon: React.ReactNode
  readonly title: string
  readonly children: React.ReactNode
}) {
  return (
    <section ref={ref} className="rounded-lg border border-border bg-card p-4">
      <div className="mb-4 flex items-center gap-2">
        {icon}
        <h2 className="text-base font-semibold">{title}</h2>
      </div>
      {children}
    </section>
  )
}

export default OperationsPage
