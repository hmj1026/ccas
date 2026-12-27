/**
 * 設定中心（`/setup/secrets` 與 `/setup/login-credentials`）共用的 UI 元件：
 * - `SourceBadge`：來源標記（DB / env / 未設定）
 * - `MasterKeyBackupBanner`：不可關閉的 master.key 備份警告橫幅
 * - `EnvImportBanner`：一鍵將既有環境變數加密匯入 DB 的提示橫幅
 * - `SetupStatusBanners`：頂層錯誤與操作結果提示
 * - `EncryptedSecretDialog`：受控加密值輸入對話框（關閉自動清狀態，錯誤顯示於 dialog 內）
 * - `ConfirmDeleteDialog`：受控刪除確認對話框（刪除失敗於 dialog 內顯示錯誤，不關閉）
 */
import { useMutation } from '@tanstack/react-query'
import { AlertTriangle } from 'lucide-react'
import { type ReactNode, useState } from 'react'
import type { CredentialSource, SecretSource } from '@/lib/types'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'

export type SetupSecretSource = SecretSource | CredentialSource

const SOURCE_STYLES: Record<SetupSecretSource, string> = {
  db: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:text-emerald-200',
  env: 'border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-200',
  none: 'border-border bg-muted text-muted-foreground',
}

const SOURCE_LABELS: Record<SetupSecretSource, string> = {
  db: 'DB',
  env: 'env',
  none: '未設定',
}

/** 顯示加密項目目前生效來源（DB 優先於 env）。 */
export function SourceBadge({ source }: { readonly source: SetupSecretSource }) {
  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium ${SOURCE_STYLES[source]}`}
      aria-label={`目前來源：${SOURCE_LABELS[source]}`}
      title="DB 優先於 env；DB 刪除後 env 仍生效則自動 fallback"
    >
      {SOURCE_LABELS[source]}
    </span>
  )
}

/** 永久顯示的 `master.key` 備份警告橫幅。 */
export function MasterKeyBackupBanner({
  subject,
}: {
  readonly subject: string
}) {
  return (
    <div
      role="note"
      className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-200"
    >
      <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <p>
        備份提醒：{subject}以 <code>master.key</code> 加密儲存。請定期完整備份{' '}
        <code>${'{CCAS_DATA_LOCATION}'}</code> 目錄；遺失 master.key 將導致
        所有 DB {subject}永久無法解密。
      </p>
    </div>
  )
}

/** 頁首操作錯誤與匯入成功提示橫幅。 */
export function SetupStatusBanners({
  error,
  notice,
}: {
  readonly error: string
  readonly notice: string
}) {
  return (
    <>
      {error ? (
        <p
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          {error}
        </p>
      ) : null}
      {notice ? (
        <p
          role="status"
          className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-sm text-emerald-800 dark:text-emerald-200"
        >
          {notice}
        </p>
      ) : null}
    </>
  )
}

/** 偵測到僅存在於環境變數的條目時，顯示一鍵加密匯入橫幅。 */
export function EnvImportBanner({
  count,
  subject,
  ariaLabel,
  isPending,
  onImport,
}: {
  readonly count: number
  readonly subject: string
  readonly ariaLabel: string
  readonly isPending: boolean
  readonly onImport: () => void
}) {
  if (count <= 0) return null
  return (
    <div className="flex flex-col gap-2 rounded-md border border-border bg-card p-3 sm:flex-row sm:items-center sm:justify-between">
      <p className="text-sm">
        偵測到 {count} 筆環境變數{subject}尚未匯入 DB。是否一鍵加密匯入？
      </p>
      <Button
        size="sm"
        onClick={onImport}
        disabled={isPending}
        aria-label={ariaLabel}
      >
        {isPending ? '匯入中...' : '一鍵匯入'}
      </Button>
    </div>
  )
}

/**
 * 受控加密值設定對話框。
 *
 * - 關閉時自動清空敏感輸入與錯誤訊息，避免殘留於 React state。
 * - API 錯誤顯示於對話框內（不被 backdrop 遮擋）。
 */
export function EncryptedSecretDialog({
  trigger,
  title,
  description,
  fieldLabel,
  inputAriaLabel,
  submitAriaLabel,
  extraField,
  onResetExtra,
  onSubmitValue,
  onSaved,
}: {
  readonly trigger: React.ReactElement
  readonly title: ReactNode
  readonly description: ReactNode
  readonly fieldLabel: string
  readonly inputAriaLabel: string
  readonly submitAriaLabel: string
  readonly extraField?: ReactNode
  readonly onResetExtra?: () => void
  readonly onSubmitValue: (value: string) => Promise<unknown>
  readonly onSaved: () => void
}) {
  const [value, setValue] = useState('')
  const [modalError, setModalError] = useState('')
  const [open, setOpen] = useState(false)

  function resetFields() {
    setValue('')
    setModalError('')
    onResetExtra?.()
  }

  function handleOpenChange(nextOpen: boolean) {
    setOpen(nextOpen)
    if (!nextOpen) {
      resetFields()
    }
  }

  const mutation = useMutation({
    mutationFn: onSubmitValue,
    onSuccess: () => {
      resetFields()
      setOpen(false)
      onSaved()
    },
    onError: (error: Error) => {
      setModalError(error.message)
    },
  })

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogTrigger render={trigger} />
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <form
          className="space-y-3 py-2"
          onSubmit={(event) => {
            event.preventDefault()
            if (value) {
              setModalError('')
              mutation.mutate(value)
            }
          }}
        >
          {extraField}
          <label className="block space-y-1 text-sm">
            <span>{fieldLabel}</span>
            <input
              type="password"
              value={value}
              onChange={(event) => {
                setValue(event.target.value)
                if (modalError) setModalError('')
              }}
              required
              autoFocus={!extraField}
              aria-label={inputAriaLabel}
              className="block w-full rounded-md border border-input bg-background px-3 py-1.5 text-sm shadow-sm focus:border-ring focus:outline-none focus:ring-1 focus:ring-ring"
            />
          </label>
          {modalError ? (
            <p
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
            >
              {modalError}
            </p>
          ) : null}
          <DialogFooter>
            <DialogClose
              render={
                <Button variant="outline" size="sm" type="button">
                  取消
                </Button>
              }
            />
            <Button
              type="submit"
              size="sm"
              disabled={!value || mutation.isPending}
              aria-label={submitAriaLabel}
            >
              {mutation.isPending ? '儲存中...' : '儲存'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

/**
 * 受控刪除確認對話框。
 *
 * 刪除成功時自動關閉並呼叫 `onDeleted`；刪除失敗時留在對話框內顯示錯誤訊息。
 */
export function ConfirmDeleteDialog({
  trigger,
  title,
  description,
  confirmAriaLabel,
  onConfirm,
  onDeleted,
}: {
  readonly trigger: React.ReactElement
  readonly title: ReactNode
  readonly description: ReactNode
  readonly confirmAriaLabel: string
  readonly onConfirm: () => Promise<unknown>
  readonly onDeleted: () => void
}) {
  const [open, setOpen] = useState(false)
  const [modalError, setModalError] = useState('')

  function handleOpenChange(nextOpen: boolean) {
    setOpen(nextOpen)
    if (!nextOpen) {
      setModalError('')
    }
  }

  const mutation = useMutation({
    mutationFn: onConfirm,
    onSuccess: () => {
      setModalError('')
      setOpen(false)
      onDeleted()
    },
    onError: (error: Error) => {
      setModalError(error.message)
    },
  })

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogTrigger render={trigger} />
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        {modalError ? (
          <p
            role="alert"
            className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          >
            {modalError}
          </p>
        ) : null}
        <DialogFooter>
          <DialogClose
            render={
              <Button variant="outline" size="sm" type="button">
                取消
              </Button>
            }
          />
          <Button
            variant="destructive"
            size="sm"
            onClick={() => {
              setModalError('')
              mutation.mutate()
            }}
            disabled={mutation.isPending}
            aria-label={confirmAriaLabel}
          >
            {mutation.isPending ? '刪除中...' : '確認刪除'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
