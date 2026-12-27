/**
 * Overview 頁面 -- 本月總覽與即將到期帳單。
 * 預設顯示當月（API 端 fallback：當月無資料則最近有資料月份）。
 * BudgetAlertBanner 與總覽查詢並行掛載，避免串行 waterfall。
 */
import { useQuery } from '@tanstack/react-query'
import { CalendarClock, CreditCard, CheckCircle, AlertCircle } from 'lucide-react'
import { useMemo } from 'react'
import { useSearchParams } from 'react-router'
import { apiGet } from '@/lib/api-client'
import type { ApiResponse, OverviewData } from '@/lib/types'
import { formatAmount, formatDate } from '@/lib/utils'
import { LoadingState, ErrorState, EmptyState } from '@/components/shared/states'
import { FilterBar, type FilterBarParams } from '@/components/shared/filter-bar'
import { BudgetAlertBanner } from '@/components/budget-alert-banner'
import { ReminderBanner } from '@/components/reminder-banner'
import { useFilterParams } from '@/lib/use-filter-params'

const FILTER_SHOW = ['month'] as const

function OverviewPage() {
  const [searchParams] = useSearchParams()
  const month = searchParams.get('month') ?? ''

  const filterValues = useMemo<FilterBarParams>(
    () => ({ year: '', month, bank: '', status: '', category: '', q: '' }),
    [month],
  )

  const handleFilterChange = useFilterParams()

  const { data, isLoading, error, refetch, isFetching } = useQuery({
    queryKey: ['overview', month],
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<OverviewData>>(
        '/api/overview',
        { month: month || undefined },
        { signal },
      ),
  })

  const overview = data?.data

  return (
    <div className="space-y-6">
      <BudgetAlertBanner />

      {isLoading ? (
        <LoadingState />
      ) : error ? (
        <ErrorState
          message={error.message}
          onRetry={() => refetch()}
          isRetrying={isFetching}
        />
      ) : !overview ? (
        <EmptyState message="尚無本月資料" />
      ) : (
        <>
          <ReminderBanner banners={overview.reminder_banners} />
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h1 className="text-2xl font-bold">
              {formatDate(overview.month)} 總覽
            </h1>
            <FilterBar
              show={FILTER_SHOW}
              values={filterValues}
              onChange={handleFilterChange}
            />
          </div>

          {/* Summary cards */}
          <div className="grid gap-4 sm:grid-cols-3">
            <SummaryCard
              icon={<CreditCard className="size-5 text-muted-foreground" />}
              label="總消費"
              value={formatAmount(overview.total_spending)}
            />
            <SummaryCard
              icon={<CheckCircle className="size-5 text-green-600" />}
              label="已繳"
              value={formatAmount(overview.total_paid)}
            />
            <SummaryCard
              icon={<AlertCircle className="size-5 text-orange-500" />}
              label="未繳"
              value={formatAmount(overview.total_unpaid)}
            />
          </div>

          {/* Upcoming bills */}
          <section>
            <h2 className="mb-3 text-lg font-semibold">即將到期帳單</h2>
            {overview.upcoming_bills.length === 0 ? (
              <EmptyState message="沒有即將到期的帳單" />
            ) : (
              <div className="space-y-2">
                {overview.upcoming_bills.map((bill) => (
                  <div
                    key={bill.id}
                    className="flex items-center justify-between rounded-lg border border-border p-3"
                  >
                    <div className="flex items-center gap-3">
                      <CalendarClock className="size-4 text-muted-foreground" />
                      <div>
                        <p className="text-sm font-medium">
                          {bill.bank_name ?? bill.bank_code}
                        </p>
                        <p className="text-xs text-muted-foreground">
                          到期日: {formatDate(bill.due_date)}
                        </p>
                      </div>
                    </div>
                    <div className="text-right">
                      <p className="text-sm font-semibold">
                        {formatAmount(bill.total_amount)}
                      </p>
                      <p
                        className={`text-xs ${
                          bill.is_paid ? 'text-green-600' : 'text-orange-500'
                        }`}
                      >
                        {bill.is_paid ? '已繳' : '未繳'}
                      </p>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>
        </>
      )}
    </div>
  )
}

/**
 * 總覽頁統計卡片，顯示圖示、標籤與數值。
 *
 * @param icon - 左側圖示元素
 * @param label - 統計指標名稱
 * @param value - 格式化後的數值字串
 */
function SummaryCard({
  icon,
  label,
  value,
}: {
  readonly icon: React.ReactNode
  readonly label: string
  readonly value: string
}) {
  return (
    <div className="rounded-lg border border-border bg-card p-4">
      <div className="flex items-center gap-2">
        {icon}
        <span className="text-sm text-muted-foreground">{label}</span>
      </div>
      <p className="mt-2 text-2xl font-bold">{value}</p>
    </div>
  )
}

export default OverviewPage
