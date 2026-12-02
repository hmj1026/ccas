/**
 * 付款提醒橫幅（payment-reminders-management）。
 *
 * 顯示排程依 `ui_banner` / `both` 管道寫入、尚未過期且帳單未繳的付款提醒；
 * 設定頁「測試發送」寫入的測試橫幅以「[測試]」標示。無橫幅時不渲染。
 */
import { BellRing } from 'lucide-react'
import type { ReminderBannerItem } from '@/lib/types'
import { formatAmount } from '@/lib/utils'

function describeLead(banner: ReminderBannerItem): string {
  if (banner.days_before === null) return ''
  if (banner.days_before === 0) return '今天到期'
  return `${banner.days_before} 天後到期`
}

function describeBanner(banner: ReminderBannerItem): string {
  const prefix = banner.is_test ? '[測試] ' : ''
  const bank = banner.bank_name ?? banner.bank_code
  const lead = describeLead(banner)
  const due = lead ? `${banner.due_date}（${lead}）` : banner.due_date
  return `${prefix}${bank} 應繳 ${formatAmount(banner.total_amount)}，到期日 ${due}`
}

export function ReminderBanner({
  banners,
}: {
  readonly banners: readonly ReminderBannerItem[]
}) {
  if (banners.length === 0) return null

  return (
    <div
      role="status"
      aria-label="付款提醒"
      className="rounded-lg border border-sky-300 bg-sky-500/10 p-3 space-y-2 dark:border-sky-500/40"
    >
      <div className="flex items-center gap-2 text-sm font-semibold text-sky-700 dark:text-sky-300">
        <BellRing className="size-4" />
        付款提醒
      </div>
      <ul className="space-y-1 text-sm text-sky-900 dark:text-sky-200">
        {banners.map((banner) => (
          <li key={`${banner.bill_id}-${banner.kind}`}>
            {describeBanner(banner)}
          </li>
        ))}
      </ul>
    </div>
  )
}
