/**
 * ReminderBanner 測試 -- 空陣列不渲染、排程橫幅與測試橫幅的描述。
 */
import { render, screen } from '@testing-library/react'
import { describe, it, expect } from 'vitest'
import { ReminderBanner } from '../reminder-banner'
import type { ReminderBannerItem } from '@/lib/types'

const SCHEDULED: ReminderBannerItem = {
  bill_id: 1,
  bank_code: 'CTBC',
  bank_name: '中國信託',
  total_amount: 12345,
  due_date: '2026-04-15',
  kind: '3day',
  days_before: 3,
  is_test: false,
}

const DUE_TODAY: ReminderBannerItem = {
  ...SCHEDULED,
  bill_id: 2,
  bank_code: 'ESUN',
  bank_name: null,
  kind: '0day',
  days_before: 0,
}

const TEST_BANNER: ReminderBannerItem = {
  ...SCHEDULED,
  kind: 'test',
  days_before: null,
  is_test: true,
}

describe('ReminderBanner', () => {
  it('renders nothing when there are no banners', () => {
    const { container } = render(<ReminderBanner banners={[]} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('describes scheduled reminders with lead time', () => {
    render(<ReminderBanner banners={[SCHEDULED, DUE_TODAY]} />)
    expect(screen.getByRole('status', { name: '付款提醒' })).toBeInTheDocument()
    expect(
      screen.getByText('中國信託 應繳 $12,345，到期日 2026-04-15（3 天後到期）'),
    ).toBeInTheDocument()
    expect(
      screen.getByText('ESUN 應繳 $12,345，到期日 2026-04-15（今天到期）'),
    ).toBeInTheDocument()
  })

  it('marks test banners', () => {
    render(<ReminderBanner banners={[TEST_BANNER]} />)
    expect(
      screen.getByText('[測試] 中國信託 應繳 $12,345，到期日 2026-04-15'),
    ).toBeInTheDocument()
  })
})
