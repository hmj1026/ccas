/**
 * useFilterParams 測試 -- 驗證單鍵 / 批次更新、bank → bank_code 別名、
 * 空值刪除、replace: true 與 resetPage 分支。
 */
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { MemoryRouter, useNavigationType, useSearchParams } from 'react-router'
import { useFilterParams } from '@/lib/use-filter-params'

function Harness({ resetPage = false }: { readonly resetPage?: boolean }) {
  const setFilter = useFilterParams(resetPage)
  const [params] = useSearchParams()
  const navType = useNavigationType()
  return (
    <>
      <output data-testid="search">{params.toString()}</output>
      <output data-testid="nav-type">{navType}</output>
      <button type="button" onClick={() => setFilter('year', '2026')}>
        set-year
      </button>
      <button type="button" onClick={() => setFilter('bank', 'CTBC')}>
        set-bank
      </button>
      <button type="button" onClick={() => setFilter('category', '')}>
        clear-cat
      </button>
      <button
        type="button"
        onClick={() => setFilter({ month: '', year: '2026', bank: undefined })}
      >
        batch-year
      </button>
    </>
  )
}

function renderHarness(initialEntry = '/', resetPage = false) {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Harness resetPage={resetPage} />
    </MemoryRouter>,
  )
}

function searchString() {
  return screen.getByTestId('search').textContent ?? ''
}

describe('useFilterParams', () => {
  it('sets keys, aliases bank to bank_code, deletes empty values, and uses replace navigation', async () => {
    const user = userEvent.setup()
    renderHarness('/?category=food')

    await user.click(screen.getByRole('button', { name: 'set-year' }))
    expect(searchString()).toBe('category=food&year=2026')
    expect(screen.getByTestId('nav-type')).toHaveTextContent('REPLACE')

    await user.click(screen.getByRole('button', { name: 'set-bank' }))
    expect(new URLSearchParams(searchString()).get('bank_code')).toBe('CTBC')

    await user.click(screen.getByRole('button', { name: 'clear-cat' }))
    expect(new URLSearchParams(searchString()).has('category')).toBe(false)
  })

  it('applies batched updates in a single replace navigation while skipping undefined keys', async () => {
    const user = userEvent.setup()
    renderHarness('/?month=2026-03&bank_code=ESUN&page=3', true)

    await user.click(screen.getByRole('button', { name: 'batch-year' }))
    const params = new URLSearchParams(searchString())
    expect(params.get('year')).toBe('2026')
    expect(params.has('month')).toBe(false)
    expect(params.get('bank_code')).toBe('ESUN')
    expect(params.has('page')).toBe(false)
    expect(screen.getByTestId('nav-type')).toHaveTextContent('REPLACE')
  })

  it('preserves page when resetPage is false', async () => {
    const user = userEvent.setup()
    renderHarness('/?page=3', false)

    await user.click(screen.getByRole('button', { name: 'set-year' }))
    const params = new URLSearchParams(searchString())
    expect(params.get('page')).toBe('3')
    expect(params.get('year')).toBe('2026')
  })
})
