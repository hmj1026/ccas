# CCAS — Credit Card Automation System

Gmail PDF → decrypt → parse → classify → REST API / Telegram notification.

- Respond in **Traditional Chinese**.
- Pull requests target `develop`; `master` only receives releases ([RELEASE.md](RELEASE.md)).
- This file is the single source for project instructions; `CLAUDE.md` is a symlink to it.
- Agent client directories and installed skills are local-only. Do not vendor them here.
- When source, config or tests disagree with a document, they win.

## Read before

| Before | Read |
|---|---|
| Naming a domain concept, or writing an issue or test name | `GLOSSARY.md`; use its terms, not synonyms |
| Changing a recorded trade-off | the relevant ADR in `docs/adr/`; name the conflict if you contradict one |
| Changing a function, class or method; committing | [code navigation](docs/agents/code-navigation.md) |
| Reviewing a diff, or writing a task brief | [review checklist](docs/agents/review-checklist.md) |
| Working on, triaging or closing an issue | [issue tracker](docs/agents/issue-tracker.md) |

## Enforced rules

| Rule | Enforced by |
|---|---|
| Python, Node, and pnpm versions stay aligned across config, `backend/.python-version`, Dockerfiles, and CI | `backend/.python-version`, `scripts/check_toolchain_sync.py` (pre-push, CI `scripts-checks`, `tests/scripts/test_toolchain_sync.py`) |
| Frontend Blob downloads go through `downloadBlob` in `frontend/src/lib/download.ts`; tests never polyfill `URL.createObjectURL` | `frontend/eslint.config.js` (`no-restricted-properties`), `frontend/src/test-setup.ts`, `frontend/src/lib/__tests__/download.test.ts` |
| Every new SQLite Alembic migration survives an upgrade or downgrade half-run rerun | `backend/tests/unit/storage/test_migration_resumability.py` (pre-push, CI `backend-test`) |
| Every SQLite table with an `updated_at` column has a guarded `<table>_updated_at_trigger` at Alembic head | `backend/tests/unit/storage/test_restore_updated_at_migration.py` (pre-push, CI `backend-test`) |
| A pipeline run starts only while holding the pipeline lock: `run_pipeline` takes a `PipelineRunLease` from `ccas.pipeline.run_lock.hold_pipeline_lock`. Broker collection has its own lock and lease type: `collect_broker_statements` takes a `BrokerCollectionLease` from `ccas.investments.run_lock.hold_broker_lock` ([ADR-0008](docs/adr/0008-single-pipeline-run-and-user-actions-win.md)) | the required `lease` parameter (pyright, CI `backend-lint`), `lease.require_held()`, `backend/tests/unit/pipeline/test_run_lock.py`, `backend/tests/integration/pipeline/test_single_run.py` and `backend/tests/unit/investments/test_single_collection.py` (CI `backend-test`) |
| Request/input `bank_code` values use `NormalizedBankCode` (`ccas.shared.validation`) or `normalize_bank_code` (`ccas.storage.paths`) instead of ad-hoc `.strip().upper()` or duplicate regex/length limits | `backend/tests/unit/api/test_bank_code_contract.py` (pre-push, CI `backend-test`) |
| Production file writes go through `ccas.storage.atomic` (`atomic_write_bytes` / `atomic_replace_via`) or `write_statement_pdf`, never raw `.write_bytes()`, `.write_text()`, or write-mode `open()` | `backend/tests/unit/storage/test_atomic_writes_guard.py` (pre-push, CI `backend-test`) |
| Shared domain `Literal` types live in `ccas.shared.schema_literals` (no inline duplicates in `api`/`services` schemas), and backend/frontend ReDoS complex-regex heuristics stay identical | `backend/tests/unit/api/test_schema_enum_sync.py` (pre-push, CI `backend-test`), `tests/scripts/test_redos_regex_sync.py` (pre-push, CI `scripts-checks`) |
| Tests build real `Settings` via `tests.conftest.build_test_settings` (or `spec=Settings`), never unspec'd `MagicMock()` doubles | `backend/tests/unit/test_settings_doubles_guard.py` (pre-push, CI `backend-test`) |
| The backend image takes root files (`.env.example`, `scripts/`, `config/*.example.yaml`) with `COPY --from=ccas-repo-root` in `backend/Dockerfile`, never from a copy under `backend/` | `backend/tests/unit/config/test_backend_image_sources.py` (pre-push, CI `backend-test`) |
| Tests that wait for something to finish use `HANG_GUARD_SECONDS` or `wait_until` from `backend/tests/hang_guard.py`, or in the frontend the shared limits in `frontend/vite.config.ts` and `frontend/src/test-setup.ts`; backend limits from 1 to below 30 seconds and per-test limits under `frontend/src` are rejected | `backend/tests/unit/test_hang_limits_guard.py` (pre-push, CI `backend-test`), `frontend/eslint.config.js` (`no-restricted-syntax`) |
| Tests never touch the checkout's own `.env` or `data/`: in-process backend tests get a temporary `Settings` root, standalone shell tests run in a throwaway copy. Not covered: child processes a test starts (pass them every path) and `# requires-backend-env` shell tests | `backend/tests/checkout_guard.py` (pre-push, CI `backend-test`), `tests/scripts/run_shell_tests.sh` (pre-push, CI `scripts-checks`) |
| Tests never connect to a real Redis; pass a `fakeredis` client where one is needed. Not covered: child processes a test starts | `backend/tests/redis_guard.py`, installed by `backend/tests/conftest.py` for every backend test, and `backend/tests/unit/test_redis_guard.py` (pre-push, CI `backend-test`) |
| Gmail API failures leave `backend/src/ccas/ingestor/retry.py` as `GmailApiError` (status only), and only `retry.py` and `gmail_client.py` import `googleapiclient`; its `HttpError` carries the search filter and response body | Ruff `TID251` in `backend/pyproject.toml` (pre-commit, pre-push, CI `backend-lint`), `backend/tests/unit/ingestor/test_gmail_error_privacy.py` (pre-push, CI `backend-test`) |
| `bills`, `transactions` and `staged_attachments` are written only inside `ccas.storage.write_transaction` (ADR-0008), which holds database work and quick local steps only | `backend/tests/write_guard.py`, installed by `backend/tests/conftest.py` for every backend test (pre-push, CI `backend-test`); only writes a test executes are checked |
