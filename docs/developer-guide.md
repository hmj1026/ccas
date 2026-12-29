# CCAS 開發者指南

本指南面向開發者，涵蓋環境設定、架構總覽、測試和貢獻流程。

## 前置需求

- Docker Engine 24+ 和 Docker Compose v2（推薦）
- Python 3.14+、[uv](https://docs.astral.sh/uv/)（本地開發用）
- Node.js 26+ 和 pnpm（前端開發用；CI 與 Dockerfile 使用 Node 26）
- Git

## 1. 取得專案

```bash
git clone <repository-url>
cd ccas
```

## 2. 環境設定

```bash
cp .env.example .env
cp config/banks.example.yaml config/banks.yaml
```

編輯 `.env`，依要執行的功能填入變數（詳見 [使用者操作手冊](user-guide.md#2-設定環境變數)）。

本機開發時，路徑變數預設使用 `./data/`，實際會解析到 `backend/data/`。
Docker Compose 啟動時會再覆寫成容器內的 `/data/` 掛載點。

> Docker entrypoint 中的 `API_TOKEN` **可不填**：首次啟動會自動生成 32-byte token，root
> Compose host 對應 `backend/data/secrets/api-token`（容器內 `/data/secrets/api-token`，權限
> 0600）；pull-only production 則對應 `${CCAS_DATA_LOCATION}/secrets/api-token`。該 token
> 同時是 Web UI 登入憑證與 Bearer 認證。`docker compose exec backend cat /data/secrets/api-token`
> 可隨時取得。直接以 uv 執行 `scripts/setup.sh` 時，則須先在 `.env` 或環境中提供 `API_TOKEN`。

本機 HTTP 開發請在 `.env` 設 `API_COOKIE_SECURE=false`；正式 HTTPS 入口維持 `true`。

驗證環境變數：
```bash
./scripts/check-env.sh
```

## 3. 初始化

首次設定執行：
```bash
./scripts/setup.sh
```

此腳本會：驗證環境變數 -> 安裝依賴 -> Gmail OAuth 認證 -> 資料庫 migration -> 同步銀行設定。

**Agent 工具設定與已安裝 skills 均為本機產物，不納入版控**；需要可重現的 Git hooks 時，請執行 `./scripts/setup-hooks.sh`。

啟用 Git hooks（手動 git push 保護）：
```bash
./scripts/setup-hooks.sh
```

安裝器會在 Git 共用 hooks 目錄建立入口，每次 commit 或 push 時會從目前 worktree
根目錄執行該 worktree 的 hook script。既有 clone 請重新執行一次
`./scripts/setup-hooks.sh`，以新入口取代舊 symlink。

Pre-commit hook 針對 staged 檔案執行 gitleaks secret scan、ruff auto-fix、pyright、frontend ESLint。Pre-push hook 執行 backend lint/type 與 frontend lint/build/test；backend 測試在 pushed refs 沒有 `backend/` 變更時只跑 unit suite，有 backend 變更或 diff 無法判定時跑 CI 的三個 suites。需要 gitleaks：`brew install gitleaks`。

常見失敗模式：
- Python 變更只通過 `ruff check` 不代表 CI 會過；`ruff format --check` 也會擋下過長行與格式不一致。提交前請至少跑 `./scripts/dev-lint.sh` 或 `cd backend && uv run ruff format --check .`
- `pnpm test` 只允許執行 Vitest 單元測試。Playwright 規格必須放在 `frontend/e2e/`，並透過 `pnpm e2e` 執行；不要讓 `vite.config.ts` 的 Vitest `include` 收到 `e2e/**`，否則 CI 會在 Vitest 階段因 `test.describe()` 失敗

## 4. 啟動開發伺服器（Docker，推薦）

```bash
docker compose up --build
```

Docker Compose 以開發模式啟動（含 override，6 個服務）：
- **Backend**: uvicorn with `--reload`、tesseract OCR 已內建
- **Worker**: RQ 2.x worker，跑 pipeline / classifier / notifier
- **Scheduler**: APScheduler cron + heartbeat writer（`/data/scheduler-heartbeat`）
- **Bot**: Telegram long polling（未填 token 則 disabled idle）
- **Frontend**: Vite dev server（port 5173，hot reload）
- **Redis**: 本地容器

> 對應的 prod release 部署（`docker/docker-compose.yml`）會多一個 `proxy`（nginx reverse proxy）作為對外入口，dev 模式不啟用。

Dev 模式將 `backend/data/` 掛載到容器的 `/data/`，原始碼變更即時生效。

### 服務位址

| 服務 | 位址 |
|------|------|
| Backend API | http://127.0.0.1:8000 |
| Frontend | http://localhost:5173 |
| API Docs | http://127.0.0.1:8000/docs（需 `ENABLE_API_DOCS=true`） |

> **Docker Compose 開發模式**：`docker compose up` 會自動套用 `docker-compose.override.yml`，將 backend/frontend 切至 `dev` target、bind mount 原始碼、frontend 走 Vite dev server（`http://localhost:5173`）。
>
> **生產部署**：執行 `docker compose -f docker-compose.yaml up -d`（明確指定 base compose 即可略過 override），此時 frontend 改走 nginx production build（`http://localhost:8080`）。

#### 新增依賴後需要 rebuild image

Dev override **只 bind mount 原始碼**（backend `src/` + `alembic/`、frontend 整個目錄），**不會**同步容器內的 `.venv` 或 `node_modules`。當你修改了 `pyproject.toml` / `uv.lock` 或 `package.json` / `pnpm-lock.yaml`，必須 rebuild image 才會生效，否則容器內會以舊的依賴跑新的 import，最常見的徵兆是 `ModuleNotFoundError`。

```bash
# 修改 pyproject.toml 或 uv.lock 之後
docker compose up -d --build backend worker scheduler bot

# 修改 package.json 或 pnpm-lock.yaml 之後
docker compose up -d --build frontend
```

> 這是刻意設計：避免 host 的 `.venv` / `node_modules`（可能含跨平台 binary）污染容器。若需快速試一個 dep，可進入容器：`docker compose exec backend uv add --no-sync <pkg>` 或 `docker compose exec frontend pnpm add <pkg>`，但 commit 前仍要 rebuild 一次驗證。

### 開發者 GUI 工具（資料檢視）

啟動資料庫與快取的瀏覽器 GUI（opt-in）：

```bash
docker compose --profile dev-tools up
```

| 工具 | 用途 | 位址 |
|------|------|------|
| sqlite-web | SQLite 資料表瀏覽、SQL 查詢 | http://localhost:8088 |
| redis-commander | Redis keys 瀏覽、值檢視 | http://localhost:8081 |

**注意事項：**
- sqlite-web 以 read-only 模式掛載，無法透過 GUI 修改資料
- redis-commander 自動連線至 Redis，啟動即用
- 這些服務僅在指定 `--profile dev-tools` 時啟動，不影響預設流程
- redis-commander 中 RQ job data 顯示為亂碼屬正常現象（RQ 使用 pickle + zlib 序列化）。檢視 job 資訊請用 CLI：
  ```bash
  docker compose exec worker uv run rq info --url redis://redis:6379/0
  docker compose exec worker uv run rq job <job-id> --url redis://redis:6379/0
  ```

**Port 衝突排解：** 若 8088 或 8081 已被佔用，可在 `docker-compose.yaml` 中修改對應的 host port mapping（冒號左側的數字）。

**本地開發替代方案（不使用 Docker 時）：**
- **SQLite**: VS Code 安裝 [SQLite Viewer](https://marketplace.visualstudio.com/items?itemName=qwtel.sqlite-viewer) 擴充功能，直接開啟 `backend/data/ccas.db`
- **SQLite CLI**: `sqlite3 backend/data/ccas.db`（macOS 內建）
- **Redis**: `redis-cli`（需本地安裝 Redis）

### Docker 內執行 Pipeline

```bash
# 透過便利腳本（推薦）
./scripts/pipeline.sh --bank CTBC
./scripts/pipeline.sh --from parse --to classify --force

# 或直接 docker compose exec
docker compose exec backend uv run python -m ccas.pipeline --bank CTBC
```

若 staging PDF 已清空，`--from parse --force` 會略過狀態為 `parsed` 的附件，不會將其覆寫為 `parse_failed`，並記錄警告；若需重新下載 PDF，請改從 `--from ingest` 執行。

### Docker 內執行測試

```bash
# 透過便利腳本（推薦）
./scripts/test.sh
./scripts/test.sh tests/unit/ -v
./scripts/test.sh --cov --cov-report=term-missing

# 或直接 docker compose exec
docker compose exec backend uv run pytest
```

### Production 模式（僅 base compose）

```bash
docker compose -f docker-compose.yaml up --build
```

此指令會啟動 backend、worker、scheduler、bot、frontend、redis；frontend 以
nginx static 提供 Web UI，並直接暴露在 `http://localhost:8080`。正式 pull-only
部署則使用 `docker/docker-compose.yml`，由 `proxy` 統一提供 `/` 與 `/api`。
詳見 [部署指南](deployment-guide.md)。

## 5. 本地開發（進階，無 Docker）

不使用 Docker 時，部分功能受限：
- tesseract OCR 需手動安裝（`apt-get install tesseract-ocr tesseract-ocr-chi-tra`）
- 未安裝 tesseract 時 merchant OCR 會略過（graceful fallback）

若只在本機提供 Agent MCP，不需要啟動 frontend、Redis 或 Docker；請先讀
[無 Docker 的 Agent Host](non-docker-agent-host.md)，依照 MCP-only 的最小流程以
`get_payment_due` 做第一個 smoke check。需要 worker 或 scheduler 時，Redis 必須由
Linux systemd 或 macOS Homebrew service 管理，兩個平台的指令不同；常駐服務的
安裝、重啟與 smoke check 見 [無 Docker 的 Host Services 維運](non-docker-host-services.md)。

### 腳本啟動

```bash
./scripts/start.sh
```

### 分別啟動

```bash
# Terminal 1: Backend
cd backend && uv run uvicorn ccas.api.app:create_app --factory --reload

# Terminal 2: Frontend
cd frontend && pnpm dev
```

## 6. 架構總覽

Pipeline 依序執行 ingest → decrypt → parse → classify → notify，入口是
`backend/src/ccas/pipeline/orchestrator.py`。實作細節以原始碼為準，需求意圖見 `openspec/specs/`，
領域詞彙見 [`GLOSSARY.md`](../GLOSSARY.md)，已定案的取捨見 [`docs/adr/`](adr/)。

變更完成條件：受影響的說明已反映新行為，且文件中的命令、設定名稱與
實作／設定檔一致。

## 7. 測試

### 從專案根目錄執行（推薦）

測試使用 in-memory SQLite，不需 Docker、tesseract 或 Redis。

```bash
./scripts/dev-test.sh                      # 預設 pytest 工作流程
./scripts/dev-test.sh --ci                 # CI 的 unit、integration、e2e suites
./scripts/dev-test.sh --ci --suite unit    # 單獨執行 unit suite
./scripts/dev-test.sh --ci --suite integration
./scripts/dev-test.sh --ci --suite e2e
```

### 從 backend/ 目錄執行

```bash
cd backend
uv run pytest
```

完整 CI backend suites 請從專案根目錄執行 `./scripts/dev-test.sh --ci`。

### Docker 環境（QA 或需 OCR 時）

需先啟動容器（`docker compose up --build`）：

```bash
./scripts/test.sh                          # 全部測試（含 tesseract OCR）
./scripts/test.sh tests/unit/ -v           # 只跑 unit tests
```

## 8. 程式碼品質

### 從專案根目錄（推薦）

```bash
./scripts/dev-lint.sh                      # ruff check + format check + pyright
```

### 從 backend/ 目錄

```bash
cd backend
uv run ruff check .
uv run ruff format .
uv run pyright
```

### CI 檢查項目

GitHub Actions 的工作定義以 [ci.yaml](../.github/workflows/ci.yaml) 為準。
`CI Change Plan` 只將根目錄明列的 Markdown 與 `docs/**/*.md` 判定為文件變更；
程式、設定、未知路徑、symlink 或無法取得 diff 都走完整驗證。重新命名會檢查新舊路徑。

文件變更仍執行 `Documentation Links` 與 `Scripts & Env Sync Checks`。
前者檢查所有已追蹤 Markdown 的本機連結目的地（含圖片與 reference links），
略過 fenced 範例、遠端 URL 與標題 anchor；不是完整 Markdown parser 或外部連結檢查器。
其他變更另執行 backend lint/unit/integration/e2e、frontend lint/build/unit 與 Playwright E2E。
固定的 `CI Gate` 會驗證所選工作確實成功；完整流程中意外 skipped 的工作不算通過。
若啟用 branch protection，應以 `CI Gate` 作為必要檢查，避免文件分流等待被跳過的工作。

本機可執行：

```bash
python3 scripts/check_docs.py
python3 tests/scripts/run_python_tests.py standalone
python3 scripts/ci_plan.py --base origin/develop --head HEAD
```

修改銀行 parser 或解析品質檢查時，用本機的真實帳單比對修改前後的解析結果：

```bash
cd backend
uv run python ../scripts/parse_snapshot.py run --out /path/outside/repo/base   # 在基準 commit 執行
uv run python ../scripts/parse_snapshot.py run --out /path/outside/repo/new    # 在修改後的程式碼執行
python3 ../scripts/parse_snapshot.py diff /path/outside/repo/base /path/outside/repo/new
```

`run` 讀取 `backend/data/staging/<銀行代碼>/` 下的 PDF（可用 `--staging` 指定其他目錄），以目前 checkout 的 rules parser 解析並寫出每份帳單的 JSON。
`diff` 依「銀行、欄位、舊值、新值」彙整差異並列出份數，有差異時以 1 結束；`--ignore-key <欄位>` 可略過預期中新增的欄位。
兩個指令在無法得出結果時以 2 結束：路徑不可用、輸出目錄非空、快照檔讀不出來，或某家銀行的 PDF 全部解析失敗。
在 linked worktree 執行時 `backend/data/staging/` 不存在，請用 `--staging` 指向主 checkout 的目錄。
快照含帳單內容，`run` 拒絕寫入 repository 內的路徑；請勿提交或貼到 PR。

監看 PR 預設只讀，只有明確加上 `--merge` 才合併：

```bash
python3 scripts/watch_pr.py 123 --repo hmj1026/ccas
python3 scripts/watch_pr.py 123 --repo hmj1026/ccas --merge
python3 scripts/watch_pr.py 123 --repo hmj1026/ccas --head "$(git rev-parse HEAD)"
```

`--head` 接受完整 40 位小寫 SHA；若觀察一開始的 head 與之不同（例如剛推送的版本尚未生效），會直接拒絕並以非零結束。
工具固定開始時的完整 head SHA，只在狀態改變時輸出摘要；失敗時列出可取得的失敗步驟。
預設要求 `CI Gate` 成功，合併前重新核對狀態並使用 `--match-head-commit`。
head 改變會停止，需重新檢驗新版本。觀察逾時回傳非零，不會自行取消或重跑：
下載延遲與正在執行的測試須分別根據日誌判斷。對其他 repo，可重複使用
`--required-check` 指定該 repo 的必要檢查名稱。

#### CI 排錯備忘

- `Backend Lint & Type Check` 失敗時，先區分是 `ruff check`、`ruff format --check` 還是 `pyright`。`ruff check` 過關不代表 format check 已過關
- `Frontend Lint & Test` 的 `Test` 步驟固定跑 `pnpm test`，也就是 Vitest。若錯誤訊息提到 `Playwright Test did not expect test.describe()`，代表 `e2e/*.spec.ts` 被 Vitest 誤收，應檢查 `frontend/vite.config.ts` 的 `test.include/exclude`

## 9. 資料庫 Migration

```bash
cd backend

# 套用所有 migration
uv run alembic upgrade head

# 建立新 migration
uv run alembic revision --autogenerate -m "description"
```

## 10. Seed Data

```bash
cd backend

# 新增測試資料
uv run python scripts/seed.py

# 清除後重建
uv run python scripts/seed.py --reset
```

## 11. Pipeline CLI

```bash
cd backend

# 完整執行
uv run python -m ccas.pipeline

# 指定銀行和月份
uv run python -m ccas.pipeline --bank CTBC --year 2026 --month 3

# 強制重新處理
uv run python -m ccas.pipeline --force

# 指定階段範圍
uv run python -m ccas.pipeline --from parse --to classify
```

若 staging PDF 已清空，`--from parse --force` 會略過狀態為 `parsed` 的附件，不會將其覆寫為 `parse_failed`，並記錄警告；若需重新下載 PDF，請改從 `--from ingest` 執行。

### Agent CLI / MCP

完整的 client 設定、人工安裝、委託 AI 安裝與排錯請見
[`mcp-installation.md`](mcp-installation.md)。本節只保留 runtime 契約摘要。

唯讀 agent 查詢可使用 `ccas-agent`（本機 venv 入口為 `backend/.venv/bin/ccas-agent`，或 `python -m ccas.cli`），支援 JSON 與 table 輸出。
查詢命令共用 ccas.services 安全投影，不會輸出 secrets，也不提供 Agent 寫入工具。
另有本機維護命令 `ccas-agent reclassify-transactions`，依目前銀行規則預覽所有交易的
`kind` 變更，預設只回報 `old_kind -> new_kind` 各轉換筆數、不寫入資料庫；加上
`--apply` 才會寫入，並回報相同的轉換筆數。它不受 `AGENT_WRITE_ENABLED` 控制。
`AGENT_WRITE_ENABLED=true` 目前仍不會啟用 Agent 寫入工具。

券商對帳單相關命令同樣由 `ccas-agent` 提供，stdout 只輸出 JSON；其中 `collect-investments` 會寫入資料庫：
- `ccas-agent collect-investments [--source CODE] [--statement-id ID] [--force] [--year Y] [--month M]`：在行程內執行券商對帳單收取並記入 `investment_runs`（`triggered_by="cli"`）；`--statement-id` 不可與 `--source`、`--year`、`--month` 併用，`--force` 須搭配 `--statement-id` 且不套用於 `app_only`。
- `ccas-agent list-investment-statements [--source CODE] [--status STATUS] [--page N] [--page-size N]`：依最新順序分頁列出已儲存的券商對帳單狀態（關閉收取時仍可使用；主旨與檔名已遮罩，不含原文）。
- `ccas-agent get-investment-statement-text ID [--offset N] [--limit N]`：分段讀取單筆對帳單遮罩後的文字。

MCP 預設暴露 6 個唯讀 tools：`list_bills`、`get_bill`、`query_transactions`、`get_payment_due`、
`budget_status`、`pipeline_status`。若明確設定 `MCP_ENABLE_OPERATIONS=true`（預設 `false`），
才額外暴露受控維運 tools：`gmail_auth_status`（唯讀，支援 `verify=true`）與
`trigger_bank_pipeline`（單一銀行、須 `confirm=true`，寫入 `PipelineRun(triggered_by="mcp")`）。
券商對帳單 tools 由 `MCP_ENABLE_INVESTMENTS` 控制（預設 `false`），重試 tool 需兩個設定都開啟，
見 [`mcp-installation.md`](mcp-installation.md)。
MCP 有兩個本機 adapter，共用 `create_server()`：
Grok／Cursor 家族 host 首選 loopback Streamable HTTP（`ccas-mcp-http` 或
`python -m ccas.mcp.http`，`http://127.0.0.1:8001/mcp`，Bearer = 既有 `API_TOKEN`）；
仍能維持子行程的 host 才用 stdio（`ccas-mcp` 或 `python -m ccas.mcp`）。HTTP 不是
deprecated HTTP+SSE，也不是遠端公開 MCP。CLI commands 對應上述六項查詢，支援
`--format json` 或 `--format table`。

## 12. 貢獻指南

### Branching

- `master`: 穩定版本
- `develop`: 開發分支
- Feature branches: `feat/<name>`
- Bug fix branches: `fix/<name>`

### Commit Messages

使用 [Conventional Commits](https://www.conventionalcommits.org/)：

```
feat: add CTBC parser ROC format support
fix: correct date parsing for December billing
refactor: extract pipeline stage validation
docs: update developer guide
test: add stage control unit tests
```

### PR 流程

1. 從 `develop` 建立 feature branch
2. 實作 + 測試（80% coverage）
3. `uv run ruff check . && uv run ruff format . && uv run pyright`
4. 推送並建立 PR 到 `develop`
