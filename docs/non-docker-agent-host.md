# 無 Docker 的 Agent Host

本文件說明在不啟動 Docker Compose 的主機上使用 CCAS Agent MCP。先分清楚
兩種用途：只提供 MCP 查詢時，主機只需要 Python、uv、CCAS backend 與可讀取的
SQLite 資料庫；要執行背景 pipeline 時，才需要 Redis、RQ worker 與 scheduler。
前者不需要 Node.js、pnpm、frontend 或 Redis。

Grok／Cursor 家族 host 首選本機 loopback Streamable HTTP
（`http://127.0.0.1:8001/mcp`）。stdio 是仍必須 spawn 子行程的 client 後援。
兩個 adapter 都讀取 `DATABASE_URL` 指向的資料庫，因此資料庫必須已由既有 CCAS
安裝產生，或先完成 migration 與登入資料準備。HTTP 路徑不自行啟動 API、worker、
scheduler 或 Redis；`install mcp-http` 也會跳過 Redis。client 設定與排錯以
[`mcp-installation.md`](mcp-installation.md) 為 SSOT。

## MCP-only 最小安裝

### 1. 準備 Python 與 backend

需求是 Python 3.14+ 與 [uv](https://docs.astral.sh/uv/)。在主機上執行：

```bash
git clone https://github.com/hmj1026/ccas.git
cd ccas
cp .env.example .env
cd backend
uv sync --frozen
```

直接以 `uv` 啟動時，`API_TOKEN` 必須存在於環境或 `.env`。stdio 不把這個值當
Bearer；loopback HTTP MCP 會用同一個 token 做 `Authorization: Bearer`。不要把
真實 token 寫進 git 或 MCP 設定檔，client 範例用 `${env:API_TOKEN}`：

```bash
export API_TOKEN="$(openssl rand -hex 32)"
```

若這是新資料庫，先建立資料目錄並執行 migration：

```bash
mkdir -p data
uv run alembic upgrade head
```

若資料庫已由既有 CCAS 安裝建立，確認 `.env` 中的 `DATABASE_URL` 指向該資料庫，
並跳過 migration。相對路徑是以 `backend/` 為目前工作目錄解析；需要固定位置時，
請改成絕對路徑。

migration 只建立空的資料表。新資料庫接著必須依序執行下列三個 seed 命令（從
`backend/` 目錄執行；Docker entrypoint 每次啟動也是照這個順序跑），否則銀行設定
頁會顯示「尚未初始化銀行設定…」，Ingestion 也會以同樣提示失敗：

```bash
cd backend
uv run python -m ccas.tools.bank_configs --apply
uv run python -m ccas.tools.categories --apply
uv run python -m ccas.tools.seed_bank_settings
cd ..
```

1. `bank_configs --apply`：把 `config/banks.yaml` 與 `config/bank-code-registry.yaml`
   同步成 `bank_configs` 資料列。重跑安全（以 YAML 為準 upsert，不會產生重複列；
   YAML 有變更時會更新對應欄位）。
2. `categories --apply`：把 `config/categories.yaml` 的分類關鍵字同步成 `categories`
   資料列。重跑安全（只更新或移除來源為 `seed` 的列，使用者自行新增或修改的關鍵字
   不會被覆蓋）。
3. `seed_bank_settings`：為 `banks.yaml` 的每個銀行補上預設 `bank_settings`
   （啟用）。重跑安全（既有列不會被覆寫，保留你在 `/setup/banks` 做的修改）。

`scripts/setup.sh` 已執行前兩個命令；若曾跑過它，只需補第三個，重跑整組也無害。

捷徑：`./scripts/host-services.sh bootstrap` 會依同一順序執行這三個命令；任一命令
以非零狀態結束時，腳本會指名失敗的命令並以非零狀態結束。它不跑 migration，也不需要
service manager，可重複執行。

### 2. 啟動與設定 MCP client（首選 HTTP）

Grok／Cursor 家族請把 host 指到 URL，不要 spawn `ccas-mcp`。常駐用 supervisord
（systemd／launchd **不能**跑 `mcp-http`）：

```bash
cd /absolute/path/to/ccas
cd backend && uv sync --frozen --extra supervisor && cd ..
./scripts/host-services.sh --driver=supervisord install mcp-http
./scripts/host-services.sh --driver=supervisord smoke mcp-http
```

`install all` 在 supervisord 下也會安裝 `mcp-http`。沒有 supervisord 時，前景檢查：

```bash
uv run --directory /absolute/path/to/ccas/backend ccas-mcp-http
# 或：uv run --directory /absolute/path/to/ccas/backend python -m ccas.mcp.http
```

無 Bearer 打 `/mcp` 應為 HTTP 401。然後在 MCP client 寫入（不要填真實 token）：

```json
{
  "mcpServers": {
    "ccas": {
      "url": "http://127.0.0.1:8001/mcp",
      "headers": {
        "Authorization": "Bearer ${env:API_TOKEN}"
      }
    }
  }
}
```

若 host 需要顯式型別，加上 `"type": "streamable-http"`。完整片段與禁止事項見
[`mcp-installation.md`](mcp-installation.md)。

仍只能 spawn 子行程的 client，才用 stdio 後援：`uv run ccas-mcp`，command 為
`uv run --directory /absolute/path/to/ccas/backend ccas-mcp`。stdio 的 stdout
只允許 MCP JSON，診斷走 stderr。

### 3. 最小 smoke check

1. HTTP：無 Bearer 的 `http://127.0.0.1:8001/mcp` 回 401；有 token 的 client 能
   `tools/list`。
2. 第一個實際查詢呼叫 `get_payment_due`，它不需要參數，也不需要 Redis、REST API
   或 frontend。沒有帳單時，收到空的 `data` 或可理解的業務結果即可。
3. 再呼叫 `list_bills` 或 `pipeline_status`，確認 client 讀到的是目標資料庫。

每一個 request 都要等待前一個 response 後再送下一個。stdio 不要用「一次寫完
所有 JSON-RPC request 後立即關閉 stdin」；EOF race 可能只得到
`Connection closed`。

若 HTTP host 連得上但 stdio 顯示 `connected`／tools=6、`tools/call` 卻 `Not
connected`，改連 URL，不要再回收 PID 當主修法。仍走 stdio 時才依
[`mcp-installation.md`](mcp-installation.md) 回收 **stdio** PID（不要殺
`ccas-mcp-http`）。v0.8.2 的 datetime 為 UTC `Z`，不需要 database migration。

如果 tools discovery 失敗，先在 `backend/` 執行 `uv sync --frozen` 並確認 URL
或 command 路徑。若 discovery 成功但資料為空，檢查 `DATABASE_URL`、資料庫檔案
權限與目前工作目錄。

## 需要背景 pipeline 時的 Redis

MCP-only 不需要 Redis。worker 會從 Redis 取 RQ job，scheduler 會把週期性工作放
入同一個 queue；只有啟動這兩個程序時才需要在 host 管理 Redis。使用 loopback
連線並在 `.env` 設定：

```dotenv
REDIS_URL=redis://localhost:6379/0
```

### Linux（systemd）

Ubuntu/Debian 套件名稱通常是 `redis-server`：

```bash
sudo apt-get update
sudo apt-get install redis-server redis-tools
sudo systemctl enable --now redis-server
redis-cli ping
```

預期輸出是 `PONG`。若發行版使用不同 unit 名稱，查詢並啟動 `redis.service`：

```bash
systemctl list-unit-files '*redis*'
sudo systemctl enable --now redis
```

### macOS（Homebrew）

```bash
brew install redis
brew services start redis
redis-cli ping
```

預期輸出是 `PONG`。查看狀態：

```bash
brew services list | grep redis
```

`systemctl` 不存在於 macOS；不要用 Linux 的 systemd 指令管理 Homebrew Redis。

### Linux（無 systemd／policy-rc.d）

當 `systemctl` 不存在，或 `systemctl enable --now redis-server` 被 `policy-rc.d`
擋住時，不要改走 Docker。有兩條路：

1. 由 `recover --with-redis` 在 Redis 不通時於 supervisord 下啟動無密碼 loopback
   Redis（`ccas-redis`，資料目錄同下；詳見
   [`non-docker-host-services.md`](non-docker-host-services.md)）。
2. 手動以 loopback 上的 `redis-server --daemonize` 啟動。`--dir` 不要設成 `/tmp`，
   否則重開機會丟掉 RDB：

```bash
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/ccas/redis"
mkdir -p "$STATE"
redis-server --daemonize yes --bind 127.0.0.1 --port 6379 \
  --dir "$STATE" --dbfilename dump.rdb --logfile "$STATE/redis.log"
redis-cli ping
```

預期輸出是 `PONG`。此行程與 supervisord daemon 一樣不會在主機重開機後自動起來。
開機後建議直接執行：
`./scripts/host-services.sh --driver=supervisord recover all --with-redis`
（或自行 daemonize 後再執行不帶 `--with-redis` 的 `recover all`）。`cron @reboot`
與其他啟動 hook 範例見 [`non-docker-host-services.md`](non-docker-host-services.md)。

若 Redis 啟用密碼，將完整連線字串（例如
`redis://:password@localhost:6379/0`）同步寫入 `REDIS_URL`，不要只設定
`REDIS_PASSWORD`。

## 首次匯入與載入舊帳單

未指定年份與月份的首次匯入只載入最近 `INGEST_LOOKBACK_DAYS` 天（預設 120 天）。
要載入更早的帳單時，請每次指定一組 `--year` 和 `--month`，逐月執行 CLI。
在 repository 根目錄執行以下命令；它會先切到 `backend/` 再啟動 CLI：

```bash
cd backend
uv run python -m ccas.pipeline --year YYYY --month MM
```

可在 `.env` 設定 `INGEST_LOOKBACK_DAYS=0` 取消未指定月份時的日期限制。

## Frontend 的 Node、pnpm 與 Corepack

只有要在同一台 host 開發或提供 frontend 時才需要這一節。專案以 Node.js 26+
為標準；CI 與 Dockerfile 都使用 Node 26，Node 20 不在本專案支援範圍內。

```bash
node --version       # v26 或更新
npm install -g corepack   # Node 26 不再內建 Corepack
corepack --version
cd frontend
corepack enable --install-directory "$HOME/.local/bin"
export PATH="$HOME/.local/bin:$PATH"
corepack install
pnpm --version       # 應符合 package.json 的 pnpm@10.33.4
pnpm install --frozen-lockfile
```

若 `corepack enable` 回報無法寫入 `/usr/local/bin` 或其他 system directory，使用
上面的 `--install-directory "$HOME/.local/bin"`，並把該目錄加入 shell 的 PATH。
也可以改用 nvm、asdf 或 Homebrew 安裝使用者自己的 Node，再重試 `corepack enable`；
不要用 sudo 把專案依賴寫進系統 Node 目錄。

## Onboarding UI

登入頁與 Gmail 設定頁（`/login`、`/setup/gmail`、`/setup/secrets`）是 frontend
SPA 的路由。supervisord 管理的 API（`127.0.0.1:8000`，見
`scripts/host-service-runner.sh`）只提供 `/api/*`、健康檢查與 `/docs`，不提供 SPA；要用這些頁面，
必須另外在同一台 host 跑 frontend（Node／pnpm 準備見上一節）。

**frontend 不受 `host-services.sh` 或 supervisord 監督**：關掉終端機、重開機或
程序崩潰後不會自動重啟。至少用下列一種方式讓它持續執行：

```bash
# tmux（或 screen）：開一個 session 後在裡面執行 pnpm dev
tmux new -s ccas-frontend
cd frontend && pnpm dev

# 或 nohup 放背景
cd frontend && nohup pnpm dev > ../frontend-dev.log 2>&1 &
```

也可以改用 production build：`pnpm build` 產出 `frontend/dist/`，再由你自己的
static server 或 reverse proxy 提供，並需符合兩個條件：未命中檔案時回傳
`index.html`（SPA 路由），且把 `/api/` 轉送到 `http://127.0.0.1:8000`（參考
`frontend/nginx.conf` 的 `location /api/` 與 `location /`）。frontend 以相對路徑
`/api/...` 呼叫後端（`VITE_API_BASE` 預設為空），所以同源轉送不需額外設定。
此時 `PUBLIC_BASE_URL` 須設為該 static server 的 origin，Google Cloud 的 redirect URI
同步改為 `<origin>/setup/gmail/callback`，並遵守下一小節的三者一致規則。
該 static server 同樣要自行管理（systemd、tmux 等）；把它加進 supervisord 設定不在
本文範圍。

### 要開哪個 URL、要註冊哪個 redirect URI

`pnpm dev` 的 Vite dev server 監聽 `5173`，並把 `/api` 轉送到
`http://127.0.0.1:8000`（`VITE_API_PROXY_TARGET` 可覆寫，見 `frontend/README.md`）。
以預設 dev server 為例，在 `.env` 設定：

```bash
PUBLIC_BASE_URL=http://localhost:5173
```

重啟 `api` service 讓設定生效（`./scripts/host-services.sh --driver=supervisord restart api`），然後在
瀏覽器開 `http://localhost:5173/login`。此時要註冊到 Google Cloud Console
（Authorized redirect URIs）的 URI 是：

```text
http://localhost:5173/setup/gmail/callback
```

後端送給 Google 的 redirect URI 是 `PUBLIC_BASE_URL`（去掉尾端 `/`）加上固定路徑
`/setup/gmail/callback`（`backend/src/ccas/api/routers/setup/gmail.py`）；
`PUBLIC_BASE_URL` 未設定時預設為 `http://localhost:8080`，這與 dev server 的
`5173` 不同，所以非 Docker 安裝**必須**自行設定。Google 導回該 URI 後，SPA 的
callback 頁會把 `code`、`state` 轉發到 `/api/setup/gmail/callback`，由後端完成
token exchange，再導回 `/setup/gmail`。

三個值必須完全一致，包含 scheme、host 與 port：

1. Google Cloud Console 註冊的 redirect URI，
2. `.env` 的 `PUBLIC_BASE_URL` 加上 `/setup/gmail/callback`，
3. 你在瀏覽器網址列使用的 origin。

`127.0.0.1` 與 `localhost` 是不同的 origin，不會互相通用：用
`http://127.0.0.1:5173` 開頁面，卻把 `PUBLIC_BASE_URL` 設成
`http://localhost:5173`，Google 會收到 `localhost` 的 URI，授權後瀏覽器被導向
`localhost` origin，而該 origin 沒有登入 cookie，授權無法完成。

> 已知差異（追蹤於 [#131](https://github.com/hmj1026/ccas/issues/131)）：`/setup/gmail`
> 頁面顯示的 redirect URI 取自瀏覽器目前的 `window.location.origin`
> （`frontend/src/pages/setup/gmail.tsx`），不是後端的 `PUBLIC_BASE_URL`。兩者不一致時，
> 頁面顯示的值不代表後端實際送出的值；請以 `PUBLIC_BASE_URL` 為準註冊，並維持上述三者一致。

Gmail 憑證上傳與授權的操作步驟見 [`gmail-setup.md`](gmail-setup.md)。

### FRONTEND_ORIGINS

`FRONTEND_ORIGINS`（逗號分隔）是後端 CORS 允許的來源清單
（`backend/src/ccas/api/app.py`，並允許帶 cookie）。預設值為
`http://127.0.0.1:5173,http://localhost:5173`，涵蓋預設 dev server 的兩種寫法。
若你從其他 origin 開頁面（例如 production build 使用別的 port 或網域），把該
origin（scheme + host + port，無路徑）加進清單。該值為空時沒有任何來源被允許跨
origin 存取；frontend 與 `/api` 經同一個 origin 轉送時，瀏覽器不需要 CORS。

### 登入、API token 與 session cookie

登入頁只要求 API token，成功後後端核發名為 `ccas_session` 的 cookie
（`POST /api/auth/session`）。

- token 來源：`.env` 的 `API_TOKEN`（`Settings.api_token` 沒有預設值，未設定時
  後端無法啟動；產生方式見上文第 1 節的 `export API_TOKEN=...`）。若 `data/secrets/api-token`
  存在且非空，後端改用該檔內容（`api_token_path`，預設相對於 API 程序的工作目錄；
  supervisord 下是 `backend/`，即 `backend/data/secrets/api-token`），優先於
  `.env`。這個檔案由 Docker entrypoint 或 UI 的 token rotate 寫入；非 Docker 安裝
  只要沒執行過 rotate，就用 `.env` 的值。rotate 之後既有 session 立即失效。
- cookie 屬性：`HttpOnly`、`SameSite=Lax`、效期預設 43200 秒（12 小時）。
- `Secure` 旗標由 `API_COOKIE_SECURE` 決定，預設 `true`，代表 cookie 只會在 TLS
  連線送出。以純 `http://` 存取（例如上面的 `http://localhost:5173`）時，瀏覽器是否
  接受 Secure cookie 因瀏覽器而異；若登入後仍停在 `/login`，表示 cookie 沒有被送回，
  請在 `.env` 設 `API_COOKIE_SECURE=false` 並重啟 `api` service。
- 以 `https://` 對外時維持預設 `true`；`scripts/check-env.sh` 會在
  `PUBLIC_BASE_URL` 為 `https://` 卻顯式把 `API_COOKIE_SECURE` 設成非 `true` 時
  拒絕通過。

## 問題定位

| 症狀 | 先檢查 |
|---|---|
| `uv: command not found` | 安裝 uv，或把 uv 的安裝目錄加入 PATH。 |
| `API_TOKEN` 缺少 | 在 backend/ 的 shell export，或寫入本機 `.env`；不要提交 `.env`。HTTP MCP 需要此 token 當 Bearer。 |
| MCP client 顯示 JSON parse error | stdio：stdout 沒有 shell banner 或 debug print。HTTP：確認連的是 `/mcp` 而不是 REST。 |
| tools 顯示 connected 但 call 顯示 `Not connected` | Grok／Cursor 改連 loopback URL。stdio 才走 [`mcp-installation.md`](mcp-installation.md) 的 PID 回收（不要殺 `ccas-mcp-http`）。 |
| `mcp-http is only supported by supervisord` | 改 `--driver=supervisord`，或前景跑 `uv run ccas-mcp-http`。 |
| `pipeline_status` 回 `-32602`／`date-time` | 確認已是 v0.8.2+，走 MCP PID 回收；確認輸出 timestamp 帶 `Z`。 |
| tools 存在但查不到資料 | 確認 `DATABASE_URL`、資料庫檔案權限，以及 client 的 backend 路徑。 |
| worker/scheduler 連不上 queue | 確認 `REDIS_URL`、`redis-cli ping` 與 host service 狀態。 |
| macOS 沒有 `systemctl` | 使用 `brew services` 管理 Homebrew Redis。 |
| Linux `systemctl` 被擋或不存在 | 使用本文件「Linux（無 systemd／policy-rc.d）」的 `redis-server --daemonize`，或 `./scripts/host-services.sh --driver=supervisord recover all --with-redis`；不要改走 Docker。 |
| Corepack permission denied | 使用 `--install-directory "$HOME/.local/bin"` 並更新 PATH。 |

MCP 的 tools、資料投影與安全邊界仍以 [`mcp-installation.md`](mcp-installation.md)
為準；本文件只補充非 Docker host 的依賴與最小啟動路徑。需要常駐 worker、
scheduler、api 或 `mcp-http` 時，請看 [無 Docker 的 Host Services 維運](non-docker-host-services.md)。
