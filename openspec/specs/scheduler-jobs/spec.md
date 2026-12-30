# scheduler-jobs Specification

## Purpose
定義 pipeline 的背景執行、定期觸發，以及錯過每日帳單匯入時的紀錄與補跑。
## Requirements
### Requirement: 使用 RQ (Redis Queue) 執行排程工作
系統 SHALL 使用 RQ（Redis Queue）而非 APScheduler 在 FastAPI process 內執行排程工作。RQ job 應在獨立的 worker process 中執行，與 FastAPI server 分離。FastAPI 提供 `/api/pipeline/trigger` API endpoint 用於手動觸發 pipeline；定期觸發應透過 RQ scheduler 或外部 cron job 實現。

#### Scenario: RQ worker 在獨立 process 中執行 pipeline
- **WHEN** RQ worker 啟動並連線到 Redis
- **THEN** 系統可接收并執行 pipeline 任務，不阻塞 FastAPI server

#### Scenario: FastAPI 提供手動 pipeline 觸發端點
- **WHEN** POST `/api/pipeline/trigger` 被呼叫
- **THEN** 系統將 `run_pipeline()` 加入 RQ 工作隊列，立即回傳 job ID，工作在背景執行

### Requirement: Pipeline 工作失敗重試機制
系統 SHALL 為每個 pipeline RQ job 設定重試邏輯：最多重試 3 次，每次重試間隔採用指數退避（2^retry_count 秒，最多 60 秒）。重試計數由 RQ job 保存，各次重試沿用同一筆 `pipeline_runs`。重試 SHALL NOT 依賴 worker 以 `--with-scheduler` 啟動。

#### Scenario: Job 首次失敗自動重試
- **WHEN** RQ job 執行 `run_pipeline()` 並拋出例外
- **THEN** 系統自動重試該 job，重試次數不超過 3 次

#### Scenario: 重試達上限後標記為 manual_review_needed
- **WHEN** pipeline job 的重試次數達到 3 次仍失敗
- **THEN** 系統將該 job 篩選範圍（銀行、月份）內、其階段範圍會處理且未忽略的未完成 staging 項目狀態標記為 `manual_review_needed`，停止進一步自動重試，管理者可手動檢視並補救

#### Scenario: 標記時另一個執行已開始
- **WHEN** 重試用盡時，另一個帳單處理執行持有執行鎖
- **THEN** 系統 SHALL NOT 變更任何附件狀態，留給該執行或之後的執行處理

#### Scenario: 逾時不重試
- **WHEN** job 超過 RQ `job_timeout`
- **THEN** 系統將該執行標記為 `failed`，不重試，也不變更附件狀態；未處理的附件由下一次執行處理

#### Scenario: 執行 job 的行程被強制終止
- **WHEN** 行程在寫入結果前被終止（例如逾時後仍未結束，或記憶體不足），而 RQ 重新排入該 job
- **THEN** 系統 SHALL NOT 再次執行，將該執行標記為 `failed`，不變更附件狀態

#### Scenario: 重試間隔採用指數退避
- **WHEN** 重試次數為 0, 1, 2
- **THEN** 重試延遲分別為 1s, 2s, 4s（即 2^retry_count，上限 60s）

### Requirement: 週期性觸發方式（外部 cron 或 APScheduler 佐助）
系統 SHALL **不在 FastAPI process 內啟動 APScheduler**。定期觸發 pipeline SHALL 透過以下其中一種方式實現：
1. **外部 cron job** — 定期呼叫 `curl /api/pipeline/trigger`（推薦用於生產環境）
2. **CLI 命令** — `python -m ccas.scheduler` 啟動一個獨立的輕量排程服務（使用 APScheduler），該服務與 FastAPI 和 RQ worker 分別運行

Scheduler 觸發 API 時 SHALL 使用 `SCHEDULER_API_BASE_URL` 環境變數（若已設定）作為 backend API 的基礎 URL。當該變數未設定或為空時，SHALL fallback 到 `http://{api_host}:{api_port}`。此設計分離 server binding address 與 client request URL，確保 Docker 環境下 scheduler 容器能正確路由至 backend 容器。

#### Scenario: Cron job 定期觸發 pipeline
- **WHEN** 系統 cron 設定為每日午夜執行 `curl -X POST http://localhost:8000/api/pipeline/trigger -H "Authorization: Bearer $API_TOKEN"`
- **THEN** pipeline 會定期啟動，RQ job 在 worker 執行

#### Scenario: CLI 排程器啟動獨立 APScheduler
- **WHEN** 執行 `python -m ccas.scheduler` 並配置定期時間
- **THEN** 獨立進程啟動 APScheduler，定期呼叫 `/api/pipeline/trigger` 或直接向 RQ 隊列推送工作

#### Scenario: Docker 環境下 scheduler 使用 SCHEDULER_API_BASE_URL
- **WHEN** 環境變數 `SCHEDULER_API_BASE_URL` 設定為 `http://backend:8000`
- **THEN** scheduler 觸發 pipeline 時 SHALL 發送 POST 請求至 `http://backend:8000/api/pipeline/trigger`

#### Scenario: 本地開發環境 fallback 到 api_host
- **WHEN** `SCHEDULER_API_BASE_URL` 未設定或為空字串
- **THEN** scheduler 觸發 pipeline 時 SHALL 發送 POST 請求至 `http://{api_host}:{api_port}/api/pipeline/trigger`

### Requirement: 記錄錯過的每日帳單匯入
獨立排程服務 SHALL 在錯過每日帳單匯入時，寫入一筆 `status=failed`、`terminal_reason=missed_schedule`、`triggered_by=scheduler` 的 `pipeline_runs` 紀錄；`created_at` SHALL 為原排程時段，`completed_at` SHALL 為偵測時間。同一時段 SHALL 最多有一筆錯過紀錄，包含兩個排程服務同時偵測的情況。

#### Scenario: 停機期間錯過
- **WHEN** 排程服務啟動，且最近一個每日時段之後沒有任何由排程觸發的執行紀錄，但更早曾有
- **THEN** 系統 SHALL 寫入一筆錯過紀錄並記錄 warning

#### Scenario: 執行中錯過
- **WHEN** 排程服務執行中，每日帳單匯入延遲超過一小時的寬限而未執行
- **THEN** 系統 SHALL 寫入相同格式的錯過紀錄

#### Scenario: 從未由排程觸發過
- **WHEN** 排程服務啟動，且沒有任何由排程觸發的執行紀錄
- **THEN** 系統 SHALL NOT 寫入錯過紀錄

#### Scenario: 記錄失敗不影響排程
- **WHEN** 偵測或寫入錯過紀錄時發生例外
- **THEN** 系統 SHALL 記錄例外並繼續提供排程服務

### Requirement: 選用的錯過匯入補跑
系統 SHALL 提供 `SCHEDULER_CATCHUP_MISSED_PIPELINE`（預設 `false`）。啟用時，每個錯過的時段 SHALL 最多補跑一次，且 SHALL 先提交錯過紀錄再排入補跑。

#### Scenario: 預設不補跑
- **WHEN** 設定為 `false` 且偵測到錯過
- **THEN** 系統 SHALL 只寫入紀錄，下次依正常排程執行

#### Scenario: 已有執行時略過補跑
- **WHEN** 設定為 `true`，且該時段之後已有 `queued`、`running` 或 `succeeded` 的執行
- **THEN** 系統 SHALL 寫入錯過紀錄但 SHALL NOT 補跑

### Requirement: 定期驗證 Gmail 授權
獨立排程服務 SHALL 在啟動時與之後每 6 小時主動驗證一次 Gmail 授權，並依結果投遞授權通知。Gmail 尚未連線時 SHALL 略過。

#### Scenario: 授權已失效
- **WHEN** 排程驗證發現 refresh token 已被撤銷或過期
- **THEN** 系統 SHALL 記錄授權錯誤並投遞授權告警，不需等到下一次帳單匯入
