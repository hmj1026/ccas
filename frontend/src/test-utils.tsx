/**
 * 測試工具 -- 提供 QueryClient + Router 包裝的 render。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, type RenderOptions } from '@testing-library/react'
import type { ReactElement, ReactNode } from 'react'
import { MemoryRouter } from 'react-router'

function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  })
}

export type RenderWithProvidersResult = ReturnType<typeof render> & {
  readonly queryClient: QueryClient
}

let _activeTeardown: (() => Promise<void>) | null = null

export async function teardownActiveProviderRender(): Promise<void> {
  if (_activeTeardown) {
    await _activeTeardown()
    _activeTeardown = null
  }
}

// eslint-disable-next-line react-refresh/only-export-components -- test utility, not a component file
function TestProviders({
  children,
  queryClient,
  initialEntries = ['/'],
}: {
  readonly children: ReactNode
  readonly queryClient: QueryClient
  readonly initialEntries?: readonly string[]
}) {
  return (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[...initialEntries]}>{children}</MemoryRouter>
    </QueryClientProvider>
  )
}

export function renderWithProviders(
  ui: ReactElement,
  options?: Omit<RenderOptions, 'wrapper'> & {
    readonly initialEntries?: readonly string[]
  },
): RenderWithProvidersResult {
  const { initialEntries, ...renderOptions } = options ?? {}
  const queryClient = createTestQueryClient()
  const view = render(ui, {
    wrapper: ({ children }) => (
      <TestProviders queryClient={queryClient} initialEntries={initialEntries}>
        {children}
      </TestProviders>
    ),
    ...renderOptions,
  })
  _activeTeardown = async () => {
    view.unmount()
    queryClient.clear()
    cleanup()
  }
  return { ...view, queryClient }
}

export { createTestQueryClient }