# 無 Docker 的 Host Services 維運

本文件管理不使用 Docker Compose 時的 CCAS background process。範圍包括：

- RQ worker：從 Redis 取出 pipeline job。
- APScheduler：將週期性工作放入 Redis，並寫入 scheduler heartbeat。
- API：只在 supervisord driver 下由本腳本管理。
- MCP HTTP：只在 supervisord driver 下由本腳本管理（capability `mcp-http`，比照
  `api`）。stdio `ccas-mcp` 仍由 Agent host spawn，不在這裡。
- Redis：由 Linux 發行版、macOS Homebrew，或 systemd-less host 上的
  `redis-server --daemonize` 提供；啟動步驟見
  [`non-docker-agent-host.md`](non-docker-agent-host.md)。預設情況下本腳本不啟動私有
  Redis（#64）；唯一例外是 `recover --with-redis`（#339）。

Frontend 與 Telegram bot 不由這組 service manager 管理。MCP client 設定見
[`mcp-installation.md`](mcp-installation.md)；MCP-only 依賴見
[`non-docker-agent-host.md`](non-docker-agent-host.md)。

Frontend 需自行另外執行與保活；登入頁、redirect URI 與 `PUBLIC_BASE_URL` 的設定見
[`non-docker-agent-host.md` 的 Onboarding UI](non-docker-agent-host.md#onboarding-ui)。

## 前置條件

在 repository root 執行：

```bash
cp .env.example .env
cd backend
uv sync --frozen
cd ..
```

.env 必須包含 API_TOKEN，並設定 host Redis：

```dotenv
REDIS_URL=redis://localhost:6379/0
```

Linux 若有 systemd，先確認 Redis service 已啟動：

```bash
sudo systemctl enable --now redis-server
redis-cli ping
```

若發行版使用 redis.service，改用該 unit。macOS 使用 Homebrew：

```bash
brew services start redis
redis-cli ping
```

`systemctl` 不存在、或 `enable --now` 被 `policy-rc.d` 擋住時，改用
[`non-docker-agent-host.md`](non-docker-agent-host.md) 的
「Linux（無 systemd／policy-rc.d）」`redis-server --daemonize` 步驟；不要把
`--dir` 設成 `/tmp`。三個路徑的預期輸出都是 PONG。預設情況下 `host-services.sh` 只做
health check，不會自行安裝、啟動或監控另一個 Redis instance；唯一例外是
`recover --with-redis`（見下方「主機重啟或替換後的恢復（recover）」）。

## 安裝與操作

安裝會依下列順序選擇 driver：Linux 先嘗試 systemd user bus，再嘗試專案環境中的
supervisord；macOS 使用 launchd。也可以用 CLI 或環境變數覆寫：CLI 優先於
`CCAS_HOST_SERVICE_DRIVER`。

```bash
./scripts/host-services.sh --driver=supervisord install worker
CCAS_HOST_SERVICE_DRIVER=supervisord ./scripts/host-services.sh status all
```

未指定 driver 時，腳本會把目前 checkout 的絕對路徑與 uv 路徑寫入 user-level
service definition：

```bash
./scripts/host-services.sh install
./scripts/host-services.sh status
./scripts/host-services.sh smoke
```

常用操作：

```bash
./scripts/host-services.sh restart worker
./scripts/host-services.sh restart scheduler
./scripts/host-services.sh status worker
./scripts/host-services.sh uninstall
```

target 可為 `worker`、`scheduler`、`api`、`mcp-http` 或 `all`。`all` 會依目前
driver 支援的 capabilities 展開；systemd／launchd 不支援 `api` 與 `mcp-http`，
請使用 `--driver=supervisord`。只安裝 `mcp-http` 時 preflight **不會**因為 Redis
掛掉而失敗。install 會啟動選定服務，並設定失敗自動重啟：worker/scheduler 在
Linux 使用 Restart=on-failure，在 macOS 使用 KeepAlive=true 與 5 秒 throttle。
執行多次 install 是安全的，會重新產生目前 checkout 的 definition。

全新資料庫在 `alembic upgrade head` 之後，還要寫入銀行設定、分類與銀行啟用設定，
否則銀行設定頁會顯示「尚未初始化銀行設定…」。用 `bootstrap` 一次完成：

```bash
./scripts/host-services.sh bootstrap
```

它不接受 target，也不需要 service manager；從 `backend/` 依序執行
`uv run python -m ccas.tools.bank_configs --apply`、
`uv run python -m ccas.tools.categories --apply`、
`uv run python -m ccas.tools.seed_bank_settings`（與 Docker entrypoint 同順序）。
三個 seed 都可重複執行；任一命令以非零狀態結束就停止，訊息會指名該命令，並以非零
狀態結束。各 seed 的說明見 [`non-docker-agent-host.md`](non-docker-agent-host.md)。

## Linux：systemd user services

安裝位置是：

```text
~/.config/systemd/user/ccas-worker.service
~/.config/systemd/user/ccas-scheduler.service
```

檢查詳細狀態與 logs：

```bash
systemctl --user status ccas-worker.service
systemctl --user status ccas-scheduler.service
journalctl --user -u ccas-worker.service -f
journalctl --user -u ccas-scheduler.service -f
```

user service 預設在使用者登入時啟動。若要在未登入時也能於開機後啟動，管理者
可針對目前帳號啟用 linger：

```bash
sudo loginctl enable-linger "$USER"
```

這是主機層級設定，腳本不會自動替使用者開啟。若 SSH session 沒有 user systemd
bus，請在該使用者的正常 login session 執行 install，或先依發行版設定 user bus。

## macOS：launchd LaunchAgents

安裝位置是：

```text
~/Library/LaunchAgents/com.ccas.worker.plist
~/Library/LaunchAgents/com.ccas.scheduler.plist
```

launchd 會在使用者登入時載入兩個 agent；stdout/stderr 會寫入：

```text
~/Library/Logs/ccas-worker.log
~/Library/Logs/ccas-worker.error.log
~/Library/Logs/ccas-scheduler.log
~/Library/Logs/ccas-scheduler.error.log
```

查看 launchd 狀態：

```bash
launchctl print "gui/$(id -u)/com.ccas.worker"
launchctl print "gui/$(id -u)/com.ccas.scheduler"
```

請使用 launchctl 管理這兩個 agent；macOS 沒有 systemd，也不應使用
systemctl --user。

## Linux systemd-less／容器化 host：supervisord

supervisord 是透過 backend optional dependency 安裝的 user-launched daemon，不需
apt、root 或 init system：

```bash
cd backend
uv sync --frozen --extra supervisor
cd ..
./scripts/host-services.sh --driver=supervisord install worker
./scripts/host-services.sh --driver=supervisord install scheduler
./scripts/host-services.sh --driver=supervisord install api
./scripts/host-services.sh --driver=supervisord install mcp-http
```

設定與狀態檔位於：

```text
${XDG_STATE_HOME:-$HOME/.local/state}/supervisord/supervisord.conf
${XDG_STATE_HOME:-$HOME/.local/state}/supervisord/conf.d/
${XDG_STATE_HOME:-$HOME/.local/state}/supervisord/log/
```

常用操作：

```bash
./scripts/host-services.sh --driver=supervisord status all
./scripts/host-services.sh --driver=supervisord restart api
uv run --directory backend --no-sync supervisorctl \
  -c "$HOME/.local/state/supervisord/supervisord.conf" status
tail -f "$HOME/.local/state/supervisord/log/ccas-api.log"
```

supervisord 會自動重啟它管理的 worker、scheduler、API 與 mcp-http；但它本身不會
在主機或容器 reboot 後自動重新啟動。systemd-less Redis（`redis-server --daemonize`）
同樣不會在開機後自己起來。開機恢復仍需由外部 hook 觸發，但 hook 只需要呼叫
`recover`（見下方章節）。Redis 手動啟動指令見
[`non-docker-agent-host.md`](non-docker-agent-host.md)。Grok／Cursor 把 MCP host
指到 `http://127.0.0.1:8001/mcp`，見 [`mcp-installation.md`](mcp-installation.md)。

## 主機重啟或替換後的恢復（recover）

`recover` 僅支援 `supervisord` driver，用來重建重開機或替換主機後遺失的
supervisord 設定、私有 loopback Redis（選用）與各背景服務：

```bash
./scripts/host-services.sh --driver=supervisord recover [worker|scheduler|api|mcp-http|all] [--with-redis]
```

執行順序固定為六個步驟（每步輸出 `==> recover step: <name>`）：

1. `preflight`：確認 `--driver=supervisord`、`backend/`、`ROOT/.env` 存在且
   已安裝 `supervisor` extra。
2. `dependencies`：診斷 `redis-cli`、`redis-server`、`tesseract` 是否存在；缺少時
   只印安裝指令，**永不自動安裝**。
   ```text
   dependency redis-cli: ok (/usr/bin/redis-cli)
   dependency redis-server: MISSING - install: sudo apt-get install -y redis-server redis-tools
   dependency tesseract: MISSING (optional; merchant OCR is skipped without it) - install: sudo apt-get install -y tesseract-ocr tesseract-ocr-chi-tra
   ```
   - Debian/Ubuntu（`apt-get`）：
     `sudo apt-get install -y redis-server redis-tools`、
     `sudo apt-get install -y tesseract-ocr tesseract-ocr-chi-tra`
   - macOS（`brew`）：
     `brew install redis`、`brew install tesseract tesseract-lang`
   - 選定服務需要 Redis 且缺少 `redis-cli` 時在此步失敗；缺少 `tesseract` 僅為
     警告（商家 OCR 會略過）。
3. `redis`：選定服務需要 Redis 時檢查 `redis-cli -u "$REDIS_URL" ping`。已回應
   `PONG` 時維持現狀不重啟；未回應且未帶 `--with-redis` 時失敗。
   帶 `--with-redis` 時，**僅**在 Redis 不通且 `REDIS_URL` 為無密碼 loopback
   （`redis://localhost:<port>/<db>` 或 `redis://127.0.0.1:<port>/<db>`）時，於
   supervisord 下啟動 `ccas-redis`（`--bind 127.0.0.1 --protected-mode yes`，
   資料目錄 `${XDG_STATE_HOME:-$HOME/.local/state}/ccas/redis`，沿用既有 `dump.rdb`）。
   訊息不會印出 `REDIS_URL`（避免外洩密碼）。
4. `supervisord`：確保 supervisord daemon 正在執行。
5. `services`：依序安裝並啟動選定服務。
6. `smoke`：在逾時窗內重試直到 `smoke` 通過；通過後印 `recover complete`。

失敗時停止在第一個失敗步驟，stderr 印出
`ERROR: recover step '<name>' failed: <reason>`，結束碼為 `1`；用法錯誤結束碼為
`2`；全部成功結束碼為 `0`。可透過以下環境變數調整逾時（非負整數秒）：

- `CCAS_RECOVER_SMOKE_TIMEOUT`：預設 `60`。
- `CCAS_RECOVER_REDIS_TIMEOUT`：預設 `10`。

`recover` **不會**執行的事：不會執行 `sudo`、套件管理器、`uv sync`、`alembic`
或 seed 工具；不會建立或修改 `.env`、SQLite 資料庫、`data/secrets/` 金鑰或
Redis 資料目錄內既有的檔案。重複執行是安全的（Redis 已回 `PONG` 時不會再啟動
`ccas-redis`；supervisord 已在跑時不會啟動第二個 daemon）。

若之後要改回主機管理的 Redis，手動移除 `ccas-redis` 即可：

```bash
rm -f "${XDG_STATE_HOME:-$HOME/.local/state}/supervisord/conf.d/ccas-redis.conf"
uv run --directory backend --no-sync supervisorctl \
  -c "${XDG_STATE_HOME:-$HOME/.local/state}/supervisord/supervisord.conf" reread
uv run --directory backend --no-sync supervisorctl \
  -c "${XDG_STATE_HOME:-$HOME/.local/state}/supervisord/supervisord.conf" update
```

### 啟動 hook 範例

`recover` 不會啟動 watchdog；開機或啟動 hook 請同時安排兩者，並**即使 `recover`
失敗也要啟動 watchdog**：

- **Container entrypoint**：記錄錯誤到 stderr、啟動 watchdog，然後**永遠 `exec`
  主程序**（若在 `recover` 失敗後直接 `exit`，容器 PID 1 會結束，watchdog 也會在
  告警送出前跟著停掉）：
  ```bash
  cd /path/to/ccas || exit 1
  recover_rc=0
  ./scripts/host-services.sh --driver=supervisord recover all --with-redis || recover_rc=$?
  ./scripts/host-services.sh watchdog-start || true
  if [[ "$recover_rc" -ne 0 ]]; then
    printf 'ERROR: recover failed (exit %s); continuing so watchdog can alert\n' "$recover_rc" >&2
  fi
  exec <main-process>
  ```
  若該 hook **不是**容器 PID 1（例如獨立的 startup command），可視需要改在啟動
  watchdog 後回傳 `"$recover_rc"`。
- **cron**（`cron` 的預設 `PATH` 通常不含 `uv`，請明確設定 `PATH`；`watchdog-notify`
  將 stdout 導向 `/dev/null`，只把 stderr 附加到 log；將 `/home/<user>` 換成實際家目錄）：
  ```cron
  PATH=/home/<user>/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
  @reboot cd /path/to/ccas && ./scripts/host-services.sh --driver=supervisord recover all --with-redis >>"$HOME/ccas-recover.log" 2>&1
  * * * * * cd /path/to/ccas && ./scripts/host-services.sh watchdog-notify >/dev/null 2>>"$HOME/ccas-watchdog.log"
  ```
  請在 **cron 的 `watchdog-notify`** 與 **`watchdog-start` 背景迴圈**之間擇一使用，
  **不要同時啟用兩者**。
- **平台啟動 hook**（沒有 cron 的精簡環境）：把與 container entrypoint 相同的
  片段填入平台提供的 startup command（非 PID 1 時可回傳 `"$recover_rc"`）。

### 主機替換時的持久化項目

預設路徑依 `backend/src/ccas/config.py` 相對 `backend/` 解析：

| 路徑 | 主機替換後 | 說明 |
|---|---|---|
| repo checkout（含 `backend/.venv`） | 必須保留，否則重新 clone 並 `uv sync --frozen --extra supervisor` | `recover` 不會 clone 或 sync |
| `.env` | **必須持久保存** | `recover` 不會建立 |
| SQLite 資料庫（`DATABASE_URL`，預設 `backend/data/ccas.db`） | **必須持久保存** | |
| `MASTER_KEY_PATH`（預設 `backend/data/secrets/master.key`）與 `API_TOKEN_PATH`（預設 `backend/data/secrets/api-token`）所在的 secrets 目錄 | **必須持久保存**；遺失 master key 等於遺失加密資料 | |
| Gmail token／credentials（預設 `backend/data/token.json`、`backend/data/credentials.json`）、staging 目錄（預設 `backend/data/staging`） | 必須持久保存 | |
| `${XDG_STATE_HOME:-$HOME/.local/state}/supervisord/` | 可遺失，`recover` 會重建 | 遺失的只有舊 log |
| `${XDG_STATE_HOME:-$HOME/.local/state}/ccas/redis/` | 可遺失 | 只影響尚未執行的佇列工作 |
| `redis-server`、`redis-cli`、`tesseract`、`uv` 執行檔 | 可能遺失 | `recover` 會列出缺少項目與安裝指令 |

## Watchdog

watchdog 是獨立於 API、worker、scheduler、MCP 之外的程序（`ccas.tools.host_watchdog`），
**不由 supervisord 管理**，避免整個 supervisord 停掉時跟著失效。每次探測涵蓋六項：
`redis`、`worker`、`api`、`scheduler`、`mcp-http`、`ingestion`（距離上次成功帳單匯入的時間）。

| 指令 | 說明 |
|---|---|
| `./scripts/host-services.sh watchdog-check [--json] [options]` | 單次探測、不讀寫狀態檔、不發通知。結束碼 `0` 正常、`1` 異常；供外部監控呼叫。 |
| `./scripts/host-services.sh watchdog-notify [options]` | 單次探測，並只在狀態改變時發送一則 Telegram 訊息。 |
| `./scripts/host-services.sh watchdog-start [options]` | 以 `backend/.venv/bin/python` 直接在背景啟動 `watchdog-notify` 迴圈（不經 `uv` 或 supervisord），並在取得 lock 後寫入自身 PID 至 `watchdog.pid`。 |
| `./scripts/host-services.sh watchdog-stop` | 停止該背景迴圈。 |
| `./scripts/host-services.sh watchdog-status` | 迴圈執行中回傳 `0`，否則回傳 `1`。 |

常用選項與預設值：

- `--checks a,b,c`：要執行的檢查名稱（預設全部六項）。**systemd／launchd 主機**預設
  只安裝 `worker` 與 `scheduler`（沒有 `api` 與 `mcp-http`），請改用
  `--checks redis,worker,scheduler,ingestion`。
- `--heartbeat-max-age SECONDS`：scheduler heartbeat 最大允許秒數（預設 `120`，≥ 1）。
- `--ingestion-max-age-hours HOURS`：上次成功帳單匯入最大允許小時數（預設 `36`，> 0）。
- `--fail-after N`（`notify`／`loop`）：連續失敗幾次後才告警（預設 `2`，≥ 1）。
- `--interval SECONDS`（`loop`）：兩輪探測間隔秒數（預設 `60`，≥ 10）。
- `--state-file PATH`（`notify`／`loop`）：覆寫狀態檔路徑（預設為 `SCHEDULER_HEARTBEAT_PATH` 同目錄的 `watchdog-state.json`，即 `backend/data/watchdog-state.json`）。

`loop` 與 cron 的 `watchdog-notify` 請擇一使用，**不要同時啟用**。`loop` 啟動時會
在狀態檔旁持有獨佔非阻塞 lock 檔（`<state-file>.lock`），同一狀態檔不會重複啟動
兩個迴圈；此外 `loop` 僅在第一輪以及失敗集合改變時把完整報告印到 stdout（其餘輪次
不重複輸出，錯誤仍寫入 stderr）。若狀態檔暫時無法寫入，`loop` 會在記憶體保留最新
狀態並在 stderr 印出一行錯誤類別名稱，避免重複告警或中斷連續失敗計數。

背景迴圈的 PID 檔與 log 位於：

```text
${XDG_STATE_HOME:-$HOME/.local/state}/ccas/watchdog/watchdog.pid
${XDG_STATE_HOME:-$HOME/.local/state}/ccas/watchdog/watchdog.log
```

`watchdog-check --json` 在 stdout 輸出一行 JSON，固定包含以下鍵：
`status`（`"ok"`／`"failing"`）、`checked_at`、`failing`、`checks`（每項含 `name`、`ok`、`detail`）、
`last_successful_ingestion_at`、`hours_since_last_successful_ingestion`。

通知行為：只在 `ok → failing` 與 `failing → ok` 各送一次 Telegram 訊息；已在 `failing`
狀態時，即使新增失敗項目也不會重複告警。告警延遲約為 `--interval` × `--fail-after`
（預設 60s × 2 = 120s）；若 worker 是被 `SIGKILL` 強制終止，RQ 的註冊要等它的 TTL
過期後才會消失，偵測時間會因此多出這段延遲。未設定 Telegram 時只在 stderr 記錄
`Telegram is not configured` 並略過寄送。

### 整台主機停止

整台主機或容器停止時，主機內的 watchdog 也會跟著停掉，因此需要由外部監看心跳
（dead man's switch）。可用外部排程服務提供心跳 URL，在主機上定期 ping：

```bash
while sleep 60; do
  ./scripts/host-services.sh watchdog-check >/dev/null \
    && curl -fsS -m 10 "$HEARTBEAT_URL" >/dev/null
done
```

`$HEARTBEAT_URL` 請填入外部監控服務的心跳接收端點；一段時間未收到 ping 時由外部服務告警。

## 錯過的每日帳單匯入

scheduler 啟動時會對照 `pipeline_runs` 檢查停機期間是否錯過最近一個每日帳單匯入
時段（與排程器使用相同的本地時區，正確處理夏令時間切換）。若發現錯過，會在
`pipeline_runs` 寫入一筆紀錄：

- `status`：`failed`；`terminal_reason`：`missed_schedule`；`triggered_by`：`scheduler`。
- `created_at` 設為該排程時段的 UTC 時間，`completed_at` 設為偵測時間，讓這筆紀錄
  排在原本應該執行的位置，不會在 `pipeline_status` 遮蔽較新的執行中或成功紀錄。
- 可在 Pipeline 執行紀錄（`GET /api/pipeline/runs`、Pipeline 頁面）與
  `pipeline_status` 查看。
- `error_message` 範例：

  ```text
  Daily ingestion scheduled for 2026-12-30T00:00:00+08:00 did not run: the scheduler was not running. Last scheduler-triggered run: 2026-12-28T00:00:00Z.
  ```

  「Last scheduler-triggered run」只取 `terminal_reason` 不是 `missed_schedule`
  （含 `NULL`）的最後一筆 scheduler 執行時間；若先前沒有任何非 missed 的 scheduler
  執行紀錄，則顯示 `none`。去重判斷則會考量所有 `triggered_by="scheduler"` 的列
  （包含已記錄的 missed 紀錄）。

補跑由 `SCHEDULER_CATCHUP_MISSED_PIPELINE` 控制（預設 `false`）：

- 設為 `false` 時只記錄錯過、不補跑，下次依正常排程執行。
- 設為 `true` 時，先 commit missed 紀錄再透過 RQ 入列一次補跑（at-most-once）。
- 若該排程時段之後已存在狀態為 `queued`、`running` 或 `succeeded` 的執行（不論
  觸發來源），會略過補跑；`failed` 的執行不會阻擋補跑。
- 啟動檢查失敗只會記錄例外，不會阻止 scheduler 啟動。

scheduler 執行中也可能錯過：主機休眠等原因讓每日帳單匯入延遲超過一小時的寬限時，
會留下相同格式的紀錄並遵守相同的補跑設定，`error_message` 的原因改為
`the scheduler could not start it in time`。紀錄的 ID 由排程時段算出，因此同一時段
最多一筆紀錄、最多補跑一次，即使兩個 scheduler 同時偵測到也一樣。

## Smoke check 與故障排除

smoke 會依序確認：選定服務若需要 Redis 則 Redis 回 PONG、選定的 service manager
process 存活、RQ 可以連到 queue（同樣僅在需要 Redis 時），以及在選定 scheduler
時 heartbeat 在最近兩分鐘內更新。若選定 `api`，也會以同一個 `/health/ready`
endpoint 確認 API 回傳 HTTP 200。若選定 `mcp-http`，對
`http://127.0.0.1:<mcp_http_port>/mcp` **不帶** Bearer，預期 HTTP 401。

此外，`smoke` 在印出 `smoke check passed` 之前會以 `ps -ww` 檢查在
`backend/src/ccas/__init__.py` 上次修改之前啟動的 stdio MCP 程序（涵蓋
`ccas-mcp`、`ccas-mcp-logging-wrapper`、`ccas.mcp`，排除 `ccas-mcp-http` 與
`ccas.mcp.http`），並輸出 `stale stdio MCP process: pid=<pid> started before the last upgrade; reconnect its MCP client (this script does not stop it)`。
`smoke` **不會**停止這些程序，也不會改變結束碼（macOS 的 `ps` 不支援 `etimes`，
因此只會印出 skipped 訊息並略過；`ps` 不存在或 `find` 失敗時同樣維持通過）：

```bash
./scripts/host-services.sh smoke
./scripts/host-services.sh --driver=supervisord smoke mcp-http
```

若 smoke 失敗：

1. 若本次含 worker／scheduler／api，先執行 redis-cli ping，確認 host Redis 正在
   運作且 REDIS_URL 使用正確 port 與密碼。若沒有 systemd，依
   [`non-docker-agent-host.md`](non-docker-agent-host.md) 重跑 daemonize。只裝
   `mcp-http` 時跳過此步。
2. 查看 worker/scheduler 的 service logs。
3. 若包含 api，查看 supervisord API log，並以 curl 檢查
   `http://127.0.0.1:8000/health/ready`。
4. 確認 API_TOKEN、DATABASE_URL、REDIS_URL 在 repository root .env，並且
   執行 uv sync --frozen 後再重試。只裝 `mcp-http` 時不需要 Redis 活著。
5. 若包含 mcp-http，查看 supervisord MCP HTTP log，並以 curl 確認
   `http://127.0.0.1:8001/mcp` 無 Bearer 時為 401。
6. 確認 backend/data/scheduler-heartbeat 可寫入；若設定了
   SCHEDULER_HEARTBEAT_PATH，改檢查該路徑。

若只要暫停背景服務，使用 uninstall；這不會刪除 SQLite、staging、Redis 資料或
.env。
