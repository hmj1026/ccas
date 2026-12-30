# broker-statement-collection Specification

## Purpose
定義券商對帳單收取的執行生命週期與併發控制（ADR-0008）。
## Requirements
### Requirement: 同一時間最多一個券商對帳單收取
系統 SHALL 以資料庫旁的 `broker-collection.lock` 檔案鎖保證同一時間最多一個券商對帳單收取，執行者 SHALL 持有鎖直到終態寫入完成。此鎖 SHALL 與帳單處理執行鎖分開，兩者互不阻擋。取得鎖之後，系統 SHALL 先將遺留的 `running` 紀錄改為 `failed`。

#### Scenario: CLI 或 MCP 遇到進行中的收取
- **WHEN** 另一個行程持有鎖，CLI 或 MCP 要求收取
- **THEN** 短暫等待後拒絕，不建立 `investment_runs` 紀錄

#### Scenario: 持有鎖的行程被強制終止
- **WHEN** 收取中的行程被終止後，下一次收取開始
- **THEN** 取得鎖，遺留的 `running` 紀錄改為 `failed`

### Requirement: Worker 等待並認領排隊中的收取
Worker SHALL 在紀錄保持 `queued` 期間最多等待鎖 20 分鐘，取得後以單一條件式更新從 `queued` 認領。RQ `job_timeout` SHALL 為等待上限加 30 分鐘。

#### Scenario: 等待逾時
- **WHEN** 等待 20 分鐘仍無法取得鎖
- **THEN** 紀錄改為 `failed` 並附說明，job 正常結束

#### Scenario: 紀錄已不是排隊中
- **WHEN** 紀錄在認領前已是 `failed`
- **THEN** 不執行收取，紀錄維持原狀

### Requirement: 同一時間最多一筆有效的排隊紀錄
建立排隊紀錄時，檢查與寫入 SHALL 在同一個 `BEGIN IMMEDIATE` 交易內。建立時間在 job 時限內的 `queued` 紀錄 SHALL 使新的建立被拒絕；只有 `running` 紀錄時，排程 SHALL 仍入列，由 worker 等待。

#### Scenario: 排程與 CLI 同時建立
- **WHEN** 兩個行程同時建立排隊紀錄
- **THEN** 只有一個成功

### Requirement: 入列失敗只否決仍在排隊的紀錄
排程入列回報失敗時，系統 SHALL 只在紀錄仍為 `queued` 時改為 `failed`；worker 已認領時 SHALL 視為已受理。

#### Scenario: Redis 已收下 job 但回覆逾時
- **WHEN** 入列拋出逾時，而 worker 已認領該紀錄
- **THEN** 紀錄保持不變
