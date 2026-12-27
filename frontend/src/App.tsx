/**
 * 應用程式根元件。
 *
 * 設定 React Query（智慧重試跳過 4xx + 全域 401 session 失效）與 React Router，
 * 並將 ErrorBoundary 置於 Router 內隨 pathname 重置，先驗證 session 再載入 dashboard 路由。
 */
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from '@tanstack/react-query'
import { lazy, Suspense, useState, type ReactNode } from 'react'
import { BrowserRouter, Link, Navigate, Route, Routes, useLocation } from 'react-router'
import AuthGuard from '@/components/auth-guard'
import Layout from '@/components/layout'
import { ErrorBoundary } from '@/components/shared/error-boundary'
import { LoadingState } from '@/components/shared/states'
import { ApiError } from '@/lib/api-client'
import { AUTH_SESSION_QUERY_KEY } from '@/lib/auth'
import LoginPage from '@/pages/login'
import {
  importBills,
  importInsights,
  importOperations,
  importOverview,
  importSettings,
  importSettingsBudgets,
  importSettingsMerchantCorrections,
  importSettingsReminders,
  importSettingsRules,
  importSetupAdmin,
  importSetupBanks,
  importSetupGmail,
  importSetupGmailCallback,
  importSetupLayout,
  importSetupLoginCredentials,
  importSetupSecrets,
  importTransactionDetail,
  importTransactions,
} from '@/lib/route-imports'

const OverviewPage = lazy(importOverview)
const TransactionsPage = lazy(importTransactions)
const TransactionDetailPage = lazy(importTransactionDetail)
const InsightsPage = lazy(importInsights)
const BillsPage = lazy(importBills)
const OperationsPage = lazy(importOperations)
const SettingsPage = lazy(importSettings)
const SettingsRemindersPage = lazy(importSettingsReminders)
const SettingsBudgetsPage = lazy(importSettingsBudgets)
const SettingsRulesPage = lazy(importSettingsRules)
const SettingsMerchantCorrectionsPage = lazy(importSettingsMerchantCorrections)
const SetupLayout = lazy(importSetupLayout)
const SetupGmailPage = lazy(importSetupGmail)
const SetupGmailCallbackPage = lazy(importSetupGmailCallback)
const SetupBanksPage = lazy(importSetupBanks)
const SetupSecretsPage = lazy(importSetupSecrets)
const SetupLoginCredentialsPage = lazy(importSetupLoginCredentials)
const SetupAdminPage = lazy(importSetupAdmin)

function createQueryClient() {
  function handleUnauthorized(error: unknown) {
    if (error instanceof ApiError && error.status === 401) {
      // Session 已過期：標記未登入讓 AuthGuard 導向 /login，取消飛行中查詢並清除非 active 快取，
      // 避免於 AuthGuard 卸載前移除 active query 而觸發重複 fetch。
      client.setQueryData(AUTH_SESSION_QUERY_KEY, false)
      void client.cancelQueries({
        predicate: (query) => query.queryKey[0] !== 'auth',
      })
      client.removeQueries({
        type: 'inactive',
        predicate: (query) => query.queryKey[0] !== 'auth',
      })
    }
  }

  const client: QueryClient = new QueryClient({
    queryCache: new QueryCache({
      onError: (error, query) => {
        if (query.queryKey[0] === 'auth') return
        handleUnauthorized(error)
      },
    }),
    mutationCache: new MutationCache({
      onError: (error) => {
        handleUnauthorized(error)
      },
    }),
    defaultOptions: {
      queries: {
        staleTime: 30_000,
        retry: (failureCount, error) => {
          if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
            return false
          }
          return failureCount < 1
        },
        refetchOnWindowFocus: false,
      },
    },
  })

  return client
}

function RouterErrorBoundary({ children }: { readonly children: ReactNode }) {
  const { pathname } = useLocation()
  return <ErrorBoundary resetKey={pathname}>{children}</ErrorBoundary>
}

function NotFoundPage() {
  return (
    <div className="flex min-h-[50vh] flex-col items-center justify-center gap-3 text-center">
      <h1 className="text-2xl font-bold">找不到頁面</h1>
      <p className="text-sm text-muted-foreground">
        您造訪的路徑不存在，或已被移動。
      </p>
      <Link to="/overview" className="text-sm font-medium text-primary hover:underline">
        返回總覽
      </Link>
    </div>
  )
}

function App() {
  const [queryClient] = useState(createQueryClient)

  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <RouterErrorBoundary>
          <Routes>
            <Route path="login" element={<LoginPage />} />
            <Route
              element={
                <AuthGuard>
                  <Layout />
                </AuthGuard>
              }
            >
              <Route index element={<Navigate to="/overview" replace />} />
              <Route path="overview" element={<Suspense fallback={<LoadingState />}><OverviewPage /></Suspense>} />
              <Route path="transactions" element={<Suspense fallback={<LoadingState />}><TransactionsPage /></Suspense>} />
              <Route path="transactions/:id" element={<Suspense fallback={<LoadingState />}><TransactionDetailPage /></Suspense>} />
              <Route path="insights" element={<Suspense fallback={<LoadingState />}><InsightsPage /></Suspense>} />
              <Route path="analytics" element={<Navigate to="/insights" replace />} />
              <Route path="bills" element={<Suspense fallback={<LoadingState />}><BillsPage /></Suspense>} />
              <Route path="operations" element={<Suspense fallback={<LoadingState />}><OperationsPage /></Suspense>} />
              <Route path="settings" element={<Suspense fallback={<LoadingState />}><SettingsPage /></Suspense>} />
              <Route path="settings/reminders" element={<Suspense fallback={<LoadingState />}><SettingsRemindersPage /></Suspense>} />
              <Route path="settings/budgets" element={<Suspense fallback={<LoadingState />}><SettingsBudgetsPage /></Suspense>} />
              <Route path="settings/rules" element={<Suspense fallback={<LoadingState />}><SettingsRulesPage /></Suspense>} />
              <Route path="settings/merchant-corrections" element={<Suspense fallback={<LoadingState />}><SettingsMerchantCorrectionsPage /></Suspense>} />
              <Route
                path="setup"
                element={<Suspense fallback={<LoadingState />}><SetupLayout /></Suspense>}
              >
                <Route index element={<Navigate to="/setup/gmail" replace />} />
                <Route
                  path="gmail"
                  element={<Suspense fallback={<LoadingState />}><SetupGmailPage /></Suspense>}
                />
                <Route
                  path="gmail/callback"
                  element={<Suspense fallback={<LoadingState />}><SetupGmailCallbackPage /></Suspense>}
                />
                <Route
                  path="banks"
                  element={<Suspense fallback={<LoadingState />}><SetupBanksPage /></Suspense>}
                />
                <Route
                  path="secrets"
                  element={<Suspense fallback={<LoadingState />}><SetupSecretsPage /></Suspense>}
                />
                <Route
                  path="login-credentials"
                  element={<Suspense fallback={<LoadingState />}><SetupLoginCredentialsPage /></Suspense>}
                />
                <Route
                  path="admin"
                  element={<Suspense fallback={<LoadingState />}><SetupAdminPage /></Suspense>}
                />
              </Route>
              <Route path="*" element={<NotFoundPage />} />
            </Route>
          </Routes>
        </RouterErrorBoundary>
      </BrowserRouter>
    </QueryClientProvider>
  )
}

export default App
