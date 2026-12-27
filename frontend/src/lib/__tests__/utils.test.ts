/**
 * utils 純函式測試 -- 覆蓋 cn / formatDate / formatDueDate / parsePositivePage /
 * formatAmount / formatForeignBalanceAmount / currencyFormatter。
 */
import { describe, expect, it } from 'vitest'
import {
  cn,
  currencyFormatter,
  formatAmount,
  formatDate,
  formatDueDate,
  formatForeignBalanceAmount,
  parsePositivePage,
} from '@/lib/utils'

describe('utils', () => {
  it('cn merges classes, resolves Tailwind conflicts, and drops falsy values', () => {
    const isHidden = false
    const isVisible = true
    expect(cn('px-2', 'py-1')).toBe('px-2 py-1')
    expect(cn('px-2', 'px-4')).toBe('px-4')
    expect(cn('a', isHidden && 'b', null, undefined, isVisible && 'c')).toBe('a c')
  })

  it('formatDate and formatDueDate handle month-only, local YYYY-MM-DD, ISO timestamps, null, and invalid strings', () => {
    expect(formatDate('')).toBe('')
    expect(formatDate('2026-03')).toBe('2026/03')
    // Local-date parsing avoids UTC-midnight shift to the previous day in UTC- zones.
    expect(formatDate('2026-03-15')).toBe('2026/03/15')
    expect(formatDate('2026-03-15T12:00:00')).toBe('2026/03/15')
    expect(formatDate('not-a-date')).toBe('not-a-date')
    expect(formatDate('2026-99')).not.toContain('Invalid Date')
    expect(formatDueDate(null)).toBe('無需繳款')
    expect(formatDueDate('2026-03-15')).toBe('2026/03/15')
  })

  it('parsePositivePage returns valid positive integers and falls back to 1', () => {
    expect(parsePositivePage(null)).toBe(1)
    expect(parsePositivePage('')).toBe(1)
    expect(parsePositivePage('abc')).toBe(1)
    expect(parsePositivePage('0')).toBe(1)
    expect(parsePositivePage('-3')).toBe(1)
    expect(parsePositivePage('1.5')).toBe(1)
    expect(parsePositivePage('4')).toBe(4)
  })

  it('formatAmount formats TWD with $ and non-TWD with currency prefix', () => {
    expect(formatAmount(1234)).toBe('$1,234')
    expect(formatAmount(50, 'USD')).toBe('USD 50')
  })

  it('formatForeignBalanceAmount preserves exact decimal strings, negatives, large numbers, and fallback', () => {
    expect(formatForeignBalanceAmount('6000.00', 'JPY')).toBe('JPY 6,000.00')
    expect(formatForeignBalanceAmount('-50.00', 'JPY')).toBe('JPY -50.00')
    expect(formatForeignBalanceAmount('9007199254740993.01', 'USD')).toBe(
      'USD 9,007,199,254,740,993.01',
    )
    expect(formatForeignBalanceAmount('1000', 'JPY')).toBe('JPY 1,000')
    expect(formatForeignBalanceAmount('N/A', 'USD')).toBe('USD N/A')
  })

  it('currencyFormatter formats number, string, array, and undefined inputs', () => {
    expect(currencyFormatter(1234)).toBe('$1,234')
    expect(currencyFormatter('1234')).toBe('$1,234')
    expect(currencyFormatter(['5'])).toBe('$5')
    expect(currencyFormatter(undefined)).toMatch(/^\$/)
  })
})
