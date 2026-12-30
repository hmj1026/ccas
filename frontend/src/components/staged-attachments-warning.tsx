/**
 * StagedAttachmentsWarning -- 呈現需要注意的帳單附件，並支援忽略、還原與單筆重試。
 *
 * 顯示需要操作的 staged attachment 狀態，包含永久失效連結、未設定的
 * FUBON 登入憑證、解密失敗、解析失敗、需人工確認與下載失敗；已忽略或
 * 已被同期帳單取代的項目另列收合顯示。空結果時不渲染，避免干擾介面。
 */
import { useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, ChevronDown, ChevronUp } from 'lucide-react'
import { Link } from 'react-router'
import { Button } from '@/components/ui/button'
import { apiGet, apiPost, isApiError } from '@/lib/api-client'
import type {
  ApiResponse,
  PaginatedResponse,
  PipelineTriggerData,
  StagedAttachmentBulkResult,
  StagedAttachmentItem,
  StagedAttachmentStatus,
} from '@/lib/types'
import { formatDate } from '@/lib/utils'

const WARN_STATUSES = [
  'fetch_expired',
  'fetch_credentials_missing',
  'decrypt_failed',
  'failed',
  'parse_failed',
  'manual_review_needed',
] as const satisfies readonly StagedAttachmentStatus[]

type WarnStatus = (typeof WARN_STATUSES)[number]

const STATUS_BADGE: Record<
  WarnStatus,
  { readonly label: string; readonly className: string }
> = {
  fetch_expired: {
    label: '連結已失效',
    className: 'bg-orange-100 text-orange-700 border-orange-300',
  },
  fetch_credentials_missing: {
    label: '未設定 FUBON 登入資料',
    className: 'bg-blue-100 text-blue-700 border-blue-300',
  },
  decrypt_failed: {
    label: '解密失敗',
    className: 'bg-red-100 text-red-700 border-red-300',
  },
  failed: {
    label: '下載失敗',
    className: 'bg-red-100 text-red-700 border-red-300',
  },
  parse_failed: {
    label: '解析失敗',
    className: 'bg-yellow-100 text-yellow-700 border-yellow-300',
  },
  manual_review_needed: {
    label: '需人工確認',
    className: 'bg-amber-100 text-amber-700 border-amber-300',
  },
}

const NEUTRAL_BADGE_CLASS =
  'rounded border border-border bg-muted px-2 py-0.5 text-xs text-muted-foreground'

function extractErrorText(error: unknown, fallback: string): string {
  if (isApiError(error) || error instanceof Error) {
    return error.message || fallback
  }
  return fallback
}

function renderStatusHint(item: StagedAttachmentItem): ReactNode {
  const mailDate = new Date(item.message_date)
  const year = mailDate.getFullYear()
  const month = mailDate.getMonth() + 1

  switch (item.status) {
    case 'fetch_expired':
      return '下載連結已一次性使用過期，無法再自動抓取（此為正常現象，可從銀行網銀補下載後手動匯入）'
    case 'fetch_credentials_missing':
      if (item.outside_lookback) {
        return (
          <>
            請至「
            <Link
              to="/setup/login-credentials"
              className="underline hover:text-orange-900 dark:hover:text-orange-100"
            >
              設定 → 登入憑證
            </Link>
            」設定 FUBON_NATIONAL_ID 與
            FUBON_ROC_BIRTHDAY。這封信已超出匯入回溯期，一般匯入不會再處理；設定完成後請按「重試」，或到
            <Link
              to="/operations"
              className="underline hover:text-orange-900 dark:hover:text-orange-100"
            >
              操作中心
            </Link>
            指定 {year} 年 {month} 月執行匯入
          </>
        )
      }
      return (
        <>
          請至「
          <Link
            to="/setup/login-credentials"
            className="underline hover:text-orange-900 dark:hover:text-orange-100"
          >
            設定 → 登入憑證
          </Link>
          」設定 FUBON_NATIONAL_ID 與 FUBON_ROC_BIRTHDAY；設定完成後，下一次
          Ingestion 會自動重試
        </>
      )
    case 'decrypt_failed':
      return (
        <>
          PDF 解密失敗，請至「
          <Link
            to="/setup/secrets"
            className="underline hover:text-orange-900 dark:hover:text-orange-100"
          >
            設定 → PDF 密碼
          </Link>
          」確認或補充密碼
        </>
      )
    case 'failed':
      if (item.outside_lookback) {
        return (
          <>
            系統嘗試下載失敗，請檢查憑證或網路。這封信已超出匯入回溯期，一般匯入不會再處理；請按「重試」，或到
            <Link
              to="/operations"
              className="underline hover:text-orange-900 dark:hover:text-orange-100"
            >
              操作中心
            </Link>
            指定 {year} 年 {month} 月執行匯入
          </>
        )
      }
      return '系統嘗試下載失敗，請檢查憑證或網路；下一次匯入會自動重試，也可以按「重試」只重新下載這一筆'
    case 'parse_failed':
      return 'PDF 解析失敗，請確認檔案格式或建立 parser issue'
    case 'manual_review_needed':
      return '帳單解析結果需人工確認，請查看錯誤原因與操作中心紀錄'
    default:
      return undefined
  }
}

function isWarnStatus(status: StagedAttachmentStatus): status is WarnStatus {
  return (WARN_STATUSES as readonly StagedAttachmentStatus[]).includes(status)
}

export function StagedAttachmentsWarning() {
  const queryClient = useQueryClient()
  const [expanded, setExpanded] = useState(false)
  const [handledExpanded, setHandledExpanded] = useState(false)
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set())
  const [bulkError, setBulkError] = useState<string | null>(null)
  const [retriedIds, setRetriedIds] = useState<ReadonlySet<number>>(new Set())
  const [retryErrors, setRetryErrors] = useState<ReadonlyMap<number, string>>(
    new Map(),
  )

  const { data, isLoading } = useQuery({
    queryKey: ['staged-attachments', WARN_STATUSES],
    queryFn: ({ signal }) =>
      apiGet<PaginatedResponse<StagedAttachmentItem>>(
        '/api/staged-attachments',
        {
          status: WARN_STATUSES.join(','),
          page_size: 100,
        },
        { signal },
      ),
  })

  const ignoreMutation = useMutation({
    mutationFn: (ids: readonly number[]) =>
      apiPost<ApiResponse<StagedAttachmentBulkResult>>(
        '/api/staged-attachments/ignore',
        { ids },
      ),
    onSuccess: () => {
      setBulkError(null)
      setSelected(new Set())
      void queryClient.invalidateQueries({ queryKey: ['staged-attachments'] })
    },
    onError: (error) => {
      setBulkError(extractErrorText(error, '忽略失敗，請稍後再試'))
    },
  })

  const restoreMutation = useMutation({
    mutationFn: (ids: readonly number[]) =>
      apiPost<ApiResponse<StagedAttachmentBulkResult>>(
        '/api/staged-attachments/restore',
        { ids },
      ),
    onSuccess: () => {
      setBulkError(null)
      setSelected(new Set())
      void queryClient.invalidateQueries({ queryKey: ['staged-attachments'] })
    },
    onError: (error) => {
      setBulkError(extractErrorText(error, '還原失敗，請稍後再試'))
    },
  })

  const retryMutation = useMutation({
    mutationFn: (id: number) =>
      apiPost<ApiResponse<PipelineTriggerData>>(
        `/api/staged-attachments/${id}/retry`,
        {},
      ),
    onSuccess: (_result, id) => {
      setRetriedIds((prev) => new Set(prev).add(id))
      setRetryErrors((prev) => {
        const next = new Map(prev)
        next.delete(id)
        return next
      })
      void queryClient.invalidateQueries({ queryKey: ['staged-attachments'] })
      void queryClient.invalidateQueries({ queryKey: ['pipeline-runs'] })
    },
    onError: (error, id) => {
      setRetriedIds((prev) => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
      setRetryErrors((prev) => {
        const next = new Map(prev)
        next.set(id, extractErrorText(error, '重試失敗，請稍後再試'))
        return next
      })
    },
  })

  if (isLoading || !data) return null
  if (data.data.length === 0) return null

  const active = data.data.filter(
    (item) => item.attention === 'active' || item.attention == null,
  )
  const handled = data.data.filter(
    (item) => item.attention === 'ignored' || item.attention === 'superseded',
  )
  const ignoredItems = handled.filter((item) => item.attention === 'ignored')

  const validIds = new Set(data.data.map((item) => item.id))
  const selectedIds = new Set([...selected].filter((id) => validIds.has(id)))
  const selectedActiveIds = active
    .filter((item) => selectedIds.has(item.id))
    .map((item) => item.id)
  const selectedIgnoredIds = ignoredItems
    .filter((item) => selectedIds.has(item.id))
    .map((item) => item.id)

  const toggleItem = (id: number) => {
    setSelected((prev) => {
      const next = new Set([...prev].filter((itemId) => validIds.has(itemId)))
      if (next.has(id)) {
        next.delete(id)
      } else {
        next.add(id)
      }
      return next
    })
  }

  const toggleAllActive = () => {
    const allSelected =
      active.length > 0 && selectedActiveIds.length === active.length
    setSelected((prev) => {
      const next = new Set([...prev].filter((itemId) => validIds.has(itemId)))
      for (const item of active) {
        if (allSelected) {
          next.delete(item.id)
        } else {
          next.add(item.id)
        }
      }
      return next
    })
  }

  const totalCount = data.pagination?.total ?? data.data.length
  const hasMore = totalCount > data.data.length
  const countsByStatus = active.reduce<
    Partial<Record<StagedAttachmentStatus, number>>
  >((acc, item) => {
    acc[item.status] = (acc[item.status] ?? 0) + 1
    return acc
  }, {})

  const isNeutral = active.length === 0
  const bulkPending = ignoreMutation.isPending || restoreMutation.isPending

  const renderHandledRows = () => (
    <div className="space-y-2">
      {selectedIgnoredIds.length > 0 && (
        <div className="flex items-center justify-end gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={bulkPending}
            onClick={() => restoreMutation.mutate(selectedIgnoredIds)}
          >
            還原所選（{selectedIgnoredIds.length}）
          </Button>
        </div>
      )}
      {handled.map((item) => {
        const badge = isWarnStatus(item.status)
          ? STATUS_BADGE[item.status]
          : undefined
        const isIgnored = item.attention === 'ignored'
        return (
          <article
            key={item.id}
            className="rounded border border-border bg-card p-3 text-sm"
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                {isIgnored && (
                  <input
                    type="checkbox"
                    aria-label={`選取 ${item.original_filename}`}
                    checked={selectedIds.has(item.id)}
                    onChange={() => toggleItem(item.id)}
                    className="size-4 accent-primary"
                  />
                )}
                <span className="font-medium">
                  {item.bank_name ?? item.bank_code}
                </span>
                <span className="text-xs text-muted-foreground">
                  {formatDate(item.message_date)}
                </span>
              </div>
              <div className="flex items-center gap-1.5">
                {badge && (
                  <span
                    className={`rounded border px-2 py-0.5 text-xs ${badge.className}`}
                  >
                    {badge.label}
                  </span>
                )}
                <span className={NEUTRAL_BADGE_CLASS}>
                  {isIgnored ? '已忽略' : '已被取代'}
                </span>
                {isIgnored && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={bulkPending}
                    onClick={() => restoreMutation.mutate([item.id])}
                  >
                    還原
                  </Button>
                )}
              </div>
            </div>
            <p className="mt-1 text-xs text-muted-foreground">
              {item.original_filename}
            </p>
            {!isIgnored && item.superseded_by && (
              <p className="mt-1 text-xs text-muted-foreground">
                已由 {item.superseded_by.billing_month} 帳單取代，不需處理
              </p>
            )}
          </article>
        )
      })}
    </div>
  )

  return (
    <div
      className={
        isNeutral
          ? 'rounded-lg border border-border bg-muted/30 p-4'
          : 'rounded-lg border border-orange-300 bg-orange-500/10 p-4 dark:border-orange-500/40'
      }
    >
      <button
        type="button"
        className="flex w-full items-center justify-between gap-3"
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
        aria-controls="staged-attachments-panel"
      >
        <div
          className={
            isNeutral
              ? 'flex items-center gap-2 text-sm font-medium text-muted-foreground'
              : 'flex items-center gap-2 text-sm font-medium text-orange-900 dark:text-orange-200'
          }
        >
          {isNeutral ? (
            <span>已忽略或已被取代的附件（{handled.length} 筆）</span>
          ) : (
            <>
              <AlertTriangle className="size-4" />
              <span>需要注意的附件（{active.length} 筆）</span>
              <span className="text-xs text-orange-700 dark:text-orange-300">
                {WARN_STATUSES.filter((s) => countsByStatus[s])
                  .map((s) => `${STATUS_BADGE[s].label} ${countsByStatus[s]}`)
                  .join('・')}
              </span>
            </>
          )}
        </div>
        {expanded ? (
          <ChevronUp
            className={
              isNeutral
                ? 'size-4 text-muted-foreground'
                : 'size-4 text-orange-700 dark:text-orange-300'
            }
          />
        ) : (
          <ChevronDown
            className={
              isNeutral
                ? 'size-4 text-muted-foreground'
                : 'size-4 text-orange-700 dark:text-orange-300'
            }
          />
        )}
      </button>

      {/* Panel is always present so the button's aria-controls always resolves
          to a real node; the hidden attribute is the sole visibility mechanism
          (no inner expanded guard, so [hidden] alone governs the panel). */}
      <div
        id="staged-attachments-panel"
        hidden={!expanded}
        className="mt-3 space-y-2"
      >
        {bulkError && (
          <p role="alert" className="text-xs text-destructive">
            {bulkError}
          </p>
        )}

        {hasMore && (
          <p className="text-xs text-muted-foreground">
            僅顯示 100 筆（共 {totalCount} 筆），待處理項目優先
          </p>
        )}

        {active.length > 0 && selectedActiveIds.length > 0 && (
          <div className="flex items-center justify-between gap-2 rounded border border-orange-200 bg-card px-3 py-2 text-xs dark:border-orange-500/30">
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={selectedActiveIds.length === active.length}
                onChange={toggleAllActive}
                className="size-4 accent-primary"
              />
              <span>全選</span>
            </label>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={bulkPending}
              onClick={() => ignoreMutation.mutate(selectedActiveIds)}
            >
              忽略所選（{selectedActiveIds.length}）
            </Button>
          </div>
        )}

        {active.map((item) => {
          const badge = isWarnStatus(item.status)
            ? STATUS_BADGE[item.status]
            : undefined
          const hint = isWarnStatus(item.status)
            ? renderStatusHint(item)
            : undefined
          const retryError = retryErrors.get(item.id)
          const wasRetried = retriedIds.has(item.id)
          return (
            <article
              key={item.id}
              className="rounded border border-orange-200 bg-card p-3 text-sm dark:border-orange-500/30"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    aria-label={`選取 ${item.original_filename}`}
                    checked={selectedIds.has(item.id)}
                    onChange={() => toggleItem(item.id)}
                    className="size-4 accent-primary"
                  />
                  <span className="font-medium">
                    {item.bank_name ?? item.bank_code}
                  </span>
                  <span className="text-xs text-muted-foreground">
                    {formatDate(item.message_date)}
                  </span>
                </div>
                <div className="flex items-center gap-1.5">
                  {badge && (
                    <span
                      className={`rounded border px-2 py-0.5 text-xs ${badge.className}`}
                    >
                      {badge.label}
                    </span>
                  )}
                  {item.retryable && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={retryMutation.isPending}
                      onClick={() => retryMutation.mutate(item.id)}
                    >
                      重試
                    </Button>
                  )}
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={bulkPending}
                    onClick={() => ignoreMutation.mutate([item.id])}
                  >
                    忽略
                  </Button>
                </div>
              </div>
              <p className="mt-1 text-xs text-muted-foreground">
                {item.original_filename}
              </p>
              {hint && (
                <p className="mt-1 text-xs text-orange-700 dark:text-orange-300">
                  {hint}
                </p>
              )}
              {item.error_reason && (
                <p className="mt-1 break-all text-xs text-muted-foreground">
                  {item.error_reason}
                </p>
              )}
              {wasRetried && (
                <p className="mt-1 text-xs text-muted-foreground">
                  已排入重試，可到
                  <Link to="/operations" className="underline">
                    操作中心
                  </Link>
                  查看進度
                </p>
              )}
              {retryError && (
                <p role="alert" className="mt-1 text-xs text-destructive">
                  {retryError}
                </p>
              )}
            </article>
          )
        })}

        {isNeutral
          ? renderHandledRows()
          : handled.length > 0 && (
              <div className="space-y-2 pt-1">
                <button
                  type="button"
                  className="flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
                  aria-expanded={handledExpanded}
                  onClick={() => setHandledExpanded((v) => !v)}
                >
                  {handledExpanded ? (
                    <ChevronUp className="size-3.5" />
                  ) : (
                    <ChevronDown className="size-3.5" />
                  )}
                  <span>已忽略或已被取代（{handled.length} 筆）</span>
                </button>
                {handledExpanded && renderHandledRows()}
              </div>
            )}
      </div>
    </div>
  )
}
