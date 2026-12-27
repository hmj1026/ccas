/**
 * Settings 子頁：商家名稱更正（ADR-0006）。
 *
 * 上方依銀行與關鍵字（防抖搜尋）列出解析商家文字、交易筆數與目前的更正；輸入商家名稱後
 * 「套用並記住」，確認對話框顯示將更新的筆數。下方列出已保存的更正，刪除時
 * 交易還原為解析商家文字。成功後重新載入更正、交易與洞察資料，搜尋條件保留。
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronLeft, ChevronRight, Trash2 } from 'lucide-react'
import { useEffect, useState } from 'react'
import { apiDelete, apiGet, apiPost, apiPut } from '@/lib/api-client'
import { useBanksQuery } from '@/hooks/use-reference-data'
import type {
  ApiResponse,
  MerchantCorrectionApplyResult,
  MerchantCorrectionItem,
  MerchantTextItem,
  PaginatedResponse,
} from '@/lib/types'
import { Button } from '@/components/ui/button'
import { SelectField } from '@/components/ui/select-field'
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  EmptyState,
  ErrorState,
  LoadingState,
} from '@/components/shared/states'

const BASE = '/api/merchant-corrections'
const PAGE_SIZE = 20
/** 與後端 `q` 的 min_length 一致；更短的關鍵字不送出。 */
const MIN_QUERY_LENGTH = 2
const SEARCH_DEBOUNCE_MS = 300

interface ApplyTarget {
  readonly text: MerchantTextItem
  readonly correctedText: string
}

function draftKey(text: MerchantTextItem): string {
  return `${text.bank_code}\u0000${text.parsed_text}`
}

function SettingsMerchantCorrectionsPage() {
  const queryClient = useQueryClient()
  const [bankCode, setBankCode] = useState('')
  const [search, setSearch] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const [page, setPage] = useState(1)
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [applyTarget, setApplyTarget] = useState<ApplyTarget | null>(null)
  const [deleteTarget, setDeleteTarget] =
    useState<MerchantCorrectionItem | null>(null)
  const [mutationError, setMutationError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedSearch(search)
    }, SEARCH_DEBOUNCE_MS)
    return () => window.clearTimeout(timer)
  }, [search])

  const q =
    debouncedSearch.trim().length >= MIN_QUERY_LENGTH
      ? debouncedSearch.trim()
      : ''

  const banksQuery = useBanksQuery()

  const textsQuery = useQuery({
    queryKey: ['merchant-corrections', 'texts', bankCode, q, page],
    queryFn: ({ signal }) =>
      apiGet<PaginatedResponse<MerchantTextItem>>(
        `${BASE}/texts`,
        {
          bank_code: bankCode || undefined,
          q: q || undefined,
          page,
          page_size: PAGE_SIZE,
        },
        { signal },
      ),
  })

  const correctionsQuery = useQuery({
    queryKey: ['merchant-corrections', 'list'],
    queryFn: ({ signal }) =>
      apiGet<ApiResponse<readonly MerchantCorrectionItem[]>>(BASE, undefined, {
        signal,
      }),
  })

  function invalidateAffected() {
    void queryClient.invalidateQueries({ queryKey: ['merchant-corrections'] })
    void queryClient.invalidateQueries({ queryKey: ['transactions'] })
    void queryClient.invalidateQueries({ queryKey: ['insights'] })
    void queryClient.invalidateQueries({ queryKey: ['bill-transactions'] })
    void queryClient.invalidateQueries({ queryKey: ['overview'] })
    void queryClient.invalidateQueries({ queryKey: ['analytics'] })
  }

  const applyMutation = useMutation({
    mutationFn: ({ text, correctedText }: ApplyTarget) =>
      text.correction_id === null
        ? apiPost<ApiResponse<MerchantCorrectionApplyResult>>(BASE, {
            bank_code: text.bank_code,
            parsed_text: text.parsed_text,
            corrected_text: correctedText,
          })
        : apiPut<ApiResponse<MerchantCorrectionApplyResult>>(
            `${BASE}/${text.correction_id}`,
            { corrected_text: correctedText },
          ),
    onSuccess: (resp, { text }) => {
      setMutationError(null)
      const { updated_count, manual_category_kept_count } = resp.data
      setNotice(
        manual_category_kept_count > 0
          ? `已更新 ${updated_count} 筆交易，其中 ${manual_category_kept_count} 筆保留手動指定的類別`
          : `已更新 ${updated_count} 筆交易`,
      )
      setDrafts((prev) => {
        const next = { ...prev }
        delete next[draftKey(text)]
        return next
      })
      invalidateAffected()
    },
    onError: (err: Error) => {
      setNotice(null)
      setMutationError(err.message)
    },
  })

  const deleteMutation = useMutation({
    mutationFn: (id: number) =>
      apiDelete<ApiResponse<{ id: number; reverted_count: number }>>(
        `${BASE}/${id}`,
      ),
    onSuccess: (resp) => {
      setMutationError(null)
      setNotice(`已還原 ${resp.data.reverted_count} 筆交易`)
      invalidateAffected()
    },
    onError: (err: Error) => {
      setNotice(null)
      setMutationError(err.message)
    },
  })

  const banks = banksQuery.data?.data ?? []
  const texts = textsQuery.data?.data ?? []
  const totalPages = textsQuery.data?.pagination.total_pages ?? 0
  const corrections = correctionsQuery.data?.data ?? []
  const isPending = applyMutation.isPending || deleteMutation.isPending

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold">商家名稱更正</h1>
        <p className="text-sm text-muted-foreground">
          銀行帳單讀出的商家文字有誤時，指定正確的商家名稱。更正會套用到既有交易，
          之後解析的帳單也會自動套用。
        </p>
      </div>

      {mutationError ? (
        <p
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          {mutationError}
        </p>
      ) : null}
      {notice ? (
        <p
          role="status"
          className="rounded-md border border-border bg-muted/40 px-3 py-2 text-sm"
        >
          {notice}
        </p>
      ) : null}

      <section className="space-y-3">
        <h2 className="text-lg font-semibold">解析商家文字</h2>
        <div className="flex flex-wrap items-end gap-3">
          <SelectField
            label="銀行"
            triggerClassName="min-w-40"
            value={bankCode}
            onValueChange={(v) => {
              setBankCode(v)
              setPage(1)
            }}
            options={[
              { value: '', label: '全部銀行' },
              ...banks.map((b) => ({ value: b.bank_code, label: b.bank_name })),
            ]}
          />
          <label className="flex flex-col text-sm">
            <span className="text-muted-foreground">搜尋（至少 2 字）</span>
            <input
              type="search"
              className="h-9 rounded-lg border border-input bg-background px-3"
              value={search}
              onChange={(e) => {
                setSearch(e.target.value)
                setPage(1)
              }}
              aria-label="搜尋解析商家文字"
            />
          </label>
        </div>

        {textsQuery.isLoading ? (
          <LoadingState />
        ) : textsQuery.error ? (
          <ErrorState
            message={textsQuery.error.message}
            onRetry={() => void textsQuery.refetch()}
            isRetrying={textsQuery.isRefetching}
          />
        ) : texts.length === 0 ? (
          <EmptyState message="找不到符合條件的解析商家文字" />
        ) : (
          <div className="overflow-x-auto rounded-lg border border-border">
            <table className="w-full text-sm">
              <thead>
                <tr className="bg-muted/50 text-left">
                  <th className="px-2 py-2">銀行</th>
                  <th className="px-2 py-2">解析商家文字</th>
                  <th className="px-2 py-2 text-right">筆數</th>
                  <th className="px-2 py-2">目前更正</th>
                  <th className="px-2 py-2">新的商家名稱</th>
                </tr>
              </thead>
              <tbody>
                {texts.map((text) => {
                  const key = draftKey(text)
                  const draft = drafts[key] ?? ''
                  const trimmed = draft.trim()
                  const canApply =
                    trimmed !== '' &&
                    trimmed !== text.parsed_text &&
                    trimmed !== text.corrected_text
                  return (
                    <tr
                      key={key}
                      data-testid={`merchant-text-${text.bank_code}-${text.parsed_text}`}
                    >
                      <td className="px-2 py-1 text-xs">{text.bank_code}</td>
                      <td className="px-2 py-1 font-mono text-xs">
                        {text.parsed_text}
                      </td>
                      <td className="px-2 py-1 text-right">
                        {text.transaction_count}
                      </td>
                      <td className="px-2 py-1 text-xs">
                        {text.corrected_text ?? '—'}
                      </td>
                      <td className="px-2 py-1">
                        <div className="flex gap-2">
                          <input
                            type="text"
                            className="flex-1 rounded border border-input bg-background px-2 py-1 text-sm"
                            value={draft}
                            maxLength={200}
                            onChange={(e) =>
                              setDrafts((prev) => ({
                                ...prev,
                                [key]: e.target.value,
                              }))
                            }
                            aria-label={`${text.bank_code} ${text.parsed_text} 的商家名稱`}
                          />
                          <Button
                            type="button"
                            size="sm"
                            disabled={!canApply || isPending}
                            onClick={() =>
                              setApplyTarget({ text, correctedText: trimmed })
                            }
                          >
                            套用並記住
                          </Button>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}

        {totalPages > 1 ? (
          <div className="flex items-center justify-end gap-2 text-sm">
            <Button
              variant="outline"
              size="sm"
              disabled={page <= 1}
              onClick={() => setPage((p) => p - 1)}
              aria-label="上一頁"
            >
              <ChevronLeft className="size-4" />
            </Button>
            <span>
              {page} / {totalPages}
            </span>
            <Button
              variant="outline"
              size="sm"
              disabled={page >= totalPages}
              onClick={() => setPage((p) => p + 1)}
              aria-label="下一頁"
            >
              <ChevronRight className="size-4" />
            </Button>
          </div>
        ) : null}
      </section>

      <section className="space-y-3">
        <h2 className="text-lg font-semibold">已保存的更正</h2>
        {correctionsQuery.isLoading ? (
          <LoadingState />
        ) : correctionsQuery.error ? (
          <ErrorState
            message={correctionsQuery.error.message}
            onRetry={() => void correctionsQuery.refetch()}
            isRetrying={correctionsQuery.isRefetching}
          />
        ) : corrections.length === 0 ? (
          <EmptyState message="尚未保存商家名稱更正。在上方輸入商家名稱後按「套用並記住」。" />
        ) : (
          <div className="overflow-x-auto rounded-lg border border-border">
            <table className="w-full text-sm">
              <thead>
                <tr className="bg-muted/50 text-left">
                  <th className="px-2 py-2">銀行</th>
                  <th className="px-2 py-2">解析商家文字</th>
                  <th className="px-2 py-2">商家名稱</th>
                  <th className="px-2 py-2 text-right">筆數</th>
                  <th className="px-2 py-2 sr-only">操作</th>
                </tr>
              </thead>
              <tbody>
                {corrections.map((c) => (
                  <tr key={c.id}>
                    <td className="px-2 py-1 text-xs">{c.bank_code}</td>
                    <td className="px-2 py-1 font-mono text-xs">
                      {c.parsed_text}
                    </td>
                    <td className="px-2 py-1 text-xs">{c.corrected_text}</td>
                    <td className="px-2 py-1 text-right">
                      {c.transaction_count}
                    </td>
                    <td className="px-2 py-1">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        disabled={isPending}
                        onClick={() => setDeleteTarget(c)}
                        aria-label={`刪除 ${c.parsed_text} 的更正`}
                      >
                        <Trash2 className="size-4 text-destructive" />
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <Dialog
        open={applyTarget !== null}
        onOpenChange={(open) => {
          if (!open) setApplyTarget(null)
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>套用商家名稱更正</DialogTitle>
            <DialogDescription>
              {applyTarget
                ? `將 ${applyTarget.text.bank_code} 的「${applyTarget.text.parsed_text}」改為「${applyTarget.correctedText}」，並更新 ${applyTarget.text.transaction_count} 筆交易；之後解析的帳單也會套用。`
                : ''}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <DialogClose render={<Button variant="outline" />}>取消</DialogClose>
            <Button
              disabled={applyMutation.isPending}
              onClick={() => {
                if (applyTarget) applyMutation.mutate(applyTarget)
                setApplyTarget(null)
              }}
            >
              確認套用
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null)
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>刪除商家名稱更正</DialogTitle>
            <DialogDescription>
              {deleteTarget
                ? `刪除後 ${deleteTarget.transaction_count} 筆交易會還原為解析商家文字「${deleteTarget.parsed_text}」，之後解析的帳單也不再套用。`
                : ''}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <DialogClose render={<Button variant="outline" />}>取消</DialogClose>
            <Button
              variant="destructive"
              disabled={deleteMutation.isPending}
              onClick={() => {
                if (deleteTarget) deleteMutation.mutate(deleteTarget.id)
                setDeleteTarget(null)
              }}
            >
              確認刪除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}

export default SettingsMerchantCorrectionsPage
