<!-- Verified: 2026-10-01 | Canonical details: ./current-implementation.md -->

# Backend

> 先看 [目前實作總覽](./current-implementation.md) 取得全局流程；本文件只保留
> API、pipeline stage、設定與後端模組的細節。

## API Routes

All business and setup routes under `/api` require either Bearer token auth or the
HMAC session cookie. Public endpoints are `/health`, `/api/health`, `/health/ready`,
`/api/health/ready`, and `GET/POST /api/auth/session`. Session deletion still
requires valid auth. The Gmail OAuth callback is
also protected; the frontend callback page completes it with the user's session.
Mounted in `api/app.py:create_app()` via `include_router(...)`。

```
Auth (auth.py):
  GET    /api/auth/session                    (公開，檢查瀏覽器 session)
  POST   /api/auth/session                    (公開，以 API token 建立 session)
  DELETE /api/auth/session                    (需有效 Bearer/session)

Dashboard (overview.py):
  GET    /api/overview

Bills (bills.py):
  GET    /api/bills                       (list + paginate)
  GET    /api/bills/payment-due            (agent payment-due projection)
         Requires Bearer/session auth; returns the standard ApiResponse envelope.
  PATCH  /api/bills/{id}                  (mark paid)
  GET    /api/bills/{id}/transactions     (inline transaction list)
  GET    /api/bills/{id}/pdf              (download)

Transactions (transactions.py):
  GET    /api/transactions                (filter, paginate, sort)

Transaction Edit (transactions_edit.py):
  GET    /api/transactions/{id}                       (detail)
  PATCH  /api/transactions/{id}                       (edit category/note/tags/alias → manual_override)
  POST   /api/transactions/{id}/note
  DELETE /api/transactions/{id}/manual-override       (revert to auto-classify)

Exports (exports.py):
  GET    /api/transactions/export         (CSV / Excel — XLSX via openpyxl)

Analytics v1 (analytics.py):
  GET    /api/analytics/years
  GET    /api/analytics/trend
  GET    /api/analytics/categories
  GET    /api/analytics/categories/compare
  GET    /api/analytics/banks

Analytics v2 (analytics_v2.py — Insights 頁):
  GET    /api/analytics/compare/banks
  GET    /api/analytics/compare/years
  GET    /api/analytics/top-merchants

Settings (settings.py):
  GET    /api/settings/banks
  POST   /api/settings/banks
  PATCH  /api/settings/banks/{id}
  GET    /api/settings/categories
  POST   /api/settings/categories
  PATCH  /api/settings/categories/{id}
  DELETE /api/settings/categories/{id}

Pipeline (pipeline.py):
  POST   /api/pipeline/trigger             (推入 RQ queue → 回傳 run_id)
  GET    /api/pipeline/runs                (status filter + page/page_size，page_size ≤100)
  GET    /api/pipeline/runs/{run_id}       (含 stage_summary 詳情)
  GET    /api/pipeline/status              (agent latest-run projection)
         Requires Bearer/session auth; returns the standard ApiResponse envelope.

Rules (rules.py):
  GET    /api/rules                        (filter by enabled)
  POST   /api/rules
  PUT    /api/rules/{id}
  DELETE /api/rules/{id}
  POST   /api/rules/test                   (dry-run pattern + sample matches)

Merchant corrections (merchant_corrections.py, ADR-0006):
  GET    /api/merchant-corrections/texts   (bank_code, q>=2, page; group by bank + COALESCE(parsed_merchant, merchant))
  GET    /api/merchant-corrections         (stored corrections + current row count)
  POST   /api/merchant-corrections         (201; apply and remember: store + sync existing rows)
  PUT    /api/merchant-corrections/{id}    (corrected_text only; re-sync rows)
  DELETE /api/merchant-corrections/{id}    (revert rows to parsed text, then delete)
         Sync recomputes kind and category (manual overrides kept) in the same commit;
         422 for blank/unchanged/sensitive text, the unreadable placeholder or a duplicate.
         Thin adapter: rules, queries and the transaction live in services/merchant_corrections.py,
         whose typed errors map to 404 (not found) and 422 (rejected/duplicate).

Reminders (reminders_settings.py):
  GET    /api/reminders/settings
  PUT    /api/reminders/{bill_id}/settings (days_before / channel / enabled)
  POST   /api/reminders/{bill_id}/test     (寄送測試訊息)

Budgets (budgets.py):
  GET    /api/budgets                              (list, scope filter)
  POST   /api/budgets
  PUT    /api/budgets/{id}
  DELETE /api/budgets/{id}
  GET    /api/budgets/alerts/active
  POST   /api/budgets/alerts/{id}/acknowledge
  GET    /api/budgets/{id}/current-period          (本期消費 vs 上限)

Staged Attachments (staged_attachments.py):
  GET    /api/staged-attachments           (失敗附件 + status filter)

Setup — Gmail OAuth (setup/gmail.py):
  POST   /api/setup/gmail/credentials      (上傳 client secret JSON)
  GET    /api/setup/gmail/authorize        (取得授權 URL)
  GET    /api/setup/gmail/callback         (OAuth code → token，需有效 Bearer/session)
  GET    /api/setup/gmail/status
  POST   /api/setup/gmail/revoke

Setup — Banks (setup/banks.py):
  GET    /api/setup/banks                  (含 enabled / display_name)
  PUT    /api/setup/banks/{code}

Setup — Bank Secrets (setup/secrets.py):
  GET    /api/setup/secrets                (僅回傳是否已設定)
  PUT    /api/setup/secrets/{code}         (寫入加密的 PDF 密碼)
  DELETE /api/setup/secrets/{code}
  POST   /api/setup/secrets/import-from-env

Setup — Bank Login Credentials (setup/login_credentials.py):
  GET    /api/setup/login-credentials
  PUT    /api/setup/login-credentials/{bank_code}/{credential_key}
  DELETE /api/setup/login-credentials/{bank_code}/{credential_key}
  POST   /api/setup/login-credentials/import-from-env

Setup — Admin Token (setup/admin.py):
  GET    /api/setup/admin/token-info       (rotate 時間 / 版本)
  POST   /api/setup/admin/token-rotate

Health:
  GET    /health                           (no auth)
  GET    /api/health                       (no auth)
  GET    /health/ready                     (DB + Redis readiness)
  GET    /api/health/ready                 (DB + Redis readiness)
```

## Pipeline Stages

`run_pipeline()` in `pipeline/orchestrator.py` 由 RQ worker 執行；progress 透過 `pipeline/progress.py:stage_finished()` 寫入 `PipelineRun.stage_summary`（含 counts + errors），前端 `operations.tsx` 輪詢顯示。
支援 `--from`/`--to` stage range via `PipelineOptions`。

| # | Stage | Module | Key File |
|---|-------|--------|----------|
| 1 | Ingest | `ingestor/` | `job.py`, `gmail_client.py`, `fetcher/`（FUBON web-fetch + captcha） |
| 2 | Decrypt | `decryptor/` | `job.py`, `decrypt.py`；staged_path 以 STAGING_DIR 相對路徑儲存 |
| 3 | Parse | `parser/` | `job.py`, `registry.py`, `banks/{ctbc,esun,taishin,ubot,cathay,sinopac,fubon}_v1.py`, `ocr.py` fallback |
| 4 | Classify | `classifier/` | `job.py`, `engine.py`（先匹配使用者 ClassificationRule，未命中再 keyword） |
| 5 | Notify | `bot/` | `job.py`（auto-query is_notified=False + 未通知的 parse_failed 附件），投遞經 `outbox.py` |

## Configuration (config.py Settings)

| Group | Key Fields |
|-------|-----------|
| Database | `database_url`, `staging_dir` |
| Ingestion | `ingest_lookback_days` (default `120`; `0` disables unscoped date filtering) |
| Gmail | `gmail_credentials_path`, `gmail_token_path`, `public_base_url`（OAuth redirect path: `/setup/gmail/callback`; backend API route: `/api/setup/gmail/callback`） |
| Telegram | `telegram_bot_token`, `telegram_chat_id`, `telegram_allowed_chat_ids` |
| API | `api_token`, `api_token_path`, `api_token_version_path`, `api_host`, `api_port`, `api_session_cookie_name`, `api_session_max_age`, `api_cookie_secure`, `frontend_origins` |
| Agent | `agent_write_enabled` (default false; no write tools currently exposed) |
| Redis / Queue | `redis_url`（default `redis://localhost:6379/0`） |
| Scheduler | `scheduler_api_base_url`, `scheduler_heartbeat_path`（default `/data/scheduler-heartbeat`） |
| FUBON Fetcher | `fubon_captcha_max_retries`, `fubon_captcha_fallback_llm`, `fubon_captcha_archive_dir`, `fubon_manual_staging_dir`; `FUBON_NATIONAL_ID` / `FUBON_ROC_BIRTHDAY` 由 `get_bank_credential()` 解析 |
| Anthropic | `anthropic_api_key`（SecretStr，僅 captcha LLM fallback 啟用時需要） |
| PDF / Secrets | `pdf_parse_timeout_seconds`, `master_key_path` |
| Logging | `log_level`, `log_format`, `log_dir`, `log_file_max_bytes`, `log_file_backup_count`, `log_file_prefix` |
| PDF Passwords | `get_pdf_password(bank_code)` → 讀 `bank_secrets` 表（fallback `PDF_PASSWORD_{BANK_CODE}`） |
| Database Resilience | `PRAGMA busy_timeout=30000`（per-connection on `connect`）+ `DbProgressReporter.stage_finished` 3-retry backoff（0.1 / 0.5 / 2 秒）on `database is locked` |

## Module Inventory

File and LOC counts are intentionally omitted because they drift quickly. Use the
source tree and the central as-built document for exact current boundaries.

| Module | Key files | Responsibility |
|--------|-----------|----------------|
| `api` | `app.py`, `deps.py`, `routers/`, `schemas/` | FastAPI composition, auth, business and setup endpoints |
| `ingestor` | `job.py`, `lifecycle.py`, `gmail_client.py`, `gmail_connection.py`, `fetcher/` | Gmail ingestion, durable per-item staging, FUBON web-fetch and captcha flow |
| `decryptor` | `job.py`, `decrypt.py` | Resolve bank secrets and decrypt staged PDFs |
| `parser` | `intake.py`, `registry.py`, `banks/`, `ocr.py`, `staging.py` | Discover bank/version parser, extract PDF data and persist bills/transactions, applying stored merchant corrections at write time (via `services/merchant_corrections.py`) |
| `classifier` | `job.py`, `engine.py`, `rules.py` | Manual override, user rules, keyword fallback and batch persistence |
| `pipeline` | `orchestrator.py`, `options.py`, `progress.py`, `worker.py`, `submission.py` | Stage orchestration, shared submission lifecycle/RQ adapter, CLI entry point and run progress |
| `bot` | `job.py`, `handlers.py` | Notify stage (new bills, parse failures) and bot commands |
| `outbox.py` | `Outbox`, `PaymentReminderClaim`, `BudgetAlertsClaim`, `ParseFailureClaim` | Notification delivery: persist claim before send, release on explicit rejection, hold unconfirmed outcomes for review |
| `scheduler` | `__main__.py`, `jobs.py`, `reminders.py`, `budget_evaluator.py` | Daily pipeline, reminders, budget evaluation and heartbeat |
| `storage` | `models.py`, `database.py`, `bank_directory.py`, `bank_credentials.py`, `statement_pdfs.py`, `queries.py`, `secrets.py` | ORM models, async sessions, unified Bank Directory (`BankConfig` × `BankSettings`), encrypted bank credentials (`DB > env > none`), symmetric ADR-0003 encrypted statement PDF I/O, queries and secrets |
| `shared` | `payment_rows.py`, `currency.py`, `merchants.py` | Shared domain primitives imported across parser and services without package cycles: recognized payment rows, `ForeignCurrencyBalance`, `UNREADABLE_MERCHANT_PLACEHOLDER` and `parsed_text_of` |
| `budget_assessment` | `budget_assessment.py` | 帳單月份批次預算評估、顯示百分比、精確整數閾值判斷；由查詢與排程共用 |
| `services` | `schemas.py`, `bills.py`, `transactions.py`, `budgets.py`, `pipeline.py` | Read-only agent projections shared by REST, CLI and MCP; UTC datetime, shared safe errors/month validation, requested billing-month budget assessment using current settings; `merchant_corrections.py` owns every Merchant Correction rule: parse-time lookup, validation, create/update/delete with same-commit row sync, and the grouped queries (the only write path here) |
| `mcp` | `server.py`, `http.py`, `__main__.py` | Official SDK stdio and loopback Streamable HTTP (`/mcp` on 127.0.0.1:8001) adapters sharing `create_server()`; six read-only tools; HTTP is a separate uvicorn app, not mounted on REST `create_app()` |
| `cli.py` | `cli.py` | Read-only agent CLI surface |
| `tools` | `bank_configs.py`, `gmail_auth.py`, maintenance scripts | Bank configuration, Gmail helpers and operational utilities |

`pipeline.submission.submit_pipeline()` owns queued-row persistence, enqueue failure compensation,
and job-id backfill for both HTTP and scheduler callers. `RqPipelineQueue` owns worker arguments,
retry, timeout and the failure callback. SQLite and Redis remain separate commits; a database
write error after enqueue is not classified as queue rejection. Scheduler engine disposal runs
on success and failure.

`ingestor.lifecycle` owns duplicate/backfill handling, source acquisition, file writes,
record replacement, per-item commit/rollback and post-commit old-file cleanup. Gmail
attachment and web-fetch adapters supply source details and PDF acquisition; the batch
loop consumes outcomes and reports progress. Bank settings are copied to plain values
before processing so rollback cannot expire ORM attributes needed by later items/banks.
Persistence failures count as failed items, not staged successes; cleanup failure leaves
an orphan without undoing a committed row. Filesystem and SQLite are not one atomic transaction.

`services.transactions.query_transactions()` returns a `TransactionProjection` with the existing
safe Agent payload and typed `rest_items`. Each `TransactionRead` carries native integer amounts,
original currency and all display fields; the HTTP adapter no longer joins an ID-keyed metadata
dictionary. CLI/MCP still serialize only `payload`, preserving existing money and identity contracts.

`services.bills` likewise returns a `BillProjection` with immutable `BillRead` values in
`rest_items`. Native integer amounts and PDF availability stay together; the web list and
payment-status update share one native-to-response mapping. Agent callers serialize only
`payload`, retaining Money, card validation and reconciliation identity without exposing
PDF paths or availability. Bill responses include `bank_code`, `bank_name`, `billing_month`,
`total_amount`, nullable `min_payment`, nullable `closing_date`, nullable `due_date` (null only
for a bill the bank marked 無需繳款, which is always paid), `is_paid`,
`created_at`, `card_last4s` and `reconciliation_key`; unknown summary metadata is serialized
as null. Payment updates do not acquire Agent-only validation after commit.

Agent `budget_status` accepts optional `month` (`YYYY-MM`) and returns `assessment`
only for a requested billing month (`budget_basis=current_settings`). Its optional
`current_period` aggregation continues to mean the current month; REST budget
responses retain their existing shape. CLI exposes `budget-status --month` and
labels assessment periods in table output. Business errors in CLI/MCP expose
only `code`, safe `message`, and optional `needs_human`, excluding internal data.

`services.query_outcome.require_tool_result()` owns the shared CLI/MCP tool policy:
a pipeline snapshot requiring human review becomes the existing safe business error.
The CLI retains exit-code/table/JSON handling and MCP retains protocol result handling.
MCP resource reads deliberately bypass this tool policy and retain their safe status
snapshot, including `needs_human`, rather than raising the tool error.

Loopback MCP HTTP uses only static Bearer authentication. OAuth protected
resource discovery is disabled; deprecated issuer configuration is ignored with
a fixed startup warning for a nonempty value. Official SDK 2.2.0 integration
tests cover stdio and real loopback HTTP under stateless `2026-07-28`, including
transport interruption and rebuilding with Bearer. No legacy handshake or
third-party host compatibility is claimed by these tests.
