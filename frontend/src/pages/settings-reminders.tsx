/**
 * Settings 子頁：付款提醒設定（bills-management-and-insights §11）。
 *
 * 列出所有未付帳單的提醒設定（enabled / days_before / channel），
 * 允許 toggle、編輯天數陣列（含格式驗證與伺服器同步）與通知管道，
 * 提供「測試發送」按鈕並於測試成功後失效總覽頁橫幅快取。
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Send } from 'lucide-react'
import { useState } from 'react'
import { apiGet, apiPost, apiPut } from '@/lib/api-client'
import { formatDate } from '@/lib/utils'
import type {
  ApiResponse,
  ReminderChannel,
  ReminderSettingItem,
  ReminderSettingUpdateRequest,
  ReminderTestResult,
} from '@/lib/types'
import { Button } from '@/components/ui/button'
import { SelectField } from '@/components/ui/select-field'
import { EmptyState, ErrorState, LoadingState } from '@/components/shared/states'

const CHANNEL_LABELS: Record<ReminderChannel, string> = {
  telegram: 'Telegram',
  ui_banner: 'UI Banner',
  both: 'Telegram + Banner',
  none: '停用',
}

const MAX_DAYS_BEFORE = 30

function formatDays(days: readonly number[]): string {
  if (days.length === 0) return '（無）'
  return days.map((d) => (d === 0 ? '到期當天' : `${d} 天`)).join('、')
}

/**
 * 解析並驗證提前天數輸入字串。
 * 僅允許 0–30 的非負整數（以逗號或空白分隔）；若含非法輸入則回傳錯誤，
 * 不靜默降級為空陣列。
 */
function parseDaysInput(
  raw: string,
): { readonly ok: true; readonly days: readonly number[] } | { readonly ok: false; readonly error: string } {
  const trimmed = raw.trim()
  if (!trimmed) {
    return { ok: true, days: [] }
  }
  const tokens = trimmed.split(/[,\s]+/).filter(Boolean)
  const parsed: number[] = []
  for (const token of tokens) {
    if (!/^\d+$/.test(token)) {
      return { ok: false, error: '請輸入 0 至 30 的整數，以逗號分隔' }
    }
    const n = Number.parseInt(token, 10)
    if (n < 0 || n > MAX_DAYS_BEFORE) {
      return { ok: false, error: `天數須介於 0 至 ${MAX_DAYS_BEFORE} 之間` }
    }
    if (!parsed.includes(n)) {
      parsed.push(n)
    }
  }
  return { ok: true, days: parsed }
}

function ReminderRow({
  item,
  onUpdate,
  onTest,
  isPending,
  testResult,
}: {
  readonly item: ReminderSettingItem
  readonly onUpdate: (body: ReminderSettingUpdateRequest) => void
  readonly onTest: () => void
  readonly isPending: boolean
  readonly testResult?: ReminderTestResult | null
}) {
  const serverDaysKey = item.days_before.join(',')
  const [lastServerDays, setLastServerDays] = useState(serverDaysKey)
  const [daysInput, setDaysInput] = useState(serverDaysKey)
  const [daysError, setDaysError] = useState<string | null>(null)

  // 伺服器值更新後同步輸入框，避免本地草稿停留在舊值。
  if (serverDaysKey !== lastServerDays) {
    setLastServerDays(serverDaysKey)
    setDaysInput(serverDaysKey)
    setDaysError(null)
  }

  const handleDaysCommit = () => {
    const result = parseDaysInput(daysInput)
    if (!result.ok) {
      setDaysError(result.error)
      return
    }
    setDaysError(null)
    if (result.days.join(',') === serverDaysKey) {
      return
    }
    onUpdate({ days_before: result.days })
  }

  return (
    <div className="rounded-lg border border-border p-4 space-y-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="text-sm font-semibold">
            {item.bank_name ?? item.bank_code}
            <span className="ml-2 text-xs text-muted-foreground">
              帳單月份 {formatDate(item.billing_month)} · 到期{' '}
              {formatDate(item.due_date)}
            </span>
          </p>
          {!item.has_setting && (
            <p className="text-xs text-muted-foreground">尚未自訂，使用預設設定</p>
          )}
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={item.enabled}
            disabled={isPending}
            onChange={(e) => onUpdate({ enabled: e.target.checked })}
          />
          啟用
        </label>
      </div>

      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <label className="flex flex-col text-sm">
          <span className="text-muted-foreground">
            提前天數（0–30，逗號分隔）
          </span>
          <input
            type="text"
            className="rounded border border-input bg-background px-2 py-1"
            value={daysInput}
            onChange={(e) => {
              setDaysInput(e.target.value)
              if (daysError) setDaysError(null)
            }}
            onBlur={handleDaysCommit}
            aria-invalid={daysError !== null}
            disabled={isPending}
          />
          {daysError ? (
            <span role="alert" className="mt-1 text-xs text-destructive">
              {daysError}
            </span>
          ) : (
            <span className="mt-1 text-xs text-muted-foreground">
              目前：{formatDays(item.days_before)}
            </span>
          )}
        </label>
        <SelectField
          label="通知管道"
          triggerClassName="h-auto rounded px-2 py-1"
          value={item.channel}
          disabled={isPending}
          onValueChange={(v) => onUpdate({ channel: v as ReminderChannel })}
          options={Object.entries(CHANNEL_LABELS).map(([k, label]) => ({
            value: k,
            label,
          }))}
        />
      </div>

      <div className="flex items-center gap-3">
        <Button
          variant="outline"
          size="sm"
          onClick={onTest}
          disabled={isPending}
        >
          <Send className="size-4" data-icon="inline-start" />
          測試發送
        </Button>
        {testResult && (
          <span
            className={`text-xs ${
              testResult.sent ? 'text-green-600' : 'text-muted-foreground'
            }`}
          >
            {testResult.sent ? '✓ ' : ''}
            {testResult.detail || (testResult.sent ? '已送出' : '未送出')}
          </span>
        )}
      </div>
    </div>
  )
}

function SettingsRemindersPage() {
  const queryClient = useQueryClient()
  const [mutationError, setMutationError] = useState<string | null>(null)
  const { data, isLoading, error, refetch, isRefetching } = useQuery({
    queryKey: ['reminders', 'settings'],
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<readonly ReminderSettingItem[]>>(
        '/api/reminders/settings',
        undefined,
        { signal },
      ),
  })

  const [testResults, setTestResults] = useState<
    Record<number, ReminderTestResult | null>
  >({})

  const updateMutation = useMutation({
    mutationFn: ({
      billId,
      body,
    }: {
      billId: number
      body: ReminderSettingUpdateRequest
    }) =>
      apiPut<ApiResponse<ReminderSettingItem>>(
        `/api/reminders/${billId}/settings`,
        body,
      ),
    onSuccess: () => {
      setMutationError(null)
      void queryClient.invalidateQueries({ queryKey: ['reminders', 'settings'] })
    },
    onError: (err: Error) => {
      setMutationError(err.message)
    },
  })

  const testMutation = useMutation({
    mutationFn: (billId: number) =>
      apiPost<ApiResponse<ReminderTestResult>>(
        `/api/reminders/${billId}/test`,
        {},
      ),
    onSuccess: (resp, billId) => {
      setTestResults((prev) => ({ ...prev, [billId]: resp.data }))
      // 測試提醒若含 UI Banner，須刷新總覽頁付款提醒橫幅快取。
      void queryClient.invalidateQueries({ queryKey: ['overview'] })
    },
    onError: (err: Error, billId) => {
      setTestResults((prev) => ({
        ...prev,
        [billId]: {
          sent: false,
          channel: 'telegram',
          detail: err.message,
        },
      }))
    },
  })

  if (isLoading) return <LoadingState />
  if (error) {
    return (
      <ErrorState
        message={error.message}
        onRetry={() => void refetch()}
        isRetrying={isRefetching}
      />
    )
  }
  if (!data?.data.length)
    return <EmptyState message="目前沒有未付帳單需要設定提醒" />

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-bold">付款提醒設定</h1>
        <p className="text-sm text-muted-foreground">
          每張帳單可獨立設定提前提醒天數與通知管道。
        </p>
      </div>
      {mutationError ? (
        <p
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          {mutationError}
        </p>
      ) : null}
      <div className="space-y-3">
        {data.data.map((item) => (
          <ReminderRow
            key={item.bill_id}
            item={item}
            onUpdate={(body) =>
              updateMutation.mutate({ billId: item.bill_id, body })
            }
            onTest={() => testMutation.mutate(item.bill_id)}
            isPending={updateMutation.isPending || testMutation.isPending}
            testResult={testResults[item.bill_id] ?? null}
          />
        ))}
      </div>
    </div>
  )
}

export default SettingsRemindersPage
