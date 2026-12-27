/**
 * 銀行登入憑證設定頁（P3-7）。
 *
 * 管理網銀登入憑證（如 FUBON 的 NATIONAL_ID / ROC_BIRTHDAY），與 PDF 密碼
 * （/setup/secrets）分離。共用 `setup/shared.tsx` 的來源標記、備份橫幅、
 * env 匯入與受控加密對話框。
 *
 * 憑證組合由後端註冊表（BANK_LOGIN_CREDENTIAL_KEYS）列舉；明文**不會**回傳。
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Lock, Trash2 } from 'lucide-react'
import { useState } from 'react'
import { apiDelete, apiGet, apiPost, apiPut } from '@/lib/api-client'
import type {
  ApiResponse,
  BankLoginCredentialStatus,
  LoginCredentialImportResult,
} from '@/lib/types'
import { Button } from '@/components/ui/button'
import { ErrorState, LoadingState } from '@/components/shared/states'
import {
  ConfirmDeleteDialog,
  EncryptedSecretDialog,
  EnvImportBanner,
  MasterKeyBackupBanner,
  SetupStatusBanners,
  SourceBadge,
} from './shared'

const QUERY_KEY = ['setup', 'login-credentials'] as const

function SetupLoginCredentialsPage() {
  const queryClient = useQueryClient()
  const [mutationError, setMutationError] = useState('')
  const [importMessage, setImportMessage] = useState('')

  const credentialsQuery = useQuery({
    queryKey: QUERY_KEY,
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<readonly BankLoginCredentialStatus[]>>(
        '/api/setup/login-credentials',
        undefined,
        { signal },
      ),
  })

  const importMutation = useMutation({
    mutationFn: () =>
      apiPost<ApiResponse<LoginCredentialImportResult>>(
        '/api/setup/login-credentials/import-from-env',
        {},
      ),
    onSuccess: (resp) => {
      setMutationError('')
      setImportMessage(
        `已匯入 ${resp.data.imported} 筆，略過 ${resp.data.skipped_already_in_db} 筆既有 DB 條目。`,
      )
      void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
    },
    onError: (error: Error) => {
      setImportMessage('')
      setMutationError(error.message)
    },
  })

  if (credentialsQuery.isLoading) {
    return <LoadingState message="讀取登入憑證設定..." />
  }
  if (credentialsQuery.isError) {
    return (
      <ErrorState
        message={(credentialsQuery.error as Error).message}
        onRetry={() => void credentialsQuery.refetch()}
        isRetrying={credentialsQuery.isRefetching}
      />
    )
  }
  const items = credentialsQuery.data?.data ?? []
  const envOnlyCount = items.filter(
    (i) => i.has_env_value && !i.has_db_value,
  ).length

  return (
    <div className="space-y-4">
      <header className="space-y-1">
        <h2 className="text-lg font-semibold">登入憑證</h2>
        <p className="text-sm text-muted-foreground">
          銀行網銀登入所需憑證（如身分證字號、生日）；DB 條目優先於環境變數，
          明文不會被回傳。
        </p>
      </header>

      <MasterKeyBackupBanner subject="憑證" />
      <SetupStatusBanners error={mutationError} notice={importMessage} />
      <EnvImportBanner
        count={envOnlyCount}
        subject="憑證"
        ariaLabel="一鍵匯入 env 憑證"
        isPending={importMutation.isPending}
        onImport={() => importMutation.mutate()}
      />

      <ul className="space-y-2" aria-label="登入憑證列表">
        {items.map((item) => (
          <CredentialRow
            key={`${item.bank_code}_${item.credential_key}`}
            item={item}
            onChanged={() => {
              setMutationError('')
              setImportMessage('')
              void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
            }}
          />
        ))}
      </ul>
    </div>
  )
}

function CredentialRow({
  item,
  onChanged,
}: {
  readonly item: BankLoginCredentialStatus
  readonly onChanged: () => void
}) {
  const envVar = `${item.bank_code}_${item.credential_key}`
  const label = `${item.bank_code} ${item.credential_key}`

  return (
    <li className="flex flex-col gap-3 rounded-lg border border-border bg-card p-4 sm:flex-row sm:items-center sm:justify-between">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-base font-medium">{item.bank_code}</span>
        <span className="text-sm text-muted-foreground">
          {item.credential_key}
        </span>
        <SourceBadge source={item.effective_source} />
        {item.has_env_value ? (
          <span className="text-xs text-muted-foreground">env 仍存在</span>
        ) : null}
      </div>
      <div className="flex gap-2">
        <EncryptedSecretDialog
          trigger={
            <Button variant="outline" size="sm" aria-label={`設定 ${label}`}>
              <Lock className="size-3.5" data-icon="inline-start" />
              設定憑證
            </Button>
          }
          title={`設定 ${item.bank_code} 的 ${item.credential_key}`}
          description={
            <>
              憑證會立即用 <code>master.key</code> 加密後儲存於 DB。
              既有條目將被覆寫。
            </>
          }
          fieldLabel="新憑證值"
          inputAriaLabel={`${label} 新憑證值`}
          submitAriaLabel={`儲存 ${label}`}
          onSubmitValue={(value) =>
            apiPut<ApiResponse<unknown>>(
              `/api/setup/login-credentials/${item.bank_code}/${item.credential_key}`,
              { value },
            )
          }
          onSaved={onChanged}
        />
        {item.has_db_value ? (
          <ConfirmDeleteDialog
            trigger={
              <Button
                variant="destructive"
                size="sm"
                aria-label={`刪除 ${label} DB 憑證`}
              >
                <Trash2 className="size-3.5" data-icon="inline-start" />
                刪除 DB 條目
              </Button>
            }
            title={`刪除 ${label} 的 DB 憑證？`}
            description={
              item.has_env_value
                ? `刪除後仍會 fallback 至環境變數 ${envVar}，web-fetch 登入不受影響。`
                : `刪除後該憑證將無值可用，web-fetch 登入會失敗。請先設定 env（${envVar}）或重新設定憑證。`
            }
            confirmAriaLabel={`確認刪除 ${label}`}
            onConfirm={() =>
              apiDelete<ApiResponse<unknown>>(
                `/api/setup/login-credentials/${item.bank_code}/${item.credential_key}`,
              )
            }
            onDeleted={onChanged}
          />
        ) : null}
      </div>
    </li>
  )
}

export default SetupLoginCredentialsPage
