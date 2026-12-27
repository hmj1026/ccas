/**
 * 共用參考資料（banks / categories / years）React Query hooks。
 *
 * 集中 queryKey 與 5 分鐘 staleTime，供 FilterBar、ExportDialog、
 * TransactionDetail 及設定頁共用，避免重複定義與多餘請求。
 */
import { useQuery } from '@tanstack/react-query'
import { apiGet } from '@/lib/api-client'
import type {
  ApiResponse,
  BankConfigItem,
  CategoryKeywordItem,
} from '@/lib/types'

/** 參考資料預設快取有效時間（5 分鐘）。 */
export const REFERENCE_STALE_TIME = 5 * 60 * 1000

export const BANKS_QUERY_KEY = ['settings', 'banks'] as const
export const CATEGORIES_QUERY_KEY = ['settings', 'categories'] as const
export const YEARS_QUERY_KEY = ['analytics', 'years'] as const

export interface ReferenceQueryOptions {
  /** 是否啟用查詢（預設 `true`；dialog / 條件式篩選可傳 `false` 延遲請求）。 */
  readonly enabled?: boolean
}

/** 取得所有啟用銀行設定清單。 */
export function useBanksQuery(options?: ReferenceQueryOptions) {
  return useQuery({
    queryKey: BANKS_QUERY_KEY,
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<readonly BankConfigItem[]>>(
        '/api/settings/banks',
        undefined,
        { signal },
      ),
    staleTime: REFERENCE_STALE_TIME,
    enabled: options?.enabled ?? true,
  })
}

/** 取得分類關鍵字設定清單（與設定頁共用 `['settings', 'categories']` 快取）。 */
export function useCategoriesQuery(options?: ReferenceQueryOptions) {
  return useQuery({
    queryKey: CATEGORIES_QUERY_KEY,
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<readonly CategoryKeywordItem[]>>(
        '/api/settings/categories',
        undefined,
        { signal },
      ),
    staleTime: REFERENCE_STALE_TIME,
    enabled: options?.enabled ?? true,
  })
}

/** 取得所有有交易資料的年度清單。 */
export function useYearsQuery(options?: ReferenceQueryOptions) {
  return useQuery({
    queryKey: YEARS_QUERY_KEY,
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<readonly number[]>>(
        '/api/analytics/years',
        undefined,
        { signal },
      ),
    staleTime: REFERENCE_STALE_TIME,
    enabled: options?.enabled ?? true,
  })
}
