/**
 * FilterBar -- 可組合的篩選列元件。
 *
 * 支援篩選維度：year / month / bank / status / category / search。
 * year 與 month 互斥：選其中一個會於單次批次更新中清除另一個。
 * 僅針對 `show` 實際啟用的維度發起參考資料查詢，避免多餘網路請求。
 */
import { Search } from 'lucide-react'
import { memo, useEffect, useId, useMemo, useRef, useState } from 'react'
import { SelectField } from '@/components/ui/select-field'
import {
  useBanksQuery,
  useCategoriesQuery,
  useYearsQuery,
} from '@/hooks/use-reference-data'
import type { FilterChangeHandler } from '@/lib/use-filter-params'

/** FilterBar 所有可篩選維度的目前值。 */
export interface FilterBarParams {
  /** 年度篩選，格式為 YYYY，與 month 互斥。 */
  year: string
  /** 月份篩選，格式為 YYYY-MM，與 year 互斥。 */
  month: string
  /** 銀行代碼篩選（BankConfigItem.bank_code）。 */
  bank: string
  /** 付款狀態篩選：`"paid"` | `"unpaid"` | `""`（全部）。 */
  status: string
  /** 分類文字篩選。 */
  category: string
  /** 商家名稱關鍵字搜尋。 */
  q: string
}

/** FilterBarParams 的鍵值，用於 onChange callback 指定變更的維度。 */
export type FilterKey = keyof FilterBarParams

interface FilterBarProps {
  /** 要顯示的篩選維度 */
  readonly show: readonly FilterKey[]
  /** 目前的篩選值 */
  readonly values: FilterBarParams
  /** 變更某個維度（或批次變更互斥維度）時的 callback */
  readonly onChange: FilterChangeHandler
  /** 右側附加內容（例如按鈕） */
  readonly extra?: React.ReactNode
}

/**
 * 延遲提交的文字輸入。
 * 本地即時更新，blur 或 Enter 時才觸發 onCommit，避免每次 keystroke 觸發 API 查詢。
 * 外部 value 變更（例如 URL params 重置）時自動同步。
 *
 * `minCommitLength`：非空值需達此長度才提交，避免送出後端會以 422 拒絕的過短查詢
 * （例如交易搜尋 q 的 min_length=2），並於畫面顯示最短字數提示。空字串永遠允許提交。
 */
function DebouncedInput({
  value: externalValue,
  onCommit,
  minCommitLength = 0,
  ...rest
}: Omit<React.ComponentProps<'input'>, 'onChange' | 'onBlur' | 'onKeyDown' | 'value'> & {
  readonly value: string
  readonly onCommit: (value: string) => void
  readonly minCommitLength?: number
}) {
  const [localValue, setLocalValue] = useState(externalValue)
  const [prevExternalValue, setPrevExternalValue] = useState(externalValue)
  const committedRef = useRef(externalValue)
  const hintId = useId()

  if (externalValue !== prevExternalValue) {
    setPrevExternalValue(externalValue)
    setLocalValue(externalValue)
  }

  useEffect(() => {
    committedRef.current = externalValue
  }, [externalValue])

  const trimmedLength = localValue.trim().length
  const tooShort = trimmedLength > 0 && trimmedLength < minCommitLength

  function commit() {
    const trimmed = localValue.trim()
    // 非空但未達門檻時不提交，避免觸發後端 422（空值放行以清除篩選）。
    if (trimmed && trimmed.length < minCommitLength) return
    if (trimmed !== committedRef.current) {
      committedRef.current = trimmed
      onCommit(trimmed)
    }
  }

  return (
    <div className="flex items-center gap-2">
      <div className="relative">
        <Search className="absolute left-2.5 top-2 size-4 text-muted-foreground" />
        <input
          {...rest}
          value={localValue}
          onChange={(e) => setLocalValue(e.target.value)}
          onBlur={commit}
          onKeyDown={(e) => {
            if (e.key === 'Enter') commit()
          }}
          aria-describedby={tooShort ? hintId : undefined}
        />
      </div>
      {tooShort && (
        <span
          id={hintId}
          role="status"
          className="text-xs text-muted-foreground"
        >
          請輸入至少 {minCommitLength} 個字
        </span>
      )}
    </div>
  )
}

/**
 * 可組合的篩選列，透過 `show` prop 控制要顯示哪些篩選維度。
 *
 * 已用 React.memo 包裹：只要呼叫端把 `show` (module-level const)、
 * `values` (useMemo)、`onChange` (useFilterParams) 維持 referential stability，
 * 父頁面 state 變動時即可跳過整個子樹重渲染。
 *
 * @param show - 要顯示的篩選維度陣列
 * @param values - 目前各維度的篩選值
 * @param onChange - 維度值變更時的 callback
 * @param extra - 右側附加內容（選填）
 */
export const FilterBar = memo(function FilterBar({
  show,
  values,
  onChange,
  extra,
}: FilterBarProps) {
  const showYear = show.includes('year')
  const showMonth = show.includes('month')
  const showBank = show.includes('bank')
  const showStatus = show.includes('status')
  const showCategory = show.includes('category')
  const showQuery = show.includes('q')

  const { data: yearsData } = useYearsQuery({ enabled: showYear })
  const { data: banksData } = useBanksQuery({ enabled: showBank })
  const { data: categoriesData } = useCategoriesQuery({ enabled: showCategory })

  const years = yearsData?.data ?? []
  const banks = banksData?.data ?? []
  // 後端回傳 keyword→category 映射（多 keyword 可對同一 category），
  // 去重成不重複的 category 名稱清單供下拉使用。
  const categories = useMemo(
    () =>
      Array.from(
        new Set((categoriesData?.data ?? []).map((c) => c.category)),
      ),
    [categoriesData],
  )

  /** 選年度時以單次批次更新清除月份（year 與 month 互斥）。 */
  function handleYear(value: string) {
    if (value) onChange({ month: '', year: value })
    else onChange('year', '')
  }

  /** 選月份時以單次批次更新清除年度（month 與 year 互斥）。 */
  function handleMonth(value: string) {
    if (value) onChange({ year: '', month: value })
    else onChange('month', '')
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      {showYear && (
        <SelectField
          aria-label="年度篩選"
          triggerClassName="h-8"
          value={values.year}
          onValueChange={handleYear}
          options={[
            { value: '', label: '全部年度' },
            ...years.map((y) => ({ value: String(y), label: `${y} 年` })),
          ]}
        />
      )}

      {showMonth && (
        <input
          type="month"
          value={values.month}
          onChange={(e) => handleMonth(e.target.value)}
          className="h-8 rounded-lg border border-input bg-background px-3 text-sm"
          aria-label="月份篩選"
        />
      )}

      {showBank && (
        <SelectField
          aria-label="銀行篩選"
          triggerClassName="h-8"
          value={values.bank}
          onValueChange={(v) => onChange('bank', v)}
          options={[
            { value: '', label: '全部銀行' },
            ...banks.map((b) => ({ value: b.bank_code, label: b.bank_name })),
          ]}
        />
      )}

      {showStatus && (
        <SelectField
          aria-label="付款狀態篩選"
          triggerClassName="h-8"
          value={values.status}
          onValueChange={(v) => onChange('status', v)}
          options={[
            { value: '', label: '全部' },
            { value: 'paid', label: '已繳' },
            { value: 'unpaid', label: '未繳' },
          ]}
        />
      )}

      {showCategory && (
        <SelectField
          aria-label="分類篩選"
          triggerClassName="h-8"
          value={values.category}
          onValueChange={(v) => onChange('category', v)}
          options={[
            { value: '', label: '全部分類' },
            ...categories.map((c) => ({ value: c, label: c })),
          ]}
        />
      )}

      {showQuery && (
        <DebouncedInput
          type="text"
          placeholder="搜尋商家..."
          value={values.q}
          onCommit={(v) => onChange('q', v)}
          minCommitLength={2}
          className="h-8 w-44 rounded-lg border border-input bg-background pl-8 pr-3 text-sm"
          aria-label="商家搜尋"
        />
      )}

      {extra && <div className="ml-auto flex items-center gap-2">{extra}</div>}
    </div>
  )
})
