# Changelog

本專案所有重要變更皆記錄於此檔案。

格式參考 [Keep a Changelog](https://keepachangelog.com/zh-TW/1.1.0/)，版本號遵循 [Semantic Versioning](https://semver.org/lang/zh-TW/)。

- 各版本的升級步驟、資料庫遷移注意事項與回滾流程，請見 [`docs/upgrade-guide.md`](docs/upgrade-guide.md)。
- 發布流程與自動化 tag / image 規範，請見 [`RELEASE.md`](RELEASE.md)。

## [Unreleased]

## [0.23.1] - 2026-12-30

### 修正
- 發布版 Docker 部署的 frontend 與 proxy 健康檢查改連 `127.0.0.1`：容器內 `localhost` 先解析成 IPv6 時，frontend 會一直是 unhealthy，proxy 不會啟動，網頁無法開啟。

## [0.23.0] - 2026-12-30

### 新增
- `scripts/host-services.sh` 新增 `recover`（含選用 `--with-redis` 私有 loopback Redis 與依賴診斷），在無 systemd 的 supervisord 主機重啟或替換後依序重建並驗證背景服務（#339）。
- 新增獨立於 supervisord 的 `host_watchdog`（`watchdog-check`／`watchdog-notify`／`watchdog-start`／`watchdog-stop`／`watchdog-status`），探測 Redis、worker、API、scheduler heartbeat、MCP HTTP 與距離上次成功帳單匯入的時間，並在狀態改變與恢復時各發送一次 Telegram 通知（#339）。
- Gmail 授權失效主動告警：排程啟動時與每 6 小時驗證授權，Telegram 一次性通知、全站橫幅，授權恢復後自動清除（#340）。
- 新增需登入的 `GET /api/system/status` 運作狀態端點，並在 `pipeline_status` 回應附帶 `gmail_auth` 摘要（不含信箱與憑證）（#340）。
- 新增 `GMAIL_OAUTH_TESTING_MODE` 設定與到期前提醒，依記錄的授權時間提前一天通知；既有授權需重新授權一次才會記錄授權時間（#340）。
- 排程器啟動時偵測停機期間錯過的每日帳單匯入，寫入一筆 `failed`（`terminal_reason=missed_schedule`）的 `pipeline_runs` 紀錄並記錄 warning，可透過 Pipeline 執行紀錄與 `pipeline_status` 查看（#339）。
- 新增 `SCHEDULER_CATCHUP_MISSED_PIPELINE` 設定（預設 `false`）：啟用時對錯過的每日帳單匯入補跑一次（at-most-once），若該時段已有排隊、執行中或成功的執行則略過（#339）。
- MCP server（stdio 與 loopback HTTP）在磁碟版本與啟動版本不一致時，於成功的工具結果追加重新連線提示並寫入一次 stderr warning，不改動 `structured_content` 與 stdout；`host-services.sh smoke` 另會以 `ps -ww` 列出升級前啟動的 stdio MCP 程序（不停止程序、不改變結束碼；macOS 的 `ps` 無 `etimes` 時會印出略過訊息）（#339）。
- 帳單頁「需要注意的附件」可單筆或批次忽略與還原、可單筆重試（只重新下載該附件）、被同期帳單取代的網銀項目另列顯示（Alembic `b3d5f7a9c1e2`）（#341）。

### 移除
- 移除 `backend/scripts/reimport.py`：指定 `--bank` 時仍會清空所有銀行的帳單與交易，使用者的分類、備註與已繳標記也會遺失。請改用 `./scripts/pipeline.sh --from parse --to classify --force --bank <BANK_CODE>`（非 Docker 部署在 `backend/` 執行 `uv run python -m ccas.pipeline`，參數相同）。

### 修正
- 超出匯入回溯期的項目改顯示可行的重試方式；OCR 未安裝、執行失敗與無文字記錄為不同原因（#341）。
- Gmail token 自動更新不再覆蓋同時進行的重新授權，也不會讓已解除的連結恢復（#348）。
- 排程器執行中錯過每日帳單匯入（例如主機休眠超過一小時）時，也會留下 `missed_schedule` 紀錄並遵守補跑設定；同一時段最多記錄與補跑一次，包含兩個排程器同時啟動的情況（#347）。
- 同一時間只執行一個帳單處理：排程與網頁觸發的執行最多等前一個 20 分鐘，CLI 與 MCP 直接拒絕並指出執行中的 run id；行程被強制終止後遺留的 `running` 紀錄改標為失敗，不再擋住單筆重試、MCP 觸發與錯過匯入的補跑（ADR-0008）。
- 使用者已成功的操作不再被同時進行的帳單處理執行覆蓋：手動改分類、忽略帳單附件、標記已繳、備註，以及刪除中的商家名稱更正（ADR-0008）。
- 強制重新解析後帳單沿用原本的 id；仍停留在舊畫面編輯交易時回覆「帳單已重新解析，請重新整理後再試」，不會改到別筆交易（重新解析結果沒有任何交易時除外，見 ADR-0008）。
- `ccas-agent reclassify-transactions --apply` 與 `dedupe_staged_attachments.py`、`migrate_staging_paths.py` 維護腳本改在寫入鎖內讀取並寫入，不再覆蓋執行中服務的寫入（ADR-0008）。
- 帳單處理因例外失敗時的自動重試現在會實際執行；先前工作停在 RQ 的 scheduled 狀態，從未重跑，也不會標記為需人工處理。逾時或被強制終止的工作不重試（#354）。
- 網銀來源的一次性連結失效時，若先前下載的檔案還在，重試與 `--force` 會改用該檔案，不再標為連結已失效（#354）。
- `--force` 不再重新解密或解析已忽略的帳單附件；要重新處理時請先還原。
- `dedupe_staged_attachments.py` 改以 staging 目錄解析檔案路徑；先前從其他目錄執行時不會清除重複項目的檔案。帳單仍在使用的檔案不會刪除。
- 單筆重試連點兩次只排入一次；已繳帳單不再收到排定中的付款提醒；首次同時儲存提醒設定與匯入 `.env` 密碼時不再回應錯誤（ADR-0008）。
- 同一時間只執行一個券商對帳單收取，避免重複下載：排程的收取最多等前一個 20 分鐘，CLI 與 MCP 直接拒絕；中斷後遺留的 `running` 紀錄在下一次收取時改為失敗，不再等 60 分鐘（ADR-0008）。

### 變更
- backend image 直接從 repo 根目錄取用 entrypoint、`.env.example` 與設定範本，移除 `backend/docker-image/` 副本與同步腳本；手動建置須加上 `--build-context ccas-repo-root=.`（#353）。

### 安全性
- Gmail API 失敗時，日誌與執行摘要只保留 HTTP 狀態碼，不再包含銀行搜尋條件與 Google 回應內容；`LOG_LEVEL=DEBUG` 時也不再記錄 Gmail 請求網址（#353）。

### 文件
- 設定與疑難排解文件補充 Google OAuth Testing 7 天失效限制與切換為 In production 的說明（#340）。

## [0.22.1] - 2026-12-30

### 修正
- PDF 解析逾時後會終止解析程式，不再於背景繼續占用 CPU 與記憶體：信用卡的規則解析與 OCR，以及券商對帳單的解密與文字擷取，改在獨立子行程執行（#328）。
- 信用卡帳單的 PDF 解密新增逾時：卡住的檔案會標記為 `decrypt_failed`，不再擋住同批其他帳單（#335）。

### 安全性
- OCR 的帳單頁面影像與辨識文字不再寫入系統暫存目錄，改以 pipe 與 tesseract 交換；不再依賴 `pytesseract`（#328）。

## [0.22.0] - 2026-12-29

### 新增
- 可選擇啟用券商對帳單收取：從 Gmail 收取 `config/brokers.yaml` 啟用的來源，在記憶體內解密並加密保存文字，與信用卡資料分開儲存。預設關閉（Alembic `a7c3e9f1b5d2`）（#320）。
- `ccas-agent` 新增 `collect-investments`、`list-investment-statements` 與 `get-investment-statement-text`（#320）。
- `/setup/secrets` 列出券商密碼項目與密碼規則提示（#320）。
- MCP 券商對帳單工具，以 `MCP_ENABLE_INVESTMENTS` 啟用；重試工具另需 `MCP_ENABLE_OPERATIONS`（#320）。

### 修正
- 商家名稱含交易編號等長數字時，不再被誤判為卡號而讓整頁交易查詢失敗：數字須通過卡號檢查碼才會擋下查詢；商家名稱更正與 `decrypt-pdf` 的密碼規則提示使用相同判定（#331）。

### 安全性
- `ccas-agent decrypt-pdf --text` 除了卡號與憑證字串，也會遮罩身分證字號與已儲存的 PDF 密碼；緊接中文字的卡號不再漏遮。任一已儲存密碼無法讀取時不輸出文字（退出碼 `2`）（#320）。
- 緊接中文字的卡號與憑證字串不再漏遮：Telegram 解析失敗通知會遮罩，Agent 查詢與商家名稱更正會拒絕（#325）。

## [0.21.0] - 2026-12-27

### 新增
- 交易匯出 API 支援以帳單月份 `month`／年度 `year` 篩選與 `q` 商家關鍵字；交易頁匯出的 CSV 與畫面清單使用相同條件（#318）。
- Telegram bot 的帳單訊息附帶雙幣卡的外幣應繳餘額（#318）。

### 修正
- **前端**：設定、設定精靈與維運頁於操作處顯示 API 錯誤，刪除前須確認；輪替 API token 後，畫面上的一次性 token 不再被重新載入覆蓋；離開頁面時會送出尚未儲存的交易備註與別名（#318）。
- **預算告警**：以唯一索引避免並行評估寫入重複告警，既有重複列於遷移時合併並保留已確認狀態（Alembic `f8b2d4e6a9c1`）（#318）。
- **輸入驗證**：更新分類規則時補上 ReDoS 檢查，避免先建關鍵字規則再改為 regex 而繞過；`staged-attachments` 的未知 `status` 與無效 `bank_code` 改回傳 422（#318）。
- **Pipeline**：MCP 觸發會一併等待排隊中的執行，超過 30 分鐘的排隊紀錄視為遺失、不再阻擋；OCR／LLM fallback 改用獨立逾時（`pdf_parse_timeout_seconds` 的 5 倍），多頁掃描帳單不再被規則解析的上限中斷（#318）。
- **容器啟動**：secrets 與設定檔改為原子建立，並可自動復原中斷啟動留下的空白 `api-token`；只有 backend 執行資料庫初始化，其他服務等待其健康後才啟動（#318）。
- `host-services.sh` 正確跳脫 launchd plist 路徑中的特殊字元，`smoke` 改用設定的 API port（#318）。

### 變更
- 啟動檢查改為同時檢查容器環境變數：`CCAS_*_LOCATION` 為空字串，或 HTTPS 部署關閉 Secure cookie 時，容器會拒絕啟動（見升級指南）（#318）。
- 憑證載入、試算表寫入與佇列呼叫移出 event loop，逐列查詢改為批次，Redis 連線加上逾時（#318）。
- `:release`、`:vX`、`:vX.Y` image tag 不再被 pre-release 覆蓋；nginx 基底固定為 `1.27-alpine`（#318）。
- CI 加入 job 逾時、依賴快取、secret scan 與 ShellCheck；合併重複測試（後端 3,969 → 2,411、前端 332 → 171），涵蓋率未降低（#318）。

### 安全性
- 日誌、traceback 與 Telegram 例外訊息會遮罩 bot token；Redis 密碼改由環境變數傳入健康檢查，不再內插至 shell 指令（#318）。

## [0.20.0] - 2026-12-27

### 新增
- **多候選銀行密碼與受控解密 CLI**：新增 `bank_secret_candidates` 資料表（Alembic `e5a1c8d3b9f2`，含 `updated_at` trigger）與 `/setup/secrets` 備用密碼管理；新增本機 `ccas-agent decrypt-pdf` CLI，以已存候選密碼於記憶體內解密外部 PDF，支援脫敏 `--text` 擷取與 `master.key` Fernet 加密 `--output` 落檔（#312、#313）。
- **Gmail OAuth 失效狀態與即時驗證**：持久化無敏感資訊的授權狀態 sidecar（`0600`），`GET /api/setup/gmail/status` 回傳 `credential_valid`／`last_auth_error`／`last_auth_error_at`，新增 `POST /api/setup/gmail/verify` 即時檢測 refresh token，並於設定頁顯示授權過期橫幅與驗證／重新授權按鈕（#308、#313）。
- **選用 MCP 維運工具**：預設維持 6 個唯讀工具且 `AGENT_WRITE_ENABLED` 語意不變；明確設定 `MCP_ENABLE_OPERATIONS=true` 時額外暴露 `gmail_auth_status` 與單銀行 `trigger_bank_pipeline`（須帶 `confirm=true`、防併發並紀錄 `triggered_by="mcp"`）（#311、#313）。
- **CLI 執行追蹤與版本就緒檢查**：手動執行 `python -m ccas.pipeline` 同步紀錄至 `pipeline_runs`（`triggered_by="cli"`），無須 Redis／RQ；`/health/ready` 與 `/api/health/ready`（含 200／503）回傳 `version`（#309、#310、#313）。

### 修正
- **缺失 staging PDF 防護**：staging PDF 已清除時，重跑 parse 保留已解析（`parsed`）帳單附件並記錄無 PII 警告，不再覆寫為 `parse_failed`；`backend/scripts/reimport.py` 於目標 staging PDF 缺失時提前中止，避免誤刪帳單與消費交易（#307、#313）。
- **玉山零結帳單精確餘額判斷**：摘要餘額改以精確 `Decimal` 保留外幣小數並檢查明細表完整性，避免臺幣為 0 但外幣仍有小額餘額的帳單被誤判為零結帳單而略過（#315）。

### 變更
- **內部重構**：7 家銀行 parser 共用未匹配列掃描與明細紀錄；CLI、MCP 與 RQ 共用 `execute_running_pipeline()` 生命週期與終態寫入；分離 Gmail 連線狀態查詢與 OAuth callback 設定（#315）。
- **工程防呆與驗證強化**：新增 `backend/.python-version`（`3.14`）納入工具鏈同步檢查；`updated_at` trigger 契約改由 SQLite schema 動態推導；統一 `NormalizedBankCode` 輸入驗證、強制 production 檔案改經 `atomic_write_bytes` 寫入、收斂共用 `ccas.shared.schema_literals` 與前後端 ReDoS regex 同步檢查，並將測試中的 `MagicMock` Settings 替換為真實 `Settings`（#314、#316）。

## [0.19.0] - 2026-12-26

### 新增
- 新增根目錄 `CHANGELOG.md`（Keep a Changelog 格式），並整合至 `RELEASE.md`、`scripts/bump_version.py` 與 `scripts/ci_plan.py` 文件輕量 CI lane（#300）。
- 新增三項自動化防呆檢查：工具鏈版本 SSOT 同步（`scripts/check_toolchain_sync.py`）、前端統一 `downloadBlob`（`frontend/src/lib/download.ts`）搭配 ESLint 禁用散落 `URL.createObjectURL`，以及 Alembic SQLite 半途重跑契約測試（`test_migration_resumability.py`）（#305）。

### 變更
- **後端 Runtime 與依賴升級**：Python 最低版本升至 **3.14**（`backend/Dockerfile` 使用 `python:3.14-slim` + `ghcr.io/astral-sh/uv:0.14`），全面升級後端主要套件（`sqlalchemy 2.1.10`、`rq 3.1.0`、`redis 8.2.1`、`fastapi 0.168.5`、`cryptography 51.0.1`、`onnxruntime 1.32.0`、`pillow 13.0.0`、`opencv-python 5.1.0.95`、`anthropic 2.25.0`、`ruff 0.17.8`、`pyright 1.1.414`、`pytest 9.2.0` 等，維持 `ddddocr==1.6.1` 釘選）（#300、#301）。
- **前端 Runtime 與依賴升級**：Node.js 升至 **26 Active LTS** 並對齊 `pnpm 10.33.4`（`frontend/Dockerfile` 改以 `npm install -g pnpm@10.33.4` 取代 Node 26 移除的 Corepack）；升級 `react`/`react-dom 19.3.1`、`react-router 8.5.5`、`@fontsource-variable/geist 6.0.0`、`vite 8.4.6`、`tailwindcss 4.3.5`、`recharts 3.11.3`、`eslint 10.17.0`、`vitest 5.1.2`、`jsdom 31.3.0`、`@testing-library/jest-dom 8.0.0`（#302、#303、#304）。

### 安全性
- 透過前端與開發工具鏈升級消除 `vite`、`react-router`、`shadcn`/`proxy-addr`、`eslint`/`cross-spawn`、`jsdom`/`undici` 與 `vitest` 相關漏洞，將 `pnpm audit --audit-level=moderate` 降至 0 個通報（#302、#304）。

## [0.18.2] - 2026-12-26

### 修正
- 玉山（ESUN）帳單月份次月的消費日與入帳日改取不晚於結帳日的最近一年，避免跨年時少一年；force 重解析改變交易年份時，手動編輯改以月日與金額重新對應（#287）。
- OCR 摘要缺少帳單月份、應繳總額或繳費截止日時視為無結果，避免誤判為負數應繳帳單（#290）。
- 帳單匯入改以設定精靈的啟用狀態為準，與精靈畫面一致；精靈填寫的銀行顯示名稱統一套用到所有銀行名稱顯示處（#289）。

### 變更
- 內部重構：將銀行憑證與帳單 PDF 儲存、銀行網頁抓取錯誤、解析流程、帳單寫入與商家名稱更正各自收斂至單一模組（#288、#291–#295）。
- 開發流程：pre-push hook 拒絕無 body 或標題不符 Conventional Commits 的新 commit、非 kebab-case 新分支，以及從 `master` 起始的分支；移除已完成工作的計畫檔與 `docs/CODEMAPS/`（#297、#298）。

## [0.18.1] - 2026-12-13

### 修正
- 玉山（ESUN）結帳日改從第 1 頁「預借現金額度 / 信用額度」列開頭讀取，支援民國與西元年，並驗證落於繳款截止日前 1–45 天（#282）。
- Force 重解析在應繳總額與到期日皆未變動時，沿用既有已通知狀態與已確認送出的通知／提醒紀錄，不再重複發送 Telegram 通知（#284）。

## [0.18.0] - 2026-12-12

### 新增
- 設定頁新增「商家名稱更正」，支援將特定銀行的解析商家文字對應至正確商家名稱；既有交易即時更新，後續解析與 force 重解析自動套用（#275）。
- 支援銀行標示「無需繳款」的帳單：`bills.due_date` 改為可空，建立時即為已繳，不進未繳清單亦不發繳款提醒（#273）。
- Force 重解析保留交易的手動分類覆寫、備註、標籤與商家別名，並在金額與到期日未變時維持帳單已繳狀態（#279）。
- 資料庫遷移：新增 `merchant_corrections` 表、`transactions.parsed_merchant` 欄位，以及 `bills.due_date` 可空化（#273、#275）。

### 修正
- 中信（CTBC）商家名稱改讀帳單內嵌點陣圖文字，修正殘字與誤認（#274）。
- 富邦（FUBON）保留「自動扣繳」繳款列；永豐（SINOPAC）以金額欄標題保護 TWD 交易並標記略過的外幣列為待審原因（#255–#258、#267、#268、#270）。
- 補回先前重建資料表時遺失的 `transactions`／`budgets` `updated_at` trigger 與 `budget_alerts` 索引排序（#277）。

### 變更
- 共用帳單摘要抽取、候選品質判定與零餘額帳單路徑；單一 parser 失敗不再中止後續 parser。
- `scripts/parse_snapshot.py` 改經 rules 候選判定；pre-push 在工具變更時執行 shell 測試（#266、#269、#271、#272）。

## [0.17.0] - 2026-12-11

### 新增
- `transactions` 新增 `kind` 欄位持久化 canonical 交易種類（含既有資料回填 migration）（#224）。
- 新增 `bill_foreign_balances` 表，儲存非 TWD 幣別的帳單餘額與最低應繳（#247）。
- 新增 `scripts/parse_snapshot.py`，以真實帳單 PDF 比對解析快照進行回歸驗證（#244）。

### 變更
- 共用 `StatementPages` 邊界、交易列版面與 declarative `BillSummary` 抽取，各銀行 parser 透過 `BankParser.quality_checks` 宣告品質檢查（#225、#227、#230、#233）。
- Rules 解析結果須通過 parse-quality gate 才會持久化，並以帳單摘要勾稽取代純 rules 加總檢查（#232、#243）。
- Telegram 到期提醒改為單一路徑渲染（#248）。

### 修正
- 聯邦、玉山、新光、台新、國泰、中信等多家銀行 parser 修正遺漏列、分期金額、繳款列分類、外幣區段與摘要總額來源問題（#216–#221、#238–#242）。

## [0.16.0] - 2026-12-09

### 修正
- 中信（CTBC）在標籤缺漏時從裸欄位讀取結帳日與最低應繳、保留空白或無法辨識的商店名稱為 placeholder，並在 tesseract 可用時對描繪儲存格做 OCR 補回商店說明（#195、#198、#203）。
- 國泰（CATHAY）文字層缺少結帳日標籤時，採用第一頁繳款日前已驗證的日期與金額列（#196）。
- 聯邦（UBOT）從表頭「優惠注意事項」列讀取最低應繳並與總額對齊同一列（#197）。

### 變更
- 對齊 parser fallback、通知交付與 parse review 規格；`watch_pr` 支援釘選預期 head SHA；測試固定 OCR 可用性不再依賴本機 tesseract（#201、#202、#206、#207）。

## [0.15.3] - 2026-12-08

### 修正
- `post-merge` hook 的 GitNexus 背景索引更新改以行程持有 `flock` 互斥鎖，避免 Ubuntu 26.04（uutils coreutils）下目錄鎖競態導致重複啟動（#188）。

## [0.15.2] - 2026-12-08

### 修正
- 聯邦（UBOT）新增結帳日萃取並修正跨年帳單日期 fallback（#181）。
- 國泰（CATHAY）正確解析繳款列與手續費列（#182）。
- 消費與預算彙總排除繳款列，避免重複計入支出（#183）。

### 新增
- 主 checkout 合併或拉取後自動於背景刷新 GitNexus 索引（#185、#186）。

## [0.15.1] - 2026-12-08

### 修正
- 永豐（SINOPAC）修正外幣帳單頁尾 trailer 列誤判為交易列；台新（TAISHIN）還原相鄰列商店名稱並排除誤配；中信（CTBC）解析 ROC 日期列內嵌商店文字並記錄未配對列（#168–#171、#175）。

### 變更
- 新增 `scripts/bootstrap-worktree.sh` 以 idempotent 步驟初始化 worktree 依賴；整合所有 shell 腳本測試至單一 runner（#174、#176、#177）。

## [0.15.0] - 2026-12-07

### 安全性
- 通過 decrypt stage 的帳單 PDF 改以 Fernet（`master.key`）靜態加密落檔；提供 `ccas.tools.encrypt_statement_pdfs` 轉換既有明文 PDF 並加入 key guard 檢查（#124、ADR-0003）。

### 新增
- `bills` 新增可空 `min_payment` 與 `closing_date` 欄位（migration `e91a72c4d608`），於 parser、staging 與 API 暴露帳單繳款摘要 metadata（#121、#129）。
- 支援可設定的 Gmail ingestion lookback 與配額 403 自動重試；設定頁顯示實際 Gmail redirect URI（#129）。
- 非 Docker 部署新增 `host-services.sh bootstrap` 執行 idempotent seed。

### 修正
- 多銀行摘要與短日期列、玉山零餘額脚注與富邦帳單月修正；force 重解析保留繳款提醒設定（#103）。
- `pre-push` 隔離 worktree／全域 Git 環境變數洩漏；後端測試集中至 `scripts/dev-test.sh --ci`。

## [0.14.1] - 2026-12-03

### 修正
- 修正 Intel AMX 主機上 `onnxruntime` 執行 `ddddocr` 量化模型導致驗證碼辨識失敗的 CI 問題：新增 `backend/scripts/issue108_noamx.c` `LD_PRELOAD` shim 與診斷腳本（#108、#110–#114）。

## [0.14.0] - 2026-12-02

### 新增
- 繳款提醒改為每張帳單設定驅動，新增 `reminder_banners` 表與 `/api/overview` 未過期橫幅支援（#104）。
- 新增 [`RELEASE.md`](RELEASE.md)、`scripts/bump_version.py` 與 `scripts/check_release_images.py` 精簡發版流程（#98）。

### 修正
- 持久化未確認的 Telegram 交付 claim（新增 `payment_reminders`／`budget_alerts`／`staged_attachments` delivery claim 欄位），避免帳單或提醒被永久鎖定（#100）。

### 變更
- 深化附件生命週期、pipeline 操作快照、預算／分類統計與 statement 寫入邊界（#99–#102、#105–#107）。

## [0.13.1] - 2026-11-09

### 變更
- `scripts/pre-push.sh` 在只推送 ref（刪除分支、指向既有 remote commit 的 tag）時略過完整檢查（#96）。
- 新增 `.github/workflows/release-tag.yaml`：`Release vX.Y.Z` PR 合併至 `master` 後自動驗證版號 pin、建立 annotated tag 並觸發 `release-docker.yaml`（#96）。

## [0.13.0] - 2026-11-09

### 新增
- 新增 `ccas.outbox` 模組集中管理 Telegram 通知交付與重試，並於 `staged_attachments` 新增 `failure_notified_at` 欄位（#89、#90）。
- 新增保守文件分流 `scripts/ci_plan.py` 與固定 head PR 監控腳本 `scripts/watch_pr.py`（#87、#88）。

### 變更
- Agent 查詢錯誤收斂為封閉枚舉與型別（`services.query_errors`），統一 REST API、MCP 與 CLI 的錯誤消毒邏輯（#91、#92）。
- 交易分類決策整合至單一 `Classifier` 模組（#93）。
- Playwright E2E CI 固定於 `ubuntu-24.04` 執行。

### 修正
- 修正單一 statement 解密／解析 commit 失敗時中斷整批 pipeline 的問題，並於 Telegram 發送失敗時釋放 new-bill claim（#89、#94）。

## [0.12.0] - 2026-10-23

### 變更
- 深化帳單讀取投影（read projection）並集中收斂 Agent 查詢結果策略（`query_outcome`）（#83）。
- 抽離 statement staging 生命週期至 `ingestor.lifecycle`，並解耦 `pipeline.submission` 與排程器邏輯（#83）。
- 統一預算評估邏輯至共用 `budget_assessment` 模組（#82）。
- 領域術語文件規範化命名為 [`GLOSSARY.md`](GLOSSARY.md)，並強化儲存庫驗證 guardrails（#84、#85）。

## [0.11.0] - 2026-10-01

### 新增
- `budget_status` 服務與 CLI `budget-status --month YYYY-MM` 支援指定帳單月份評估；新增 `BillingMonth` 格式與實曆檢驗（#80）。
- 新增 `schemas.public_query_error()`，確保 CLI 與 MCP 業務錯誤不洩漏內部除錯細節（#80）。

### 棄用
- 棄用並忽略 `MCP_OAUTH_ISSUER_URL`，MCP HTTP 傳輸統一收斂至與 REST API 相同的靜態 Bearer 認證（#80）。

### 變更
- 補齊 MCP Python SDK 2.2.0 stdio 與 loopback HTTP 的斷線重連、資源與跨介面一致性測試（#80）。

## [0.10.1] - 2026-09-15

### 修正
- 於 `fubon/captcha.py` 設定 ONNX Runtime 單執行緒循序推論，並於 CI 加上 `ORT_DISABLE_THREAD_SPINNING=1`，穩定虛擬化環境下的富邦驗證碼 OCR（#75）。

## [0.10.0] - 2026-09-15

### 新增
- 實作完整 MCP 輸出契約：protocol discovery（`server/discover`）、resources（`ccas://pipeline/status`、`ccas://payment-due`、`ccas://bill/{bill_id}`）、prompts（`reconcile_with_notion`、`monthly_budget_review`）、參數補全與快取提示（SEP-2549）（#72）。
- 統一所有 MCP 回傳 datetime 為 ISO 8601 UTC（`Z` 字尾）與結構化錯誤格式（#72）。

### 修正
- 修正 OpenSpec delta operations 與規格名稱解析（#71）。

## [0.9.1] - 2026-09-15

### 變更
- 全面同步 31 份架構文件、部署指南與 API 規格至現行實作（#69）。

## [0.9.0] - 2026-09-15

### 新增
- 新增 Agent MCP loopback Streamable HTTP adapter（`ccas-mcp-http`），提供 Bearer Token 驗證保護（`http://127.0.0.1:8001/mcp`）並整合至 `host-services.sh`（`supervisord` 驅動）。

### 修正
- 強化富邦驗證碼閘門在各 CI runner 與 CPU 拓撲環境下的穩定性。

## [0.8.5] - 2026-09-14

### 變更
- 補齊無 systemd 主機的 `redis-server --daemonize yes` 啟動指引、開機 checklist 與非 Docker MCP 行程回收 SOP。

## [0.8.4] - 2026-09-14

### 修正
- 富邦驗證碼評估器同步檢查最低接受率、辨識正確率與 false positive，並將真實 ONNX fixture gate 固定於專用 integration job。

## [0.8.3] - 2026-09-14

### 修正
- 修復 `backend/Dockerfile` `builder` 階段缺少 `src/` 導致 Hatchling 動態版號建置失敗的問題。
- 整合 0.8.2 修正：Agent DTO 的 datetime 統一以 UTC RFC3339 `Z` 字尾輸出，且 MCP、CLI 與 API runtime metadata 共用同一個 package version 來源。

## [0.8.1] - 2026-09-14

### 新增
- `host-services.sh` 新增純 Python 的 `supervisord` 常駐驅動（支援 `api` 服務管理與 HTTP readiness smoke check），並重構為統一驅動契約（`systemd`、`launchd`、`supervisord`）。

### 變更
- 同步歸檔 `agent-cli-interface`、`agent-mcp-interface` 與 `reconciliation-identity` OpenSpec 規格。

## [0.8.0] - 2026-09-13

### 新增
- 建立 Rules／OCR／選用 LLM 三層帳單解析管線與確定性信心度評估機制，並新增 `schemas/bill_parse_result.schema.json` 與 golden fixtures 測試。
- 資料庫遷移（`d4e7f2a1b9c3`）：`bills` 新增 `parse_source`、`parse_confidence` 與 `parse_metadata` 欄位。

### 修正
- 收緊富邦驗證碼信心度閘門，降低邊界誤判。

## [0.7.1] - 2026-09-13

### 新增
- 新增非 Docker 背景服務管理腳本（Linux systemd user service 與 macOS launchd，涵蓋 worker／scheduler 與 smoke check）。
- 將 45 個富邦 CAPTCHA fixture 辨識率閘門納入 CI，並新增 deterministic HTTP／OCR／retry／PDF 測試。

### 修正
- MCP 工具錯誤維持 `isError=true` 與 JSON `TextContent`，不再混入成功 `structuredContent`。

## [0.7.0] - 2026-09-12

### 新增
- 新增唯讀 `ccas-agent` CLI 與標準 MCP 伺服器，提供帳單、交易、預算與管線狀態查詢，並新增 [`docs/mcp-installation.md`](docs/mcp-installation.md) 與 [ADR-0001](docs/adr/0001-agent-notion-trust-boundary.md)。
- 資料庫遷移（`b72e619af430`）：`pipeline_runs` 新增 `terminal_reason` 欄位記錄管線終止原因。

## [0.6.2] - 2026-09-10

### 變更
- 歸檔 `deepen-codebase-architecture` 與模組深度規格，同步開發手冊、Runbook、README 與 `.gitignore` 規則（忽略本機 Agent 工具目錄）。

## [0.6.1] - 2026-07-15

### 新增
- 前端支援交易備註與標籤編輯；後端新增 Gmail 連線管理 API；`setup.sh` 在本機設定檔缺漏時自動複製範本。

### 變更
- 重構 Pipeline 狀態生命週期管理與 Ingestor／Parser 職責邊界；替換遭 yanked 的 `pydantic-extra-types` 並升級 `pyright`。

## [0.6.0] - 2026-06-23

### 修正
- 修正中信（CTBC）退款明細誤記為正數消費，改為正確負數化。
- 修正聯邦（UBOT）應繳總額在缺少排版錨點時誤抓最低應繳金額的問題。
- 修正 pipeline 資料階段（ingest／decrypt／parse）失敗時仍誤標 `SUCCEEDED` 的靜默成功問題。

### 安全性
- `TELEGRAM_BOT_TOKEN` 與 `API_TOKEN` 改以 `SecretStr` 處理並自動遮罩日誌；`API_TOKEN` 長度低於 32 字元時輸出啟動警告。
- 銀行密碼 API 的 `bank_code` 路徑參數加入白名單格式驗證（`^[A-Z0-9_-]{1,32}$`）。

### 變更
- **破壞性（API 契約）**：`GET /api/pipeline/runs` 分頁參數由 `limit`/`offset` 改為 `page`/`page_size`。
- 交易 API 新增 `installment_current`／`installment_total` 欄位；交易 `tags` 單一元素長度上限為 100 字元。

### 棄用
- `POST /api/transactions/{id}/note` 標記為 deprecated，請改用 `PATCH /api/transactions/{id}`。

## [0.5.0] - 2026-06-21

### 新增
- 新增 `bank_login_credentials` 表與「設定中心 → 登入憑證」頁面，支援以 Fernet + `master.key` 加密儲存銀行網銀登入憑證。
- `budget_alerts` 新增 `notified` 欄位強化預算告警補推，並隔離 Gmail 逐封處理失敗。
- 強化前端設計系統與無障礙支援（統一 `SelectField`、鍵盤導覽與 ARIA 屬性）。

### 修正
- 修正 classify 整批 commit 失敗時誤標 `SUCCEEDED` 並遺失資料的問題。
- 修正中信（CTBC）labeled 格式跨年交易年份判定。

### 安全性
- HTTPS 正式部署未設定 `REDIS_PASSWORD` 時阻斷啟動；`redis-commander` 加入 Basic Auth；強制 SQLite `foreign_keys=ON` 與 delete 路由完整性檢查；Dockerfile 採用 `uv sync --frozen`。

## [0.4.0] - 2026-06-17

### 新增
- 建立跨銀行統一退款／沖銷明細偵測（`ccas.parser.refund_utils`）。
- 資料庫遷移：新增 `ix_transactions_trans_date` 索引與 `bills.due_date_estimated` 欄位（支援中信估計繳款期）。

### 安全性
- Gmail OAuth 憑證（`token.json`／`credentials.json`）改以 Fernet + `master.key` 加密存放於磁碟。
- PDF 解密、staged 檔案與機密寫入皆改為 temp → `os.replace` 原子寫入；登入端點加入速率限制與 XFF IP 驗證。

## [0.3.0] - 2026-06-14

### 修正
- 全專案稽核修復：強化安全設定、多銀行解析器與退款處理政策、查詢效能與 Playwright E2E CI 覆蓋率。

## [0.2.0] - 2026-06-11

### 新增
- 全面品質改善：HMAC 簽章 session cookie、登入限流、敏感資訊日誌遮罩、worker 失敗路徑與通知冪等保護、資料庫索引與批次更新最佳化、API 合約拆分（`amount_ntd` 與 analytics 端點）及前端 UX／無障礙改善。

## [0.1.3] - 2026-05-29

### 安全性
- 修補後端與前端相依套件 CVE，並將 `shadcn` 重分類至 `devDependencies`。

## [0.1.2] - 2026-05-12

### 新增
- 新增 MIT 授權條款（[`LICENSE`](LICENSE)），重寫英文 [`README.md`](README.md) 並新增繁體中文 [`README.zh-TW.md`](README.zh-TW.md)。

## [0.1.1] - 2026-05-12

### 變更
- 實作前端路由預載與 Code Splitting、優化長列表渲染效能並整合金額格式化工具。

## [0.1.0] - 2026-05-10

### 新增
- CCAS 首次正式發布：涵蓋 Gmail 帳單 PDF 抓取、解密、多銀行解析、交易分類、REST API、React 儀表板、Telegram Bot 通知與 Docker Compose 部署流程。

[Unreleased]: https://github.com/hmj1026/ccas/compare/v0.23.1...develop
[0.23.1]: https://github.com/hmj1026/ccas/compare/v0.23.0...v0.23.1
[0.23.0]: https://github.com/hmj1026/ccas/compare/v0.22.1...v0.23.0
[0.22.1]: https://github.com/hmj1026/ccas/compare/v0.22.0...v0.22.1
[0.22.0]: https://github.com/hmj1026/ccas/compare/v0.21.0...v0.22.0
[0.21.0]: https://github.com/hmj1026/ccas/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/hmj1026/ccas/compare/v0.19.0...v0.20.0
[0.19.0]: https://github.com/hmj1026/ccas/compare/v0.18.2...v0.19.0
[0.18.2]: https://github.com/hmj1026/ccas/compare/v0.18.1...v0.18.2
[0.18.1]: https://github.com/hmj1026/ccas/compare/v0.18.0...v0.18.1
[0.18.0]: https://github.com/hmj1026/ccas/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/hmj1026/ccas/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/hmj1026/ccas/compare/v0.15.3...v0.16.0
[0.15.3]: https://github.com/hmj1026/ccas/compare/v0.15.2...v0.15.3
[0.15.2]: https://github.com/hmj1026/ccas/compare/v0.15.1...v0.15.2
[0.15.1]: https://github.com/hmj1026/ccas/compare/v0.15.0...v0.15.1
[0.15.0]: https://github.com/hmj1026/ccas/compare/v0.14.1...v0.15.0
[0.14.1]: https://github.com/hmj1026/ccas/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/hmj1026/ccas/compare/v0.13.1...v0.14.0
[0.13.1]: https://github.com/hmj1026/ccas/compare/v0.13.0...v0.13.1
[0.13.0]: https://github.com/hmj1026/ccas/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/hmj1026/ccas/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/hmj1026/ccas/compare/v0.10.1...v0.11.0
[0.10.1]: https://github.com/hmj1026/ccas/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/hmj1026/ccas/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/hmj1026/ccas/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/hmj1026/ccas/compare/v0.8.5...v0.9.0
[0.8.5]: https://github.com/hmj1026/ccas/compare/v0.8.4...v0.8.5
[0.8.4]: https://github.com/hmj1026/ccas/compare/v0.8.3...v0.8.4
[0.8.3]: https://github.com/hmj1026/ccas/compare/v0.8.1...v0.8.3
[0.8.1]: https://github.com/hmj1026/ccas/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/hmj1026/ccas/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/hmj1026/ccas/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/hmj1026/ccas/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/hmj1026/ccas/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/hmj1026/ccas/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/hmj1026/ccas/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/hmj1026/ccas/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/hmj1026/ccas/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/hmj1026/ccas/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/hmj1026/ccas/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/hmj1026/ccas/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/hmj1026/ccas/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/hmj1026/ccas/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/hmj1026/ccas/releases/tag/v0.1.0
