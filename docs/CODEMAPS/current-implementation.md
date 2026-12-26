<!-- Verified: 2026-10-01 | Sources: source tree, tests, compose files, GitNexus -->

# 目前實作總覽（As-built）

本文件描述目前程式碼實際提供的行為，作為後續功能規劃與文件維護的入口。需求意圖請看 `openspec/specs/`；部署操作請看 `docs/deployment-guide.md` 與 `docs/RUNBOOK.md`。

> 文件界線：本文件記錄 runtime 的 as-built 行為；`openspec/specs/` 記錄需求與
> 已接受的設計，可能保留歷史命名。規劃新變更時，先將相關 spec 與 source、tests
> 對照；若契約不同，先確認要延續 runtime 或修正 spec，再建立下一個 change。

## 1. 系統責任分布

CCAS 是一個以 SQLite 為資料來源、以 Redis/RQ 執行非同步工作、由 React 前端與 Telegram 提供讀取入口的信用卡帳單自動化系統。

```text
                         ┌──────────────────────┐
                         │   React SPA / 瀏覽器   │
                         │  login、dashboard、設定 │
                         └──────────┬───────────┘
                                    │ HTTP + session cookie
                                    v
┌─────────────┐   ┌─────────────┐  ┌──────────────────────┐
│ Gmail API   │──>│             │  │ FastAPI backend      │
└─────────────┘   │             │  │ /api、health、setup │
┌─────────────┐   │  Ingestor   │  └──────────┬───────────┘
│ 銀行網銀     │──>│             │             │ enqueue / query
│ 目前 FUBON   │   └──────┬──────┘             v
└─────────────┘          │             ┌─────────────┐
                         v             │ Redis / RQ  │
                  staged attachment   └──────┬──────┘
                                               v
                                      ┌─────────────────┐
                                      │ RQ worker       │
                                      │ 五階段 pipeline │
                                      └────────┬────────┘
                                               │
                  ┌────────────────────────────┼────────────────────────────┐
                  v                            v                            v
             SQLite DB                  staged PDF files             Telegram API
       Bill / Transaction / rules       /data/staging                 push / bot
```

### Runtime entry points

| Runtime | 入口 | 責任 |
|---|---|---|
| Backend | `ccas.api.app:create_app` | FastAPI、認證、業務 API、setup API、health/readiness |
| Worker | `ccas.pipeline.worker:run_pipeline_sync` | RQ 同步工作入口，建立 async session，執行 pipeline 並持久化 run 終態 |
| Pipeline CLI | `python -m ccas.pipeline` | 直接執行 pipeline；使用 `NoopProgressReporter`，不建立 `pipeline_runs` |
| Scheduler | `python -m ccas.scheduler` | 每日觸發 pipeline、付款提醒、預算評估；每 30 秒寫 heartbeat |
| Telegram bot | `python -m ccas.bot` | long polling、白名單指令、查詢與標記帳單已繳 |
| Agent CLI | `ccas-agent` / `python -m ccas.cli` | 唯讀 agent 查詢，JSON/table 輸出；本機 `reclassify-transactions` 預設預覽轉換筆數，僅 `--apply` 寫入 |
| Agent MCP | `ccas-mcp` / `python -m ccas.mcp` 與 `ccas-mcp-http` / `python -m ccas.mcp.http` | stdio 與 loopback Streamable HTTP 共用 create_server()；HTTP 綁 127.0.0.1:8001 /mcp；serverInfo version 與 package metadata 同步；能力面為 6 個唯讀 tool + resources（`ccas://pipeline/status`、`ccas://payment-due`、template `ccas://bill/{bill_id}`）+ 2 個 prompt + argument completions |
| Frontend | Vite dev / Nginx production | React Router、React Query、頁面與設定中心 |

Docker Compose 將 backend、worker、scheduler、bot、frontend、redis 分開執行；production pull-only compose 另外以 proxy 統一對外暴露入口。

Scheduler 的固定工作為：每日 00:00 觸發 pipeline、每日 02:00 評估預算、每日
09:00 發送付款提醒；另有每 30 秒更新一次的 heartbeat。每日工作允許最多延遲
一小時執行，單一工作不允許重疊；heartbeat 的 misfire grace 為 15 秒。

## 2. 主要資料流程

```text
帳單來源
  └─> ingest：找郵件／網銀連結、下載 PDF、寫入 staged_attachments
        └─> decrypt：解析銀行密碼，必要時產生解密檔
              └─> parse：選擇銀行 parser，產生 Bill + Transaction
                    └─> classify：套用手動覆寫保護、使用者規則、內建關鍵字
                          └─> notify：對尚未通知的 Bill 與解析失敗附件發 Telegram
```

`run_pipeline()` 固定依序執行 `ingest → decrypt → parse → classify → notify`。每個 stage 以獨立 job 負責自己的資料查詢、逐項處理與摘要，orchestrator 只負責順序、stage 範圍、錯誤隔離與摘要彙整。

### Pipeline stage 契約

| Stage | 輸入與主要行為 | 成功結果 | 失敗／重試語意 | 主要實作 |
|---|---|---|---|---|
| ingest | 查詢啟用銀行；搜尋 Gmail PDF 或符合條件的 FUBON web-fetch 郵件；以 message/part 去重後下載，檔案仍是銀行寄來的原貌 | `staged_attachments.status=staged` | decrypt 前附件留在 staging；`decrypt_failed` 附件仍維持原貌；單附件失敗記為 `failed`；失效 serial key 記為 `fetch_expired`；FUBON 雙憑證皆未設定時記為可重試的 `fetch_credentials_missing`，每銀行每次執行最多警告一次；每項目提交 | `ingestor/job.py`, `gmail_client.py`, `fetcher/` |
| decrypt | 取 `staged` 附件，依銀行解析 DB 密碼與 env fallback；不論來源 PDF 是否有銀行密碼，解密結果都以 `master.key` Fernet 加密後原子寫回 staging | `decrypted`（staging 內是 Fernet 密文） | 單附件失敗記為 `decrypt_failed`；每銀行只解析一次密碼，逐項提交 | `decryptor/job.py`, `decrypt.py`, `password.py`, `storage/statement_pdfs.py` |
| parse | 取 `decrypted` 附件；於記憶體解密 legacy 明文或 Fernet 密文，再依 bank code 與 active parser version 嘗試候選 parser；必要時使用 OCR | 建立 `Bill` 與 `Transaction`，附件成為 `parsed` | master.key 不匹配會以明確錯誤記為 `parse_failed`；其他單附件失敗亦記為 `parse_failed`；零額歷史帳單為 `parse_skipped`；OCR 暫存影像與文字會寫入系統 temp，程序遭強制終止時可能殘留；單項提交；`force` 可刪除同銀行同月份舊 Bill 重建 | `parser/intake.py`, `parser/registry.py`, `parser/banks/*_vN.py` |
| classify | 取未分類交易；保留手動覆寫；依 user rules 再走內建 keyword engine | 寫入 category；回傳 user/engine/default 統計 | 整批寫入為 all-or-nothing；flush/commit 失敗會 rollback 並使 stage 失敗 | `classifier/job.py`, `engine.py`, `user_rules.py` |
| notify | 查詢 `is_notified=false` 的 Bill 與 `parse_failed` 且尚未確認或認領的附件；經 `Outbox` 持久認領後投遞 | 成功後設 `Bill.is_notified=true`；解析失敗合併一則訊息並設 `failure_notified_at` | 缺 Telegram 設定時跳過；明確拒絕可重試，結果未確認時保留認領供查核 | `bot/job.py`, `outbox.py` |

每個 stage crash 都會被 `_run_stage()` 轉為 `StageSummary`，後續 stage 仍會執行。ingest/decrypt/parse 的已提交項目會保留；RQ job 若達到重試上限，worker 會把仍處於 `staged` 或 `decrypted` 的項目標為 `manual_review_needed`。

PDF at-rest 加密只從 decrypt stage 成功後開始：Ingestion 到 decrypt 前的附件仍在磁碟上保持銀行寄來的原貌（通常有銀行密碼，有時未加密），`decrypt_failed` 附件亦同。FUBON manual-staging fallback 移入 `staging/FUBON/` 的檔案，在下一次 converter 執行前仍保持放入時的狀態。OCR 由 `parser/ocr.py` 和 `banks/ctbc_v1.py` 呼叫 pytesseract；它會在系統 temp 寫入頁面影像與辨識文字，正常結束後清除，但程序被強制終止時可能殘留。操作人員可把服務的系統 temp 設為 tmpfs。Converter 會列出但不刪除舊版留下的 dot-prefixed `*.tmp` staging 檔，因為可能含有明文 PDF。沒有 `master.key` 的備份不會讀取已通過 decrypt stage 的 PDF，但仍可能含有前述未保護的 Statement attachment。資料庫本身不加密，解析後的 Bills 與 Transactions 仍以明文存放。

## 3. Pipeline 執行生命週期

### API / Scheduler 路徑

1. API router 與 scheduler 呼叫共用 `pipeline.submission.submit_pipeline()`，先提交 `PipelineRun(status=queued)`。
2. `RqPipelineQueue` 集中 worker 參數、retry、timeout 與 failure callback；入列後由 submission module 回填 job id。入列失敗先寫入 `failed/enqueue_failure`，再由入口轉成 HTTP 503 或重新拋出原始 queue exception。資料庫寫入失敗不冒充入列失敗；scheduler 在成功與失敗時均釋放 engine。
3. worker 以 `DbLifecycleStore` 將 run 標為 `running`。
4. `run_pipeline_sync` 在組裝點注入 `run_notify_job`，呼叫與 bot 解耦的 `run_pipeline()`。
5. `DbProgressReporter` 以短生命週期 session 寫入目前 stage 與 `stage_summary`；item progress 以 250ms 節流，stage finish 立即 flush 並對 SQLite lock 重試三次。
6. `RunLifecycle` 根據 stage errors 與 classify rollback 判定 `succeeded` 或 `failed`，再由 `DbLifecycleStore` 寫回終態。
7. `/operations` 前端輪詢 `/api/pipeline/runs/{run_id}` 讀取同一筆 `PipelineRun`。

### CLI 路徑

CLI 直接在同一個 async process 中呼叫 orchestrator，輸出 JSON summary。它不寫 `pipeline_runs`，也不使用 DB progress reporter；這保留了手動重跑與 scheduler 以外的簡單執行路徑。

### `PipelineRun` 狀態

`queued → running → succeeded | failed`；`cancelled` 目前只保留資料模型值，沒有 cancel API。資料階段（ingest/decrypt/parse）有錯誤或 classify 整批 rollback 時為 failed；notify 是盡力而為通道，單筆 Telegram 失敗不會把已完整持久化的資料 run 標成 failed。

## 4. Parser 與來源擴充點

Parser 對外只需要 `BankParser.can_parse()` 與 `BankParser.parse()`，接收唯讀的 `StatementPages` 並回傳與 ORM 無關的 `ParseResult`。`parser/pages.py` 提供 `StatementPage` protocol、頁面序列 `StatementPages`、`open_statement_pages()` pdfplumber adapter，以及把 `images` 內嵌 1-bit image mask 解成原尺寸點陣圖的 `image_mask_bitmap()`；intake 每份 PDF 只開啟一次，並讓所有候選 parser 共用同一份 pages。`parser/pages.py` 是 `ccas` production package 中唯一可 import `pdfplumber` 的 module。`parser/banks/__init__.py` 會自動探索符合 `{bank}_v{N}.py` 的模組並註冊至 registry，目前有 7 個 v1 parser：CTBC、E.SUN、Taishin、UBOT、Cathay、SinoPac、Fubon。各 parser 只辨識欄位與日期格式；省略年份的交易日／入帳日依帳單月份補年（晚於帳單月份即屬前一年；E.SUN 的帳單月份於次月結帳，改取不晚於結帳日的最近一年，無結帳日時以次月月底為上限）、民國年轉換與曆日有效性集中在 `parser/dates.py`。

解析流程會先依 `bank_configs.active_parser_version` 排候選，再以 `can_parse()` 判斷格式，成功後才建立資料庫資料。每筆 PDF 的同步解析工作放入 thread，並受 `PDF_PARSE_TIMEOUT_SECONDS` 保護；逾時會標成 `parse_failed`，worker 可繼續下一筆。

`assess_parse_result()`（`parser/result.py`）是唯一的候選品質評估入口，由 `candidate_gate.evaluate_candidate()` 呼叫：一次完成銀行專屬檢查、未符合明細列提示、必要欄位、交叉檢查與方法規則（無明細的 OCR 摘要信心上限 0.95；LLM 自評未過即拒絕），並回傳 `acceptable`。每筆待審原因為 `QualityFinding(reason, blocking)`，存於 `ParseResult.findings`；`review_reasons` 只是其文字。通用 OCR 摘要（`parse_ocr_text`）缺帳單月份、應繳總額或繳費截止日任一項時不產生候選。Rules 路徑先套用銀行專屬品質檢查，再完成必要欄位、日期與卡號末四碼檢查；有摘要勾稽資料時，使用帳單摘要等式檢查摘要自洽、非繳款明細完整度及可辨識的繳款列，即使沒有交易也會執行。Rules 結果沒有摘要時，有交易會附非阻擋的待審原因且不降低信心；零筆交易但應繳總額非零會阻擋並進入 OCR fallback。OCR 與 LLM 結果沒有摘要時，仍只在有交易時檢查消費交易加總。每筆交易寫入時依帳單銀行、商家與金額判定 `Transaction.kind`；帳單繳款列與分期本金仍保留在 `Transaction`。寫入前若該銀行有符合解析商家文字的商家名稱更正（`merchant_corrections`，完全相等比對，佔位文字「商家名稱無法辨識」除外），`merchant` 寫入更正後的名稱、`parsed_merchant` 保留解析商家文字，`kind` 依更正後的名稱判定；品質檢查與摘要勾稽仍使用解析商家文字（ADR-0006）。force 重解析會再次套用。force 重解析刪除並重建帳單與交易前，會先記下提醒設定、已繳狀態、已通知狀態與已確認送出的通知及提醒紀錄（後三者在應繳總額與到期日都沒變時才沿用，避免重複通知；投遞中的認領不沿用）與每筆交易的手動編輯（手動分類覆寫、備註、標籤、商家別名），重建後寫回；交易以交易日與金額對應，同日同金額的多筆先比對解析商家文字、其餘在兩邊筆數相同時依帳單順序對應；仍未對應的列再以月日與金額依同樣規則對應一次（年份可能因 parser 修正而改變，#286），最後對不到的手動編輯不保留並記錄警告（`ccas.parser.manual_edits`）。

Ingestor 同時支援兩種帳單來源：一般 Gmail MIME PDF attachment，以及從 Gmail HTML 內連結觸發的 web-fetch。web-fetch 目前實作 FUBON，透過 fetcher registry、銀行登入憑證、captcha OCR／可選 LLM fallback 取得 PDF；來源記錄在 `staged_attachments.source_type`。

兩種來源共用 `ingestor.lifecycle` 的逐筆持久化：去重、舊資料 part-id 回填、取得
PDF、原子寫檔、更新紀錄及 commit；只有提交成功才清理被取代的舊檔。持久化
失敗會 rollback 並計入失敗，清理失敗則只保留無參照檔案。批次開始前先保存
銀行代碼與搜尋條件的普通值，避免 rollback 後讀取過期 ORM 欄位而中斷後續項目。
進度回報仍由批次處理，回報失敗不回滾已提交資料；檔案與 SQLite 不具共同原子性。

## 5. Domain data 與持久化

SQLite 使用 SQLAlchemy async session、WAL、`synchronous=NORMAL`、每連線 `busy_timeout=30000` 與 foreign keys。`updated_at` 由 SQLite trigger 補足 Core-style bulk UPDATE 不會觸發 ORM `onupdate` 的情況。

```text
Bill 1──* Transaction
Bill 1──* PaymentReminder      （發送去重／歷史）
Bill 1──1 ReminderSetting      （提醒策略覆寫）
Budget 1──* BudgetAlert
Category 1──* classification_rules
PipelineRun                  （獨立執行歷史，不與 Bill 建 FK）
```

重要持久化集合：

- `bills` / `transactions`：解析後的帳單與交易；金額以 NTD 整數元保存。`transactions.kind` 由 parser 建立交易時依銀行規則判定，值為 `spending`、`payment` 或 `installment_principal`；下游消費彙總只篩選 `spending`。`bills` 另保留
  nullable 的 `min_payment`、`closing_date`，以及 `parse_method`、`parse_confidence`、
  `needs_review`、`review_reasons` 解析觀測欄位。未知摘要值為 NULL；只有強制重新解析
  會更新既有帳單，沒有自動回填。
- `categories`：seed 與 user keyword 分類資料；`classification_rules` 是支援 keyword/exact/regex/priority 的進階使用者規則。
- `merchant_corrections`：商家名稱更正，`(bank_code, parsed_text)` 唯一。`/api/merchant-corrections` 建立、修改或刪除更正時，`services/merchant_corrections.sync_transactions` 在同一個 commit 改寫比對 `COALESCE(parsed_merchant, merchant)` 的既有交易（更正不接續），重新判定 `kind` 與消費類別並保留手動分類覆寫；刪除時還原為解析商家文字。`merchant` 改變也會改變 Agent 的交易穩定識別鍵。
- `bank_configs` / `bank_settings`：前者是 parser／Gmail 設定，後者是使用者啟用與顯示偏好，兩者並存。
- `staged_attachments`：來源文件、相對 staging path、處理狀態與錯誤原因；Gmail 的穩定去重鍵是 `(gmail_message_id, gmail_part_id)`。
- `bank_secrets` / `bank_login_credentials`：以 `master.key` 加密的 PDF 密碼與銀行登入憑證；缺少 DB row 時才走 env fallback。
- `gmail_oauth_state`：短期 PKCE state；`pipeline_runs`：執行狀態、stage progress、參數與摘要。

完整欄位、索引與 migration chain 見 [`data.md`](data.md)。

## 6. API、前端與安全邊界

### API

`create_app()` 建立 FastAPI，公開 liveness/readiness health 端點與 auth session 端點；業務、pipeline、setup 路由統一套用 `verify_token`。認證接受有效 Bearer token 或 HMAC 簽章 session cookie。

完整 endpoint 清單見 [`backend.md`](backend.md)。API 錯誤統一為 `{success, message, data}`；OpenAPI `/docs`、`/redoc`、`/openapi.json` 預設關閉，需 `ENABLE_API_DOCS=true` 才開啟。

### Frontend

`App` 建立 QueryClient 與 BrowserRouter；除 `/login` 外的頁面經 `AuthGuard` 驗證 session，再進入 `Layout` 與 lazy-loaded route。Gmail OAuth 先回到前端 `/setup/gmail/callback`，再由該中介頁帶著 code/state 導向受保護的 backend callback，避免 token 出現在前端程式碼中。

Server state 使用 TanStack Query；交易、設定與 pipeline progress 的 cache invalidation／polling 都在 page 或 hook 中處理。完整頁面與 component map 見 [`frontend.md`](frontend.md)。

### Secrets 與設定

`Settings` 從 `.env`／環境變數載入；`.env.example` 是變數說明的 SSOT。API token、master key、Gmail credentials/token 與 bank secrets 都有獨立的檔案或加密儲存規則；文件只描述路徑與來源，不記錄實際秘密值。

消費交易查詢由 `services.transactions` 先建立完整、具型別的 `TransactionRead`，再產生
Agent payload 與原生金額的 `rest_items`。網頁 adapter 直接映射完整交易，無需按 id 拼接
`rest_metadata` 或將 Money 字串轉回整數；Agent 的 TWD Money、對帳識別鍵與敏感資料檢查
維持原契約。

信用卡帳單查詢同樣以不可變 `BillRead` 保存原生金額與 PDF 可用性，透過
`BillProjection.rest_items` 供網頁使用；列表與付款狀態更新共用映射，不再拼接
metadata。Agent 只序列化安全 `payload`，不包含 PDF 路徑或可用性；付款更新
不在 commit 後新增 Agent 專用的卡號或月份驗證。REST 與 Agent Bill 回應都包含 nullable
的 `min_payment` 與 `closing_date`，未知時輸出 NULL。

消費類別統計由 `services/category_spending.py` 決定：依帳單月份歸期、未分類歸入預設
消費類別、退款以負數相抵為交易淨額，`Transaction.kind` 為帳單繳款列或分期本金時不計入消費總和。網頁 `/api/analytics/categories`、
`/categories/compare` 與 Telegram `/category` 只是呈現層 adapter。銀行應繳總額
（趨勢、銀行比較）仍以 `Bill.total_amount` 加總，屬於不同指標。

付款提醒的有效設定、到期判定與總覽頁橫幅由 `services/payment_reminders.py` 決定，
每日排程與 `/api/reminders/*` 共用。

Agent surfaces 共用 `ccas.services` 的安全投影；REST 提供 `/api/bills/payment-due` 與 `/api/pipeline/status`，Agent 查詢命令與 MCP tools 維持唯讀。`ccas-agent reclassify-transactions` 是獨立的本機維護命令，預設只預覽依目前規則重新分類後的 `old_kind -> new_kind` 筆數，只有傳入 `--apply` 才會寫入交易性質。loopback Streamable HTTP MCP 只接受與 REST 相同來源的 Bearer API token，不接受儀表板 session cookie。Agent response DTO 的 datetime 在 JSON serialization boundary 統一輸出 UTC RFC3339 `Z`；`AGENT_WRITE_ENABLED` 預設為 false，且目前不會暴露任何 Agent 寫入工具。MCP 的 resources／prompts 與 tools 走同一組 service 投影，同樣唯讀；RFC 9728 protected resource metadata 一律不發布，舊 issuer 設定忽略並在非空時輸出固定棄用警告。現行 `2026-07-28` HTTP 協定為逐請求無 session；中斷後重建 SDK transport 並重新帶 Bearer（見 [`mcp-installation.md`](../mcp-installation.md)）。

REST／MCP／CLI 的 Agent 查詢錯誤共用 `services/query_errors.py`：錯誤只能以封閉的 `QueryErrorKind` 建立，對外訊息由範本產生（唯一參數是 1–12 位數的呼叫端識別），`public_query_error()` 僅公開 code、message 與必要的 needs_human；非預期例外經 `public_unexpected_error()` 投影（REST 僅套用在 Agent 查詢路由的 `AgentQueryRoute`）。月份 query DTO 與 prompts 共用有效 ASCII `YYYY-MM` 驗證。`budget_status(month=...)`／CLI `budget-status --month` 增加指定帳單月份的 assessment，以目前設定（budget_basis=current_settings）評估帳單月份消費；current_period 仍獨立表示本月，未指定 month 時不輸出 assessment。REST 本月預算契約保持相容。

CLI 與 MCP tool 透過 `services.query_outcome.require_tool_result()` 共用人工介入
判定；重試耗盡的流程狀態轉成既有安全業務錯誤。MCP resource 不套用此工具政策，
仍回傳安全的狀態快照（含 `needs_human`），不公開內部 metadata。

預算查詢、本期單筆查詢與排程共用 `budget_assessment.assess_budgets()`，按帳單月份
批次彙總消費，並以整數交叉相乘判斷閾值；顯示百分比的取整不影響達標判斷。
退款抵減且允許負淨消費，已辨識的帳單繳款列不計入彙總；非正額預算顯示 0% 且不達標。查詢仍包含停用預算，
排程只處理啟用且金額為正的預算。告警兩階（設定閾值、100%）、去重與傳送由
排程持有；未通知紀錄只有目前仍達精確門檻才補推，既有紀錄不回溯刪除。

MCP client 的人工安裝與委託 AI 安裝步驟集中於 [`docs/mcp-installation.md`](../mcp-installation.md)；本文件只保留 as-built 契約，避免複製易漂移的 client 設定片段。

## 7. 測試與文件維護入口

```bash
./scripts/dev-test.sh                 # backend pytest
./scripts/dev-test.sh --ci            # backend CI unit, integration, and e2e suites
./scripts/dev-lint.sh                 # ruff + format check + pyright
cd frontend && pnpm lint && pnpm build && pnpm test
cd frontend && pnpm e2e              # 需要可運作的應用環境
```

Backend unit、integration 與 e2e 的 pytest 設定集中在 `scripts/dev-test.sh`；CI、precommit full mode 與 pre-push 共用這個入口。

文件維護規則：

| 改動區域 | 先更新的文件 |
|---|---|
| pipeline、stage、progress、retry | 本文件、`CODEMAPS/backend.md`、`docs/RUNBOOK.md`（若操作方式改變） |
| ORM、migration、狀態值、索引 | `CODEMAPS/data.md`、本文件 |
| API route / schema | `CODEMAPS/backend.md`、本文件；必要時同步 frontend types |
| route、page、query cache | `CODEMAPS/frontend.md`、本文件 |
| env、compose、secret、服務入口 | `CODEMAPS/dependencies.md`、deployment / developer guide |
| 領域詞彙 | `GLOSSARY.md`；不可逆且具取捨的決策才新增 ADR |
