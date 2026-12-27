/**
 * transaction-edit controller 純邏輯測試（無 DOM）：draft debounce、成功清草稿、
 * blur flush 去重、category/tag commit、失敗處理、reset override 與 dispose 卸載保護。
 */
import { describe, expect, it, vi } from 'vitest'
import {
  createTransactionEditController,
  NOTE_DEBOUNCE_MS,
  SAVED_RESET_MS,
  type EditScheduler,
  type TimerHandle,
  type TransactionEditDeps,
} from '@/lib/transaction-edit'
import type { ApiResponse, TransactionDetailItem } from '@/lib/types'

function makeClock() {
  let now = 0
  let nextId = 1
  const timers = new Map<number, { time: number; fn: () => void }>()

  const scheduler: EditScheduler = {
    setTimeout(fn, ms) {
      const id = nextId++
      timers.set(id, { time: now + ms, fn })
      return id as unknown as TimerHandle
    },
    clearTimeout(handle) {
      timers.delete(handle as unknown as number)
    },
  }

  function tick(ms: number) {
    now += ms
    let firedSomething = true
    while (firedSomething) {
      firedSomething = false
      const due = Array.from(timers.entries())
        .filter(([, t]) => t.time <= now)
        .sort((a, b) => a[1].time - b[1].time)
      for (const [id, t] of due) {
        if (!timers.has(id)) continue
        timers.delete(id)
        t.fn()
        firedSomething = true
      }
    }
  }

  return { scheduler, tick }
}

async function flush() {
  await Promise.resolve()
  await Promise.resolve()
}

const BASE_DETAIL: TransactionDetailItem = {
  id: 42,
  bill_id: 7,
  trans_date: '2026-03-15',
  posting_date: null,
  merchant: 'Starbucks',
  amount: 150,
  currency: 'TWD',
  original_amount: null,
  card_last4: '1234',
  category: '餐飲',
  bank_code: 'CTBC',
  billing_month: '2026-03',
  installment_current: null,
  installment_total: null,
  note: null,
  manual_category_override: false,
  tags: [],
  merchant_alias: '',
  updated_at: '2026-03-16T10:00:00',
}

function okResponse(
  data: TransactionDetailItem,
): ApiResponse<TransactionDetailItem> {
  return { success: true, data, message: '' }
}

function makeHarness(overrides: Partial<TransactionEditDeps> = {}) {
  const clock = makeClock()
  const deps: TransactionEditDeps = {
    patch: vi.fn().mockImplementation((body) =>
      Promise.resolve(okResponse({ ...BASE_DETAIL, ...body })),
    ),
    reset: vi.fn().mockResolvedValue(okResponse(BASE_DETAIL)),
    setCache: vi.fn(),
    scheduler: clock.scheduler,
    ...overrides,
  }
  const controller = createTransactionEditController(deps)
  controller.syncServerDetail(BASE_DETAIL)
  return {
    clock,
    patch: deps.patch as ReturnType<typeof vi.fn>,
    reset: deps.reset as ReturnType<typeof vi.fn>,
    setCache: deps.setCache as ReturnType<typeof vi.fn>,
    controller,
  }
}

describe('createTransactionEditController', () => {
  it('falls back to server values and collapses rapid note/alias edits into debounced PATCHes that clear drafts', async () => {
    const { controller, clock, patch, setCache } = makeHarness()
    expect(controller.noteValue()).toBe('')
    expect(controller.aliasValue()).toBe('')

    controller.syncServerDetail({ ...BASE_DETAIL, note: '既有備註' })
    expect(controller.noteValue()).toBe('既有備註')

    // Draft equal to server value schedules no PATCH.
    controller.setNoteDraft('既有備註')
    clock.tick(NOTE_DEBOUNCE_MS)
    expect(patch).not.toHaveBeenCalled()

    // Rapid edits collapse to one PATCH and clear noteDraft on success.
    controller.setNoteDraft('a')
    controller.setNoteDraft('abc')
    expect(controller.noteValue()).toBe('abc')
    clock.tick(NOTE_DEBOUNCE_MS)
    await flush()

    expect(patch).toHaveBeenCalledTimes(1)
    expect(patch).toHaveBeenCalledWith({ note: 'abc' })
    expect(setCache).toHaveBeenCalledTimes(1)
    expect(controller.getSnapshot().noteDraft).toBeNull()
    expect(controller.getSnapshot().saveStatus).toBe('saved')

    clock.tick(SAVED_RESET_MS)
    expect(controller.getSnapshot().saveStatus).toBe('idle')

    // Alias debounce also clears aliasDraft on success.
    controller.setAliasDraft('常用店')
    clock.tick(NOTE_DEBOUNCE_MS)
    await flush()
    expect(patch).toHaveBeenLastCalledWith({ merchant_alias: '常用店' })
    expect(controller.getSnapshot().aliasDraft).toBeNull()
  })

  it('flushNote and flushAlias save immediately and avoid duplicate in-flight PATCHes', async () => {
    let resolveFirst!: (resp: ApiResponse<TransactionDetailItem>) => void
    const patch = vi.fn().mockImplementation(
      () =>
        new Promise<ApiResponse<TransactionDetailItem>>((resolve) => {
          resolveFirst = resolve
        }),
    )
    const { controller, clock } = makeHarness({ patch })

    // No-op when no draft or matching server value.
    controller.flushNote()
    controller.flushAlias()
    expect(patch).not.toHaveBeenCalled()

    // Flush starts in-flight PATCH; calling flushNote again with same value skips duplicate PATCH.
    controller.setNoteDraft('立即送出')
    controller.flushNote()
    controller.flushNote()
    clock.tick(NOTE_DEBOUNCE_MS)
    expect(patch).toHaveBeenCalledTimes(1)

    // Typing a newer draft while in-flight is NOT wiped when the older PATCH resolves.
    controller.setNoteDraft('更新後草稿')
    resolveFirst(okResponse({ ...BASE_DETAIL, note: '立即送出' }))
    await flush()
    expect(controller.getSnapshot().noteDraft).toBe('更新後草稿')

    // Flush alias also prevents duplicate in-flight PATCH.
    controller.setAliasDraft('別名A')
    controller.flushAlias()
    controller.flushAlias()
    expect(patch).toHaveBeenCalledTimes(2)

    // Reverting to the server value while another value is in flight must be saved.
    controller.setAliasDraft('')
    clock.tick(NOTE_DEBOUNCE_MS)
    expect(patch).toHaveBeenLastCalledWith({ merchant_alias: '' })
  })

  it('commits category and tag changes immediately while ignoring empty or duplicate tags', () => {
    const { controller, patch } = makeHarness()
    controller.changeCategory(2)
    expect(patch).toHaveBeenCalledWith({ category_id: 2 })

    controller.setTagInput('  業務  ')
    controller.addTag()
    expect(patch).toHaveBeenCalledWith({ tags: ['業務'] })
    expect(controller.getSnapshot().tagInput).toBe('')

    // Duplicate and whitespace tags are ignored.
    controller.syncServerDetail({ ...BASE_DETAIL, tags: ['業務', '出差'] })
    patch.mockClear()
    controller.setTagInput('業務')
    controller.addTag()
    controller.setTagInput('   ')
    controller.addTag()
    expect(patch).not.toHaveBeenCalled()

    controller.removeTag('業務')
    expect(patch).toHaveBeenCalledWith({ tags: ['出差'] })
  })

  it('handles auto-save errors (including non-Error values) without overwriting cache', async () => {
    const { controller, clock, setCache } = makeHarness({
      patch: vi.fn().mockRejectedValue('純字串錯誤') as unknown as TransactionEditDeps['patch'],
    })
    controller.setNoteDraft('失敗備註')
    clock.tick(NOTE_DEBOUNCE_MS)
    await flush()

    const snap = controller.getSnapshot()
    expect(snap.saveStatus).toBe('error')
    expect(snap.error?.message).toBe('純字串錯誤')
    expect(setCache).not.toHaveBeenCalled()
  })

  it('resetOverride preserves metadata, updates cache, and tracks isResetting', async () => {
    const resp = okResponse({
      ...BASE_DETAIL,
      note: '保留備註',
      tags: ['保留標籤'],
      merchant_alias: '保留別名',
      manual_category_override: false,
    })
    const { controller, reset, setCache } = makeHarness({
      reset: vi.fn().mockResolvedValue(resp) as unknown as TransactionEditDeps['reset'],
    })

    controller.resetOverride()
    expect(controller.getSnapshot().isResetting).toBe(true)
    await flush()

    expect(reset).toHaveBeenCalledTimes(1)
    expect(setCache).toHaveBeenCalledWith(resp)
    expect(controller.getSnapshot().isResetting).toBe(false)
  })

  it('dispose flushes pending debounced edits best-effort and suppresses post-unmount state updates', async () => {
    let resolvePending!: (resp: ApiResponse<TransactionDetailItem>) => void
    const patch = vi.fn().mockImplementation(
      () =>
        new Promise<ApiResponse<TransactionDetailItem>>((resolve) => {
          resolvePending = resolve
        }),
    )
    const { controller, setCache } = makeHarness({ patch })
    const listener = vi.fn()
    controller.subscribe(listener)

    controller.setNoteDraft('未送出備註')
    controller.setAliasDraft('未送出別名')
    listener.mockClear()

    controller.dispose()

    expect(patch).toHaveBeenCalledTimes(1)
    expect(patch).toHaveBeenCalledWith({
      note: '未送出備註',
      merchant_alias: '未送出別名',
    })

    // Resolving after dispose updates cache but triggers zero listener notifications.
    resolvePending(okResponse({ ...BASE_DETAIL, note: '未送出備註' }))
    await flush()
    expect(setCache).toHaveBeenCalledTimes(1)
    expect(listener).not.toHaveBeenCalled()
  })

  it('stays editable when re-activated after dispose (StrictMode remount)', () => {
    const { controller } = makeHarness()
    controller.dispose()
    controller.activate()
    controller.setNoteDraft('typed')
    expect(controller.noteValue()).toBe('typed')
  })
})
