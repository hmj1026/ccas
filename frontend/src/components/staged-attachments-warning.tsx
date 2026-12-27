/**
 * StagedAttachmentsWarning -- 呈現需要注意的帳單附件。
 *
 * 顯示需要操作的 staged attachment 狀態，包含永久失效連結、未設定的
 * FUBON 登入憑證、解密失敗、解析失敗、需人工確認與下載失敗。
 * 空結果時不渲染，避免干擾介面。
 */
import { useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, ChevronDown, ChevronUp } from 'lucide-react'
import { Link } from 'react-router'
import { apiGet } from '@/lib/api-client'
import type {
  PaginatedResponse,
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

function renderStatusHint(status: WarnStatus): ReactNode {
  switch (status) {
    case 'fetch_expired':
      return '下載連結已一次性使用過期，無法再自動抓取（此為正常現象，可從銀行網銀補下載後手動匯入）'
    case 'fetch_credentials_missing':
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
      return '系統嘗試下載失敗，請檢查憑證或網路'
    case 'parse_failed':
      return 'PDF 解析失敗，請確認檔案格式或建立 parser issue'
    case 'manual_review_needed':
      return '帳單解析結果需人工確認，請查看錯誤原因與操作中心紀錄'
  }
}

function isWarnStatus(status: StagedAttachmentStatus): status is WarnStatus {
  return (WARN_STATUSES as readonly StagedAttachmentStatus[]).includes(status)
}

export function StagedAttachmentsWarning() {
  const [expanded, setExpanded] = useState(false)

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

  if (isLoading || !data) return null
  if (data.data.length === 0) return null

  const totalCount = data.pagination?.total ?? data.data.length

  const countsByStatus = data.data.reduce<
    Partial<Record<StagedAttachmentStatus, number>>
  >((acc, item) => {
    acc[item.status] = (acc[item.status] ?? 0) + 1
    return acc
  }, {})

  return (
    <div className="rounded-lg border border-orange-300 bg-orange-500/10 p-4 dark:border-orange-500/40">
      <button
        type="button"
        className="flex w-full items-center justify-between gap-3"
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
        aria-controls="staged-attachments-panel"
      >
        <div className="flex items-center gap-2 text-sm font-medium text-orange-900 dark:text-orange-200">
          <AlertTriangle className="size-4" />
          <span>需要注意的附件（{totalCount} 筆）</span>
          <span className="text-xs text-orange-700 dark:text-orange-300">
            {WARN_STATUSES.filter((s) => countsByStatus[s])
              .map((s) => `${STATUS_BADGE[s].label} ${countsByStatus[s]}`)
              .join('・')}
          </span>
        </div>
        {expanded ? (
          <ChevronUp className="size-4 text-orange-700 dark:text-orange-300" />
        ) : (
          <ChevronDown className="size-4 text-orange-700 dark:text-orange-300" />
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
        {data.data.map((item) => {
          const badge = isWarnStatus(item.status)
            ? STATUS_BADGE[item.status]
            : undefined
          const hint = isWarnStatus(item.status)
            ? renderStatusHint(item.status)
            : undefined
          return (
            <div
              key={item.id}
              className="rounded border border-orange-200 bg-card p-3 text-sm dark:border-orange-500/30"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="font-medium">
                    {item.bank_name ?? item.bank_code}
                  </span>
                  <span className="text-xs text-muted-foreground">
                    {formatDate(item.message_date)}
                  </span>
                </div>
                {badge && (
                  <span
                    className={`rounded border px-2 py-0.5 text-xs ${badge.className}`}
                  >
                    {badge.label}
                  </span>
                )}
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
            </div>
          )
        })}
      </div>
    </div>
  )
}
