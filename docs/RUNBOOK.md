# CCAS Operational Runbook

此文件供正式環境維運使用。初次部署請先閱讀 [部署指南](deployment-guide.md)。

## 服務健康檢查

### 快速狀態確認

```bash
# 全部服務狀態
docker compose -f docker-compose.yaml ps

# Backend API
curl -s http://localhost:8000/health
# 預期回應: {"status":"ok"}

# Redis 可用性
docker compose -f docker-compose.yaml exec redis redis-cli ping
# 預期回應: PONG
```

### 逐服務檢查

<!-- AUTO-GENERATED: healthchecks — 由 docker/docker-compose.yml 抽出 -->

| 服務 | 檢查指令 | 正常狀態 |
|------|---------|---------|
| backend | `curl http://localhost:8000/health` | `{"status":"ok"}` |
| worker | `docker compose exec worker uv run rq info -u $REDIS_URL --raw -Q` | rc=0、列出 queue（rq 2.x 已無 `--quiet` flag） |
| scheduler | `docker compose exec scheduler test -f /data/scheduler-heartbeat && find /data/scheduler-heartbeat -mmin -1 \| grep -q .` | rc=0；heartbeat 檔 60s 內須更新 |
| bot | `docker compose logs bot --tail=20` | 無 ERROR 訊息 |
| redis | `docker exec ccas-redis-1 redis-cli ping` | `PONG` |
| frontend | `curl -I http://localhost:8080/` | `200 OK`（nginx 靜態 SPA） |

> Scheduler 主程式週期寫入 `SCHEDULER_HEARTBEAT_PATH=/data/scheduler-heartbeat`；若 healthcheck 反覆失敗，先檢查 scheduler container 的 stdout，再確認 `/data` volume 是否可寫入。

<!-- /AUTO-GENERATED -->

## 服務監控指標

### Agent MCP（stdio 與 loopback Streamable HTTP）

兩個 adapter 共用 `create_server()`。Grok／Cursor 家族請連
`http://127.0.0.1:8001/mcp`（**僅**非 Docker `./scripts/host-services.sh --driver=supervisord`
的 `mcp-http`；production Docker compose 不跑此行程）；stdio 子行程是後援。
排查時先區分：

- 無 Bearer 的 `/mcp` 不是 401：HTTP adapter 未起來或聽錯 port。
- 有效 Bearer 但 MCP session 404：idle 後需重新 initialize，不是 query 失敗。
- stdio `connected`、tools=6，但 `tools/call` 在 4–22ms 內失敗且 server wire log
  沒有 request：host stale session。改連 URL，或依
  [`mcp-installation.md`](mcp-installation.md) 回收 **stdio** PID（不要
  `pkill -f ccas-mcp`，會誤殺 `ccas-mcp-http`）。
- server wire log 有 `tools/call` 與 response，但 host 回 `-32602` 並指出
  `date-time`：client structured output validation，或仍連到升級前的行程。
  v0.8.2 會輸出帶 `Z` 的 UTC datetime；不需要 Redis restart 或 database migration。

驗證時要逐次等待 `initialize`／`tools/list`／`tools/call` 的 response。HTTP smoke
是無 Bearer → 401；`timeout ... ccas-mcp` 只驗證 stdio 程序存活。

### Redis 工作佇列

```bash
# 佇列深度與 worker 狀態
docker compose exec worker uv run rq info --url redis://redis:6379/0

# 查看特定 job
docker compose exec worker uv run rq job <job-id> --url redis://redis:6379/0
```

關注點：
- `queued` 數量持續增加 → worker 可能卡住
- `failed` 數量增加 → pipeline 出現錯誤，需查 logs

### Backend Logs

```bash
# 即時 logs（JSON 格式）
docker compose -f docker-compose.yaml logs -f backend

# 過濾 ERROR
docker compose -f docker-compose.yaml logs backend 2>&1 | grep '"level":"ERROR"'

# 過濾特定時間範圍
docker compose -f docker-compose.yaml logs backend --since=1h
```

若設定了 `LOG_DIR`，日誌同步寫入檔案：

```bash
# 檔案日誌位置（容器內，對應 host 的 ./logs/）
docker compose exec backend ls /logs/

# 讀取最新日誌
docker compose exec backend tail -f /logs/ccas.log
```

## 常見問題速查

### Pipeline 不執行 / 卡住

**症狀：** 排程到期但 pipeline 未執行，或 job 停在 `queued`

同一時間只會有一個帳單處理執行（[ADR-0008](adr/0008-single-pipeline-run-and-user-actions-win.md)）：

- 排程與網頁觸發的執行由 worker 等前一個結束，期間停在 `queued`，最多 20 分鐘；逾時記為 `failed`（`terminal_reason=lock_timeout`），附件狀態不變，重新觸發即可。
- CLI 與 MCP 不等待，直接拒絕並指出執行中的 run id。
- worker 的執行因例外失敗時自動重試最多 3 次（間隔 1、2、4 秒），沿用同一筆紀錄，期間可能短暫顯示 `failed`。全部失敗後記為 `terminal_reason=retries_exhausted`，範圍內尚未處理完的附件改為 `manual_review_needed`，可在帳單頁逐筆按「重試」。逾時（50 分鐘）或行程被強制終止時不重試，附件狀態不變。
- 行程被強制終止後，紀錄會暫時停在 `running`；下一次執行開始時改為 `failed`（`terminal_reason=interrupted`），不需手動改資料庫。
- 只支援單一部署：只能有一個 worker、一個 API 行程，Docker 與 host 服務不可同時啟動。
- 鎖檔是資料庫旁的 `pipeline-run.lock`，行程結束時由作業系統釋放鎖，**不要刪除**這個檔案。

券商對帳單收取採相同規則，但使用另一把鎖 `broker-collection.lock`（同樣**不要刪除**），與帳單處理互不阻擋：

- 排程的收取由 worker 最多等 20 分鐘；逾時記為 `failed`，重新觸發即可。
- CLI 與 MCP 遇到進行中或剛排隊的收取直接拒絕。
- 中斷後遺留的 `running` 紀錄，在下一次收取開始時改為 `failed`。

```bash
# 確認 worker 是否存活
docker compose ps worker

# 重啟 worker（rq 2.x 已不再支援 --quiet，預設 healthcheck 改用 `rq info --raw -Q`）
docker compose -f docker-compose.yaml restart worker

# 手動觸發 pipeline
docker compose exec backend uv run python -m ccas.pipeline --bank CTBC

# 強制重新處理特定月份
docker compose exec backend uv run python -m ccas.pipeline --force --bank CTBC --year 2026 --month 3
```

**從 UI 觸發與追蹤（pipeline-operations-center）：**

```bash
# 列出最近執行紀錄（status filter 可用 queued / running / succeeded / failed / cancelled）
curl -s -H "Authorization: Bearer $API_TOKEN" \
  "http://localhost:8000/api/pipeline/runs?limit=10"

# 查看單一 run 的 stage_summary（含每 stage 的 ok / fail / counts / errors）
curl -s -H "Authorization: Bearer $API_TOKEN" \
  "http://localhost:8000/api/pipeline/runs/<run_id>"

# 經 API 觸發（等同前端 /operations 頁）
curl -s -X POST -H "Authorization: Bearer $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"bank_code":"CTBC","force":true}' \
  "http://localhost:8000/api/pipeline/trigger"
```

> `pipeline_runs` 表記錄 stage_summary（JSON），由 `pipeline.progress.stage_finished()` 寫入；前端 `/operations` 頁短輪詢同一資料。
> 若出現 `status=failed` 且 `terminal_reason=missed_schedule` 的紀錄，代表 scheduler 停機，或執行中因主機休眠等原因延遲超過一小時，而錯過每日帳單匯入（`created_at` 為原排程時段、`completed_at` 為偵測時間）；若需自動補跑一次，請設定 `SCHEDULER_CATCHUP_MISSED_PIPELINE=true`（預設 `false`，該時段已有 `queued`、`running` 或 `succeeded` 執行時略過）。

### SQLite database is locked / busy timeout

**症狀：** logs 出現 `sqlite3.OperationalError: database is locked` 或 pipeline stage 進度卡住但無明顯錯誤

**內建保護**（PR #6 / #11，2026-05-10 後）：
- 每個 SQLAlchemy connection 開啟時自動設 `PRAGMA busy_timeout=30000`（30 秒），避免 scheduler heartbeat / worker / backend GET 多寫者瞬間衝突
- `DbProgressReporter.stage_finished()` 對 `database is locked` 自動重試 3 次，backoff 0.1 / 0.5 / 2 秒（`pipeline/progress.py:_STAGE_FINISHED_*`）

**若仍頻繁出現**：
```bash
# 確認沒有外部 sqlite3 / sqlite-web 持鎖
docker compose ps sqlite-web        # dev-tools profile
docker compose exec backend lsof /data/ccas.db | head

# 確認 WAL 模式仍生效（應看到 -wal / -shm 檔）
docker compose exec backend ls -la /data/ccas.db*

# 切回 single-writer 重啟（暫時性紓困，會丟掉 in-flight RQ jobs）
docker compose -f docker-compose.yaml restart worker scheduler bot
```

如果是 schema migration 期間，請先 `docker compose stop worker scheduler bot` 讓 backend 獨佔 alembic upgrade，完成後再 start 其他服務。

### Gmail OAuth Token 過期

**症狀：** Telegram 收到「Gmail 授權已失效」告警、所有登入後頁面頂端出現警示橫幅，或 ingest 階段／排程驗證 logs 顯示 `invalid_grant`、`token_invalid` 或 `Token has been expired`。

**狀態查詢與告警規則：**
- 以需登入的 `GET /api/system/status` 查詢 `gmail.alert_active`、`gmail.last_verified_at`、`gmail.last_successful_ingest_at`（不含信箱與憑證）。
- `/health/ready` **只檢查資料庫與 Redis**，Gmail 授權失效時仍會回傳 `200`。
- 永久性錯誤（`invalid_grant`、`token_invalid`）首次記錄即告警；暫時性錯誤（`refresh_failed`）連續 3 次才告警。
- Telegram 投遞結果未確認（逾時、5xx）時保留認領、不自動重送，但 Web UI 橫幅仍會持續顯示。

**若約一週內反覆失效：**
- 多半是 Google OAuth 應用程式仍為 **External + Testing**（refresh token 自授權同意起 **7 天後失效**，詳見 [Refresh token 失效條件](https://developers.google.com/identity/protocols/oauth2#expiration)）。
- 改為 **In production**：Google Cloud Console → APIs & Services → OAuth consent screen（新版介面為 Google Auth Platform → Audience）→ Publishing status → **Publish app** → 確認（個人使用不需送審；授權時若出現未驗證警示，點 Advanced（進階）→ Go to CCAS (unsafe)（前往 CCAS（不安全）），見 [Publishing status](https://support.google.com/cloud/answer/15549945)、[未驗證的應用程式](https://support.google.com/cloud/answer/7454865)）。
- Google 未說明切換為 In production 後既有 token 是否會延長，**建議切換後到 `/setup/gmail` 解除連線並重新授權一次**。
- 若暫時維持 Testing，可在 `.env` 設定 `GMAIL_OAUTH_TESTING_MODE=true`，到期前一天會提醒（v0.22.1 以前完成的授權需重新授權一次才會記錄授權時間）。

```bash
# 確認 token 存在
docker compose exec backend ls /data/credentials.json /data/token.json

# 在本機重新執行 OAuth 流程
./scripts/setup.sh   # 選擇 Gmail 認證步驟

# 將新 token 複製到 volume
docker cp backend/data/token.json ccas-backend-1:/data/token.json
```

> 手動 `docker cp` 更新 `token.json` 後，請至 `/setup/gmail` 按「**立即驗證**」，驗證成功後才會清除告警與橫幅。

**或透過 Setup Wizard（前端 `/setup/gmail`）：**

1. 上傳 Google client secret JSON → `POST /api/setup/gmail/credentials`
2. 取得授權 URL → `GET /api/setup/gmail/authorize`
3. 完成授權後由 `GET /api/setup/gmail/callback` 自動寫回 token
4. 確認狀態 → `GET /api/setup/gmail/status`（僅讀本機狀態）；需即時驗證 refresh token 時呼叫 `POST /api/setup/gmail/verify`

`gmail_oauth_state` 表存放 PKCE state，redirect URI 由 `PUBLIC_BASE_URL` 組成
`${PUBLIC_BASE_URL}/setup/gmail/callback`（local / docker / prod 依部署網址設定）。

### Redis 連線失敗

**症狀：** backend logs 顯示 `ConnectionError: Error 111 connecting to redis`

```bash
# 確認 Redis 容器
docker compose ps redis

# 重啟 Redis（注意：會清空記憶體中的 job queue）
docker compose -f docker-compose.yaml restart redis

# 確認 REDIS_URL 設定
grep REDIS_URL .env
```

### 無 systemd 主機：背景服務全部停止

**症狀：** 無 systemd 主機或容器重啟／替換後，Redis、supervisord 與背景服務皆未啟動。
執行 `./scripts/host-services.sh --driver=supervisord recover all --with-redis` 依序恢復並驗證（可再接 `watchdog-start`）。
步驟、持久化項目、依賴診斷與 watchdog 詳見 [`non-docker-host-services.md`](non-docker-host-services.md)。

### Backend 無法啟動 / Migration 失敗

**症狀：** backend 容器反覆重啟，logs 顯示 migration error

```bash
# 查看詳細錯誤
docker compose logs backend --tail=50

# 手動執行 migration
docker compose exec backend uv run alembic upgrade head

# 查看 migration 狀態
docker compose exec backend uv run alembic current
```

### API_TOKEN 找不到 / Web UI 無法登入

**症狀：** 不知道 API token 是什麼，或 `${CCAS_DATA_LOCATION}/secrets/api-token` 不存在

**內建行為**：entrypoint 在 backend 首啟時會自動生成 32-byte token 並落地至 `${CCAS_DATA_LOCATION}/secrets/api-token`（檔案權限 0600）。`.env` 不需設 `API_TOKEN`；若顯式設為空字串會被驗證腳本擋下。

```bash
# 1) 直接讀取自動生成的 token
docker compose exec backend cat /data/secrets/api-token

# 2) 從 host 端讀（CCAS_DATA_LOCATION 對應路徑）
cat "${CCAS_DATA_LOCATION:-./data}/secrets/api-token"

# 3) 不見時：確認 secrets 目錄寫入權限正常
docker compose exec backend ls -la /data/secrets/
docker compose exec backend stat /data/secrets/

# 4) 強制重新生成：刪除檔案後重啟 backend
docker compose exec backend rm /data/secrets/api-token
docker compose -f docker-compose.yaml restart backend
docker compose exec backend cat /data/secrets/api-token
```

> token 同時是 Web UI 登入憑證與 Bearer 認證；revoke 後請更新所有外部腳本與 reverse proxy。

### OCR 功能缺失

**症狀：** logs 顯示 `tesseract OCR 未安裝`，merchant 欄位空白

解析失敗附件的 `error_reason` 會區分三種 OCR 結果：
- `OCR 不可用：未安裝 tesseract`：環境缺少 tesseract；安裝並確認下方檢查為 `True` 後，可在帳單頁「需要注意的附件」逐筆按「重試」
- `OCR 執行失敗`：PDF 無法開啟，或至少有一頁 OCR 執行失敗且沒有其他頁面產出文字
- `OCR 未產出文字`：OCR 正常執行完畢，但未辨識出任何文字

```bash
# 確認使用 production image（非 dev）
docker compose -f docker-compose.yaml build --no-cache backend

# 驗證 OCR 可用性
docker compose exec backend python -c \
  "from ccas.parser.ocr import is_ocr_available; print('OCR:', is_ocr_available())"
```

### FUBON Web-Fetch 失敗 / Captcha LLM Fallback 問題

**症狀：** ingest 階段 FUBON 失敗，logs 顯示 `CaptchaError`、`LoginError` 或 `anthropic` 相關錯誤

```bash
# 確認 FUBON 相關設定
grep FUBON .env
grep ANTHROPIC_API_KEY .env

# 查看 FUBON 詳細 logs
docker compose logs backend 2>&1 | grep -i fubon

# 若 FUBON_CAPTCHA_FALLBACK_LLM=true，確認 Anthropic API key 已設定
docker compose exec backend python -c \
  "from ccas.config import get_settings; s=get_settings(); print('anthropic key set:', bool(s.anthropic_api_key))"

# 停用 LLM fallback，回到純 OCR 模式（排查用）
# 編輯 .env: FUBON_CAPTCHA_FALLBACK_LLM=false
docker compose -f docker-compose.yaml restart backend
```

**常見原因：**
- `FUBON_NATIONAL_ID` / `FUBON_ROC_BIRTHDAY` 未填或格式錯誤（ROC 生日需 7 碼，例 `0881010`）
- `FUBON_CAPTCHA_FALLBACK_LLM=true` 但 `ANTHROPIC_API_KEY` 未設定 → LLM fallback 無法啟動
- 驗證碼重試超過 `FUBON_CAPTCHA_MAX_RETRIES`（預設 7）→ pipeline 放棄，需 manual staging
- SPA 自動化失敗時，可將 PDF 手動放入 `FUBON_MANUAL_STAGING_DIR`，下次 ingest 自動拾取

## 日誌分析

### JSON Log 格式

```json
{"timestamp":"2026-04-07T10:00:00","level":"INFO","message":"...","module":"..."}
```

常用過濾：

```bash
# 只看 ERROR
docker compose logs backend | python3 -c "
import sys, json
for line in sys.stdin:
    try:
        obj = json.loads(line)
        if obj.get('level') in ('ERROR', 'CRITICAL'):
            print(line.strip())
    except: pass
"

# 最近 100 行 pipeline 活動
docker compose logs backend --tail=100 | grep pipeline
```

### 排程器 Logs

```bash
docker compose logs scheduler --tail=50
```

正常輸出應包含每次排程執行的時間戳與結果。

## 回滾程序

### 應用程式版本回滾

```bash
# 確認要回滾的版本
git log --oneline -10

# 切換到目標版本
git checkout <commit-hash>

# 重建並重啟服務
docker compose -f docker-compose.yaml up --build -d
```

### 資料庫 Migration 回滾

```bash
# 查看 migration 歷史
docker compose exec backend uv run alembic history

# 回滾一個版本
docker compose exec backend uv run alembic downgrade -1

# 回滾到指定版本
docker compose exec backend uv run alembic downgrade <revision-id>
```

**注意：** downgrade 可能遺失資料。回滾前務必先備份。

### 緊急備份

```bash
# 備份資料庫（從 bind mount ./backend/data/）
mkdir -p backups
cp backend/data/ccas.db backups/ccas-$(date +%Y%m%d-%H%M%S).db

echo "Backup saved to backups/"
```

## Telegram 告警

### 查核投遞結果未確認的通知

在升級前先停止 worker、scheduler、bot 與正在執行的 pipeline CLI，備份 SQLite，再執行 Alembic 升級。升級後使用同版行程重新啟動。

從投遞日誌取得帳單 ID 和提醒類型，或取得告警／附件 ID。以唯讀方式查看對應記錄。

| 事件 | 待查核欄位 | 識別方式 |
|---|---|---|
| 新帳單與付款提醒 | `payment_reminders.delivery_claimed_at` | `bill_id` 和 `reminder_type` |
| 預算告警 | `budget_alerts.delivery_claimed_at` | 告警 ID |
| 解析失敗通知 | `staged_attachments.failure_delivery_claimed_at` | 附件 ID |

停止投遞行程後才處理資料，並在同一交易處理同一則合併通知的全部 ID。保留無法確認的認領。

- 確認已送達時，填寫既有送達欄位，並將對應認領時間改為 NULL。付款提醒寫入 `sent_at`，新帳單同時設定 `bills.is_notified=true`。告警設定 `notified=true`，解析失敗通知寫入 `failure_notified_at`。
- 確認未送達且要讓排程重試時，刪除該筆待查核的付款提醒認領，或清空告警／附件的認領時間。條件需包含上表識別欄位及認領時間非空。下一次仍符合發送條件才會補送。
- 降版前查核所有未確認認領。欄位仍有值時，migration 會拒絕降版，避免舊行程重送。


CCAS Telegram Bot 傳送的通知類型：

| 告警類型 | 觸發條件 | 範例訊息 |
|---------|---------|---------|
| 帳單摘要 | Pipeline notify 階段完成 | 月結帳單金額、待繳項目 |
| 繳費提醒 | 距繳費日符合 `reminder_settings.days_before`（預設 `[3, 1]`） | 「CTBC 帳單將於 XX/XX 到期」|
| 預算超標 | `BudgetAlert` 觸發（current ≥ `alert_threshold_percent`） | 「Total / 餐飲 月度預算已達 85%」|

> 提醒策略可在前端 `/settings/reminders` 逐張帳單覆寫；預算與門檻在 `/settings/budgets` 維護。Backend dispatch：scheduler 週期性查表 → bot send → 寫入 `payment_reminders` 與 `budget_alerts`。

若需暫停 Telegram 通知（例如維護期間）：

```bash
# 方法 1：移除 TELEGRAM_BOT_TOKEN（重啟後生效）
# 編輯 .env，清空 TELEGRAM_BOT_TOKEN=
docker compose -f docker-compose.yaml restart bot

# 方法 2：停止 bot 服務
docker compose -f docker-compose.yaml stop bot
```

恢復通知：

```bash
docker compose -f docker-compose.yaml start bot
```
