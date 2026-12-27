/**
 * states 測試 -- LoadingState / ErrorState / EmptyState 的預設值與選填分支。
 */
import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { EmptyState, ErrorState, LoadingState } from '../states'
import { renderWithProviders } from '@/test-utils'

describe('shared states', () => {
  it('LoadingState renders default and custom messages', () => {
    const { rerender } = renderWithProviders(<LoadingState />)
    expect(screen.getByRole('status')).toHaveTextContent('載入中...')
    rerender(<LoadingState message="正在計算..." />)
    expect(screen.getByRole('status')).toHaveTextContent('正在計算...')
  })

  it('ErrorState renders default/custom messages, optional retry click, and retrying spinner state', async () => {
    const onRetry = vi.fn()
    const user = userEvent.setup()
    const { container, rerender } = renderWithProviders(<ErrorState />)

    expect(screen.getByRole('alert')).toHaveTextContent('發生錯誤')
    expect(screen.queryByRole('button')).not.toBeInTheDocument()

    rerender(<ErrorState message="伺服器爆炸" onRetry={onRetry} />)
    expect(screen.getByText('伺服器爆炸')).toBeInTheDocument()
    const button = screen.getByRole('button', { name: '重試' })
    expect(button).toBeEnabled()
    expect(container.querySelector('.animate-spin')).toBeNull()
    await user.click(button)
    expect(onRetry).toHaveBeenCalledTimes(1)

    rerender(<ErrorState message="伺服器爆炸" onRetry={onRetry} isRetrying />)
    expect(screen.getByRole('button', { name: '重試中...' })).toBeDisabled()
    expect(container.querySelector('.animate-spin')).not.toBeNull()
  })

  it('EmptyState renders default and custom messages', () => {
    const { rerender } = renderWithProviders(<EmptyState />)
    expect(screen.getByRole('status')).toHaveTextContent('暫無資料')
    rerender(<EmptyState message="找不到符合的交易" />)
    expect(screen.getByRole('status')).toHaveTextContent('找不到符合的交易')
  })
})
