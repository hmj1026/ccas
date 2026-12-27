/**
 * 共用認證與登出 helpers。
 *
 * 統一 session query key 與登出清快取流程，確保登出時敏感財務/設定資料
 * 立即從 React Query 記憶體快取清除（Layout 與 SetupAdminPage 共用）。
 */
import { type QueryClient, useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router'
import { apiDelete } from '@/lib/api-client'
import type { ApiResponse } from '@/lib/types'

/** Session 驗證狀態共用的 React Query key。 */
export const AUTH_SESSION_QUERY_KEY = ['auth', 'session'] as const

/**
 * 清空整個 React Query 快取並將 session 標記為未登入，
 * 避免登出後敏感財務或設定資料殘留於記憶體中。
 *
 * @param queryClient - 目前的 React Query client
 */
export function clearAuthCache(queryClient: QueryClient): void {
  queryClient.clear()
  queryClient.setQueryData(AUTH_SESSION_QUERY_KEY, false)
}

/**
 * 呼叫登出端點並清空所有前端快取；即使 API 失敗仍保證清除快取。
 *
 * @param queryClient - 目前的 React Query client
 */
export async function logoutAndClearCache(queryClient: QueryClient): Promise<void> {
  try {
    await apiDelete<ApiResponse<null>>('/api/auth/session')
  } finally {
    clearAuthCache(queryClient)
  }
}

export interface UseLogoutOptions {
  /** 登出 API 失敗時的可選錯誤回呼（不會阻擋後續清快取與導向 /login）。 */
  readonly onError?: (error: Error) => void
}

/**
 * 登出 mutation hook：不論 API 成敗，一律於 `onSettled` 清空 React Query
 * 快取、寫入未登入狀態並導向 `/login`。
 */
export function useLogout(options?: UseLogoutOptions) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: () => apiDelete<ApiResponse<null>>('/api/auth/session'),
    onError: (error: Error) => {
      options?.onError?.(error)
    },
    onSettled: () => {
      clearAuthCache(queryClient)
      navigate('/login', { replace: true })
    },
  })
}
