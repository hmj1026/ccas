/**
 * PrefetchLink 測試 -- 渲染 NavLink、hover/focus 觸發一次預載、失敗後可重試。
 */
import { fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { PrefetchLink } from '../prefetch-link'
import { renderWithProviders } from '@/test-utils'

describe('PrefetchLink', () => {
  it('renders href and triggers prefetch once across mouseEnter and focus', () => {
    const onPrefetch = vi.fn().mockResolvedValue(undefined)
    renderWithProviders(
      <PrefetchLink to="/overview" onPrefetch={onPrefetch}>
        總覽
      </PrefetchLink>,
    )
    const link = screen.getByRole('link', { name: '總覽' })
    expect(link).toHaveAttribute('href', '/overview')

    fireEvent.mouseEnter(link)
    fireEvent.mouseEnter(link)
    fireEvent.focus(link)
    expect(onPrefetch).toHaveBeenCalledTimes(1)
  })

  it('retries prefetch after a previous attempt rejects', async () => {
    const onPrefetch = vi
      .fn()
      .mockRejectedValueOnce(new Error('chunk error'))
      .mockResolvedValue(undefined)
    renderWithProviders(
      <PrefetchLink to="/overview" onPrefetch={onPrefetch}>
        總覽
      </PrefetchLink>,
    )
    const link = screen.getByRole('link', { name: '總覽' })

    fireEvent.focus(link)
    expect(onPrefetch).toHaveBeenCalledTimes(1)

    await Promise.resolve()
    await Promise.resolve()

    fireEvent.mouseEnter(link)
    expect(onPrefetch).toHaveBeenCalledTimes(2)
  })
})
