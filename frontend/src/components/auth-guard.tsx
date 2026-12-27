/**
 * AuthGuard -- 路由層級驗證守衛。
 * 載入時查詢 session 狀態；未驗證（含 401）則重導至登入頁並記錄來源路徑；
 * 網路錯誤或 5xx 則顯示錯誤畫面與重試按鈕，避免誤導使用者重新登入。
 */
import { useQuery } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { Navigate, useLocation } from 'react-router'
import { ApiError, apiGet } from '@/lib/api-client'
import { AUTH_SESSION_QUERY_KEY } from '@/lib/auth'
import type { ApiResponse, SessionStatus } from '@/lib/types'
import { ErrorState, LoadingState } from '@/components/shared/states'

/**
 * 驗證目前 session 是否有效；未登入時重導至 `/login`。
 * 驗證期間顯示載入畫面；遇網路或伺服器錯誤時提供重試而非誤導向登入頁。
 *
 * @param children - 驗證通過後渲染的子元件
 */
function AuthGuard({ children }: { readonly children: ReactNode }) {
  const location = useLocation()
  const sessionQuery = useQuery({
    queryKey: AUTH_SESSION_QUERY_KEY,
    queryFn: async ({ signal }) => {
      try {
        const response = await apiGet<ApiResponse<SessionStatus>>(
          '/api/auth/session',
          undefined,
          { signal },
        )
        return response.data.authenticated
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) {
          return false
        }
        throw error
      }
    },
    retry: false,
  })

  if (sessionQuery.isLoading) {
    return <LoadingState message="驗證登入狀態..." />
  }

  if (sessionQuery.isError) {
    const message =
      sessionQuery.error instanceof Error
        ? sessionQuery.error.message
        : '無法驗證登入狀態，請稍後再試'
    return (
      <ErrorState
        message={message}
        onRetry={() => sessionQuery.refetch()}
        isRetrying={sessionQuery.isFetching}
      />
    )
  }

  if (!sessionQuery.data) {
    return <Navigate to="/login" replace state={{ from: location }} />
  }

  return <>{children}</>
}

export default AuthGuard
