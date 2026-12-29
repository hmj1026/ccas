/**
 * PDF secrets 設定頁（oauth-onboarding-ui §10）。
 *
 * 提供：
 * - 永久顯示 master.key 備份警告 banner（不可關閉）
 * - 來源 badge：db（綠）/ env（黃）/ none（灰），DB 優先於 env
 * - 設定 / 刪除單一銀行主密碼與備用密碼（dialog 確認；錯誤顯示於 dialog 內，關閉清密碼）
 * - 一鍵將既有 env 密碼匯入 DB（adopt 既有部署）
 *
 * Response **不會**回傳明文；本頁也不要求使用者重複輸入即可看到密碼。
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { KeyRound, Plus, Trash2 } from 'lucide-react'
import { useState } from 'react'
import { apiDelete, apiGet, apiPost, apiPut } from '@/lib/api-client'
import type {
  ApiResponse,
  BankSecretCandidateInfo,
  BankSecretStatus,
  ImportFromEnvResult,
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

const QUERY_KEY = ['setup', 'secrets'] as const

function SetupSecretsPage() {
  const queryClient = useQueryClient()
  const [mutationError, setMutationError] = useState('')
  const [importMessage, setImportMessage] = useState('')

  const secretsQuery = useQuery({
    queryKey: QUERY_KEY,
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<readonly BankSecretStatus[]>>(
        '/api/setup/secrets',
        undefined,
        { signal },
      ),
  })

  const importMutation = useMutation({
    mutationFn: () =>
      apiPost<ApiResponse<ImportFromEnvResult>>(
        '/api/setup/secrets/import-from-env',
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

  if (secretsQuery.isLoading) return <LoadingState message="讀取密碼設定..." />
  if (secretsQuery.isError) {
    return (
      <ErrorState
        message={(secretsQuery.error as Error).message}
        onRetry={() => void secretsQuery.refetch()}
        isRetrying={secretsQuery.isRefetching}
      />
    )
  }
  const items = secretsQuery.data?.data ?? []
  const envOnlyCount = items.filter(
    (i) => i.has_env_secret && !i.has_db_secret,
  ).length

  return (
    <div className="space-y-4">
      <header className="space-y-1">
        <h2 className="text-lg font-semibold">PDF 密碼</h2>
        <p className="text-sm text-muted-foreground">
          DB 條目優先於環境變數；明文密碼不會被回傳。
        </p>
      </header>

      <MasterKeyBackupBanner subject="密碼" />
      <SetupStatusBanners error={mutationError} notice={importMessage} />
      <EnvImportBanner
        count={envOnlyCount}
        subject="密碼"
        ariaLabel="一鍵匯入 env 密碼"
        isPending={importMutation.isPending}
        onImport={() => importMutation.mutate()}
      />

      <ul className="space-y-2" aria-label="銀行密碼列表">
        {items.map((item) => (
          <SecretRow
            key={item.bank_code}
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

function SecretRow({
  item,
  onChanged,
}: {
  readonly item: BankSecretStatus
  readonly onChanged: () => void
}) {
  const extraCandidates = item.extra_candidates ?? []
  const isBroker = Boolean(item.display_name)
  const deleteDescription = isBroker
    ? item.has_env_secret
      ? `刪除後仍會 fallback 至環境變數 PDF_PASSWORD_${item.bank_code}，該券商對帳單解密不受影響。`
      : `刪除後該券商將無 PDF 密碼可用，對帳單在重新設定密碼前將無法開啟。請先設定 env 或在 ${item.bank_code} 重新設定密碼。`
    : item.has_env_secret
      ? `刪除後仍會 fallback 至環境變數 PDF_PASSWORD_${item.bank_code}，pipeline 解密不受影響。`
      : `刪除後該銀行將無 PDF 密碼可用，pipeline 解密階段會失敗。請先設定 env 或在 ${item.bank_code} 重新設定密碼。`

  return (
    <li className="space-y-3 rounded-lg border border-border bg-card p-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        {isBroker ? (
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-base font-medium">{item.display_name}</span>
              <span className="text-xs text-muted-foreground">
                {item.bank_code}
              </span>
              <SourceBadge source={item.effective_source} />
              {item.has_env_secret ? (
                <span className="text-xs text-muted-foreground">env 仍存在</span>
              ) : null}
            </div>
            {item.password_rule_hint ? (
              <p className="text-xs text-muted-foreground">
                {item.password_rule_hint}
              </p>
            ) : null}
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-base font-medium">{item.bank_code}</span>
            <SourceBadge source={item.effective_source} />
            {item.has_env_secret ? (
              <span className="text-xs text-muted-foreground">env 仍存在</span>
            ) : null}
          </div>
        )}
        <div className="flex flex-wrap gap-2">
          <SetPasswordDialog code={item.bank_code} onSaved={onChanged} />
          <AddCandidateDialog
            code={item.bank_code}
            isBroker={isBroker}
            onSaved={onChanged}
          />
          {item.has_db_secret ? (
            <ConfirmDeleteDialog
              trigger={
                <Button
                  variant="destructive"
                  size="sm"
                  aria-label={`刪除 ${item.bank_code} DB 密碼`}
                >
                  <Trash2 className="size-3.5" data-icon="inline-start" />
                  刪除 DB 條目
                </Button>
              }
              title={`刪除 ${item.bank_code} 的 DB 密碼？`}
              description={deleteDescription}
              confirmAriaLabel={`確認刪除 ${item.bank_code}`}
              onConfirm={() =>
                apiDelete<ApiResponse<unknown>>(
                  `/api/setup/secrets/${item.bank_code}`,
                )
              }
              onDeleted={onChanged}
            />
          ) : null}
        </div>
      </div>
      {extraCandidates.length > 0 ? (
        <ul
          className="space-y-1.5 border-t border-border pt-3"
          aria-label={`${item.bank_code} 備用密碼列表`}
        >
          {extraCandidates.map((candidate) => (
            <CandidateRow
              key={candidate.id}
              code={item.bank_code}
              candidate={candidate}
              onDeleted={onChanged}
            />
          ))}
        </ul>
      ) : null}
    </li>
  )
}

function CandidateRow({
  code,
  candidate,
  onDeleted,
}: {
  readonly code: string
  readonly candidate: BankSecretCandidateInfo
  readonly onDeleted: () => void
}) {
  const displayLabel = candidate.label || `備用密碼 #${candidate.id}`

  return (
    <li className="flex items-center justify-between gap-2 rounded-md bg-muted/40 px-3 py-1.5 text-sm">
      <span className="text-foreground">{displayLabel}</span>
      <ConfirmDeleteDialog
        trigger={
          <Button
            variant="ghost"
            size="sm"
            aria-label={`刪除 ${code} 備用密碼 ${displayLabel}`}
          >
            <Trash2 className="size-3.5" data-icon="inline-start" />
            刪除
          </Button>
        }
        title={`刪除 ${code} 的備用密碼「${displayLabel}」？`}
        description="刪除後此備用密碼將不再參與 PDF 解密嘗試；此動作無法復原。"
        confirmAriaLabel={`確認刪除 ${code} 備用密碼 ${displayLabel}`}
        onConfirm={() =>
          apiDelete<ApiResponse<unknown>>(
            `/api/setup/secrets/${code}/candidates/${candidate.id}`,
          )
        }
        onDeleted={onDeleted}
      />
    </li>
  )
}

function AddCandidateDialog({
  code,
  isBroker = false,
  onSaved,
}: {
  readonly code: string
  readonly isBroker?: boolean
  readonly onSaved: () => void
}) {
  const [label, setLabel] = useState('')

  return (
    <EncryptedSecretDialog
      trigger={
        <Button
          variant="outline"
          size="sm"
          aria-label={`新增 ${code} 備用密碼`}
        >
          <Plus className="size-3.5" data-icon="inline-start" />
          新增備用密碼
        </Button>
      }
      title={`新增 ${code} 的備用 PDF 密碼`}
      description={
        <>
          {isBroker
            ? '適用於同券商不同類型對帳單使用不同密碼的情況。'
            : '適用於同銀行不同類型檔案（如證券對帳單）。'}
          密碼會以 <code>master.key</code> 加密後儲存，不會回傳明文。
        </>
      }
      fieldLabel="備用密碼"
      inputAriaLabel={`${code} 備用密碼`}
      submitAriaLabel={`儲存 ${code} 備用密碼`}
      extraField={
        <label className="block space-y-1 text-sm">
          <span>標籤（選填）</span>
          <input
            type="text"
            value={label}
            maxLength={64}
            placeholder={isBroker ? '例如：複委託對帳單' : '例如：證券對帳單'}
            onChange={(event) => setLabel(event.target.value)}
            aria-label={`${code} 備用密碼標籤`}
            className="block w-full rounded-md border border-input bg-background px-3 py-1.5 text-sm shadow-sm focus:border-ring focus:outline-none focus:ring-1 focus:ring-ring"
          />
        </label>
      }
      onResetExtra={() => setLabel('')}
      onSubmitValue={(password) =>
        apiPost<ApiResponse<BankSecretCandidateInfo>>(
          `/api/setup/secrets/${code}/candidates`,
          { password, label },
        )
      }
      onSaved={onSaved}
    />
  )
}

function SetPasswordDialog({
  code,
  onSaved,
}: {
  readonly code: string
  readonly onSaved: () => void
}) {
  return (
    <EncryptedSecretDialog
      trigger={
        <Button variant="outline" size="sm" aria-label={`設定 ${code} 密碼`}>
          <KeyRound className="size-3.5" data-icon="inline-start" />
          設定密碼
        </Button>
      }
      title={`設定 ${code} 的 PDF 密碼`}
      description={
        <>
          密碼會立即用 <code>master.key</code> 加密後儲存於 DB。
          既有條目將被覆寫。
        </>
      }
      fieldLabel="新密碼"
      inputAriaLabel={`${code} 新密碼`}
      submitAriaLabel={`儲存 ${code} 密碼`}
      onSubmitValue={(password) =>
        apiPut<ApiResponse<unknown>>(`/api/setup/secrets/${code}`, { password })
      }
      onSaved={onSaved}
    />
  )
}

export default SetupSecretsPage
