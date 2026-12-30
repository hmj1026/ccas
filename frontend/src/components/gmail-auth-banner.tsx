/**
 * 全域 Gmail 授權告警與 Testing 模式到期提醒橫幅。
 *
 * 掛載於 Layout 的 `<main>` 內、`<Outlet />` 之前；所有登入後頁面皆可見。
 */
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle } from 'lucide-react'
import { Link } from 'react-router'
import { fetchSystemStatus, SYSTEM_STATUS_QUERY_KEY } from '@/lib/system-status'

const PERMANENT_ERROR_CODES = new Set(['invalid_grant', 'token_invalid'])

function formatDateTime(value: string | null): string | null {
  if (!value) return null
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return null
  return parsed.toLocaleString('zh-TW')
}

export function GmailAuthBanner() {
  const { data } = useQuery({
    queryKey: SYSTEM_STATUS_QUERY_KEY,
    queryFn: ({ signal }) => fetchSystemStatus(signal),
    refetchInterval: 5 * 60_000,
  })

  const gmail = data?.data?.gmail
  if (!gmail || !gmail.connected) return null

  if (gmail.alert_active) {
    const isPermanent =
      gmail.last_auth_error !== null &&
      PERMANENT_ERROR_CODES.has(gmail.last_auth_error)
    const title = isPermanent
      ? 'Gmail 授權已失效，帳單匯入已停止'
      : 'Gmail 授權連續驗證失敗，帳單匯入可能已停止'
    const description = isPermanent
      ? '請重新授權 Gmail，授權恢復後會自動繼續匯入帳單。'
      : '請檢查網路連線，或重新驗證授權。'
    const lastVerified = formatDateTime(gmail.last_verified_at)
    const lastIngest = formatDateTime(gmail.last_successful_ingest_at)

    return (
      <div
        role="alert"
        className="mb-4 space-y-2 rounded-lg border border-orange-300 bg-orange-500/10 p-3 dark:border-orange-500/40"
      >
        <div className="flex items-center gap-2 text-sm font-semibold text-orange-700 dark:text-orange-300">
          <AlertTriangle className="size-4 shrink-0" />
          <span>{title}</span>
        </div>
        <p className="text-sm text-orange-900 dark:text-orange-200">
          {description}
        </p>
        {(lastVerified || lastIngest) && (
          <p className="text-xs text-orange-800 dark:text-orange-200/80">
            {lastVerified ? `最後驗證：${lastVerified}` : null}
            {lastVerified && lastIngest ? '　' : null}
            {lastIngest ? `上次成功匯入：${lastIngest}` : null}
          </p>
        )}
        <Link
          to="/setup/gmail"
          className="inline-block text-sm font-medium text-orange-800 underline underline-offset-4 hover:text-orange-950 dark:text-orange-200 dark:hover:text-orange-100"
        >
          前往 Gmail 設定
        </Link>
      </div>
    )
  }

  if (gmail.expiry_reminder_active) {
    const expiresAt = formatDateTime(gmail.authorization_expires_at)

    return (
      <div
        role="status"
        className="mb-4 space-y-2 rounded-lg border border-orange-300 bg-orange-500/10 p-3 dark:border-orange-500/40"
      >
        <div className="flex items-center gap-2 text-sm font-semibold text-orange-700 dark:text-orange-300">
          <AlertTriangle className="size-4 shrink-0" />
          <span>Gmail 授權即將到期</span>
        </div>
        <p className="text-sm text-orange-900 dark:text-orange-200">
          Google OAuth Testing 模式的授權 7 天後失效。請重新授權，或將 OAuth
          應用程式改為 In production。
        </p>
        {expiresAt && (
          <p className="text-xs text-orange-800 dark:text-orange-200/80">
            預計失效時間：{expiresAt}
          </p>
        )}
        <Link
          to="/setup/gmail"
          className="inline-block text-sm font-medium text-orange-800 underline underline-offset-4 hover:text-orange-950 dark:text-orange-200 dark:hover:text-orange-100"
        >
          前往 Gmail 設定
        </Link>
      </div>
    )
  }

  return null
}
