# 貢獻指南

## 前置閱讀

開始貢獻前請先閱讀：

- [開發者指南](developer-guide.md) — 環境設定、架構總覽、測試流程
- [AGENTS.md](../AGENTS.md) — Agent 指示的唯一來源（`CLAUDE.md` 為指向它的 symlink）

## 分支策略

| 分支 | 用途 |
|------|------|
| `master` | 穩定版本，只接受 PR merge |
| `develop` | 開發主線，feature / fix branches 的目標 |
| `feat/<name>` | 新功能 |
| `fix/<name>` | Bug 修正 |

從 `develop` 建立 branch，PR 目標也是 `develop`。發版（`develop` → `master`、tag、image）流程見 [`RELEASE.md`](../RELEASE.md)。

## Commit Message 格式

遵循 [Conventional Commits](https://www.conventionalcommits.org/)：

```
<type>: <description>

<body：說明為什麼需要這個變更>
```

Pre-push hook 會拒絕標題格式不符或沒有 body 的新 commit、非 kebab-case 的新分支，以及從 `master` 起始的分支。

| Type | 用途 |
|------|------|
| `feat` | 新功能 |
| `fix` | Bug 修正 |
| `refactor` | 重構（不改行為）|
| `docs` | 文件 |
| `test` | 測試 |
| `chore` | 工具、設定 |
| `perf` | 效能改善 |
| `ci` | CI/CD |

範例：
```
feat: add CTBC parser ROC format support
fix: correct date parsing for December billing
refactor: extract pipeline stage validation
docs: update developer guide
test: add stage control unit tests
```

## PR 流程

1. 從 `develop` 建立 feature / fix branch
2. 實作功能，先寫測試（TDD）
3. 執行品質檢查（見下方）
4. 推送並在 GitHub 建立 PR，目標 branch：`develop`
5. PR 說明填寫變更摘要與測試計畫

## Git Hooks 設定

### Git hooks

Agent 客戶端設定與已安裝 skills 不納入版控；所有開發者若要在本機啟用 Git hooks，請執行：

```bash
./scripts/setup-hooks.sh
```

安裝器會在 Git 共用 hooks 目錄建立入口，執行時依目前 worktree 根目錄呼叫自己的
`scripts/pre-commit.sh` 或 `scripts/pre-push.sh`。既有 clone 請重新執行一次
`./scripts/setup-hooks.sh`，以新入口取代舊 symlink。

### Pre-commit hook（`scripts/pre-commit.sh`）

只針對 **staged 檔案**執行，速度快：

| 步驟 | 說明 |
|------|------|
| gitleaks secret scan | 掃描 staged diff 是否含金鑰/PII（需安裝 `brew install gitleaks`；未安裝時警告不中止）|
| ruff check --fix | 自動修正 lint 問題後重新 stage |
| ruff format | 格式化 Python 檔案 |
| pyright | 型別檢查（針對整個 backend）|
| eslint | 針對 staged `.ts`/`.tsx` 檔案 |

### Pre-push hook（`scripts/pre-push.sh`）

執行 `git push` 前需先跑 `setup-hooks.sh` 安裝 hook。非 ref-only push 會執行 repo、backend 與 frontend 檢查；backend 測試依 pushed refs 選擇：沒有 `backend/` 變更時執行 unit suite，有變更或無法判定 diff 時執行全部三個 CI suites。

| 步驟 | 說明 |
|------|------|
| ruff check + format + pyright | 完整 backend 靜態分析 |
| pytest suites | backend 變更或 diff 無法判定時執行 CI 的 unit、integration、e2e suites；其他變更只執行 unit suite |
| pnpm lint + build + test | 前端完整驗證（TypeScript 編譯含其中）|

注意：
- 只推 ref 時（刪除分支、tag 指向已在 remote 分支上的 commit，例如 release tag）會印 `pre-push: ref-only push; skipping checks` 並略過全部檢查；其餘推送照常完整執行
- `pnpm test` 是 Vitest 單元測試，不應執行 `frontend/e2e/*.spec.ts`
- Playwright E2E 測試請用 `pnpm e2e`；若 CI 在前端 `Test` 步驟出現 `test.describe()` 錯誤，通常是 Vitest 設定誤收了 `e2e/**`
- Python 變更請同時注意 `ruff check` 與 `ruff format --check`；長行或格式偏差常在後者才被擋下

## 可用指令速查

<!-- AUTO-GENERATED: scripts table — 由 scripts/ 與 frontend/package.json 抽出，請勿手動編輯 -->

### Repo scripts（`./scripts/*.sh`）

| Script | 用途 |
|--------|------|
| `dev-lint.sh` | `ruff check` + `ruff format --check` + `pyright`（後端完整靜態檢查） |
| `dev-test.sh` | `uv run pytest "$@"`（預設；in-memory SQLite，免 Docker / Redis），或 `--ci [--suite unit|integration|e2e]` 執行 CI suites |
| `pre-commit.sh` | gitleaks + ruff + pyright + eslint（針對 staged 檔案） |
| `pre-push.sh` | ruff + pyright + pnpm lint/build/test；backend 沒變更時跑 unit suite，有變更或 diff 無法判定時跑三個 CI suites |
| `setup-hooks.sh` | 安裝 git pre-commit / pre-push 入口，執行時定位目前 worktree 的腳本 |
| `setup.sh` | 互動式環境初始化（依賴、`.env`、Gmail OAuth、banks.yaml 等） |
| `pipeline.sh` | `docker compose exec backend uv run python -m ccas.pipeline "$@"` |
| `start.sh` | 啟動本機 dev backend（`uv run uvicorn ccas.api.app:create_app --factory --reload`） |
| `test.sh` | Docker 內 pytest 入口 |
| `check-env.sh` | 比對 `.env` 與 `.env.example`，缺漏 / 弱密碼即 fail-fast |
| `check-env-sync.sh` | CI 用：確認 `.env.example` 與 `Settings` 欄位無漂移 |
| `sync-docker-image-assets.sh` | SSOT 檔案同步至各 Docker stage（觸發後須一併 commit mirrors） |
| `get-telegram-chat-id.sh` | `/getUpdates` 解析 chat_id helper |

### Frontend（`pnpm` in `frontend/`）

| Script | 用途 |
|--------|------|
| `pnpm dev` | Vite dev server（含 `/api` proxy） |
| `pnpm build` | `tsc -b && vite build` |
| `pnpm lint` | ESLint |
| `pnpm test` | Vitest 單元測試（`src/**`，**不含** `e2e/**`） |
| `pnpm test:watch` | Vitest watch 模式 |
| `pnpm e2e` | Playwright E2E（`frontend/e2e/*.spec.ts`） |
| `pnpm e2e:ui` | Playwright UI 模式 |
| `pnpm preview` | 本機預覽 production build |

<!-- /AUTO-GENERATED -->

## 程式碼品質要求

### 執行測試

```bash
# 從專案根目錄（推薦）
./scripts/dev-test.sh                              # 預設 pytest 工作流程
./scripts/dev-test.sh --ci                         # CI 的 unit、integration、e2e suites
./scripts/dev-test.sh --ci --suite integration     # 單獨執行一個 CI suite
```

`pre-push` 會依 pushed commits 是否改動 `backend/` 選擇 unit suite 或三個 CI suites；suite 的 pytest 設定集中在 `scripts/dev-test.sh`。

### Lint & Type Check

```bash
./scripts/dev-lint.sh    # ruff check + format check + pyright
```

個別執行（於 `backend/` 目錄）：

```bash
uv run ruff check .      # lint
uv run ruff format .     # auto-format
uv run pyright           # type check
```

### TDD 工作流

新功能與 bug fix 遵循 RED-GREEN-REFACTOR：

1. 先寫失敗的測試（RED）
2. 寫最小實作讓測試通過（GREEN）
3. 重構，確認測試仍通過（REFACTOR）

## PR 提交清單

在提交 PR 前確認：

- [ ] 本機完整 backend 驗證通過：`./scripts/dev-test.sh --ci`
- [ ] Lint 通過：`./scripts/dev-lint.sh`
- [ ] 新功能有對應的 unit / integration tests
- [ ] Commit messages 符合 Conventional Commits 格式
- [ ] PR 說明包含：變更摘要、測試方式、相關 issue（若有）
- [ ] 不含硬編碼密鑰或敏感資料（`.env` 等不應進 PR）
