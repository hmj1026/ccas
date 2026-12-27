/**
 * Transaction detail 頁面編輯狀態的 pure controller（無 React / DOM 依賴）。
 *
 * 從 ``transaction-detail.tsx`` 抽出 note / merchant_alias debounce、
 * category / tags 立即 commit、reset override 等狀態轉換邏輯，讓
 * ``useTransactionEdit`` hook 只負責把 controller 接上 React Query 與
 * ``useSyncExternalStore``，同時讓這些轉換能在無 DOM 環境下被單元測試涵蓋。
 */
import type {
  ApiResponse,
  TransactionDetailItem,
  TransactionUpdateRequest,
} from '@/lib/types'

export const NOTE_DEBOUNCE_MS = 500
export const ALIAS_DEBOUNCE_MS = 500
export const SAVED_RESET_MS = 2000

/** note / merchant_alias 自動儲存的狀態；category / tags 的立即 commit 不使用此欄位。 */
export type SaveStatus = 'idle' | 'saving' | 'saved' | 'error'

/** 計時器 handle 的型別（沿用 ``setTimeout`` 回傳型別，容許測試注入 fake clock）。 */
export type TimerHandle = ReturnType<typeof setTimeout>

/** 可注入的計時器介面，預設實作在呼叫當下才存取全域 ``setTimeout`` / ``clearTimeout``。 */
export interface EditScheduler {
  setTimeout(fn: () => void, ms: number): TimerHandle
  clearTimeout(handle: TimerHandle): void
}

const defaultScheduler: EditScheduler = {
  setTimeout: (fn, ms) => setTimeout(fn, ms),
  clearTimeout: (handle) => clearTimeout(handle),
}

export interface TransactionEditDeps {
  patch(
    body: TransactionUpdateRequest,
  ): Promise<ApiResponse<TransactionDetailItem>>
  reset(): Promise<ApiResponse<TransactionDetailItem>>
  setCache(resp: ApiResponse<TransactionDetailItem>): void
  scheduler?: EditScheduler
  debounceMs?: number
  savedResetMs?: number
}

export interface TransactionEditState {
  readonly noteDraft: string | null
  readonly aliasDraft: string | null
  readonly tagInput: string
  readonly saveStatus: SaveStatus
  readonly error: Error | null
  readonly isResetting: boolean
}

export interface TransactionEditController {
  getSnapshot(): TransactionEditState
  subscribe(listener: () => void): () => void
  /** 只儲存最新的 server detail，不觸發 notify——供 render 期間呼叫。 */
  syncServerDetail(detail: TransactionDetailItem | undefined): void
  noteValue(): string
  aliasValue(): string
  setNoteDraft(value: string): void
  flushNote(): void
  setAliasDraft(value: string): void
  flushAlias(): void
  setTagInput(value: string): void
  changeCategory(categoryId: number): void
  addTag(): void
  removeTag(tag: string): void
  resetOverride(): void
  /** 掛載時呼叫；StrictMode 會在同一個 controller 上 dispose 後重新掛載。 */
  activate(): void
  dispose(): void
}

function toError(err: unknown): Error {
  return err instanceof Error ? err : new Error(String(err))
}

/**
 * 建立交易編輯 controller，管理 note / alias debounce、category / tags 立即
 * commit、reset override 等狀態轉換。所有狀態變更皆透過 ``subscribe`` 通知。
 */
export function createTransactionEditController(
  deps: TransactionEditDeps,
): TransactionEditController {
  const scheduler = deps.scheduler ?? defaultScheduler
  const debounceMs = deps.debounceMs ?? NOTE_DEBOUNCE_MS
  const savedResetMs = deps.savedResetMs ?? SAVED_RESET_MS

  let detail: TransactionDetailItem | undefined
  let disposed = false
  let inFlightNote: string | null = null
  let inFlightAlias: string | null = null

  let state: TransactionEditState = {
    noteDraft: null,
    aliasDraft: null,
    tagInput: '',
    saveStatus: 'idle',
    error: null,
    isResetting: false,
  }
  const listeners = new Set<() => void>()

  let noteTimer: TimerHandle | null = null
  let aliasTimer: TimerHandle | null = null
  let savedResetTimer: TimerHandle | null = null

  function setState(patch: Partial<TransactionEditState>) {
    if (disposed) return
    state = { ...state, ...patch }
    for (const listener of listeners) listener()
  }

  // 草稿的比較基準：送出中的值優先，否則改回原值時會誤判為「沒有變更」。
  function savedNote() {
    return inFlightNote ?? detail?.note ?? ''
  }

  function savedAlias() {
    return inFlightAlias ?? detail?.merchant_alias
  }

  function clearNoteTimer() {
    if (noteTimer !== null) {
      scheduler.clearTimeout(noteTimer)
      noteTimer = null
    }
  }

  function clearAliasTimer() {
    if (aliasTimer !== null) {
      scheduler.clearTimeout(aliasTimer)
      aliasTimer = null
    }
  }

  function clearSavedResetTimer() {
    if (savedResetTimer !== null) {
      scheduler.clearTimeout(savedResetTimer)
      savedResetTimer = null
    }
  }

  function autoSave(body: TransactionUpdateRequest) {
    const sentNote = body.note
    const sentAlias = body.merchant_alias
    if (sentNote !== undefined) inFlightNote = sentNote
    if (sentAlias !== undefined) inFlightAlias = sentAlias

    clearSavedResetTimer()
    setState({ saveStatus: 'saving', error: null })
    deps
      .patch(body)
      .then((resp) => {
        detail = resp.data
        deps.setCache(resp)
        if (disposed) return
        const nextPatch: Partial<TransactionEditState> = {
          saveStatus: 'saved',
          ...(sentNote !== undefined && state.noteDraft === sentNote
            ? { noteDraft: null }
            : {}),
          ...(sentAlias !== undefined && state.aliasDraft === sentAlias
            ? { aliasDraft: null }
            : {}),
        }
        setState(nextPatch)
        savedResetTimer = scheduler.setTimeout(() => {
          savedResetTimer = null
          setState({ saveStatus: 'idle' })
        }, savedResetMs)
      })
      .catch((err: unknown) => {
        setState({ saveStatus: 'error', error: toError(err) })
      })
      .finally(() => {
        if (sentNote !== undefined && inFlightNote === sentNote) {
          inFlightNote = null
        }
        if (sentAlias !== undefined && inFlightAlias === sentAlias) {
          inFlightAlias = null
        }
      })
  }

  function commit(body: TransactionUpdateRequest) {
    setState({ error: null })
    deps
      .patch(body)
      .then((resp) => {
        detail = resp.data
        deps.setCache(resp)
      })
      .catch((err: unknown) => {
        setState({ error: toError(err) })
      })
  }

  return {
    getSnapshot() {
      return state
    },
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    syncServerDetail(nextDetail) {
      detail = nextDetail
    },
    noteValue() {
      return state.noteDraft ?? detail?.note ?? ''
    },
    aliasValue() {
      return state.aliasDraft ?? detail?.merchant_alias ?? ''
    },
    setNoteDraft(value) {
      clearNoteTimer()
      setState({ noteDraft: value })
      if (value !== savedNote()) {
        noteTimer = scheduler.setTimeout(() => {
          noteTimer = null
          autoSave({ note: value })
        }, debounceMs)
      }
    },
    flushNote() {
      if (
        state.noteDraft !== null &&
        state.noteDraft !== savedNote()
      ) {
        clearNoteTimer()
        autoSave({ note: state.noteDraft })
      }
    },
    setAliasDraft(value) {
      clearAliasTimer()
      setState({ aliasDraft: value })
      if (value !== savedAlias()) {
        aliasTimer = scheduler.setTimeout(() => {
          aliasTimer = null
          autoSave({ merchant_alias: value })
        }, debounceMs)
      }
    },
    flushAlias() {
      if (
        state.aliasDraft !== null &&
        state.aliasDraft !== savedAlias()
      ) {
        clearAliasTimer()
        autoSave({ merchant_alias: state.aliasDraft })
      }
    },
    setTagInput(value) {
      setState({ tagInput: value })
    },
    changeCategory(categoryId) {
      commit({ category_id: categoryId })
    },
    addTag() {
      const trimmed = state.tagInput.trim()
      if (!trimmed || !detail) return
      if (detail.tags.includes(trimmed)) {
        setState({ tagInput: '' })
        return
      }
      commit({ tags: [...detail.tags, trimmed] })
      setState({ tagInput: '' })
    },
    removeTag(tag) {
      if (!detail) return
      commit({ tags: detail.tags.filter((t) => t !== tag) })
    },
    resetOverride() {
      setState({ isResetting: true, error: null })
      deps
        .reset()
        .then((resp) => {
          detail = resp.data
          deps.setCache(resp)
        })
        .catch((err: unknown) => {
          setState({ error: toError(err) })
        })
        .finally(() => {
          setState({ isResetting: false })
        })
    },
    activate() {
      disposed = false
    },
    dispose() {
      // 卸載前若尚有等待 debounce 的未送出草稿，best-effort 合併送出並更新快取，
      // 之後標記 disposed 避免非同步回呼觸發 setState 或新計時器。
      const pendingPatch: { note?: string; merchant_alias?: string } = {}
      if (
        noteTimer !== null &&
        state.noteDraft !== null &&
        state.noteDraft !== savedNote()
      ) {
        pendingPatch.note = state.noteDraft
      }
      if (
        aliasTimer !== null &&
        state.aliasDraft !== null &&
        state.aliasDraft !== savedAlias()
      ) {
        pendingPatch.merchant_alias = state.aliasDraft
      }
      clearNoteTimer()
      clearAliasTimer()
      clearSavedResetTimer()
      disposed = true
      listeners.clear()
      if (
        pendingPatch.note !== undefined ||
        pendingPatch.merchant_alias !== undefined
      ) {
        void deps
          .patch(pendingPatch)
          .then((resp) => {
            deps.setCache(resp)
          })
          .catch(() => {
            // 卸載後背景 flush 失敗靜默略過，避免 unhandled rejection
          })
      }
    },
  }
}
