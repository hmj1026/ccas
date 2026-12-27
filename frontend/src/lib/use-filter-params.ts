import { useCallback } from 'react'
import { useSearchParams } from 'react-router'
import type { FilterKey } from '@/components/shared/filter-bar'

/** 批次更新多個篩選維度的鍵值對。 */
export type FilterUpdates = Partial<Record<FilterKey, string>>

/**
 * 篩選變更 handler：支援單鍵 `(key, value)` 與批次 `({ year, month })` 兩種呼叫形式，
 * 讓互斥維度（如 year/month）在單次 URL 更新內完成，不污染瀏覽器歷史。
 */
export interface FilterChangeHandler {
  (key: FilterKey, value: string): void
  (updates: FilterUpdates): void
}

/**
 * URL search-param 變更 callback hook。
 *
 * 集中 `bank → bank_code` 別名、批次更新、`{ replace: true }` 與分頁重置，
 * 避免每個頁面重複實作或污染瀏覽器歷史紀錄。
 *
 * @param resetPage - 變更篩選時是否清除 `page` 參數（列表頁需要）
 */
export function useFilterParams(resetPage = false): FilterChangeHandler {
  const [, setSearchParams] = useSearchParams()
  return useCallback(
    (keyOrUpdates: FilterKey | FilterUpdates, value?: string) => {
      const entries: ReadonlyArray<readonly [string, string | undefined]> =
        typeof keyOrUpdates === 'string'
          ? [[keyOrUpdates, value]]
          : Object.entries(keyOrUpdates)
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev)
          for (const [key, val] of entries) {
            if (val === undefined) continue
            const paramKey = key === 'bank' ? 'bank_code' : key
            if (val) next.set(paramKey, val)
            else next.delete(paramKey)
          }
          if (resetPage) next.delete('page')
          return next
        },
        { replace: true },
      )
    },
    [setSearchParams, resetPage],
  ) as FilterChangeHandler
}
