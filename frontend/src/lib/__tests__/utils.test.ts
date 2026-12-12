/**
 * utils 純函式測試 -- 覆蓋 cn / formatDate / formatAmount / formatForeignBalanceAmount / currencyFormatter。
 */
import { describe, expect, it } from 'vitest'
import {
  cn,
  currencyFormatter,
  formatAmount,
  formatDate,
  formatDueDate,
  formatForeignBalanceAmount,
} from '@/lib/utils'

describe('cn', () => {
  it('merges multiple classes into one string', () => {
    expect(cn('px-2', 'py-1')).toBe('px-2 py-1')
  })

  it('resolves Tailwind conflicts keeping the last class', () => {
    expect(cn('px-2', 'px-4')).toBe('px-4')
  })

  it('drops falsey conditional arguments', () => {
    const isHidden = false
    expect(cn('a', isHidden && 'b', null, undefined, 'c')).toBe('a c')
  })

  it('keeps truthy conditional arguments', () => {
    const isVisible = true
    expect(cn('px-2', isVisible && 'py-1')).toBe('px-2 py-1')
  })
})

describe('formatDueDate', () => {
  it('shows 無需繳款 for a bill without a due date', () => {
    expect(formatDueDate(null)).toBe('無需繳款')
  })

  it('formats a due date like formatDate', () => {
    expect(formatDueDate('2026-03-15')).toBe(formatDate('2026-03-15'))
  })
})

describe('formatDate', () => {
  it('returns empty string unchanged', () => {
    expect(formatDate('')).toBe('')
  })

  it('formats a YYYY-MM month-only value to a zh-TW year/month string', () => {
    const result = formatDate('2026-03')
    expect(result).toContain('2026')
    expect(result).not.toContain('Invalid Date')
  })

  it('formats a full YYYY-MM-DD date to a zh-TW date string', () => {
    const result = formatDate('2026-03-15')
    expect(result).toContain('2026')
    expect(result).not.toContain('Invalid Date')
  })

  it('falls back to the original string when the date is unparseable', () => {
    expect(formatDate('not-a-date')).toBe('not-a-date')
  })

  it('formats an out-of-range month-only value via Date normalization (no Invalid Date)', () => {
    // JS Date 會把溢位的月份正規化（month 99 → 進位到後續年份），
    // 因此 month-only 分支不會產生 Invalid Date，不會回退原字串。
    const result = formatDate('2026-99')
    expect(result).not.toContain('Invalid Date')
    expect(result.length).toBeGreaterThan(0)
  })
})

describe('formatAmount', () => {
  it('formats a TWD amount with a $ prefix and thousands separator', () => {
    expect(formatAmount(1234)).toBe('$1,234')
  })

  it('formats a non-TWD amount with the currency code prefix', () => {
    expect(formatAmount(50, 'USD')).toBe('USD 50')
  })
})

describe('formatForeignBalanceAmount', () => {
  it('formats exact decimal strings with thousands separators and trailing zeros preserved', () => {
    expect(formatForeignBalanceAmount('6000.00', 'JPY')).toBe('JPY 6,000.00')
    expect(formatForeignBalanceAmount('12.34', 'USD')).toBe('USD 12.34')
  })

  it('formats negative decimal strings consistently', () => {
    expect(formatForeignBalanceAmount('-50.00', 'JPY')).toBe('JPY -50.00')
  })

  it('formats large numbers without floating-point precision loss', () => {
    expect(formatForeignBalanceAmount('1234567.89', 'USD')).toBe('USD 1,234,567.89')
    expect(formatForeignBalanceAmount('9007199254740993.01', 'USD')).toBe(
      'USD 9,007,199,254,740,993.01',
    )
  })

  it('formats integer decimal strings without adding fractional digits', () => {
    expect(formatForeignBalanceAmount('1000', 'JPY')).toBe('JPY 1,000')
  })
})

describe('currencyFormatter', () => {
  it('formats a number with a $ prefix and thousands separator', () => {
    expect(currencyFormatter(1234)).toBe('$1,234')
  })

  it('formats a string input', () => {
    expect(currencyFormatter('1234')).toBe('$1,234')
  })

  it('formats a single-element array input', () => {
    expect(currencyFormatter(['5'])).toBe('$5')
  })

  it('produces a $-prefixed string for undefined input', () => {
    expect(currencyFormatter(undefined)).toMatch(/^\$/)
  })
})
