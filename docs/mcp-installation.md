# CCAS MCP 安裝與使用

本文件是 CCAS MCP 的安裝 SSOT。CCAS 提供兩個本機 adapter，共用
`create_server()` 與同一組預設唯讀能力（六個 tool，加上 resources／prompts／completions）：

1. **loopback Streamable HTTP**（Grok／Cursor 家族 host 首選）：常駐行程聽
   `http://127.0.0.1:8001/mcp`。
2. **stdio**（仍由 host spawn 子行程的 client 後援）：`ccas-mcp`／
   `python -m ccas.mcp`。

兩者預設只讀取 CCAS 的安全資料投影，不開放寫入工具，也不回傳密碼、OAuth token、
完整卡號或其他 secrets。若需啟用受控的 Gmail 授權查詢與單銀行 pipeline 觸發工具，
須明確設定 `MCP_ENABLE_OPERATIONS=true`（預設 `false`，詳見下方「選用維運工具」）。
券商對帳單工具另由 `MCP_ENABLE_INVESTMENTS` 控制（預設 `false`，詳見下方「選用券商對帳單工具」）。
除了 tools 之外，也提供唯讀的 resources、prompts 與 argument completions（見下方契約表）。

HTTP 只聽 loopback，**不是**遠端公開 MCP。Streamable HTTP
的 GET 可能用 SSE framing 推事件，那是現行 spec 的一部分，**不是**已 deprecated
的 HTTP+SSE（獨立 `/sse` + `/messages`）；本實作不掛後者。

## 目前契約

| 項目 | 實作 |
|---|---|
| stdio server | `ccas-mcp`（等同 `python -m ccas.mcp`） |
| HTTP server | `ccas-mcp-http`（等同 `python -m ccas.mcp.http`） |
| HTTP 入口 | `http://127.0.0.1:8001/mcp`（port 由 `MCP_HTTP_PORT` 覆寫） |
| HTTP bind | 預設 `MCP_HTTP_HOST=127.0.0.1`；非 loopback 在 `create_http_app()` fail-closed，不是 Settings validator（誤設 `0.0.0.0` 不得讓 worker／API 起不來） |
| HTTP 認證 | `Authorization: Bearer`，token 與 REST 的 `API_TOKEN`／`current_api_token()` 相同；**不接受** REST session cookie |
| 授權探索 | 不發布 RFC 9728 metadata 或 `resource_metadata` challenge；舊 `MCP_OAUTH_ISSUER_URL` 已棄用並忽略 |
| List 快取 | 五個靜態清單方法（`server/discover`、`tools/list`、`prompts/list`、`resources/list`、`resources/templates/list`）回傳 `ttlMs=300000`、`cacheScope=private`（SEP-2549）；`resources/read` 為即時資料，不帶快取提示 |
| 常駐 | supervisord capability `mcp-http`（比照 `api`）。systemd／launchd **不支援** |
| Release metadata | 與 `backend/src/ccas/__init__.py` 的 package metadata 同步；目前為 v0.23.1 |
| Transport | stdio（stdout 僅 MCP JSON）或官方 SDK Streamable HTTP；禁止 deprecated HTTP+SSE |
| Tools | 預設 6 個唯讀工具：`list_bills`、`get_bill`、`query_transactions`、`get_payment_due`、`budget_status`、`pipeline_status`（回應含選填的 `gmail_auth` 摘要，不含信箱，可看出「服務存活但授權失效」）；設 `MCP_ENABLE_OPERATIONS=true` 才額外暴露 `gmail_auth_status` 與 `trigger_bank_pipeline`；設 `MCP_ENABLE_INVESTMENTS=true` 才暴露券商對帳單工具 |
| Resources | `ccas://pipeline/status`、`ccas://payment-due`；template `ccas://bill/{bill_id}`（皆為 `application/json`） |
| Prompts | `reconcile_with_notion`、`monthly_budget_review`（參數 `month`，內文帶 ADR-0001 邊界） |
| Completions | 只補全 prompt 的 `month` 與 template 的 `bill_id`；MCP 的 `completion/complete` 不接受 tool reference，故 tool 參數無法補全 |
| 寫入 / 維運 | `AGENT_WRITE_ENABLED` 仍不會開放寫入工具。維運工具改由獨立的 `MCP_ENABLE_OPERATIONS` 控制（預設 `false`）。呼叫未啟用工具回傳 JSON-RPC `-32601`（`Tool not found`）且零副作用 |
| 依賴 | Python 3.14+、uv；`backend/pyproject.toml` 宣告 `mcp>=2.2.0,<3` |
| 時間欄位 | Agent DTO 的 datetime 以 UTC RFC3339 `Z` suffix 輸出；既有 SQLite naive value 視為 UTC |

需要了解安全邊界時，先讀 [`0001-agent-notion-trust-boundary.md`](adr/0001-agent-notion-trust-boundary.md)。

## 選用維運工具（`MCP_ENABLE_OPERATIONS`）

預設維持 `MCP_ENABLE_OPERATIONS=false`，不暴露維運工具；
`AGENT_WRITE_ENABLED` 語意不變，仍不會開放任何寫入工具。

僅在本機明確設定 `MCP_ENABLE_OPERATIONS=true` 時，`tools/list` 才會額外暴露兩個受控工具：

1. **`gmail_auth_status`**（`readOnlyHint=false`、`destructiveHint=false`、`idempotentHint=false`）
   - `verify: bool = false` 預設只讀本機加密 token 與 auth status sidecar，不連 Google。設為 `true` 時會主動驗證 refresh token，可能刷新本機憑證並更新錯誤紀錄，因此標記為非唯讀／非冪等。
   - 回傳：`data` 包含 `connected`、`credential_valid`、`email`、`granted_scopes`、`last_auth_error`、`last_auth_error_at`（UTC RFC3339 `Z`）。
   - 安全邊界：永不回傳 access token、refresh token、`client_secret` 或原始 Google 錯誤內容。

2. **`trigger_bank_pipeline`**（`readOnlyHint=false`、`destructiveHint=false`、`idempotentHint=false`）
   - 參數：
     - `bank_code`（必填）：單一銀行代碼，自動去除前後空白並轉大寫，須符合 `^[A-Z0-9_-]{1,32}$` 且存在於 `bank_configs`（不允許全銀行批次或未知銀行代碼）。`bank_code` 會限縮 `ingest` / `decrypt` / `parse` 階段；若階段範圍包含 `classify` / `notify`，兩者仍會對全庫待處理項目執行。
     - `from_stage` / `to_stage`（選填）：`ingest`、`decrypt`、`parse`、`classify`、`notify`，順序不可反轉。
     - `force`（選填，預設 `false`）、`year`（`2000..2099`）、`month`（`1..12`）。
     - `confirm`（預設 `false`）：**必須明確傳入 `confirm=true`**，否則回傳 `invalid_argument` 並拒絕執行、不寫入 `pipeline_runs`。
   - 行為：與 CLI (`python -m ccas.pipeline`) 共用 `ccas.pipeline.lifecycle.run_tracked_pipeline`，同步執行並寫入 `PipelineRun(triggered_by="mcp")`（同一時間只能有一個帳單處理執行：有執行中或排隊中的執行時回傳 `invalid_argument`，訊息帶該 run id，且不寫入 `pipeline_runs`），回傳遮罩後的 `data`（`run_id`、`bank_code`、`status`、`terminal_reason`、`total_seconds`、`stages`、`error_message`）。

HTTP adapter（`ccas-mcp-http`）維持 loopback-only 且預設唯讀；僅在明確設定 `MCP_ENABLE_OPERATIONS=true` 時才會在本機 loopback 暴露這兩個工具。依 [`ADR-0002`](adr/0002-remote-mcp-exposure.md) 決策 4，遠端暴露不得預設開啟維運工具或放寬 secrets 邊界。

## 選用券商對帳單工具（`MCP_ENABLE_INVESTMENTS`）

需先依[使用者操作手冊](user-guide.md#選用券商對帳單收取)設定券商對帳單收取。兩個開關決定可用的工具：

| `MCP_ENABLE_OPERATIONS` | `MCP_ENABLE_INVESTMENTS` | 工具數 | 額外工具 |
|---|---|---|---|
| `false` | `false` | 6 | 無 |
| `true` | `false` | 8 | 維運工具 |
| `false` | `true` | 8 | `list_investment_statements`、`get_investment_statement_text` |
| `true` | `true` | 11 | 以上全部，加上 `retry_investment_statement` |

- **`list_investment_statements`**（唯讀）：依 `source_code`、`status` 篩選並分頁，回傳狀態與遮罩後的主旨、檔名。
- **`get_investment_statement_text`**（唯讀）：以 `statement_id`、`offset`、`limit`（預設 20000，上限 50000 字元）分段讀取遮罩後的文字；`next_offset` 為 `null` 表示已到結尾。
- **`retry_investment_statement`**：以 `statement_id` 與 `confirm=true` 重新收取一份尚未匯出的對帳單，在 MCP 行程內同步執行。

遮罩範圍與限制見[使用者操作手冊](user-guide.md#遮罩)。姓名、投資金額與多數帳號不會遮罩，會送到 MCP client 使用的模型。
信用卡工具不會回傳投資資料。

> **警告：不要讓無人監督的代理同時使用兩個開關。** 主旨、檔名與對帳單文字來自外部信件，可能夾帶
> 誘導代理的指示。只開啟讀取工具時，這些指示仍可能影響代理使用其他 MCP server 的工具；兩個開關都
> 開啟時，還可能觸發收取與 pipeline。`confirm=true` 由代理自己填寫，不是人工確認。若兩者都要啟用，請在
> MCP client 設定 `trigger_bank_pipeline` 與 `retry_investment_statement` 每次都需人工核准。

變更開關後需重新啟動 MCP server。

## 方式 A：人員手動安裝（本機開發）

若 MCP client 所在主機不使用 Docker，先讀
[`無 Docker 的 Agent Host`](non-docker-agent-host.md)。該文件列出 MCP-only 的最小
依賴、資料庫準備、`get_payment_due` smoke check，以及 worker/scheduler 才需要的
Redis host service。`install mcp-http` **不需要** Redis。

1. 取得程式碼並安裝 backend 依賴：

   ```bash
   git clone https://github.com/hmj1026/ccas.git
   cd ccas/backend
   uv sync
   cp ../.env.example ../.env
   export API_TOKEN="$(openssl rand -hex 32)"
   ```

   直接以 `uv` 啟動時，`API_TOKEN` 必須存在於環境或 `.env`；Docker entrypoint
   才會在未設定時自動產生 token。上述 token 僅供本機啟動檢查，請勿貼到對話或提交。
   HTTP MCP 用同一個 token 當 Bearer；git 範例只寫 `${env:API_TOKEN}` 插值。

### 首選：loopback Streamable HTTP（Grok／Cursor 家族）

2. 常駐 HTTP adapter。supervisord 是唯一支援 `mcp-http` 的 driver（與 `api` 相同）；
   systemd／launchd 會在選此 target 時失敗：

   ```bash
   cd /absolute/path/to/ccas
   cd backend && uv sync --frozen --extra supervisor && cd ..
   ./scripts/host-services.sh --driver=supervisord install mcp-http
   ./scripts/host-services.sh --driver=supervisord smoke mcp-http
   ```

   `install all` 在 supervisord 下也會一併安裝 `mcp-http`。Runner 實際執行：

   ```text
   uvicorn ccas.mcp.http:create_http_app --factory --host 127.0.0.1 --port <mcp_http_port>
   ```

   不要用 systemd／launchd 跑 MCP HTTP。前景檢查（不經 host-services）可用：

   ```bash
   uv run --directory /absolute/path/to/ccas/backend ccas-mcp-http
   # 或：uv run --directory /absolute/path/to/ccas/backend python -m ccas.mcp.http
   ```

   smoke 預期：對 `/mcp` **不帶** Bearer 得到 HTTP **401**。

   ```bash
   curl -s -o /dev/null -w '%{http_code}' \
     -H 'Accept: application/json, text/event-stream' \
     http://127.0.0.1:8001/mcp
   ```

3. 將 MCP client 設為 URL，不要把真實 token 寫進 git 或對話。Cursor／Grok 家族
   常見片段（把插值交給 host；本機 `.env` 已有 `API_TOKEN`）：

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

   若該 host 需要顯式 transport 型別，加上 `"type": "streamable-http"`（其餘欄位相同）。
   不要填 `0.0.0.0`、不要用遠端 URL、不要改掛 deprecated `/sse`。

4. 驗證：在 MCP client 中列出 tools，預設應看到上述六個名稱；再依序等待 response 後呼叫
   `get_payment_due`、`pipeline_status` 或 `list_bills`。Agent datetime 欄位應使用
   `Z` suffix。若沒有資料，先依
   [`install-quickstart.md`](install-quickstart.md) 啟動 CCAS 並完成登入。

### 後援：stdio（host 仍 spawn 子行程時）

若 client 不能連 loopback URL，才改用 stdio。確認 server 可以啟動。這是長駐的
stdio 程序，啟動後不會顯示互動提示；按 `Ctrl-C` 結束：

```bash
   uv run --directory /absolute/path/to/ccas/backend ccas-mcp
```

將 MCP client 的 server command 設為下列形式，並把路徑換成絕對路徑：

```json
{
  "mcpServers": {
    "ccas": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/ccas/backend", "ccas-mcp"]
    }
  }
}
```

MCP client 應直接啟動這個 command，不要把 stdout 導向 log 或加入 shell echo。
若 client 不支援 `--directory`，改用 `cwd=/absolute/path/to/ccas/backend`，command
為 `uv run ccas-mcp`。stdio 不要求 Bearer。

## 方式 B：委託 AI 安裝

可將下列委託內容貼給具備本機 terminal 與 MCP 設定權限的 AI coding agent：

> 請在 `/absolute/path/to/ccas` 安裝 CCAS MCP。先讀 `docs/mcp-installation.md`、
> `backend/pyproject.toml` 與 `.mcp.json`。Grok／Cursor 家族 host 請用 loopback
> Streamable HTTP：`url: http://127.0.0.1:8001/mcp` 加上
> `Authorization: Bearer ${env:API_TOKEN}`（可選 `type: "streamable-http"`），
> 並以 `./scripts/host-services.sh --driver=supervisord install mcp-http` 常駐
> （systemd／launchd 不支援）。stdio `command: ccas-mcp` 只在該 host 仍必須 spawn
> 子行程時使用。不要把真實 token 寫進 git 或對話；不要掛 deprecated HTTP+SSE
> （`/sse` + `/messages`）；不要把 bind 改成 `0.0.0.0` 或遠端 URL；不要新增寫入
> 工具。執行 `cd backend && uv sync`，確認無 Bearer 時 `GET /mcp` 為 HTTP 401，
> 然後依我指定的 MCP client 寫入其使用者設定。設定完成後列出實際修改的檔案、
> 連線方式（URL 或 stdio command）、六個 tools，以及測試結果；若缺少權限或
> client 名稱，停在可恢復的步驟並提出一個明確問題。

AI 執行時必須遵守：

- 先確認目標 client（Claude Desktop、Codex、Gemini CLI、Grok／Cursor 或其他）與
  設定檔位置，再寫入設定。能填 URL 的 host 優先 HTTP；stdio 是後援。
- 使用絕對 repository path；不要建立跨 repository symlink，也不要把 `.env`、token、
  credentials 或 MCP 設定中的秘密貼到對話或 commit。headers 只用
  `${env:API_TOKEN}` 插值。
- 設定前備份既有 client config；只新增 `mcpServers.ccas`，保留其他 server。
- HTTP 路徑：`install mcp-http`（或前景 `uv run ccas-mcp-http`）後做 401 smoke 與
  client 的 tool discovery。stdio 路徑：執行一次 `uv run ccas-mcp` 啟動檢查。
  失敗時保留錯誤輸出（遮罩秘密）並停止，不要反覆重試或刪除使用者設定。

若 AI 沒有本機寫檔或執行權限，請改用方式 A；AI 只能產生設定片段，不能代替使用者
在 GUI 中授權或輸入秘密。

## 專案內 GitNexus MCP

本 repository 的 [`.mcp.json`](../.mcp.json) 已提供 GitNexus server，供代理進行程式碼
探索與 impact analysis。它與 CCAS 業務 MCP 是兩個不同 server：

- `gitnexus`：程式碼知識圖譜，command 為 `npx -y gitnexus@1.6.12 mcp`。
- `ccas`：業務資料唯讀查詢。`.mcp.json` 已登錄 loopback HTTP 條目
  （`http://127.0.0.1:8001/mcp` + `Authorization: Bearer ${API_TOKEN}`），需要
  `ccas-mcp-http` 已常駐且環境有 `API_TOKEN`；stdio 後援為 `uv run ... ccas-mcp`。
  **`.mcp.json` 只放插值，永遠不要提交真實 token。**

不要以其中一個取代另一個。本機 loopback Streamable HTTP 已是支援的業務 MCP
通道；不要把任一個 server 改成**遠端**（非 loopback）HTTP endpoint。遠端連線的
Origin／token／scope 設計見
[`0002-remote-mcp-exposure.md`](adr/0002-remote-mcp-exposure.md)，該 ADR 目前為
**Proposed**，未被 Accept 前不得依其實作。

## 靜態 Bearer 與升級影響

HTTP 只接受與 REST 相同來源的靜態 Bearer；缺少或無效 token 回 401，
`WWW-Authenticate` 為 `Bearer`。OAuth protected resource metadata 一律 404，
challenge 不帶 `resource_metadata`。舊 `MCP_OAUTH_ISSUER_URL` 保留但忽略，
非空時 HTTP app 啟動向 stderr 輸出固定棄用警告，不回顯設定值；無效 URL 也不阻止啟動。
外部 OAuth verifier 與遠端暴露不在本次支援範圍。

CLI 業務錯誤改為最小公開欄位 `code`、安全的 `message`，必要時 `needs_human`，
並以非零退出碼結束。不再回傳內部 `data`，包括 pipeline 重試耗盡的完整執行 payload；
依賴舊錯誤 data 的 client 需調整。MCP 保留 tool error 與 protocol error 的分層。

指定帳單月份的預算評估可使用 `ccas-agent budget-status --month 2026-03`，
MCP `budget_status` 同樣接受 `month`。結果的 `assessment.period_year_month` 為指定月份，
`budget_basis=current_settings` 表示使用目前預算設定，消費按帳單月份歸屬，並非歷史快照。
若同時指定 `--include-current-period`，`current_period` 仍獨立表示本月；未指定月份時
不輸出 `assessment`，保留原 payload。Prompt 嚴格接受有效 `YYYY-MM`，不解析自然語言。

官方 Python SDK 2.2.0 驗收範圍是現行 `2026-07-28` 協定的 stdio 與真實 loopback HTTP，
涵蓋六個 tools、resources、templates、prompts、completions 與 CLI 業務資料一致性。
HTTP 為逐請求無 session 協定；中斷後重新建立 SDK transport、重新帶 Bearer 完成 discovery
與查詢。此證據不代表第三方 host 相容性或 legacy 握手支援。

## 排錯

先區分 HTTP 與 stdio。Grok／Cursor 家族 host 應連 URL；升級後重裝 `mcp-http` 即載入
新碼，不必先殺 stdio PID。

| 可觀察結果 | 意義 |
|---|---|
| 無 Bearer 的 `/mcp` 回 HTTP 401 | smoke **PASS**（認證閘門活著） |
| 無 Bearer 卻 200／不是 401 | smoke **FAIL**；不要把 host 指過去 |
| HTTP transport 中斷 | 現行協定無 MCP session；重新建立 SDK transport，帶 Bearer 完成 discovery 與查詢 |
| stdio `Not connected` 且 wire 無 JSON-RPC | host stale session；見下方 stdio 節 |

### 升級後改連 loopback HTTP

1. 若使用 host services：`./scripts/host-services.sh --driver=supervisord install mcp-http`
   （或 `install all`），再 `smoke mcp-http`（無 Bearer → 401）。
2. 將 host 設定改成 `url: http://127.0.0.1:8001/mcp` +
   `Authorization: Bearer ${env:API_TOKEN}`。
3. 依序等待 response：`tools/list` → `get_payment_due` → `pipeline_status`。
   `pipeline_status` 的 timestamp 須帶 UTC `Z`。
4. 可選：停掉舊的 stdio 子行程（見下一節）。HTTP 路徑不依賴那些 PID。

### 升級後 MCP 子行程殘留（stdio 後援）

stdio server 由 Agent host 建立子行程。`Restart`／`Add` 之後 host 可能仍顯示
connected，但實際連到升級前啟動的 `ccas-mcp` 或 logging wrapper。此時
`pipeline_status` 仍可能回舊的 `-32602 date-time`，即使 checkout 已是 v0.8.2+。

當磁碟上 `backend/src/ccas/__init__.py` 的 `__version__` 與行程啟動時不同時，
每個成功的 `tools/call` 結果（stdio 與 loopback HTTP 皆適用）會在原本的 JSON
text block 之外追加第二個 text block，內容為：

```text
CCAS on disk is version {installed}, but this MCP server process is still running {startup}. Restart or reconnect the CCAS MCP server in your client to load the new version.
```

`structured_content`、第一個 text block 與錯誤結果維持不變；server 也會在首次
偵測到不一致時向 stderr 記一行 warning（`MCP server version mismatch: ...`），
不會寫入 stdout。此外，`./scripts/host-services.sh smoke` 會以 `ps -ww` 檢查並
列出在 `backend/src/ccas/__init__.py` 上次修改（升級）之前啟動的 stdio MCP 程序
（`stale stdio MCP process: pid=...`），不會停止這些程序，也不會改變 `smoke` 的
結束碼（macOS 的 `ps` 不支援 `etimes`，`ps` 不存在或不支援 `etimes` 時會印出 skipped 訊息並略過）。

單靠 Restart **不能**保證載入新碼。每次 CCAS 升級後若仍用 stdio、或懷疑 session
殘留時：

1. 若本次有升 CCAS 且使用 host services，先重裝並 smoke，見
   [`non-docker-host-services.md`](non-docker-host-services.md)。
2. 確認殘留行程：

   ```bash
   pgrep -af 'ccas-mcp-logging-wrapper|ccas-mcp'
   ```

   清單裡的 `ccas-mcp-http` 是 supervisord 常駐 HTTP adapter，**不要**停它。

3. 只停 stdio／logging-wrapper（會中斷目前所有 `ccas-mcp` session）。
   `pkill -f ccas-mcp` 會連 `ccas-mcp-http` 一起殺掉，不要用那條：

   ```bash
   pkill -f 'ccas-mcp-logging-wrapper' || true
   pgrep -af 'ccas-mcp' | grep -v 'ccas-mcp-http'
   # 對上列剩餘的 stdio PID 再 kill
   ```

4. 在 host 端 Restart 或重新 Add MCP server。command 維持：

   ```text
   uv run --directory /absolute/path/to/ccas/backend ccas-mcp
   ```

5. 依序等待 response：`tools/list` → `get_payment_due` → `pipeline_status`。
   `pipeline_status` 的 timestamp 須帶 UTC `Z`。

區分兩種失敗：

- `tools/call` 在數毫秒內失敗，且 server／wrapper log **沒有**對應 JSON-RPC
  request：host stale session 或 routing，見下一節。
- server wire log **有** `tools/call` 與 response，但 host 回 `-32602` 並指出
  `date-time`：舊行程或未升級的 DTO，見「date-time validation」一節。

### stdio session 顯示 connected 但 tools/call 顯示 `Not connected`

若 client 顯示 server 已 connected 且能列出 6 個 tools，但呼叫在數毫秒內回報
`Not connected`，而 server／wrapper log 沒有收到對應 JSON-RPC `tools/call`，這是
host 的 stale session 或 routing lifecycle 症狀，不是 CCAS query handler 的資料錯誤。

Grok／Cursor 家族請改連 loopback URL（見「首選」），不要再 spawn stdio。若必須留在
stdio：先做上一節的 PID 回收，再於 host 端移除或停止目前的 `ccas` MCP entry，重新
Add／Restart，執行 `tools/list` 後再逐次等待 response 呼叫 `get_payment_due`。

若新 session 的 server wire log 已收到 `tools/call` 且回傳 result，請將 host connector
的原始錯誤提交給該 host 的維護者；CCAS 端不需以 Redis、API 或 systemd 解法處理
這個 pre-roundtrip failure。

### `pipeline_status` 顯示 `-32602` 與 `date-time` validation

這表示 host 已收到 server response，但嚴格驗證 structured output 時拒絕沒有 timezone
offset 的 datetime。v0.8.2 會把 Agent datetime 統一輸出為 UTC `Z`，不需要資料庫
migration。若 checkout 已是 v0.8.2+ 仍出現此錯：HTTP 路徑重裝 `mcp-http`；stdio
路徑走「升級後 MCP 子行程殘留」，不要只 Restart。

### timeout smoke test 與實際 tool call

`timeout 3 uv run ccas-mcp` 只確認 stdio 長駐程序可以啟動，不會驗證 `tools/call`。
HTTP 路徑請用無 Bearer 的 `/mcp` → 401。若一次把多個 JSON-RPC request 寫入 stdio
stdin 後立即關閉 stdin，server 可能在 pending request 完成前收到 EOF，產生
`Connection closed`；完整驗證必須逐次寫入 request、等待 response，並保持 stdin
開啟直到最後一個 response 收到。

| 症狀 | 檢查 |
|---|---|
| `uv: command not found` | 安裝 uv，或改用已安裝的 Python/venv；不要直接使用系統 Python 猜測依賴。 |
| 找不到 `ccas-mcp`／`ccas-mcp-http` | 確認 command 的 `--directory` 指向 `ccas/backend`，並重新執行 `uv sync`。 |
| `mcp-http is only supported by supervisord` | 改 `--driver=supervisord`；不要用 systemd／launchd 跑 MCP HTTP。 |
| 無 Bearer 的 `/mcp` 不是 401 | HTTP adapter 未起來或聽錯 port；檢查 `MCP_HTTP_PORT` 與 supervisord log。 |
| client 顯示 JSON parse error（stdio） | 確認 stdout 沒有 shell banner、debug print 或 log。 |
| Restart 後仍跑舊碼或 `date-time` 錯 | 留意工具結果追加的 `CCAS on disk is version ...` 提示、stderr 的 `MCP server version mismatch` 警告，以及 `host-services.sh smoke` 列出的 `stale stdio MCP process: pid=...`。HTTP：重裝 `mcp-http`。stdio：殺殘留 PID 再重接。 |
| tools 存在但查不到資料 | 啟動 CCAS backend、確認 data path 與登入狀態，再呼叫 `pipeline_status`。 |
| 需要寫入或同步 Notion | 目前契約不支援；遵守 ADR 的信任邊界，另行提出變更與授權設計。 |
| 需要遠端（非 loopback）MCP | 後續 ADR；不要把 `MCP_HTTP_HOST` 設成 `0.0.0.0`。 |
