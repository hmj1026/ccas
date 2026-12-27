/**
 * 全應用 Error Boundary（R01）。
 *
 * 捕捉子樹 render 例外與 lazy chunk 載入失敗，避免整頁白屏：
 * - 一般 render 例外：顯示錯誤畫面 + 重試鈕（重置 boundary 狀態）。
 * - chunk 載入失敗（部署後舊 chunk 失效常見）：透過 sessionStorage 節流
 *   （60 秒內最多自動重整 1 次），避免斷網或 502 時陷入無限重整迴圈。
 * - 路由切換（`resetKey` 變更）時自動重置錯誤狀態，避免切頁後仍卡錯誤畫面。
 */
import { Component, type ErrorInfo, type ReactNode } from 'react'
import { AlertCircle } from 'lucide-react'
import { Button } from '@/components/ui/button'

interface ErrorBoundaryProps {
  readonly children: ReactNode
  /** 路由 pathname 等識別鍵；變更時自動重置錯誤狀態。 */
  readonly resetKey?: string
}

interface ErrorBoundaryState {
  readonly error: Error | null
}

const CHUNK_ERROR_PATTERN =
  /Loading chunk|Failed to fetch dynamically imported module|Importing a module script failed/i

export const CHUNK_RELOAD_STORAGE_KEY = 'ccas:chunk-reload-ts'
export const CHUNK_RELOAD_COOLDOWN_MS = 60_000

/**
 * 嘗試以 sessionStorage 節流執行 chunk 失效自動重整（60 秒內最多 1 次）。
 * 若在冷卻期間內或 storage 不可用導致無法安全節流，回傳 `false` 改顯示錯誤畫面。
 */
function tryThrottledChunkReload(): boolean {
  try {
    const now = Date.now()
    const raw = window.sessionStorage.getItem(CHUNK_RELOAD_STORAGE_KEY)
    const lastReloadAt = raw ? Number(raw) : NaN
    if (Number.isFinite(lastReloadAt) && now - lastReloadAt < CHUNK_RELOAD_COOLDOWN_MS) {
      return false
    }
    window.sessionStorage.setItem(CHUNK_RELOAD_STORAGE_KEY, String(now))
  } catch {
    return false
  }
  window.location.reload()
  return true
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error }
  }

  componentDidUpdate(prevProps: ErrorBoundaryProps): void {
    if (this.state.error !== null && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ error: null })
    }
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // chunk 失效時節流自動 reload；已達冷卻上限或其他錯誤則記錄並顯示 fallback。
    if (CHUNK_ERROR_PATTERN.test(error.message) && tryThrottledChunkReload()) {
      return
    }
    console.error('[ErrorBoundary] 未預期的 render 例外', error, info.componentStack)
  }

  private readonly handleRetry = (): void => {
    this.setState({ error: null })
  }

  render(): ReactNode {
    if (this.state.error === null) {
      return this.props.children
    }

    return (
      <div
        role="alert"
        className="flex min-h-[60vh] flex-col items-center justify-center gap-4 px-6 text-center"
      >
        <AlertCircle className="size-10 text-destructive" aria-hidden="true" />
        <div>
          <p className="text-lg font-semibold">頁面發生錯誤</p>
          <p className="mt-1 text-sm text-muted-foreground">
            請重試，或重新整理頁面。若問題持續，請稍後再試。
          </p>
        </div>
        <div className="flex gap-2">
          <Button variant="outline" onClick={this.handleRetry}>
            重試
          </Button>
          <Button onClick={() => window.location.reload()}>重新整理</Button>
        </div>
      </div>
    )
  }
}
