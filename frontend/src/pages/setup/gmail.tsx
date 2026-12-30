/**
 * Gmail OAuth Web flow 頁面（oauth-onboarding-ui §8）。
 *
 * 階段式 UI，由 GET /api/setup/gmail/status 與本地 step state 共同決定當前畫面：
 * 1. 上傳 credentials.json
 * 2. 顯示 redirect URI 提示 + 「授權 Google」按鈕
 * 3. 跳轉 Google 完成授權後，由後端 callback 303 redirect 回 ?status=connected
 * 4. 已連線狀態：顯示授權 scopes、提供驗證與解除連線
 *
 * 設計取捨：
 * - credentials 狀態不暴露於 status API；以 useState 持有「本次 session 上傳成功」
 *   的旗標，重整頁面後若已 connected 直接跳到 step 4，否則回到 step 1。
 * - 使用 useQuery polling（refetchInterval=5000）等待 callback 完成；已連線、
 *   查詢失敗或分頁隱藏時停止輪詢避免噪音。
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  Loader2,
  RefreshCw,
  Upload,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router'
import { apiGet, apiPost, apiPostFormData } from '@/lib/api-client'
import { SYSTEM_STATUS_QUERY_KEY } from '@/lib/system-status'
import type {
  ApiResponse,
  GmailAuthorizeUrl,
  GmailConnectionStatus,
  GmailCredentialsUploadResult,
} from '@/lib/types'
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
import { ErrorState, LoadingState } from '@/components/shared/states'

const STATUS_QUERY_KEY = ['setup', 'gmail', 'status'] as const

function GmailSetupPage() {
  const queryClient = useQueryClient()
  const [searchParams, setSearchParams] = useSearchParams()
  const [credentialsUploaded, setCredentialsUploaded] = useState(false)
  const [uploadError, setUploadError] = useState('')
  const [authorizeError, setAuthorizeError] = useState('')
  const [verifyError, setVerifyError] = useState('')
  const [revokeError, setRevokeError] = useState('')
  const [revokeOpen, setRevokeOpen] = useState(false)

  const statusQuery = useQuery({
    queryKey: STATUS_QUERY_KEY,
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<GmailConnectionStatus>>(
        '/api/setup/gmail/status',
        undefined,
        { signal },
      ),
    refetchInterval: (query) => {
      if (query.state.status === 'error') return false
      return query.state.data?.data.connected ? false : 5000
    },
    refetchIntervalInBackground: false,
  })

  const callbackStatus = searchParams.get('status')
  useEffect(() => {
    if (callbackStatus === 'connected') {
      void queryClient.invalidateQueries({ queryKey: STATUS_QUERY_KEY })
      void queryClient.invalidateQueries({ queryKey: SYSTEM_STATUS_QUERY_KEY })
      // 清掉 query string，避免 reload 重複觸發
      const next = new URLSearchParams(searchParams)
      next.delete('status')
      setSearchParams(next, { replace: true })
    }
  }, [callbackStatus, queryClient, searchParams, setSearchParams])

  const uploadMutation = useMutation({
    mutationFn: ({ file }: { file: File; onResetInput: () => void }) => {
      const form = new FormData()
      form.append('file', file)
      return apiPostFormData<ApiResponse<GmailCredentialsUploadResult>>(
        '/api/setup/gmail/credentials',
        form,
      )
    },
    onSuccess: () => {
      setUploadError('')
      setCredentialsUploaded(true)
    },
    onError: (error: Error, { onResetInput }) => {
      setUploadError(error.message)
      onResetInput()
    },
  })

  const authorizeMutation = useMutation({
    mutationFn: () =>
      apiGet<ApiResponse<GmailAuthorizeUrl>>('/api/setup/gmail/authorize'),
    onSuccess: (response) => {
      setAuthorizeError('')
      window.location.href = response.data.authorize_url
    },
    onError: (error: Error) => {
      setAuthorizeError(error.message)
    },
  })

  const verifyMutation = useMutation({
    mutationFn: () =>
      apiPost<ApiResponse<GmailConnectionStatus>>(
        '/api/setup/gmail/verify',
        {},
      ),
    onSuccess: (response) => {
      setVerifyError('')
      queryClient.setQueryData(STATUS_QUERY_KEY, response)
      void queryClient.invalidateQueries({ queryKey: SYSTEM_STATUS_QUERY_KEY })
    },
    onError: (error: Error) => {
      setVerifyError(error.message)
    },
  })

  const revokeMutation = useMutation({
    mutationFn: () =>
      apiPost<ApiResponse<GmailConnectionStatus>>(
        '/api/setup/gmail/revoke',
        {},
      ),
    onSuccess: () => {
      setCredentialsUploaded(false)
      setAuthorizeError('')
      setVerifyError('')
      setRevokeError('')
      setRevokeOpen(false)
      void queryClient.invalidateQueries({ queryKey: STATUS_QUERY_KEY })
      void queryClient.invalidateQueries({ queryKey: SYSTEM_STATUS_QUERY_KEY })
    },
    onError: (error: Error) => {
      setRevokeError(error.message)
    },
  })

  if (statusQuery.isLoading) {
    return <LoadingState message="讀取 Gmail 連線狀態..." />
  }
  if (statusQuery.isError) {
    return (
      <ErrorState
        message={(statusQuery.error as Error).message}
        onRetry={() => void statusQuery.refetch()}
        isRetrying={statusQuery.isRefetching}
      />
    )
  }

  const connected = statusQuery.data?.data.connected ?? false
  const grantedScopes = statusQuery.data?.data.granted_scopes ?? []
  const email = statusQuery.data?.data.email ?? null
  const redirectUri = statusQuery.data?.data.redirect_uri ?? ''
  const credentialValid = statusQuery.data?.data.credential_valid ?? true
  const lastAuthError = statusQuery.data?.data.last_auth_error ?? null
  const lastAuthErrorAt = statusQuery.data?.data.last_auth_error_at ?? null

  if (connected) {
    return (
      <ConnectedView
        email={email}
        scopes={grantedScopes}
        credentialValid={credentialValid}
        lastAuthError={lastAuthError}
        lastAuthErrorAt={lastAuthErrorAt}
        onVerify={() => verifyMutation.mutate()}
        verifying={verifyMutation.isPending}
        verifyError={verifyError}
        onReauthorize={() => authorizeMutation.mutate()}
        reauthorizing={authorizeMutation.isPending}
        authorizeError={authorizeError}
        revokeOpen={revokeOpen}
        onRevokeOpenChange={(nextOpen) => {
          setRevokeOpen(nextOpen)
          if (!nextOpen) setRevokeError('')
        }}
        onRevoke={() => {
          setRevokeError('')
          revokeMutation.mutate()
        }}
        revoking={revokeMutation.isPending}
        revokeError={revokeError}
      />
    )
  }

  return (
    <div className="space-y-6">
      <StepCard
        index={1}
        title="上傳 credentials.json"
        active={!credentialsUploaded}
        done={credentialsUploaded}
      >
        <p className="text-sm text-muted-foreground">
          請先在 Google Cloud Console 啟用 Gmail API、建立 OAuth client，
          下載 credentials.json 後上傳於此。
        </p>
        <CredentialsUpload
          onUpload={(file, onResetInput) =>
            uploadMutation.mutate({ file, onResetInput })
          }
          uploading={uploadMutation.isPending}
          error={uploadError}
          uploadedClientLast8={
            uploadMutation.data?.data.client_id_last8 ?? null
          }
        />
      </StepCard>

      <StepCard
        index={2}
        title="確認 redirect URI"
        active={credentialsUploaded}
        done={false}
      >
        <p className="text-sm text-muted-foreground">
          目前的 redirect URI 為以下字串，請確認 Google Cloud Console 的
          OAuth client 已將其加入 Authorized redirect URIs。
        </p>
        <code className="block break-all rounded-md border border-border bg-muted px-3 py-2 text-xs">
          {redirectUri}
        </code>
        <p className="text-xs text-muted-foreground">
          此值由後端的 PUBLIC_BASE_URL 設定產生，也是授權請求送給 Google
          的 redirect_uri。
        </p>
      </StepCard>

      <StepCard
        index={3}
        title="授權 Google"
        active={credentialsUploaded}
        done={false}
      >
        <p className="text-sm text-muted-foreground">
          按下方按鈕後將跳轉至 Google 授權頁，授權成功後會自動回到 CCAS。
        </p>
        <Button
          onClick={() => authorizeMutation.mutate()}
          disabled={!credentialsUploaded || authorizeMutation.isPending}
          aria-label="授權 Google"
        >
          {authorizeMutation.isPending ? (
            <Loader2 className="size-4 animate-spin" data-icon="inline-start" />
          ) : (
            <ExternalLink className="size-4" data-icon="inline-start" />
          )}
          授權 Google
        </Button>
        {authorizeError ? (
          <p role="alert" className="text-sm text-destructive">
            {authorizeError}
          </p>
        ) : null}
      </StepCard>
    </div>
  )
}

function StepCard({
  index,
  title,
  active,
  done,
  children,
}: {
  readonly index: number
  readonly title: string
  readonly active: boolean
  readonly done: boolean
  readonly children: React.ReactNode
}) {
  return (
    <section
      className={`space-y-3 rounded-lg border p-4 ${
        active
          ? 'border-primary/40 bg-card'
          : done
            ? 'border-border bg-muted/30'
            : 'border-border bg-card opacity-70'
      }`}
      aria-current={active ? 'step' : undefined}
    >
      <header className="flex items-center gap-2">
        <span
          className={`flex size-6 items-center justify-center rounded-full text-xs font-semibold ${
            done
              ? 'bg-primary text-primary-foreground'
              : 'bg-muted text-muted-foreground'
          }`}
        >
          {done ? <CheckCircle2 className="size-4" /> : index}
        </span>
        <h2 className="text-base font-semibold">{title}</h2>
      </header>
      <div className="space-y-3 pl-8">{children}</div>
    </section>
  )
}

function CredentialsUpload({
  onUpload,
  uploading,
  error,
  uploadedClientLast8,
}: {
  readonly onUpload: (file: File, onResetInput: () => void) => void
  readonly uploading: boolean
  readonly error: string
  readonly uploadedClientLast8: string | null
}) {
  const inputRef = useRef<HTMLInputElement>(null)

  return (
    <div className="space-y-2">
      <label className="inline-flex cursor-pointer items-center gap-2">
        <input
          ref={inputRef}
          type="file"
          accept="application/json,.json"
          aria-label="上傳 credentials.json"
          className="block w-full text-sm file:mr-3 file:rounded-md file:border-0 file:bg-primary file:px-3 file:py-1.5 file:text-sm file:font-medium file:text-primary-foreground hover:file:bg-primary/90"
          disabled={uploading}
          onChange={(event) => {
            const file = event.target.files?.[0]
            if (file) {
              onUpload(file, () => {
                if (inputRef.current) {
                  inputRef.current.value = ''
                }
              })
            }
          }}
        />
        {uploading ? (
          <Loader2 className="size-4 animate-spin text-muted-foreground" />
        ) : (
          <Upload className="size-4 text-muted-foreground" />
        )}
      </label>
      {uploadedClientLast8 ? (
        <p className="text-xs text-muted-foreground">
          已儲存 credentials.json（client_id 末 8 字：{uploadedClientLast8}）
        </p>
      ) : null}
      {error ? (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      ) : null}
    </div>
  )
}

function formatAuthErrorTime(value: string): string | null {
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return null
  return parsed.toLocaleString('zh-TW')
}

function ConnectedView({
  email,
  scopes,
  credentialValid,
  lastAuthError,
  lastAuthErrorAt,
  onVerify,
  verifying,
  verifyError,
  onReauthorize,
  reauthorizing,
  authorizeError,
  revokeOpen,
  onRevokeOpenChange,
  onRevoke,
  revoking,
  revokeError,
}: {
  readonly email: string | null
  readonly scopes: readonly string[]
  readonly credentialValid: boolean
  readonly lastAuthError: string | null
  readonly lastAuthErrorAt: string | null
  readonly onVerify: () => void
  readonly verifying: boolean
  readonly verifyError: string
  readonly onReauthorize: () => void
  readonly reauthorizing: boolean
  readonly authorizeError: string
  readonly revokeOpen: boolean
  readonly onRevokeOpenChange: (open: boolean) => void
  readonly onRevoke: () => void
  readonly revoking: boolean
  readonly revokeError: string
}) {
  const formattedErrorAt = lastAuthErrorAt
    ? formatAuthErrorTime(lastAuthErrorAt)
    : null
  const verifyLabel = credentialValid ? '驗證授權' : '立即驗證'
  const isTransientExhausted =
    !credentialValid && lastAuthError === 'refresh_failed'

  return (
    <section
      className={`space-y-4 rounded-lg border bg-card p-4 ${
        credentialValid ? 'border-border' : 'border-amber-500/40'
      }`}
    >
      <header className="flex items-center gap-2">
        {credentialValid ? (
          <>
            <CheckCircle2 className="size-5 text-emerald-500" />
            <h2 className="text-base font-semibold">Gmail 已連線</h2>
          </>
        ) : (
          <>
            <AlertTriangle className="size-5 text-amber-600 dark:text-amber-400" />
            <h2 className="text-base font-semibold text-amber-800 dark:text-amber-200">
              {isTransientExhausted
                ? 'Gmail 授權連續驗證失敗'
                : 'Gmail 授權已失效，請重新授權'}
            </h2>
          </>
        )}
      </header>
      {credentialValid && lastAuthError === 'refresh_failed' ? (
        <div
          role="status"
          className="rounded-md border border-border bg-muted px-3 py-2 text-sm text-muted-foreground"
        >
          暫時無法驗證 Gmail 授權，系統會自動再試
        </div>
      ) : null}
      {!credentialValid ? (
        <div
          role="alert"
          className="space-y-1 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-200"
        >
          <p>
            {isTransientExhausted
              ? '請檢查網路連線，或重新驗證授權。'
              : '最近一次授權檢查失敗，系統可能無法自動拉取 Gmail 帳單附件。'}
          </p>
          {lastAuthError ? (
            <p className="text-xs">
              錯誤代碼：
              <code className="rounded bg-amber-500/20 px-1.5 py-0.5">
                {lastAuthError}
              </code>
              {formattedErrorAt ? `（${formattedErrorAt}）` : null}
            </p>
          ) : null}
        </div>
      ) : null}
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
        <dt className="text-muted-foreground">帳號</dt>
        <dd>{email ?? '（未取得使用者資訊）'}</dd>
        <dt className="text-muted-foreground">授權 scopes</dt>
        <dd className="space-y-1">
          {scopes.length > 0 ? (
            scopes.map((scope) => (
              <code
                key={scope}
                className="block break-all rounded bg-muted px-2 py-0.5 text-xs"
              >
                {scope}
              </code>
            ))
          ) : (
            <span className="text-muted-foreground">（無）</span>
          )}
        </dd>
      </dl>
      <div className="flex flex-wrap items-center gap-2">
        {!credentialValid ? (
          <Button
            size="sm"
            onClick={onReauthorize}
            disabled={reauthorizing}
            aria-label="重新授權"
          >
            {reauthorizing ? (
              <Loader2 className="size-4 animate-spin" data-icon="inline-start" />
            ) : (
              <ExternalLink className="size-4" data-icon="inline-start" />
            )}
            重新授權
          </Button>
        ) : null}
        <Button
          variant="outline"
          size="sm"
          onClick={onVerify}
          disabled={verifying}
          aria-label={verifyLabel}
        >
          {verifying ? (
            <Loader2 className="size-4 animate-spin" data-icon="inline-start" />
          ) : (
            <RefreshCw className="size-4" data-icon="inline-start" />
          )}
          {verifyLabel}
        </Button>
        <Dialog open={revokeOpen} onOpenChange={onRevokeOpenChange}>
          <DialogTrigger
            render={
              <Button variant="outline" size="sm" aria-label="解除 Gmail 連線">
                解除連線
              </Button>
            }
          />
          <DialogContent>
            <DialogHeader>
              <DialogTitle>確認解除 Gmail 連線？</DialogTitle>
              <DialogDescription>
                解除後 CCAS 將無法繼續從 Gmail 拉取信用卡帳單；本機 token.json
                會被刪除，並通知 Google 撤銷授權。下次使用前需重新上傳
                credentials.json 並完成授權流程。
              </DialogDescription>
            </DialogHeader>
            {revokeError ? (
              <p
                role="alert"
                className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
              >
                {revokeError}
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
                onClick={onRevoke}
                disabled={revoking}
                aria-label="確認解除連線"
              >
                {revoking ? '解除中...' : '確認解除'}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </div>
      {authorizeError && !credentialValid ? (
        <p role="alert" className="text-sm text-destructive">
          {authorizeError}
        </p>
      ) : null}
      {verifyError ? (
        <p role="alert" className="text-sm text-destructive">
          {verifyError}
        </p>
      ) : null}
    </section>
  )
}

export default GmailSetupPage
