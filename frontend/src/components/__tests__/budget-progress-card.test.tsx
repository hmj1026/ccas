/**
 * BudgetProgressCard 測試 -- 依 budget.alert_threshold_percent 切換三色階（綠/黃/紅）、
 * 重用 Progress 元件、scope 標題、停用標記與空 current。
 */
import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { BudgetProgressCard } from '../budget-progress-card'
import type { BudgetCurrentPeriod, BudgetItem } from '@/lib/types'

function makeBudget(overrides: Partial<BudgetItem> = {}): BudgetItem {
  return {
    id: 1,
    scope: 'monthly_total',
    scope_ref: null,
    amount_ntd: 10000,
    alert_threshold_percent: 80,
    enabled: true,
    created_at: '2026-03-01T00:00:00',
    updated_at: '2026-03-01T00:00:00',
    ...overrides,
  }
}

function makeCurrent(
  overrides: Partial<BudgetCurrentPeriod> = {},
): BudgetCurrentPeriod {
  return {
    budget_id: 1,
    period_year_month: '2026-03',
    amount_ntd: 10000,
    current_amount_ntd: 5000,
    percent: 50,
    threshold_breached: false,
    alert_threshold_percent: 80,
    ...overrides,
  }
}

describe('BudgetProgressCard', () => {
  it('uses budget.alert_threshold_percent for green/yellow/red color states and caps progress at 100%', () => {
    const { rerender } = render(
      <BudgetProgressCard
        budget={makeBudget({
          scope: 'monthly_category',
          scope_ref: '餐飲',
          alert_threshold_percent: 60,
        })}
        current={makeCurrent({ percent: 50, current_amount_ntd: 5000 })}
      />,
    )
    expect(screen.getByText('類別：餐飲')).toBeInTheDocument()
    expect(screen.getByText('50.0%')).toHaveClass('text-green-700')
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '50')
    expect(screen.getByText('已花 $5,000 / $10,000')).toBeInTheDocument()
    expect(screen.getByText('警示閾值 60%')).toBeInTheDocument()

    // 65% >= custom threshold 60% -> yellow (even though < 80%).
    rerender(
      <BudgetProgressCard
        budget={makeBudget({ alert_threshold_percent: 60 })}
        current={makeCurrent({ percent: 65, current_amount_ntd: 6500 })}
      />,
    )
    expect(screen.getByText('65.0%')).toHaveClass('text-yellow-700')

    // >= 100% -> red and capped at 100.
    rerender(
      <BudgetProgressCard
        budget={makeBudget()}
        current={makeCurrent({ percent: 120, current_amount_ntd: 12000 })}
      />,
    )
    expect(screen.getByText('120.0%')).toHaveClass('text-red-600')
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '100')
    expect(screen.getByText('整月支出')).toBeInTheDocument()
  })

  it('falls back to 0% green when current period is null and shows disabled marker', () => {
    render(
      <BudgetProgressCard
        budget={makeBudget({ enabled: false })}
        current={null}
      />,
    )
    expect(screen.getByText('0.0%')).toHaveClass('text-green-700')
    expect(screen.getByText('已花 $0 / $10,000')).toBeInTheDocument()
    expect(screen.getByText('（已停用）')).toBeInTheDocument()
  })
})
