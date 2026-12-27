/**
 * ErrorBoundary 測試（R01）：一般例外 fallback、重試、sessionStorage 節流 chunk reload 與 resetKey 重置。
 */
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  CHUNK_RELOAD_STORAGE_KEY,
  ErrorBoundary,
} from '@/components/shared/error-boundary'

function Boom({ message = 'render 爆炸' }: { readonly message?: string }): never {
  throw new Error(message)
}

let consoleSpy: ReturnType<typeof vi.spyOn>

beforeEach(() => {
  window.sessionStorage.clear()
  consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
})

afterEach(() => {
  consoleSpy.mockRestore()
  vi.restoreAllMocks()
})

describe('ErrorBoundary', () => {
  it('renders children normally, shows fallback on error, and resets on retry or resetKey change', async () => {
    const user = userEvent.setup()
    const { rerender } = render(
      <ErrorBoundary resetKey="/overview">
        <p>正常內容</p>
      </ErrorBoundary>,
    )
    expect(screen.getByText('正常內容')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()

    // Throw on /overview -> fallback renders.
    rerender(
      <ErrorBoundary resetKey="/overview">
        <Boom />
      </ErrorBoundary>,
    )
    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(screen.getByText('頁面發生錯誤')).toBeInTheDocument()

    // Clicking 重試 clears error (child still throws -> alert remains without crashing).
    await user.click(screen.getByRole('button', { name: '重試' }))
    expect(screen.getByRole('alert')).toBeInTheDocument()

    // Navigating to a new pathname (resetKey change) clears error and mounts new children.
    rerender(
      <ErrorBoundary resetKey="/bills">
        <p>帳單頁內容</p>
      </ErrorBoundary>,
    )
    expect(screen.getByText('帳單頁內容')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('throttles automatic reload for chunk errors to at most once per 60s via sessionStorage', () => {
    const reloadMock = vi.fn()
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, reload: reloadMock },
    })

    try {
      // First chunk error triggers reload and records timestamp.
      const { unmount } = render(
        <ErrorBoundary>
          <Boom message="Failed to fetch dynamically imported module /assets/x.js" />
        </ErrorBoundary>,
      )
      expect(reloadMock).toHaveBeenCalledTimes(1)
      expect(window.sessionStorage.getItem(CHUNK_RELOAD_STORAGE_KEY)).toBeTruthy()
      unmount()

      // Second chunk error within cooldown does NOT reload again and shows fallback.
      render(
        <ErrorBoundary>
          <Boom message="Loading chunk 42 failed" />
        </ErrorBoundary>,
      )
      expect(reloadMock).toHaveBeenCalledTimes(1)
      expect(screen.getByRole('alert')).toBeInTheDocument()
    } finally {
      Object.defineProperty(window, 'location', {
        configurable: true,
        value: originalLocation,
      })
    }
  })

  it('falls back to error UI without reloading when sessionStorage throws', () => {
    const reloadMock = vi.fn()
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, reload: reloadMock },
    })
    const getItemSpy = vi
      .spyOn(Storage.prototype, 'getItem')
      .mockImplementation(() => {
        throw new Error('storage blocked')
      })

    try {
      render(
        <ErrorBoundary>
          <Boom message="Importing a module script failed" />
        </ErrorBoundary>,
      )
      expect(reloadMock).not.toHaveBeenCalled()
      expect(screen.getByRole('alert')).toBeInTheDocument()
    } finally {
      getItemSpy.mockRestore()
      Object.defineProperty(window, 'location', {
        configurable: true,
        value: originalLocation,
      })
    }
  })
})
