# CCAS 升級指南

本文件說明從現有版本升級至新版的步驟、相容性政策與回滾建議。

> **prod pull-only**（`docker/docker-compose.yml`）用下方「標準升級流程」。
> **dev（含原始碼 + Compose）** 走 `git pull` + `docker compose up -d --build`。
> **非 Docker**（uv + supervisord，無 Compose）走「非 Docker（uv + supervisord）升級」。

---

## TL;DR — 標準升級流程

```bash
cd ~/ccas    # 你 docker-compose.yml 所在的目錄

# 1) 修改 .env 的版本
sed -i 's/^CCAS_VERSION=.*/CCAS_VERSION=v0.23.1/' .env

# 2) 拉新 image 並重啟
docker compose -f docker-compose.yml pull
docker compose -f docker-compose.yml up -d

# 3) 驗證
curl -fsS http://localhost:${CCAS_PORT:-8080}/api/health
```

**alembic migration 會在 backend 容器啟動時自動執行**（entrypoint 已內建），不需手動跑。
entrypoint 也會執行 staging PDF converter：未加密且可直接開啟的 PDF 會轉成
`master.key` 密文，仍有銀行密碼的 PDF 會保留給 decrypt stage。退出碼 3 代表轉換中的
寫入或 I/O 失敗，backend 會停止啟動；退出碼 4 代表 key guard 拒絕轉換，entrypoint
會警告並繼續啟動（目前金鑰缺失或無效也使用此碼）；退出碼 5 代表有無法辨識或損毀的 PDF，entrypoint 會列出檔名並警告，
但仍繼續啟動。其他非零退出碼表示 converter 本身沒有正確執行，backend 會停止啟動。

at-rest 加密只涵蓋成功通過 decrypt stage 的 PDF。Ingestion 到 decrypt 之前，附件仍在
staging 以銀行寄來的原貌存放（通常有銀行密碼，有時未加密）；`decrypt_failed` 附件
亦維持原貌。FUBON manual-staging fallback 移入 `staging/FUBON/` 的檔案，會留在該處
直到下一次 converter 執行。v0.22.0 與更早版本在 OCR 期間會把頁面影像與辨識文字寫入系統
temp，程序被強制終止時可能殘留 `tess_*` 檔案；之後的版本不再寫入。
Converter 會列出舊版留下的 dot-prefixed `*.tmp` staging 檔供操作人員檢查，但不會
自動刪除；它們可能包含舊版解密時產生的明文 PDF。
因此，沒有 `master.key` 的 data 目錄備份不會讀取已通過 decrypt stage 的 PDF，但仍可能
含有 decrypt 前或尚未轉換的 Statement attachment。資料庫本身不加密，解析後的 Bills
與 Transactions 仍以明文存放。

若 key guard 警告 `master.key` 與既有加密資料不匹配，服務仍會啟動，讓操作人員可選擇：

1. 從備份還原原本的 `${CCAS_DATA_LOCATION}/secrets/master.key`，以讀取舊帳單 PDF、銀行
   密碼與 OAuth 憑證。
2. 明確放棄舊密文：舊金鑰加密的 statement PDF 與 stored secrets 仍會無法讀取；重新
   輸入銀行密碼、登入憑證與 Gmail 授權，並重新匯入 statements。停止服務以免和 decrypt
   stage 同時讀寫 staging，進入 `backend/` 後執行：

   ```bash
   uv run python -m ccas.tools.encrypt_statement_pdfs --accept-current-key
   ```

   這會略過舊密文金鑰檢查，以目前有效的 `master.key` 加密仍在磁碟上的明文 PDF；預設
   converter 不會隱含接受目前金鑰。此旗標不會恢復原先已加密的資料。

---

## TL;DR — 非 Docker（uv + supervisord）升級

適用於沒有 Docker、以 `uv` 與 `host-services.sh --driver=supervisord` 常駐
api／worker／scheduler／mcp-http 的 host。Redis 啟動方式見
[`non-docker-agent-host.md`](non-docker-agent-host.md)（systemd、Homebrew，或
systemd-less `redis-server --daemonize`）。Grok／Cursor 家族 MCP 改連 loopback
URL，見 [`mcp-installation.md`](mcp-installation.md)。systemd／launchd **不能**
跑 `mcp-http`（與 `api` 相同）。

```bash
cd /path/to/ccas
# 先停止服務；converter 沒有鎖。未啟動的 supervisord 不需 stop。
if uv run --directory backend --no-sync supervisorctl \
  -c "${XDG_STATE_HOME:-${HOME}/.local/state}/supervisord/supervisord.conf" pid \
  >/dev/null 2>&1; then
  uv run --directory backend --no-sync supervisorctl \
    -c "${XDG_STATE_HOME:-${HOME}/.local/state}/supervisord/supervisord.conf" stop all
fi

git fetch --tags
git checkout v0.23.1    # 改成目標 tag

cd backend
uv sync --frozen --extra supervisor
uv run alembic upgrade head
# 轉換未加密的 legacy staging PDF；必須在 migration 後執行
uv run python -m ccas.tools.encrypt_statement_pdfs
cd ..

# Redis：systemd / brew / daemonize，見 non-docker-agent-host.md
./scripts/host-services.sh --driver=supervisord install all
./scripts/host-services.sh --driver=supervisord smoke all

# Grok／Cursor：安裝 mcp-http（install all 已含）後把 host 指到 URL
# ./scripts/host-services.sh --driver=supervisord install mcp-http
# ./scripts/host-services.sh --driver=supervisord smoke mcp-http
# 無 Bearer → HTTP 401 於 http://127.0.0.1:8001/mcp
# mcpServers.ccas.url = http://127.0.0.1:8001/mcp
# headers.Authorization = Bearer ${env:API_TOKEN}
# 可選 type: "streamable-http"；不要把真實 token 寫進 git
# systemd／launchd 不能跑 mcp-http

# stdio 後援才需要回收子行程；smoke 會列出升級前啟動的 stdio 程序（不會停止它們；macOS 的 ps 無 etimes，會略過並印出提示）
# 不要 pkill -f ccas-mcp（會誤殺 ccas-mcp-http）
# pgrep -af 'ccas-mcp-logging-wrapper|ccas-mcp'
# 然後在仍用 stdio 的 MCP client Restart：
# uv run --directory /absolute/path/to/ccas/backend ccas-mcp
# 依序：tools/list → get_payment_due → pipeline_status（timestamp 須帶 Z）
```

無 systemd 時 Redis 與 supervisord 重開機後都不會自己起來；開機後可用
`./scripts/host-services.sh --driver=supervisord recover all`（或加上 `--with-redis`
讓 supervisord 管理無密碼 loopback Redis）一次恢復並執行 `smoke`。細節、啟動 hook
範例與 watchdog 設定見 [`non-docker-agent-host.md`](non-docker-agent-host.md) 與
[`non-docker-host-services.md`](non-docker-host-services.md)。
`host-services.sh` 不會跑 alembic；有 schema 變更時先在 `backend/` 執行
`uv run alembic upgrade head`。v0.23.1 無 schema 變更；v0.23.0 含資料庫 schema 變更（`staged_attachments` 新增可空的 `ignored_at`）；v0.22.1 無 schema 變更；v0.22.0 含資料庫 schema 變更（新增 `investment_statements` 與 `investment_runs` 表）；v0.21.0 含資料庫 schema 變更（`budget_alerts` 唯一索引，並合併既有重複告警）；v0.20.0 含資料庫 schema 變更（新增 `bank_secret_candidates` 表與其 `updated_at` trigger）；v0.19.0、v0.18.2 與 v0.18.1 無 schema 變更；v0.18.0 含資料庫 schema 變更（`bills.due_date` 可空、`merchant_corrections` 表、`transactions.parsed_merchant` 與補回的 `updated_at` trigger）；v0.17.0 含資料庫 schema 變更（`transactions.kind` 與 `bill_foreign_balances` 表）；v0.15.0 含資料庫 schema 變更（`bills` 表新增可空的 `min_payment` 與 `closing_date`）；v0.16.0、v0.15.3、v0.15.2、v0.15.1 與 v0.14.1 無 schema 變更。自 v0.13.1 以前版本跨越升級者須依序套用 v0.13.0 起的 migration（v0.14.0 新增通知 delivery claim 欄位與 `reminder_banners` 表；v0.15.0 新增帳單繳款摘要欄位）。

升級後**不必**重跑 seed 命令，但重跑無害：已初始化的資料庫升級時沿用既有資料；只有
全新資料庫（migration 後資料表為空）必須執行一次 `./scripts/host-services.sh bootstrap`。
Docker 的 entrypoint 每次啟動都會重跑這些 seed；非 Docker 不會自動執行，所以若升級
連帶更新了 `config/banks.yaml`、`config/bank-code-registry.yaml` 或
`config/categories.yaml`（例如新增銀行或分類關鍵字），請再執行一次 `bootstrap` 讓
變更寫入資料庫。命令與說明見 [`non-docker-agent-host.md`](non-docker-agent-host.md)。

---

## 版本相容性政策

CCAS 採 [SemVer](https://semver.org/)：

| 升級類型 | 預期影響 | 額外步驟 |
|---|---|---|
| Patch（`v0.1.0` → `v0.1.1`） | 純 bugfix；DB schema 不動 | 無 |
| Minor（`v0.1.0` → `v0.2.0`） | 新功能；可能含 alembic migration | 升級前**備份** `${CCAS_DATA_LOCATION}` |
| Major（`v0.x.x` → `v1.0.0`） | 可能 breaking change；release notes 會明示 | 升級前**閱讀 release notes**、備份 |

每次 release 的詳細 changelog 見 [GitHub Releases](https://github.com/<owner>/ccas/releases)。

---

## v0.23.1（Patch）— 2026-12-30 — 修正 Docker 部署網頁無法開啟

**適用對象**：v0.23.0 升級至 v0.23.1。無資料庫 schema 變更，不需執行 migration。使用發布版 `docker-compose.yml` 的部署建議升級，尤其是 frontend 顯示 unhealthy、proxy 未啟動者；非 Docker 部署的執行行為與 v0.23.0 相同。從 v0.22.1 或更早版本升級者，請一併閱讀下方各版本的說明。

**必須更新 `docker-compose.yml`**：健康檢查寫在這個檔案，會蓋過 image 內建的檢查，只更新 image 不會修正問題。請從 [v0.23.1 Release](https://github.com/hmj1026/ccas/releases/tag/v0.23.1) 下載新版 `docker-compose.yml` 取代舊檔（自行修改過的內容請先保留），再執行上方的標準升級流程。

**修正內容**：frontend 與 proxy 的健康檢查原本連 `localhost`，在部分 Docker 環境（實測 29.10）會先解析成 IPv6，而 nginx 只監聽 IPv4；frontend 因此一直是 unhealthy，proxy 不會啟動，網頁無法開啟。現在改連 `127.0.0.1`。

---

## v0.23.0（Minor）— 2026-12-30 — 同一時間只執行一個帳單處理、Gmail 授權告警、附件處理與主機恢復

**適用對象**：v0.22.1 升級至 v0.23.0。**含資料庫 schema 變更**；Docker 會在 backend 啟動時自動執行 alembic，非 Docker 須在 `backend/` 執行 `uv run alembic upgrade head`。升級前請**備份** `${CCAS_DATA_LOCATION}`（含 `master.key`）。建議所有 v0.22.1 部署升級。

**升級前先停止所有服務**：請先停止 worker、API、scheduler、bot 與執行中的 pipeline CLI／MCP，再以新版一起啟動；舊版行程不會取得鎖。Docker 部署請在拉取新 image 後、`up -d` 之前執行 `docker compose -f docker-compose.yml down`。`docker-compose.yml` 與 v0.22.1 相同，不需更新。

**資料庫（#341）**：
- `staged_attachments` 新增可空的 `ignored_at`（Alembic `b3d5f7a9c1e2`），並移除既有錯誤訊息中不正確的「會自動重試」說明。
- 降級會刪除此欄位，已忽略的附件會重新出現在「需要注意的附件」。

**同一時間只執行一個帳單處理（ADR-0008）**：
- 已有帳單處理執行時，`python -m ccas.pipeline` 與 MCP `trigger_bank_pipeline` 會拒絕並指出執行中的 run id；CLI 以 1 結束。
- 排程與網頁觸發的執行最多等 20 分鐘；RQ `job_timeout` 由 30 分鐘改為 50 分鐘。
- 新增終態原因 `interrupted`（行程中斷）與 `lock_timeout`（等待逾時）。
- 券商對帳單收取套用相同規則，但使用另一把鎖。
- 只支援單一部署：只能有一個 worker、一個 API 行程，Docker 與 host 服務不可同時啟動。資料庫所在目錄須支援 `flock`。

**重試與 `--force` 行為變更**：
- 因例外失敗的帳單處理現在會實際自動重試；逾時或被強制終止的工作不重試（#354）。
- `--force` 不再處理已忽略的帳單附件，要重新處理時請先還原。
- 帳單強制重新解析後，停留在舊畫面的交易編輯會回傳 409，請重新整理頁面。

**移除 `backend/scripts/reimport.py`**：請改用 `./scripts/pipeline.sh --from parse --to classify --force --bank <BANK_CODE>`；非 Docker 部署在 `backend/` 執行 `uv run python -m ccas.pipeline`，參數相同。

**Gmail 授權告警（#340）**：
- 排程啟動時與每 6 小時驗證授權，失效時顯示全站橫幅，並在已設定 Telegram 時通知一次。不需修改設定。
- OAuth 應用程式仍為 Testing 時，可設定 `GMAIL_OAUTH_TESTING_MODE=true`，在到期前一天提醒；既有授權須重新授權一次才會開始提醒。建議改為 In production，見 [`gmail-setup.md`](gmail-setup.md)。

**錯過的每日帳單匯入（#339、#347）**：停機或主機休眠而錯過時，會留下一筆 `missed_schedule` 失敗紀錄。預設不補跑；要自動補跑一次請設定 `SCHEDULER_CATCHUP_MISSED_PIPELINE=true`。

**非 Docker 主機（#339）**：
- 新增 `host-services.sh recover` 與獨立的 watchdog，兩者都須自行啟用，見 [`non-docker-host-services.md`](non-docker-host-services.md)。
- 使用 stdio MCP 的 client 升級後請重新連線；日後版本不一致時，工具結果會附上提示。

**從原始碼建置 image（#353）**：`docker-compose.yaml` 改用 `additional_contexts`，Docker Compose 須支援此設定。手動建置請在 repo 根目錄執行 `docker build --target production --build-context ccas-repo-root=. backend/`。

---

## v0.22.1（Patch）— 2026-12-30 — PDF 解密與解析逾時後真正終止

**適用對象**：v0.22.0 升級至 v0.22.1。無資料庫 schema 變更，不需執行 migration。建議所有 v0.22.0 部署升級；Docker 部署須同時更新 `docker-compose.yml`（見下）。

**PDF 解析改在獨立子行程執行（#328）**：
- Docker 部署請一併更新 `docker-compose.yml`：backend、worker、scheduler、bot 新增 `init: true`，用來回收被終止的行程。沿用舊檔仍可執行，但每次解析逾時可能留下 zombie 行程，直到容器重啟。
- OCR 的頁面影像不再寫入系統暫存目錄；舊版若曾被強制終止，請檢查並刪除殘留的 `tess_*` 檔案。
- 解析逾時會終止子行程與它啟動的 tesseract。逾時設定、錯誤狀態與重試方式不變；逾時的券商對帳單仍會在每次收取時重試。
- 每份 PDF 會多花約 0.5 秒（28 份真實信用卡帳單實測：中位數 0.43 秒、最多 1.38 秒），解析期間另需約 90 MB 記憶體。

**信用卡帳單解密新增逾時（#335）**：
- 解密改用同一種子行程，每份 PDF 以 `PDF_PARSE_TIMEOUT_SECONDS`（預設 60 秒）為限。逾時的附件標記為 `decrypt_failed`，原始檔案不變；一般執行不會自動重試，要再試一次請加上 `--force`。
- 每份 PDF 的解密會再多花約 0.5 秒（35 份真實信用卡帳單實測：中位數 0.54 秒、最多 0.60 秒）。

---

## v0.22.0（Minor）— 2026-12-29 — 選用券商對帳單收取、卡號判定與遮罩修正

**適用對象**：v0.21.0 升級至 v0.22.0。**含資料庫 schema 變更**；Docker 會在 backend 啟動時自動執行 alembic，非 Docker 須在 `backend/` 執行 `uv run alembic upgrade head`。升級前請**備份** `${CCAS_DATA_LOCATION}`（含 `master.key`）。建議所有 v0.21.0 部署升級。

**券商對帳單收取（#320）**：
- 新增 `investment_statements` 與 `investment_runs` 資料表（Alembic `a7c3e9f1b5d2`）。降級會刪除這兩個資料表與已保存的對帳單文字。
- 預設關閉，不需修改任何設定；沒有 `config/brokers.yaml` 時不會搜尋券商信件，信用卡流程不變。啟用方式見[使用者操作手冊](user-guide.md#選用券商對帳單收取)。
- 若曾把券商密碼存成銀行的備用密碼，請在 `/setup/secrets` 的券商列重新輸入。
- 新的 MCP 工具預設關閉，既有 MCP 工具清單不變。啟用 `MCP_ENABLE_INVESTMENTS` 前請先讀 [`mcp-installation.md`](mcp-installation.md) 的警告。

**`ccas-agent decrypt-pdf --text` 行為變更（#320）**：
- 輸出文字改為遮罩身分證字號、已儲存的 PDF 密碼與卡號。依賴原始文字的腳本需要調整。
- 任一已儲存密碼無法以目前的 `master.key` 解密時，回傳 `redaction_unavailable`（退出碼 `2`），不輸出文字也不寫出 `--output`。不加 `--text` 時行為不變。

**卡號與憑證判定（#325、#331）**：
- 商家名稱含交易編號等長數字時，交易頁與 Agent 查詢不再整頁失敗。13 到 19 位數字須通過卡號檢查碼，或其中含有已知發卡組織的有效卡號，才會擋下查詢；代價與範圍見 [ADR-0001](adr/0001-agent-notion-trust-boundary.md) 第 5 點。
- 緊接中文字的卡號與憑證字串現在也會被偵測。原本可查詢的交易若商家名稱含這類內容，查詢會改為回傳 `needs_human`；可用「商家名稱更正」改寫該商家名稱。

**已知限制**：
- 券商對帳單收取只以合成資料測試，尚未以真實券商 PDF 與信箱驗證。啟用後請先用 `ccas-agent list-investment-statements` 確認收取結果。
- PDF 解析逾時後，背景執行緒會執行到解析程式自行返回為止；同一份逾時的券商對帳單會在每次收取時重試（#328）。

---

## v0.21.0（Minor）— 2026-12-27 — 服務流程強化、匯出與清單一致、容器啟動防護

**適用對象**：v0.20.0 升級至 v0.21.0。**含資料庫 schema 變更**；Docker 會在 backend 啟動時自動執行 alembic，非 Docker 須在 `backend/` 執行 `uv run alembic upgrade head`。升級前請**備份** `${CCAS_DATA_LOCATION}`（含 `master.key`）。建議所有 v0.20.0 部署升級。

**升級前檢查 `.env`**：容器啟動檢查現在也會讀取由 compose 注入的環境變數，下列設定以往不會被發現，升級後會讓容器**拒絕啟動**：
- `CCAS_DATA_LOCATION`、`CCAS_CONFIG_LOCATION` 或 `CCAS_LOG_LOCATION` 設為空字串：請填入路徑，或移除該行。
- `PUBLIC_BASE_URL` 為 `https://` 且 `API_COOKIE_SECURE` 不是 `true`：請改為 `true`，或移除該行。

**更新 `docker-compose.yml`（建議）**：新版 compose 讓 scheduler 與 bot 等待 backend 健康後才啟動，bot 健康檢查改為本地檢查、不再輪詢 Telegram，且 Redis 密碼不再內插至健康檢查指令。請從 v0.21.0 Release 重新下載，並保留自己的修改。

**資料庫（#318）**：
- `budget_alerts` 新增唯一索引 `uq_budget_alerts_budget_period_threshold`（Alembic `f8b2d4e6a9c1`）。建立前會合併同一預算、月份與門檻的重複告警；其中任一筆已確認，保留的那筆也會是已確認。
- 降級只會移除索引，**不會還原**已合併的重複列；如需還原請使用升級前備份。

**行為變更（#318）**：
- `GET /api/transactions/export` 的 `q` 只比對商家名稱，與交易清單一致。交易頁依帳單月份匯出；匯出對話框仍依交易日期。
- `staged-attachments` 清單收到未知的 `status` 或無效的 `bank_code` 時回傳 422，不再忽略；自行呼叫 API 的腳本請確認參數。
- OCR／LLM fallback 的逾時為 `pdf_parse_timeout_seconds` 的 5 倍，掃描帳單的解析可能比以往久。
- `:release`、`:vX` 與 `:vX.Y` image tag 只隨正式版更新。

**使用原始碼 Compose 的開發環境（#318）**：
- `docker-compose.yaml` 將 `api-token`、`api-token-version`、`master.key` 與 scheduler heartbeat 的路徑明確指向 `/data`。若升級後出現金鑰不匹配警告，請依上方「標準升級流程」的說明處理。

**已知問題**：
- 對舊帳單執行 force 重解析時，若金額或到期日有變，日誌可能誤報帳單資料不一致的警告。
- 在不支援硬連結的檔案系統上，全新安裝首次建立 `master.key` 可能失敗；已有 `master.key` 的部署不受影響。

---

## v0.20.0（Minor）— 2026-12-27 — 維運與外部代理工具強化、多候選銀行密碼與解析深化

**適用對象**：v0.19.0 升級至 v0.20.0。**含資料庫 schema 變更**；Docker 會在 backend 啟動時自動執行 alembic，非 Docker 須在 `backend/` 執行 `uv run alembic upgrade head`。升級前請**備份** `${CCAS_DATA_LOCATION}`（含 `master.key`）。建議所有 v0.19.0 部署升級。

**資料庫（#312、#313）**：
- 新增 `bank_secret_candidates` 資料表（Alembic `e5a1c8d3b9f2`）與 `bank_secret_candidates_updated_at_trigger`，供同一銀行儲存多組加密備用 PDF 密碼（降級將清空此資料表）。

**多候選銀行密碼與 `ccas-agent decrypt-pdf`（#312、#313）**：
- 設定頁 `/setup/secrets` 支援為各銀行新增與管理多組備用密碼；解密順序為 DB 主密碼（`bank_secrets`）→ DB 備用候選密碼（`bank_secret_candidates`）→ `.env` 主密碼與 `_LEGACY_N`。
- 新增本機 CLI `ccas-agent decrypt-pdf`，於記憶體內以已存候選密碼解密外部 PDF，支援脫敏 `--text` 擷取與 `master.key` Fernet 加密 `--output` 落檔，永不輸出密碼明文或寫出明文 PDF（詳見 [`user-guide.md`](user-guide.md)）。

**Gmail OAuth 失效狀態與即時驗證（#308、#313）**：
- 持久化無敏感資訊的授權錯誤狀態 sidecar（`invalid_grant`／`token_invalid`／`refresh_failed`），`GET /api/setup/gmail/status` 回傳 `credential_valid`、`last_auth_error` 與 `last_auth_error_at`，新增 `POST /api/setup/gmail/verify` 供即時檢測 refresh token；設定頁新增授權過期橫幅與驗證／重新授權按鈕。

**選用 MCP 維運工具（#311、#313）**：
- 預設 `MCP_ENABLE_OPERATIONS=false` 行為不變，僅維持 6 個唯讀工具；如需讓外部代理呼叫 `gmail_auth_status` 與單銀行 `trigger_bank_pipeline`，請依 [`mcp-installation.md`](mcp-installation.md) 明確啟用 `MCP_ENABLE_OPERATIONS=true`。

**Pipeline、健康檢查與解析修正（#307、#309、#310、#313、#315）**：
- 手動 CLI 執行 `python -m ccas.pipeline` 會同步紀錄於 `pipeline_runs`（`triggered_by="cli"`），無須依賴 Redis／RQ。
- `/health/ready` 與 `/api/health/ready` 回傳 `version` 欄位（200／503 皆回傳），`/health` 維持純 liveness。
- Staging PDF 缺失時不再將已解析（`parsed`）帳單附件覆寫為 `parse_failed`；`backend/scripts/reimport.py` 於刪除帳單前會先確認目標 PDF 存在。
- 玉山零結帳單判定改以精確 `Decimal` 保留外幣小數並驗證明細表完整性，避免外幣小額餘額帳單被誤略過。

**內部重構與工程防呆（#314、#315、#316）**：
- 7 家銀行 parser 共用未匹配列掃描；CLI／MCP／RQ 共用 tracked pipeline 執行；分離 Gmail 連線狀態查詢與 OAuth callback 設定。
- 釘選 `backend/.python-version`（`3.14`）、動態驗證 SQLite `updated_at` trigger、統一 `bank_code` 輸入驗證（非法字元或超過 32 字元回傳 422）、全面強制 production 檔案改經 `atomic_write_bytes` 寫入、共用 `ccas.shared.schema_literals` 與前後端 ReDoS regex 同步檢查。

---

## v0.19.0（Minor）— 2026-12-26 — Python 3.14、Node 26、前後端依賴全面升級與 CHANGELOG 整合

**適用對象**：v0.18.2 升級至 v0.19.0。**無資料庫 schema 變更**，不需執行 migration。**Docker 部署**直接拉取新版 image 即可（Python 3.14 與 Node 26 皆已內建）；**非 Docker 主機部署**升級前須先準備 **Python 3.14+**（若於主機自建或開發前端，亦須升級至 **Node.js 26+** 並使用 `pnpm 10.33.4`）。

**非 Docker 主機升級提示**：
- 後端 `requires-python` 改為 `>=3.14`。於 `backend/` 執行 `uv sync --frozen --extra supervisor` 時，`uv` 會自動使用或下載 Python 3.14 重建 `.venv`。
- Node 26 不再內建 Corepack；若在非 Docker 主機開發或建置前端，請先執行 `npm install -g corepack` 或直接安裝 `pnpm@10.33.4`。

**後端 Runtime 與依賴（#300、#301）**：
- Python Runtime 由 3.12 升級至 **Python 3.14**，Docker 建置工具 `uv` 升至 `0.14`。
- 升級核心與 OCR／PDF 相依套件：`sqlalchemy 2.1.10`、`rq 3.1.0`、`redis 8.2.1`、`fastapi 0.168.5`、`uvicorn 0.58.0`、`pydantic 2.14.4`、`cryptography 51.0.1`、`onnxruntime 1.32.0`、`pillow 13.0.0`、`opencv-python 5.1.0.95`、`anthropic 2.25.0`、`mcp 2.4.1` 等；`ddddocr==1.6.1` 維持精確釘選。

**前端 Runtime、安全修補與依賴（#302、#303、#304）**：
- Node.js 升級至 **26 Active LTS**、CI 與 Dockerfile 對齊 `pnpm 10.33.4`。
- 升級 `react`/`react-dom 19.3.1`、`react-router 8.5.5`、`@fontsource-variable/geist 6.0.0`、`vite 8.4.6`、`tailwindcss 4.3.5`、`recharts 3.11.3`、`eslint 10.17.0`、`vitest 5.1.2`、`jsdom 31.3.0`、`@testing-library/jest-dom 8.0.0`。
- 修補 `vite`、`react-router`、`shadcn`/`proxy-addr`、`eslint`/`cross-spawn`、`jsdom`/`undici` 與 `vitest` 相關漏洞（`pnpm audit --audit-level=moderate` 為 0）。

**發版文件與工程防呆（#300、#305）**：
- 新增根目錄 [`CHANGELOG.md`](../CHANGELOG.md) 並整合至發版流程與 CI 文件分流。
- 新增工具鏈版本 SSOT 同步檢查（`scripts/check_toolchain_sync.py`）、前端統一 `downloadBlob` 與 ESLint 規則、以及 SQLite Alembic 遷移半途重跑契約測試。

---

## v0.18.2（Patch）— 2026-12-26 — 玉山交易年份修正與銀行停用設定一致

**適用對象**：v0.18.1 升級至 v0.18.2。無資料庫 schema 變更，不需執行 migration。建議所有匯入玉山帳單的部署升級。

**升級後建議**：升級不會改動既有資料。既有玉山帳單需 force 重解析，交易年份才會更正（#286）。請先**備份** `${CCAS_DATA_LOCATION}`（含 `master.key`），再於 `docker-compose.yml` 所在目錄執行：

```bash
docker compose -f docker-compose.yml exec backend \
  uv run python -m ccas.pipeline --bank ESUN --from parse --to classify --force
```

非 Docker 部署在 `backend/` 執行 `uv run python -m ccas.pipeline --bank ESUN --from parse --to classify --force`。交易的手動分類覆寫、備註、標籤與商家別名會寫回對應的交易；無法判定對應的編輯（例如同日同金額的多筆交易）不保留，並記錄警告。

**Parser（#287、#290）**：
- 玉山：帳單月份次月的消費日與入帳日不再少一年，改取不晚於結帳日的最近一年；金額不受影響。
- Force 重解析改變交易年份時，手動編輯改以月日與金額再對應一次，不會因年份更正而遺失。
- OCR 摘要缺帳單月份、應繳總額或繳費截止日時視為沒有結果，不再可能被當成負數應繳的帳單。

**銀行設定（#289）**：
- 匯入改以設定精靈的啟用狀態為準，與精靈畫面一致。在精靈啟用、但 `bank_configs.is_active` 為停用的銀行，先前不會匯入，升級後會開始匯入；不想匯入者請在精靈停用。在精靈停用的銀行仍然不會匯入。
- 設定精靈填寫的銀行顯示名稱會套用到所有顯示銀行名稱的地方。

**內部重構（#288、#291–#295）**：
- 銀行憑證與帳單 PDF 儲存、銀行網頁抓取錯誤、解析流程、帳單寫入與商家名稱更正各自集中到單一模組，行為不變。

**開發流程（#297、#298）**：
- Pre-push 會拒絕沒有 body 或標題不符 Conventional Commits 的新 commit、非 kebab-case 的新分支，以及從 `master` 起始的分支。
- 移除 `docs/CODEMAPS/` 與已完成工作的計畫文件；實作細節以原始碼為準。

---

## v0.18.1（Patch）— 2026-12-13 — 玉山結帳日與 force 重解析不再重複通知

**適用對象**：v0.18.0 升級至 v0.18.1。無資料庫 schema 變更，不需執行 migration。建議所有 v0.18.0 部署升級，尤其打算對既有帳單做 force 重解析者。

**升級後建議**：既有玉山帳單需 force 重解析才會補上結帳日（#281）；中信帳單同 v0.18.0 建議（#274）。本版起 force 重解析不會再重複發送新帳單通知與已寄出的繳款提醒（#283）。

**Parser（#282）**：
- 玉山：結帳日改從第 1 頁「預借現金額度 / 信用額度」那一行開頭的日期讀取（標籤為圖片、文字層只有數值），支援民國與西元年；只在落於繳款截止日前 1–45 天時採用。

**Force 重解析（#284）**：
- 應繳總額與到期日都沒變時，重建後的帳單沿用已通知狀態與已確認送出的通知、提醒紀錄，不再重複發送 Telegram；總額或到期日變了則視為新帳單重新通知。

---

## v0.18.0（Minor）— 2026-12-12 — 商家名稱更正、無需繳款帳單、中信商家名稱與 force 重解析保留手動編輯

**適用對象**：v0.17.0 升級至 v0.18.0。**含資料庫 schema 變更**；Docker 會在 backend 啟動時跑 alembic，非 Docker 須在 `backend/` 執行 `uv run alembic upgrade head`。升級前請**備份** `${CCAS_DATA_LOCATION}`（含 `master.key`）。建議所有 v0.17.0 部署升級。

**升級後建議**：既有中信帳單需 force 重解析才會取得新的商家名稱讀法（#274）。本版起 force 重解析會保留交易的手動編輯（#279），可放心執行。

**資料庫（#273、#275、#277）**：
- `bills.due_date` 改為可空，供銀行標示「無需繳款」的帳單使用。
- 新增 `merchant_corrections` 表與 `transactions.parsed_merchant` 欄位。
- 補回先前重建資料表時遺失的 `transactions`／`budgets` `updated_at` trigger 與 `budget_alerts` 索引排序。

**商家名稱更正（#275）**：
- 設定頁新增「商家名稱更正」：把某銀行的一段解析商家文字指定為正確的商家名稱，既有交易立即更新，之後每次解析（含 force 重解析）自動套用；分類判定、商家排行與 Agent 讀到的都是更正後的名稱。

**無需繳款帳單（#273）**：
- 銀行標示無需繳款的帳單不再解析失敗：沒有到期日，建立時即為已繳，不進未繳清單也不發繳款提醒。

**Parser（#255–#258、#267、#268、#270、#274）**：
- 中信：商家名稱改讀帳單內嵌的點陣圖文字，修正殘字與誤認。
- 富邦：保留「自動扣繳」繳款列。永豐：以金額欄標題保護 TWD 交易，略過的外幣列列為待審原因。
- 帳單摘要抽取、候選品質判定與零餘額帳單改為共用路徑；未對應的交易列會計數並列為待審原因；單一 parser 失敗不再中止後續 parser。

**force 重解析（#279）**：
- 交易的手動分類覆寫、備註、標籤與商家別名在 force 重解析後寫回同一筆交易（以交易日與金額對應）；對不到的編輯不保留並記錄警告。
- 已標為已繳的帳單在應繳總額與到期日都沒變時維持已繳。

**工具與測試（#266、#269、#271、#272）**：
- `scripts/parse_snapshot.py` 改經 rules 候選判定；pre-push 在工具變更時執行 shell 測試；測試不得因缺環境而略過。

---

## v0.17.0（Minor）— 2026-12-11 — Parser 深化、交易種類與多幣別帳單餘額

**適用對象**：v0.16.0 升級至 v0.17.0。**含資料庫 schema 變更**；Docker 會在 backend 啟動時跑 alembic，非 Docker 須在 `backend/` 執行 `uv run alembic upgrade head`。升級前請**備份** `${CCAS_DATA_LOCATION}`（含 `master.key`）。建議所有 v0.16.0 部署升級，以取得多銀行 parser 修正、帳單勾稽與持久化的交易分類。

**資料庫（#224、#247）**：
- `transactions` 新增 `kind` 欄位，於 parse 時寫入 canonical 交易分類（既有列會在 migration 中回填）。
- 新增 `bill_foreign_balances` 表，存放非 TWD 幣別的帳單餘額與最低應繳（支援玉山等多幣別摘要）。

**Parser 架構（#225、#227、#230、#233）**：
- 共用 `StatementPages` 邊界、交易列版面與 declarative `BillSummary` 抽取，降低各銀行重複邏輯。
- 各銀行 parser 以 `BankParser.quality_checks` 宣告品質檢查。

**Parser：多銀行修正（#216–#221、#238–#242）**：
- 聯邦／玉山／新光／台新／國泰／中信等：修正遺漏列、分期金額、繳款列分類、外幣區段與摘要總額來源等問題。

**解析品質（#232、#243）**：
- rules 解析結果須通過 parse-quality gate 才會持久化。
- 以帳單摘要勾稽取代僅靠 rules 的交易加總檢查。

**工具與通知（#244、#248）**：
- `scripts/parse_snapshot.py`：以真實帳單 PDF 比對解析快照，協助回歸驗證。
- Telegram 到期提醒訊息改為單一路徑渲染，避免重複格式。

---

## v0.16.0（Minor）— 2026-12-09 — 中信、國泰、聯邦結帳日、最低應繳與商店名稱

**適用對象**：v0.15.3 升級至 v0.16.0。無資料庫 schema 變更，不需執行 migration。建議已部署的使用者升級，以補上中信、國泰、聯邦帳單先前留空的結帳日、最低應繳或商店名稱。

**Parser：中信（#195、#198、#203）**：
- 標籤缺漏時，從穩定的裸欄位讀取結帳日與最低應繳，並略過最低應繳前的利率有效月份。
- 商店名稱空白或無法辨識時保留該筆交易，並以 placeholder 標記，不因此降低 parser confidence。
- tesseract 可用時，對描繪後的說明儲存格做 OCR 補回商店說明；只讀換行說明的第一行。tesseract 不可用、辨識為空或失敗時，仍保留 placeholder。

**Parser：國泰、聯邦（#196、#197）**：
- 國泰：文字層沒有結帳日標籤時，採用第一頁、繳款日前、已驗證的日期與金額列。
- 聯邦：從表頭「優惠注意事項」列讀取最低應繳，並與總額使用同一列，避免相鄰數字列錯位。

**規格與開發流程（#201、#202、#206、#207）**：
- 對齊 parser fallback、通知交付與 parse review 規格。
- `watch_pr` 可釘住預期的 head SHA。
- 測試固定 OCR 是否可用，不再依賴本機是否安裝 tesseract。

---

## v0.15.3（Patch）— 2026-12-08 — post-merge GitNexus refresh 只啟動一次

**適用對象**：v0.15.2 升級至 v0.15.3。無資料庫 schema 變更，不需執行 migration。執行期 image 行為與 v0.15.2 相同。使用本倉庫 git hook 的開發環境建議升級。

**開發體驗（#188）**：
- merge 或 pull 之後的 GitNexus refresh 改由執行 `gitnexus analyze` 的行程持有 flock，直到分析結束。Ubuntu 26.04 的 `mkdir`（uutils coreutils）在同時建立同一個目錄時可能多個呼叫一起成功，舊的目錄鎖因此會啟動兩次分析。

---

## v0.15.2（Patch）— 2026-12-08 — 國泰／聯邦 parser 與消費彙總修正

**適用對象**：v0.15.1 升級至 v0.15.2。無資料庫 schema 變更，不需執行 migration。建議已部署 v0.15.1 的使用者升級，以修正國泰／聯邦帳單解析與儀表板消費總額計算。

**Parser：國泰、聯邦（#181、#182）**：
- 聯邦（UBOT）：萃取結帳日；修正跨年帳單日期 fallback。
- 國泰（CATHAY）：正確解析繳款列與手續費列；維持 parser review 保證；文件補充最低應繳支援。

**彙總與文件（#183、#184）**：
- 消費／預算彙總排除繳款列，避免重複計入支出。
- Agent review checklist 與 payment row 測試範圍文件更新。

**開發體驗（#185、#186）**：
- 主 checkout merge 後自動刷新 GitNexus 索引（本地 agent 工作流；不影響執行期 image 行為）。

---

## v0.15.1（Patch）— 2026-12-08 — 多銀行 parser 修正、worktree 依賴 bootstrap 與 CI 強化

**適用對象**：v0.15.0 升級至 v0.15.1。無資料庫 schema 變更，不需執行 migration。執行期 image 行為與 v0.15.0 相同之處為 parser 與開發流程修正；已在 v0.15.0 的部署建議升級以取得帳單解析修正。

**Parser：台新、中信、永豐（#168–#171、#175）**：
- 永豐（SINOPAC）：修正外幣帳單頁尾 trailer 列誤判為交易列。
- 台新（TAISHIN）：保留無 merchant 文字列、從相鄰列還原 merchant、拒絕 statement 標籤／suffix 誤配為 merchant。
- 中信（CTBC）：解析 ROC 日期列內嵌 merchant 文字；未配對列記錄於 log 方便排查。

**開發流程與 CI（#174、#176、#177）**：
- 新 worktree 以 idempotent 步驟 bootstrap Python／Node 依賴，避免乾淨 clone 缺套件。
- 所有 shell 腳本測試改由單一 runner 執行；agent code review checklist 補上 match-list 與 silent-fallback 項目。

---

## v0.15.0（Minor）— 2026-12-07 — 帳單 PDF 靜態加密、繳款摘要 metadata、Gmail 匯入收斂與 parser 強化

**適用對象**：v0.14.1 升級至 v0.15.0。含資料庫 schema 變更（`bills.min_payment`、`bills.closing_date` 可空欄位，migration `e91a72c4d608`），升級時需執行 alembic migration（`uv run alembic upgrade head`）或重啟 Docker Compose 服務自動遷移。解密後的帳單 PDF 改以 `master.key` 加密落檔；既有 staging 明文 PDF 會在容器 entrypoint 或非 Docker 升級步驟中由 `encrypt_statement_pdfs` 轉換（見上方 TL;DR）。升級前請備份 `${CCAS_DATA_LOCATION}` 與 `secrets/master.key`。

**Statement PDF 靜態加密（#124、ADR-0003）**：
- 通過 decrypt stage 的帳單 PDF 以 Fernet（`master.key`）加密寫入 staging；下載與 force 重解析在記憶體內解密。
- 提供 `ccas.tools.encrypt_statement_pdfs` 與 key guard／金鑰不符時的升級路徑；文件化 at-rest 範圍與備份風險。

**帳單繳款摘要與 API（#121、#129）**：
- Parser 與 staging 暴露最低應繳、結帳日等 summary metadata；API／服務層可查詢。
- 新增 migration；既有帳單列維持 NULL，由之後重新解析或新帳單填入。

**Gmail 匯入與 FUBON（#129 等）**：
- 可設定 ingestion lookback，限制未加範圍的 Gmail 搜尋；配額 403 自動重試。
- 空白 FUBON 憑證與缺憑證時略過 web fetch；設定頁顯示實際 Gmail redirect URI。
- 非 Docker 新增 `host-services.sh bootstrap` 做 idempotent seed。

**Parser 與帳單生命週期**：
- 多銀行 summary／短日期列、ESUN 零餘額脚注、FUBON 帳單月等修正；force 重解析時保留繳款提醒設定（#103）。
- Statement PDF migration 在 key 不符或邊界檔案時更可預期。

**開發流程與 CI**：
- `pre-push` 隔離 worktree／全域 Git 設定洩漏；後端測試 suite 集中於 `dev-test.sh --ci`。
- Agent 文件與 Gmail／non-docker 設定說明更新。

---

## v0.14.1（Patch）— 2026-12-03 — 修正 Intel AMX 主機上 FUBON CAPTCHA 辨識失效的 CI 檢查

**適用對象**：v0.14.0 升級至 v0.14.1。無資料庫 schema 變更，不需執行 migration。執行期程式與 image 行為與 v0.14.0 相同，僅版號 metadata 更新；已在 v0.14.0 的部署可選擇不升級。

**CI：FUBON CAPTCHA 檢查與 Intel AMX（#108、#110–#114）**：
- 查明 v0.14.0 master CI 失敗原因：onnxruntime 在 Intel AMX 主機上以 AMX int8 運算執行 ddddocr 量化模型時輸出錯誤，所有驗證碼都辨識成同一字串（CI 接受率 0%）。
- CI 在 AMX 主機上以 `LD_PRELOAD` 載入 `backend/scripts/issue108_noamx.c`，拒絕 onnxruntime 申請 AMX 權限，改走非 AMX 運算（Xeon 6975P-C 實測接受率 97.8%、準確率 100%）。
- 新增 `backend/scripts/diag_ort_qgemm_selftest.py`、`diag_captcha_input_stats.py` 診斷腳本。

---

## v0.14.0（Minor）— 2026-12-02 — 帳單繳款提醒設定驅動、通知交付 claim 持久化與管線／讀取模型深化

**適用對象**：v0.13.1 升級至 v0.14.0。含資料庫 schema 變更（`payment_reminders`／`budget_alerts`／`staged_attachments` 的 delivery claim 欄位，以及新表 `reminder_banners`），升級時需執行 alembic migration（`uv run alembic upgrade head`）或重啟 Docker Compose 服務自動遷移。

**繳款提醒與儀表板橫幅（#104）**：
- 繳款提醒改由每張帳單設定驅動排程，支援 UI 橫幅與既有通知管道。
- 新增 `reminder_banners` 與對應 migration；`/api/overview` 讀取未過期橫幅。

**通知交付與管線深化（#98–#107）**：
- 修正並持久化未確認的 Telegram 交付 claim（#100），避免帳單／提醒被永久鎖定。
- 深化附件生命週期、pipeline 操作快照、預算／分類統計與 statement 寫入邊界（#99–#102、#105–#107）。
- 新增 [`RELEASE.md`](../RELEASE.md)、`scripts/bump_version.py` 與 `scripts/check_release_images.py` 精簡發佈流程（#98）。

---

## v0.13.1（Patch）— 2026-11-09 — Pre-push 只推 ref 時略過檢查、Release PR 自動打 tag

**適用對象**：v0.13.0 升級至 v0.13.1。無資料庫 schema 變更，不需執行 migration。執行期程式與 image 行為與 v0.13.0 相同，僅版號 metadata 更新；已在 v0.13.0 的部署可選擇不升級。

**開發與發佈流程（#96）**：
- `scripts/pre-push.sh` 在只推 ref（刪除分支、tag 指向已在 remote 分支上的 commit）時略過完整檢查；coverage 輸出精簡為未全覆蓋檔案與摘要，門檻不變。
- 新增 `.github/workflows/release-tag.yaml`：標題為 `Release vX.Y.Z` 的 PR 合併進 `master` 後，驗證三處 `RELEASE=` pin、在 merge commit 打 annotated tag，並以 `workflow_dispatch` 啟動 `release-docker.yaml` 建 image 與 GitHub Release。

---

## v0.13.0（Minor）— 2026-11-09 — Outbox 通知收斂、交易分類器整合、Agent 查詢錯誤閉合與 Pipeline 批次容錯

**適用對象**：v0.12.0 升級至 v0.13.0。含資料庫 schema 變更（新增 `staged_attachments.failure_notified_at`），升級時需執行 alembic migration（`uv run alembic upgrade head`）或重啟 Docker Compose 服務自動遷移。

**通知交付收斂與 Outbox 模組（#89, #90）**：
- 將 Telegram 通知推送與狀態重試收斂深化至單一 Outbox 模組（`ccas.outbox`），集中管理失敗重試與交付可靠性。
- 新增 `staged_attachments.failure_notified_at` 欄位與對應 migration，精確追蹤附件解密失敗通知狀態。
- 修正 Telegram 發送失敗時釋放 new-bill claim，防止帳單被永久鎖定。

**Agent 查詢錯誤閉合與安全防護（#91, #92）**：
- 將 Agent 查詢錯誤架構深化為封閉錯誤枚舉與類型（`services.query_errors`），消除脆弱的字串匹配與非預期例外暴露。
- 統一 REST API、MCP 與 CLI 的錯誤消毒（sanitize）邏輯，確保安全訊息回傳一致且不洩漏內部細節。

**交易分類架構收斂（#93）**：
- 將交易分類推論決策整合收斂至單一 `Classifier` 模組，提升分類規則評估效率與一致性。

**Pipeline 批次容錯與持續推進（#94）**：
- 修正單一 statement 解密/解析 commit 失敗時中斷批次的行為，確保批次內其餘有效項目持續處理並正確統計錯誤計數。

**工程品質與 CI 監控強化（#87, #88）**：
- 實裝保守 docs 路由與 fixed-head PR 監控腳本（`ci_plan.py`, `watch_pr.py`），優化 CI 觸發判定。
- 固定 Playwright E2E 測試工作流於 `ubuntu-24.04` 環境。

---

## v0.12.0（Minor）— 2026-10-23 — 帳單讀取投影深化、Statement 暫存生命週期收斂與預算評估架構統一

**適用對象**：v0.11.0 升級至 v0.12.0。無資料庫 schema 變更，不需執行 migration。

**帳單讀取投影與查詢深化（#83）**：
- 深化 native bill 讀取投影與交易查詢相容合約，精確區分純讀取投影（read projection）與領域實體狀態。
- 集中收斂 Agent tool 查詢結果策略（`query_outcome`），統一處理未就緒、空結果與人為介入標記。

**Statement 暫存與 Pipeline 任務耐久生命週期（#83）**：
- 抽離 statement staging 耐久性生命週期至獨立模組（`ingestor.lifecycle`），確保附件解密與暫存處理在重試與異常時的狀態一致性。
- 解耦 Pipeline 任務提交（`pipeline.submission`）與排程器任務邏輯，提升整體 ingestion 流程強健性。

**預算評估架構統一（#82）**：
- 抽取共用預算評估邏輯至 `budget_assessment` 模組，消除排程評估器與服務層重複計算邏輯，並確保消費比例與告警門檻一致。

**工程品質與 Guardrails 強化（#84, #85）**：
- 配置儲存庫層級驗證 guardrails，嚴格隔離 staged checks 與驗證腳本執行範疇。
- 將領域術語情境文件規範化重命名為 `GLOSSARY.md`，維持單一事實來源（SSOT）。

---

## v0.11.0（Minor）— 2026-10-01 — Agent 協定契約強化、指定月份預算評估與靜態 Bearer 認證收斂

**適用對象**：v0.10.1 升級至 v0.11.0。無資料庫 schema 變更，不需執行 migration。

**預算評估與查詢能力（#80）**：
- 擴充 `budget_status` 服務與 CLI `budget-status --month YYYY-MM`，支援指定帳單月份，以目前預算設定（`budget_basis=current_settings`）評估消費佔比與預算告警。
- 增加 `BillingMonth` 格式與真實曆月檢驗（有效 ASCII `YYYY-MM`），同步應用於 bills 與 transactions 查詢。

**Agent 錯誤處理與安全防護（#80）**：
- 新增 `schemas.public_query_error()`，CLI 與 MCP 業務錯誤僅暴露安全模板訊息與必要之 `needs_human` 標記，徹底杜絕內部除錯資料與堆疊外洩。

**MCP HTTP 傳輸與認證收斂（#80）**：
- 棄用並忽略 `MCP_OAUTH_ISSUER_URL`，停用未實裝之 RFC 9728 探索文件發布，收斂至與 REST API 相同之靜態 Bearer 認證機制。
- 現行 `2026-07-28` 協定採逐請求無 session 模式；中斷後重新建立 SDK transport 並重新提供 Bearer。
- 補齊官方 Python SDK 2.2.0 stdio 與 loopback HTTP 之完整傳輸斷線重連、資源與跨介面一致性測試。

---

## v0.10.1（Patch）— 2026-09-15 — 穩定 CI 虛擬化環境 FUBON CAPTCHA OCR

**適用對象**：v0.10.0 升級至 v0.10.1。無資料庫 schema 變更，不需執行 migration。

**CI 與 CAPTCHA OCR 穩定性修復（#75）**：
- 於 `fubon/captcha.py` 配置 ONNX Runtime 單執行緒循序執行選項（`intra_op=1`, `inter_op=1`, `ORT_SEQUENTIAL`），徹底規避多核心虛擬機 runner 下執行緒池競爭與空推論結果問題。
- 於 GitHub Actions CI 工作流加入 `ORT_DISABLE_THREAD_SPINNING=1`，並調整評估策略優先採循序單執行緒推論。
- 擴充 `scripts/eval_captcha.py` 診斷工具，支援 verbose logging 與被拒絕樣本預覽。
- 補齊 `_configure_ort_single_threaded` 與 CLI evaluator 相關單元測試。

---

## v0.10.0（Minor）— 2026-09-15 — Agent MCP 完整輸出契約與新功能擴充

**適用對象**：v0.9.1 升級至 v0.10.0。無資料庫 schema 變更，不需執行 migration。

**Agent MCP 完整輸出契約與功能擴展（#72）**：
- 完成 MCP protocol discovery（`server/discover`）、resources（`ccas://pipeline/status`、`ccas://payment-due`、`ccas://bill/{bill_id}`）、prompts（`reconcile_with_notion`、`monthly_budget_review`）與參數補全（completions）。
- 五大清單方法加入快取新鮮度提示（SEP-2549 `ttlMs=300000`, `cacheScope=private`）。
- 強化 MCP HTTP loopback 安全機制、Bearer 驗證與可選 RFC 9728 OAuth Protected Resource Metadata 掛載。
- 統一所有 MCP 回傳 datetime 為 ISO 8601 UTC（`Z` 字尾）以及結構化錯誤格式。
- 新增單元與整合測試（`test_mcp_resources_prompts.py`、`test_agent_mcp_http.py` 等）。

**OpenSpec 規範維護（#71）**：
- 修復 OpenSpec delta operations 與規格名稱解析，完成完成態變更歸檔與主要規格同步。

---

## v0.9.1（Patch）— 2026-09-15 — 系統文件與現有實作全面同步

**適用對象**：v0.9.0 升級至 v0.9.1。無資料庫 schema 變更，不需執行 migration。

**文件與架構同步（#69）**：
- 全面同步 31 份架構文件、CODEMAPS、部署指南與 API 規格，消除與現有程式碼之落差。
- 更新 GitNexus 代碼知識庫索引數據。

**升級後**：本版為純文件與索引同步；已部署 v0.9.0 之 Docker 或非 Docker 環境功能行為不受影響，可選擇性更新至 `v0.9.1`。

---

## v0.9.0（Minor）— 2026-09-15 — Agent MCP loopback Streamable HTTP adapter 與 CI 穩定性強化

**適用對象**：v0.8.5 升級至 v0.9.0。包含 `d4e7f2a1b9c3` 帳單解析 metadata migration；啟動時由 entrypoint 自動執行 `alembic upgrade head`。

**新增功能（Agent MCP）**：
- 新增 loopback Streamable HTTP adapter (`ccas-mcp-http`)，支援以 HTTP 串流方式掛載 MCP 服務（適用於 Grok、Cursor 等現代 MCP clients）。
- 支援 Bearer Token 驗證保護（`http://127.0.0.1:8001/mcp`），無 Token 自動回應 HTTP 401。
- 整合至 `host-services.sh`（`--driver=supervisord install mcp-http` / `smoke mcp-http`）。

**CI 與系統穩定性**：
- 強化 FUBON 驗證碼辨識閘門在不同 GitHub Actions runner 與 CPU 拓撲環境下的穩定性。

**升級後**：pull-only Docker 部署請使用 `CCAS_VERSION=v0.9.0`；非 Docker 環境若需使用 Streamable HTTP MCP，請執行 `./scripts/host-services.sh --driver=supervisord install all`。

---

## v0.8.5（Patch）— 2026-09-14 — systemd-less Redis 與 MCP 行程回收運維手冊強化

**適用對象**：v0.8.4 升級至 v0.8.5。無資料庫 schema 變更，不需執行 migration。

**運維手冊與非 Docker 部署強化**：
- 針對無 systemd 之 host 環境補齊 `redis-server --daemonize yes` 啟動路徑與重開機 checklist。
- 補充非 Docker MCP host 升級後之殘留行程回收（`pkill -f`）與重連驗證 SOP。
- 同步主幹版本與發布分支。

**升級後**：pull-only Docker 部署請使用 `CCAS_VERSION=v0.8.5`；非 Docker 環境請依手冊執行行程回收與重啟。

---

## v0.8.4（Patch）— 2026-09-14 — FUBON 驗證碼閘門與 CI 穩定性修正

**適用對象**：v0.8.3 升級至 v0.8.4。無資料庫 schema 變更，不需執行 migration。

**驗證碼與 CI**：
- FUBON 驗證碼評估器同時檢查最低接受率、辨識正確率與 false positive，避免樣本幾乎全被拒絕時仍因「接受樣本 100% 正確」而錯誤通過。
- 將真實 ONNX 驗證碼 fixture gate 保留在專用 integration job，並固定 CI runner／CPU 拓撲以降低模型執行環境差異造成的誤報。
- 正式 OCR confidence gate 維持不變。

**升級後**：pull-only Docker 部署請使用 `CCAS_VERSION=v0.8.4`。

---

## v0.8.3（Patch）— 2026-09-14 — Dockerfile 動態版號構建修復與發布對齊

**適用對象**：v0.8.1 或 v0.8.2 升級至 v0.8.3。無資料庫 schema 變更，不需執行 migration。

**Docker 部署與構建**：
- 修復 `backend/Dockerfile` 在 `builder` 階段缺少 `src/` 導致 Hatchling 解析動態版號失敗的問題。
- 整合 v0.8.2 之 Agent MCP datetime UTC RFC3339 `Z` 格式與跨層 metadata 一致性。

**升級後**：pull-only Docker 部署請使用 `CCAS_VERSION=v0.8.3`。

---

## v0.8.2（Patch）— 2026-09-14 — Agent MCP datetime contract 與版本 metadata 修正

**適用對象**：v0.8.1 升級至 v0.8.2。無資料庫 schema 變更，不需執行 migration。

**Agent MCP／CLI**：
- Agent DTO 的 datetime 統一以 UTC RFC3339 `Z` suffix 輸出，既有 SQLite naive timestamp
  在讀取時視為 UTC。
- MCP、CLI 與 API runtime metadata 使用同一個 package version source，serverInfo
  version 對齊 `0.8.2`。

**Host troubleshooting**：
- 若 host 顯示 MCP connected／tools=6，但 tools/call 在 JSON-RPC 前回報
  `Not connected`，或 Restart 後仍跑舊碼，請依
  [`mcp-installation.md`](mcp-installation.md) 殺掉殘留 PID 再 Add／Restart。
- 若 host 已收到 response 但回報 `-32602 date-time`，請確認已升級至 v0.8.2 並走
  同一份 PID 回收 SOP；不要只 Restart。

**升級後**：pull-only Docker 部署請使用 `CCAS_VERSION=v0.8.2`；非 Docker MCP host
  不需 Redis 才能查詢，但升級後必須回收 MCP 子行程，見
  [`mcp-installation.md`](mcp-installation.md)。

---

## v0.8.1（Patch）— 2026-09-14 — Supervisord 宿主常駐驅動、API 服務管理與 Agent 規格同步

**適用對象**：v0.8.0 升級至 v0.8.1。無資料庫 schema 變更，不含破壞性變更。

**非 Docker 宿主常駐服務（Host Services）**：
- **Supervisord 常駐驅動**：新增第三種常駐驅動 `supervisord`，為無 systemd user bus 的 Linux 環境（如容器化或限制 init 的 host）提供第一方 fallback。純 Python 實作、無需 root 權限。
- **API 服務常駐管理**：`supervisord` 驅動正式納入 `api` (uvicorn) 服務管理，提供正式 production 啟動參數與 HTTP readiness smoke check。
- **統一驅動契約架構**：重構 `host-services.sh` 平台邏輯為統一的 driver 契約（`systemd`、`launchd`、`supervisord`），各自宣告能力並提供完整生命週期操作（install、uninstall、status、restart、is_running）。

**OpenSpec 規格與索引同步**：
- **Agent 規格歸檔**：同步已歸檔之 `agent-cli-interface`、`agent-mcp-interface` 與 `reconciliation-identity` 規格文件，補齊 stdio MCP / CLI 唯讀介面與對帳查詢規格。
- **GitNexus 索引**：同步最新程式碼拓撲分析指標。

**升級後**：pull-only Docker 部署請使用 `CCAS_VERSION=v0.8.1`，無資料庫 migration；非 Docker 部署如需使用 supervisord 可參考 `docs/non-docker-host-services.md`。

---

## v0.8.0（Minor）— 2026-09-13 — 帳單解析管線強化、結構化詮釋資料與資料庫遷移

**適用對象**：v0.7.1 升級至 v0.8.0。包含 alembic migration（`d4e7f2a1b9c3_add_bill_parse_metadata`），不含破壞性變更。升級前建議備份 `${CCAS_DATA_LOCATION}`。

**帳單解析管線（Bill Parsing Pipeline）**：
- **三層解析與信心度管理**：提供 Rules 規則引擎、OCR 文字辨識與選用 LLM 參考輔助三層架構，具備確定性（deterministic）信心度評估與跨視角回退機制。
- **解析結果合約與 Schema**：新增 `schemas/bill_parse_result.schema.json` 結構契約與驗證工具，規範各層解析來源與結構化資料。
- **Golden Fixtures 測試覆蓋**：新增 rules-only、ocr-fallback、llm-assisted、low-confidence 與 failed 等完整 golden 測試案例。

**資料庫與儲存**：
- **帳單詮釋資料（Metadata）**：`bills` 資料表新增 `parse_source`、`parse_confidence` 與 `parse_metadata` 欄位，由 migration 自動補齊既有資料預設值。

**驗證碼與穩定度**：
- **FUBON 驗證碼辨識**：進一步收緊並微調 FUBON 驗證碼信心度閘門，消除 CI 與正式環境的偶發邊界問題。

**升級後**：pull-only Docker 部署請使用 `CCAS_VERSION=v0.8.0`，容器啟動時 entrypoint 會自動執行資料庫 migration。

---

## v0.7.1（Patch）— 2026-09-13 — FUBON 驗證碼測試與非 Docker 維運補強

**適用對象**：v0.7.0 升級至 v0.7.1。無資料庫 schema 變更，不含破壞性變更。

**MCP 與維運**：
- **MCP 錯誤契約**：工具執行錯誤維持 `isError=true` 與 JSON `TextContent`，不再把錯誤 payload 放入成功 `structuredContent` schema。
- **非 Docker background services**：新增 worker／scheduler 的 Linux systemd user service 與 macOS launchd 管理腳本，包含 restart 與 smoke check；此路徑使用主機 Redis。
- **Docker Redis**：Docker Compose 部署仍使用 Compose 管理的 Redis container，無需安裝 host Redis。

**FUBON 驗證碼**：
- 新增 deterministic HTTP/OCR/retry/PDF end-to-end 測試。
- 將 45 個 CAPTCHA fixture 的辨識率 gate 納入 CI，最低門檻維持 80%。

**升級後**：pull-only Docker 部署請使用 `CCAS_VERSION=v0.7.1`，不需要手動執行資料庫 migration。

---

## v0.7.0（Minor）— 2026-09-12 — Agent CLI 與 MCP 唯讀介面、對帳架構與管線狀態升級

**適用對象**：v0.6.2 升級至 v0.7.0。包含 alembic migration（`b72e619af430_add_pipeline_terminal_reason`），不含破壞性變更。

**Agent CLI 與 MCP 伺服器**：
- **唯讀介面**：新增 `ccas agent` CLI 指令與標準 Model Context Protocol (MCP) 伺服器，支援外部代理讀取帳單、交易、預算與管線狀態。
- **對帳與領域語彙 (ADR 0001)**：建立外部代理與 Notion 信任邊界架構決策紀錄，導入穩定識別鍵 (Reconciliation identity) 機制。
- **安裝與整合指南**：新增 `docs/mcp-installation.md` 提供完整 MCP 設定與使用指引。

**管線與資料庫**：
- **管線終止原因追蹤**：Alembic 遷移新增 `pipeline_runs.terminal_reason` 欄位，精準記錄管線終止、失敗或中止原因。

**Harness 與規格對齊**：
- **DHPK 執行期對齊**：移除已追蹤的失效 Codex 技能符號連結，全面對齊 DHPK v0.58.0 執行期規格並加入防禦性測試。

**升級後**：容器啟動時自動套用 alembic migration，無額外手動步驟。

---

## v0.6.2（Patch）— 2026-09-10 — 架構圖資更新、Agent 協作規範與忽略規則維護

**適用對象**：v0.6.1 升級至 v0.6.2。alembic schema 不變，不含破壞性變更。

**規格與架構圖資**：
- **架構地圖與現行實作總覽**：新增 `docs/CODEMAPS/current-implementation.md` 現行實作總覽，並全面更新整體架構地圖與領域上下文 (`GLOSSARY.md`)。
- **模組深度規格**：歸檔 `deepen-codebase-architecture`，並新增 Gmail 連線管理、帳單收取流程 (Intake)、Pipeline 生命週期與交易編輯深度規格。
- **開發指南對齊**：更新開發手冊、Runbook 與 README，統一對齊測試覆蓋率門檻與部署設定。

**Agent 與 Harness 維護**：
- **Agent 規範配置**：配置 Agent 協作規範、議題追蹤指引與更新規格配置。
- **忽略規則調整**：精細化 `.gitignore` 配置，忽略外部安裝之 Agent 技能與工具生成目錄（`.claude/`、`.agents/`、`.agent/`、`.codex/`、`.cursor/`、`.gemini/`），以及本機 skill lock；專案說明仍保留在根目錄文件。

**升級後**：無額外手動步驟。

---

## v0.6.1（Patch）— 2026-07-15 — 功能增強與架構重構

**適用對象**：v0.6.0 升級至 v0.6.1。alembic schema 不變，不含破壞性變更。

**功能增強與修復**：
- **交易編輯與 Hook 機制**：前端實作交易編輯功能，支援編輯備註與標籤，並加入 Hook 觸發更新。
- **Gmail 連線管理 API**：後端實作 Gmail 連線狀態監控與 API 設定路由，增強對 Gmail 連線健康狀態的控制。
- **系統初始化腳本**：支援在本地設定檔缺失時，由 `setup.sh` 自動複製範本檔案，降低新環境的佈署門檻。

**架構重構與優化**：
- **Pipeline 生命週期管理**：抽離與重構 Pipeline 任務狀態管理，增強狀態轉移時的防禦性邏輯。
- **Parser 職責重構**：抽離 Ingestor/Parser 職責，明確區分帳單下載/收取 (Intake) 與解析 (Parse) 的責任邊界，並增加其單元測試覆蓋率。
- **依賴套件更新**：替換遭 yanked 的 `pydantic-extra-types` 並升級 `pyright` 靜態分析工具。

**升級後**：無額外手動步驟。

---

## v0.6.0（Minor）— 品質稽核修復（解析正確性、靜默失敗、SecretStr、API 契約）

**適用對象**：v0.5.x 升級至 v0.6.0。alembic schema 不變，但含 **API 契約變更**，
若你有自寫的 API 消費端請先閱讀下方破壞性變更。

**資料正確性（重要）**：
- 修正 **CTBC 退款記為正數消費**：兩條解析路徑此前完全不做退款負數化，退款金額
  被當成消費累加，造成對帳膨脹。升級後新解析的 CTBC 帳單退款明細會正確保留為負數
  （既有資料需 force 重解析才會更新）。
- 修正 **UBOT 應繳總額誤抓「本期最低應繳金額」**：當帳單缺特定排版錨點時 fallback
  會回傳最低應繳值而非應繳總額。
- 修正 **pipeline 靜默成功**：Gmail 分頁中途失敗等資料階段錯誤此前仍被標 SUCCEEDED、
  儀表板綠燈，導致郵件靜默遺漏。升級後任一資料階段（ingest/decrypt/parse）失敗即
  正確標 FAILED（notify 通知為盡力而為通道，單筆失敗不影響 run 狀態）。

**安全強化**：
- `TELEGRAM_BOT_TOKEN` / `API_TOKEN` 改以 `SecretStr` 處理，避免在 DEBUG repr / log
  意外洩漏；日誌 RedactingFilter 一併遮蔽。**無需改設定**。
- `API_TOKEN` 長度 < 32 時 entrypoint 會輸出**非阻斷警告**（不影響啟動）；建議改用
  ≥32 字元的高熵 token。
- 銀行密碼 API 的 `bank_code` 路徑參數加格式白名單（`^[A-Z0-9_-]{1,32}$`）。

**API 契約變更（破壞性，僅影響自寫消費端；前端不受影響）**：
- `GET /api/pipeline/runs` 分頁參數由 `limit` / `offset` 改為 `page` / `page_size`
  （與 `/api/bills`、`/api/transactions` 一致）。請改用 `?page=N&page_size=M`。
- 交易 API 新增 `installment_current` / `installment_total` 欄位（分期資訊，無分期時為
  `null`）；為新增欄位，既有消費端可忽略。
- `POST /api/transactions/{id}/note` 標記為 **deprecated**（行為不變），請改用
  `PATCH /api/transactions/{id}`；將於下個 major 移除。
- 交易 `tags` 單一元素長度上限 100 字元（超出回 422）。

**升級後**：無額外手動步驟；如需讓既有 CTBC 帳單套用退款負數化，可對該帳單執行
force 重新解析。

---

## v0.5.0（Minor）— 品質稽核修復（資料正確性、安全、架構、效能、無障礙）

**適用對象**：v0.4.x 升級至 v0.5.0。

**資料正確性（重要）**：
- 修正 classify 整批 commit 失敗時誤標 SUCCEEDED 並遺失資料
- 修正 CTBC labeled 格式跨年交易的年份判定

**新增功能**：
- **銀行網銀登入憑證可加密儲存**：FUBON `NATIONAL_ID` / `ROC_BIRTHDAY` 等可改存
  DB（Fernet + `master.key`），不再僅依賴明文環境變數；新增「設定中心 → 登入憑證」
  頁，支援一鍵將既有 env 憑證加密匯入（env 仍為 legacy fallback）
- 前端設計系統與無障礙強化：統一下拉元件（SelectField）、鍵盤可達性、表單標籤、
  展開區 aria 屬性
- 通知可靠性：預算告警補推、Gmail 逐封失敗隔離；staged 重試韌性

**安全強化**：
- `REDIS_PASSWORD` 空值在 **https 正式部署**升級為阻斷（dev http 維持警告）
- Telegram 空允許名單告警、redis-commander 加上 Basic Auth、Dockerfile `--frozen`
- SQLite 外鍵強制（`foreign_keys=ON`）+ delete 路由級聯／409 完整性

**Database 異動**：
- 新表：`bank_login_credentials`（複合主鍵 `bank_code`+`credential_key`、Fernet 密文）
- 新欄位：`budget_alerts.notified`（補推用）

**Migration 自動執行**：Alembic migration 會在 backend 容器啟動時自動執行，**無需手動操作**。

**安全相關注意**：
- **登入憑證／master.key 備份**：DB 登入憑證以 `master.key` 加密；遺失 `master.key`
  = 既有 DB 憑證無法解密。沿用 v0.4.0 的備份建議：完整備份 `${CCAS_DATA_LOCATION}`
  並**單獨保管 `master.key`**（見 [secrets-management.md](secrets-management.md)）
- **https 部署需設 `REDIS_PASSWORD`**：若 `PUBLIC_BASE_URL` 為 https 而 `REDIS_PASSWORD`
  留空，`check-env.sh` 將阻斷啟動；升級前請確認已設定

---

## v0.4.0（Minor）— 解析正確性、加密、效能

**適用對象**：v0.3.x 升級至 v0.4.0。

**新增功能**：
- 退款 / 沖銷明細統一跨行偵測（`ccas.parser.refund_utils`）
- OAuth credentials（`token.json` / `credentials.json`）**現已於磁碟上以 Fernet + `master.key` 加密存放**（非明文）
- 原子寫入保護（PDF 解密、staged 檔、機密寫入皆採 temp→`os.replace`）
- 登入端點速率限制
- 帳單估計繳款期（CTBC 特定功能）
- 交易日期快速索引優化

**Database 異動**：
- 新 index：`ix_transactions_trans_date`（交易查詢加速）
- 新欄位：`bills.due_date_estimated`（bool，區分實際期限 vs 估計期限）

**Migration 自動執行**：Alembic migration 會在 backend 容器啟動時自動執行，**無需手動操作**。

**安全相關注意**：
- **OAuth 加密金鑰備份**：v0.4.0 開始，Gmail `token.json` 與 `credentials.json` 以 `master.key` 加密寫入磁碟檔（非明文）
  - `master.key` 遺失 = 既有授權變成無法解密
  - **強烈建議**：除了定期備份 `${CCAS_DATA_LOCATION}` 整個目錄外，**務必單獨妥善保管 `master.key`**
  - 如果只備份了資料目錄但沒有 `master.key`，該備份在實災時無法復原 OAuth 授權
  - 如何備份與復原：見 [secrets-management.md](secrets-management.md) 詳細指南

---

## 升級前備份（強烈建議；以下以 pull-only production 為例）

Pull-only production 的所有狀態（SQLite、staging PDF、Gmail token、API token、master.key、redis dump）皆落在
`${CCAS_DATA_LOCATION}` 單一目錄。備份只需：

```bash
docker compose -f docker-compose.yml stop
tar -czf "ccas-backup-$(date +%Y%m%d-%H%M%S).tar.gz" data/   # 路徑為 .env 的 CCAS_DATA_LOCATION
docker compose -f docker-compose.yml start
```

> `.env` 本身建議另外備份；它可能含 PDF 密碼 fallback、Telegram token 等敏感設定。

---

## 升級到含 `/setup/*` 的版本

新版設定中心會在啟動時做三件相容性初始化：

1. 自動建立 `${CCAS_DATA_LOCATION}/secrets/master.key`（權限 0600），供 `/setup/secrets` 加密 PDF 密碼。
2. Alembic 新增 `bank_settings`、`bank_secrets`、`gmail_oauth_state` 三張表。
3. entrypoint 從既有銀行設定 seed `bank_settings`，既有 row 不覆寫。

既有部署升級後行為維持：

- `.env` 中的 `PDF_PASSWORD_<BANK>` 仍會生效；進 `/setup/secrets` 可一鍵匯入 DB，匯入後 DB 優先生效。
- 既有銀行啟用狀態會 seed 到 `bank_settings`；之後請用 `/setup/banks` 管理。
- 既有 Gmail `credentials.json` / `token.json` 路徑仍可使用；也可改到 `/setup/gmail` 重新上傳與授權。
- `API_TOKEN` 可繼續使用；若要換 token，進 `/setup/admin` rotate。rotate 後舊 token 與舊 cookie 立即失效。

`master.key` 遺失會導致既有 `bank_secrets` 無法解密。備份與復原細節見
[secrets-management.md](secrets-management.md)。

---

## 回滾流程

若升級後出問題，回滾步驟：

```bash
# 1) 停服務
docker compose -f docker-compose.yml down

# 2) 保留目前資料目錄，再還原備份（若有 schema migration，回滾 image 同時必須還原備份）
mv data "data.before-restore-$(date +%Y%m%d-%H%M%S)"
tar -xzf ccas-backup-<舊時間戳>.tar.gz

# 3) 改 .env 的 CCAS_VERSION 回舊版（換成你要回滾到的版號）
sed -i 's/^CCAS_VERSION=.*/CCAS_VERSION=<舊版號>/' .env

# 4) 重新啟動
docker compose -f docker-compose.yml pull
docker compose -f docker-compose.yml up -d
```

> ⚠️ 不建議**只**回滾 image 而不還原資料：minor / major 升級若已跑了 alembic
> migration，舊版 backend 連不到新 schema，會直接 crashloop。

---

## 自動化升級（cron / scheduler）

不建議在 prod 設「自動拉 floating tag」（`CCAS_VERSION=release`）+ 自動重啟，原因：

1. minor / major 升級可能含 alembic migration 或 spec 行為變動
2. 沒事先備份就升級 = 出狀況時無路可退
3. release floating tag 在 main push 時會更新；若你沒追 commit log，可能在意外時段拉到 unfinished work

建議：在 `.env` 釘精確版號（例：`v0.4.0`），手動排定升級時段。

---

## 常見升級問題

### Q: alembic migration 卡住或失敗

```bash
docker compose -f docker-compose.yml logs backend | grep -i alembic
```

若出現 schema 衝突或 lock：先停所有 service（`down`）、還原備份、查看 release notes
是否有額外 migration 步驟。

### Q: 升級後 frontend 顯示 404 / 白屏

清除瀏覽器 cache（新 frontend image 內 bundle 檔名含 hash，但 `index.html` 可能被 cache）。

### Q: Telegram bot 沒反應

bot 會在每次重啟時重新註冊；若 token 不變、bot logs 顯示 connected 即正常。bot 不
crashloop 設計：未填 `TELEGRAM_BOT_TOKEN` 時 idle，不影響其他 service。

---

## 路徑分流提醒

- **prod（pull-only）**：`docker/docker-compose.yml`，用本文件開頭的標準升級流程
- **dev Compose**：`git pull` + 根目錄 `docker-compose.yaml`，與 prod 不同
- **非 Docker uv + supervisord**：用本文件「非 Docker（uv + supervisord）升級」；
  Redis 以 agent-host 為 SSOT；MCP 以 mcp-installation 為 SSOT（HTTP 重裝
  `mcp-http`，stdio PID 回收為後援）
- **prod self-build**：根目錄 `docker-compose.yaml` 是受支援的自建 production 路徑；請明確帶 `-f docker-compose.yaml` 以跳過自動載入的 dev override。需要 pull-only 時才切換至 `docker/docker-compose.yml`。
