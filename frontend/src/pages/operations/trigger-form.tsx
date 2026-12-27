/**
 * Pipeline 手動觸發表單。
 *
 * 當銀行清單載入失敗時降級呈現警告與重試按鈕，保留「全部銀行」可觸發，
 * 不阻斷操作中心其餘區塊（進行中與歷史紀錄）。
 */
import { Play, RefreshCw } from 'lucide-react'
import { useMemo, useState } from 'react'
import type {
  BankConfigItem,
  PipelineStage,
  PipelineTriggerRequest,
} from '@/lib/types'
import { Button } from '@/components/ui/button'
import { SelectField } from '@/components/ui/select-field'
import { STAGE_LABELS, STAGES } from './helpers'

export function TriggerForm({
  banks,
  banksLoading = false,
  banksError = '',
  onRetryBanks,
  isPending,
  error,
  onSubmit,
}: {
  readonly banks: readonly BankConfigItem[]
  readonly banksLoading?: boolean
  readonly banksError?: string
  readonly onRetryBanks?: () => void
  readonly isPending: boolean
  readonly error: string
  readonly onSubmit: (payload: PipelineTriggerRequest) => void
}) {
  const currentYear = new Date().getFullYear()
  const years = useMemo(
    () => Array.from({ length: 5 }, (_, index) => currentYear - 3 + index),
    [currentYear],
  )
  const [bankCode, setBankCode] = useState('')
  const [year, setYear] = useState('')
  const [month, setMonth] = useState('')
  const [fromStage, setFromStage] = useState<PipelineStage>('ingest')
  const [toStage, setToStage] = useState<PipelineStage>('notify')
  const [force, setForce] = useState(false)

  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault()
        onSubmit({
          force,
          bank_code: bankCode || null,
          year: year ? Number(year) : null,
          month: month ? Number(month) : null,
          from_stage: fromStage,
          to_stage: toStage,
        })
      }}
    >
      {banksError ? (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
        >
          <span>銀行清單載入失敗（{banksError}），目前僅可執行全部銀行。</span>
          {onRetryBanks ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={onRetryBanks}
              disabled={banksLoading}
              aria-label="重試載入銀行清單"
            >
              <RefreshCw className="size-3.5" data-icon="inline-start" />
              重試
            </Button>
          ) : null}
        </div>
      ) : null}

      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-1">
        <SelectField
          label="銀行"
          triggerClassName="w-full"
          value={bankCode}
          disabled={banksLoading}
          onValueChange={setBankCode}
          options={[
            {
              value: '',
              label: banksLoading ? '讀取銀行中...' : '全部銀行',
            },
            ...banks.map((bank) => ({
              value: bank.bank_code,
              label: bank.bank_name,
            })),
          ]}
        />

        <div className="grid grid-cols-2 gap-2">
          <SelectField
            label="年度"
            triggerClassName="w-full"
            value={year}
            onValueChange={setYear}
            options={[
              { value: '', label: '全部' },
              ...years.map((item) => ({
                value: String(item),
                label: String(item),
              })),
            ]}
          />
          <SelectField
            label="月份"
            triggerClassName="w-full"
            value={month}
            onValueChange={setMonth}
            options={[
              { value: '', label: '全部' },
              ...Array.from({ length: 12 }, (_, index) => index + 1).map(
                (item) => ({ value: String(item), label: String(item) }),
              ),
            ]}
          />
        </div>

        <div className="grid grid-cols-2 gap-2">
          <StageSelect
            label="起始階段"
            value={fromStage}
            onChange={setFromStage}
          />
          <StageSelect label="結束階段" value={toStage} onChange={setToStage} />
        </div>
      </div>

      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={force}
          onChange={(event) => setForce(event.target.checked)}
          className="size-4 rounded border-input"
        />
        強制重跑
      </label>

      {error ? (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      ) : null}

      <Button type="submit" disabled={isPending}>
        <Play className="size-4" data-icon="inline-start" />
        {isPending ? '送出中' : '開始執行'}
      </Button>
    </form>
  )
}

function StageSelect({
  label,
  value,
  onChange,
}: {
  readonly label: string
  readonly value: PipelineStage
  readonly onChange: (value: PipelineStage) => void
}) {
  return (
    <SelectField
      label={label}
      triggerClassName="w-full"
      value={value}
      onValueChange={(v) => onChange(v as PipelineStage)}
      options={STAGES.map((stage) => ({
        value: stage,
        label: STAGE_LABELS[stage],
      }))}
    />
  )
}
