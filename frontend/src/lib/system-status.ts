/**
 * 需登入的運作狀態 API client。
 */
import { apiGet } from '@/lib/api-client'
import type { ApiResponse, SystemStatus } from '@/lib/types'

export const SYSTEM_STATUS_QUERY_KEY = ['system', 'status'] as const

export function fetchSystemStatus(
  signal?: AbortSignal,
): Promise<ApiResponse<SystemStatus>> {
  return apiGet<ApiResponse<SystemStatus>>('/api/system/status', undefined, {
    signal,
  })
}
