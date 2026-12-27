/**
 * QuerySection 測試 -- loading / error / retry / success render-prop 各分支。
 */
import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { QuerySection, type SectionQuery } from '../query-section'
import { renderWithProviders } from '@/test-utils'

function makeQuery<T>(overrides: Partial<SectionQuery<T>>): SectionQuery<T> {
  return { isLoading: false, error: null, ...overrides }
}

describe('QuerySection', () => {
  it('renders loading state while pending', () => {
    renderWithProviders(
      <QuerySection query={makeQuery<string>({ isLoading: true })}>
        {() => <div>內容</div>}
      </QuerySection>,
    )
    expect(screen.getByText('載入中...')).toBeInTheDocument()
    expect(screen.queryByText('內容')).not.toBeInTheDocument()
  })

  it('renders error without retry when omitted, triggers onRetry, and disables while fetching', async () => {
    const onRetry = vi.fn()
    const user = userEvent.setup()
    const { rerender } = renderWithProviders(
      <QuerySection query={makeQuery<string>({ error: new Error('查詢失敗') })}>
        {() => <div>內容</div>}
      </QuerySection>,
    )
    expect(screen.getByText('查詢失敗')).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()

    rerender(
      <QuerySection
        query={makeQuery<string>({ error: new Error('查詢失敗') })}
        onRetry={onRetry}
      >
        {() => <div>內容</div>}
      </QuerySection>,
    )
    await user.click(screen.getByRole('button', { name: '重試' }))
    expect(onRetry).toHaveBeenCalledTimes(1)

    rerender(
      <QuerySection
        query={makeQuery<string>({
          error: new Error('查詢失敗'),
          isFetching: true,
        })}
        onRetry={onRetry}
      >
        {() => <div>內容</div>}
      </QuerySection>,
    )
    expect(screen.getByRole('button', { name: '重試中...' })).toBeDisabled()
  })

  it('unwraps success data and falls back to an empty array when data is missing', () => {
    const { rerender } = renderWithProviders(
      <QuerySection
        query={makeQuery<string>({
          data: { success: true, data: ['a', 'b'], message: '' },
        })}
      >
        {(data) => <div data-testid="content">{data.join('|')}</div>}
      </QuerySection>,
    )
    expect(screen.getByTestId('content')).toHaveTextContent('a|b')

    rerender(
      <QuerySection query={makeQuery<string>({})}>
        {(data) => <div data-testid="content">len:{data.length}</div>}
      </QuerySection>,
    )
    expect(screen.getByTestId('content')).toHaveTextContent('len:0')
  })
})
