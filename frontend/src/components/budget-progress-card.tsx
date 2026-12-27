/**
 * Budget progress card (bills-management-and-insights §12.5)。
 *
 * 顯示「當月已花 / 預算 / 百分比」進度條（依 `budget.alert_threshold_percent`
 * 切換綠/黃/紅三色階）+ scope 標題 + threshold 標記，重用 `ui/progress.tsx`。
 */
import { Progress } from '@/components/ui/progress'
import type { BudgetItem, BudgetCurrentPeriod } from '@/lib/types'
import { formatAmount } from '@/lib/utils'

const SCOPE_LABELS: Record<BudgetItem['scope'], string> = {
  monthly_total: '整月支出',
  monthly_category: '類別',
  monthly_bank: '銀行',
}

function colorByPercent(
  percent: number,
  threshold: number,
): {
  readonly indicatorClass: string
  readonly text: string
} {
  if (percent >= 100) {
    return {
      indicatorClass: '[&_[data-slot=progress-indicator]]:bg-red-500',
      text: 'text-red-600',
    }
  }
  if (percent >= threshold) {
    return {
      indicatorClass: '[&_[data-slot=progress-indicator]]:bg-yellow-500',
      text: 'text-yellow-700',
    }
  }
  return {
    indicatorClass: '[&_[data-slot=progress-indicator]]:bg-green-500',
    text: 'text-green-700',
  }
}

export function BudgetProgressCard({
  budget,
  current,
}: {
  readonly budget: BudgetItem
  readonly current: BudgetCurrentPeriod | null
}) {
  const percent = current?.percent ?? 0
  const cur = current?.current_amount_ntd ?? 0
  const colors = colorByPercent(percent, budget.alert_threshold_percent)
  const scopeTitle = budget.scope_ref
    ? `${SCOPE_LABELS[budget.scope]}：${budget.scope_ref}`
    : SCOPE_LABELS[budget.scope]

  return (
    <div className="rounded-lg border border-border p-4 space-y-2">
      <div className="flex items-center justify-between">
        <p className="text-sm font-semibold">{scopeTitle}</p>
        <span className={`text-xs font-medium ${colors.text}`}>
          {percent.toFixed(1)}%
        </span>
      </div>
      <Progress
        value={Math.min(percent, 100)}
        aria-label="預算進度"
        className={colors.indicatorClass}
      />
      <div className="flex items-center justify-between text-xs text-muted-foreground">
        <span>
          已花 {formatAmount(cur)} / {formatAmount(budget.amount_ntd)}
        </span>
        <span>警示閾值 {budget.alert_threshold_percent}%</span>
      </div>
      {!budget.enabled && (
        <p className="text-xs text-muted-foreground">（已停用）</p>
      )}
    </div>
  )
}
