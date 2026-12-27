/**
 * Login 頁面 -- 以 API Token 建立瀏覽器 session。
 * 登入成功（或已持有有效 session）後重導至原先欲存取的路徑（含 query/hash），
 * 或預設至 `/overview`。
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useState } from 'react'
import { Navigate, useLocation, useNavigate } from 'react-router'
import { apiGet, apiPost } from '@/lib/api-client'
import { AUTH_SESSION_QUERY_KEY } from '@/lib/auth'
import type { ApiResponse, SessionStatus } from '@/lib/types'
import { Button } from '@/components/ui/button'

/** React Router location state，記錄登入前的來源路徑（含 search 與 hash）以供重導。 */
type LocationState = {
  readonly from?: {
    readonly pathname?: string
    readonly search?: string
    readonly hash?: string
  }
}

/** 組合登入後重導目標，保留 query string 與 hash，並避開 `/login` 自我迴圈。 */
function resolveRedirectTarget(state: LocationState | null): string {
  const from = state?.from
  if (!from?.pathname || from.pathname === '/login') {
    return '/overview'
  }
  return `${from.pathname}${from.search ?? ''}${from.hash ?? ''}`
}

/**
 * 登入頁面元件。
 * 若使用者已登入則直接重導回來源頁或 `/overview`；否則顯示 API Token 表單。
 */
function LoginPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const queryClient = useQueryClient()
  const [token, setToken] = useState('')
  const [errorMessage, setErrorMessage] = useState('')

  const redirectTarget = resolveRedirectTarget(
    location.state as LocationState | null,
  )

  const sessionQuery = useQuery({
    queryKey: AUTH_SESSION_QUERY_KEY,
    queryFn: async ({ signal }) => {
      try {
        const response = await apiGet<ApiResponse<SessionStatus>>(
          '/api/auth/session',
          undefined,
          { signal },
        )
        return response?.data?.authenticated ?? false
      } catch {
        return false
      }
    },
    retry: false,
    staleTime: 30_000,
  })

  const login = useMutation({
    mutationFn: (value: string) =>
      apiPost<ApiResponse<null>>('/api/auth/session', { token: value }),
    onSuccess: async () => {
      queryClient.setQueryData(AUTH_SESSION_QUERY_KEY, true)
      await queryClient.invalidateQueries({ queryKey: AUTH_SESSION_QUERY_KEY })
      navigate(redirectTarget, { replace: true })
    },
    onError: (error: Error) => {
      setErrorMessage(error.message)
    },
  })

  if (sessionQuery.data === true) {
    return <Navigate to={redirectTarget} replace />
  }

  /**
   * 表單送出 handler；驗證 token 非空後呼叫登入 mutation。
   *
   * @param event - 表單提交事件
   */
  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!token.trim()) {
      setErrorMessage('請輸入 API Token')
      return
    }
    setErrorMessage('')
    login.mutate(token.trim())
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <form
        className="w-full max-w-md space-y-5 rounded-2xl border border-border bg-card p-6 shadow-sm"
        onSubmit={handleSubmit}
      >
        <div className="space-y-2">
          <h1 className="text-2xl font-bold">登入 CCAS</h1>
          <p className="text-sm text-muted-foreground">
            以 API Token 建立瀏覽器 session，Token 不會再嵌入前端 bundle。
          </p>
        </div>

        <label className="block space-y-2">
          <span className="text-sm font-medium">API Token</span>
          <input
            type="password"
            value={token}
            onChange={(event) => setToken(event.target.value)}
            className="h-10 w-full rounded-lg border border-input bg-background px-3 text-sm"
            autoComplete="current-password"
            aria-label="API Token"
            aria-describedby="login-error"
            aria-invalid={errorMessage !== ''}
          />
        </label>

        {/*
          Persistent live region: always mounted so screen readers announce新
          錯誤；用 min-h 預留高度避免錯誤出現時 layout shift。渲染空字串而非
          條件 unmount，避免 SR 朗讀殘留內容。
        */}
        <p
          id="login-error"
          role="alert"
          aria-live="assertive"
          className="min-h-5 text-sm text-destructive"
        >
          {errorMessage}
        </p>

        <Button
          type="submit"
          className="w-full"
          disabled={login.isPending}
          aria-label="登入"
        >
          {login.isPending ? '登入中...' : '登入'}
        </Button>
      </form>
    </div>
  )
}

export default LoginPage
