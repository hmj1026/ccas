# attachment-staging Specification

## Purpose
定義帳單附件的保存、去重、狀態，以及使用者忽略與重試附件的規則。
## Requirements
### Requirement: 保存 staged attachment metadata
系統 SHALL 為每個已處理的 PDF 附件保存一筆 staging record，讓後續元件可以追溯該檔案的 Gmail 來源與處理結果。

#### Scenario: 成功建立 staging 紀錄
- **WHEN** 某個 PDF 附件下載成功
- **THEN** 系統會保存一筆 staging record，至少包含銀行代碼、Gmail message identifier、attachment identifier、message date、原始檔名、staged file path、status 與 created timestamp

#### Scenario: 失敗的 staging 紀錄保留錯誤脈絡
- **WHEN** 已辨識出候選 PDF 後，附件下載或檔案保存失敗
- **THEN** 系統會建立或更新 staging record，將 status 標記為失敗，並保存描述失敗原因的 error reason

### Requirement: 防止同一個 Gmail 附件重複 staging
系統 SHALL 在後續重跑時避免為同一個 Gmail message attachment 建立重複的 staging record 或重複 staged file。Dedupe 鍵 MUST 使用 stable 的 Gmail MIME part identifier（`gmail_message_id` + `gmail_part_id`），MUST NOT 使用 `gmail_attachment_id`（Gmail API 每次呼叫重新生成）。當既有記錄無 `gmail_part_id`（pre-migration 舊資料）時，系統 SHALL fallback 使用 `(gmail_message_id, original_filename)` 比對。當既有記錄的 status 為 `"failed"` 時，系統 SHALL 自動重試下載，而非跳過。

#### Scenario: 重跑時略過已成功 staged 的附件
- **WHEN** ingestion job 再次遇到相同 `gmail_message_id` 與 `gmail_part_id` 的 staging record，且 status 非 `"failed"`
- **THEN** 系統不會建立第二筆 staging record，並會在 job result 中將該附件標記為 skipped

#### Scenario: 重跑時自動重試 failed 附件
- **WHEN** ingestion job 再次遇到相同 `gmail_message_id` 與 `gmail_part_id` 的 staging record，且 status 為 `"failed"`
- **THEN** 系統 SHALL 自動重新下載該附件並更新 staging record，無需使用 `--force` 旗標

#### Scenario: 同一封郵件中的不同 MIME parts 可分別存在
- **WHEN** 某封 Gmail 郵件包含多個 PDF 附件（不同 `partId`）
- **THEN** 雖然它們共用同一個 `gmail_message_id`，但每個附件仍可各自擁有獨立的 staging record

#### Scenario: 既有資料無 part_id 時以檔名 fallback 略過
- **WHEN** ingestion job 再次遇到 `gmail_message_id` 已存在但 DB 中該列 `gmail_part_id` 為 NULL 的 staging record，且下載到的新附件 `original_filename` 與 DB 既有列相同
- **THEN** 系統 SHALL 視為已存在、標記為 skipped，且 MAY 於該次寫回 `gmail_part_id` 以完成漸進遷移

#### Scenario: Gmail API 變動 attachment_id 不影響 dedupe
- **WHEN** 同一封郵件的同一個附件在不同 Gmail API 呼叫中回傳不同的 `attachmentId`，但 `partId` 相同
- **THEN** 系統 SHALL 仍視為同一筆、skip 該附件，不會建立新的 staging record

### Requirement: 保留 staged 檔案供後續 parser 接手
系統 SHALL 保留已成功下載的 staged PDF 檔案，供後續 parser 使用，而不是在 ingestion run 結束時刪除。

#### Scenario: 後續解析流程透過 staged file reference 接手
- **WHEN** 後續處理步驟需要解析某個已匯入附件
- **THEN** 它可以直接從 staging storage 取得 staged file path 與 metadata，而不需重新向 Gmail 下載附件

### Requirement: Staging 附件資料表模型
系統 SHALL 維持 `StagedAttachment` 資料模型的既有欄位與唯一約束，新增 `gmail_part_id: str | None` 欄位以記錄 Gmail MIME part 的穩定識別碼，且 `created_at` 的 Python 端預設值 SHALL 為 timezone-aware 的 `datetime.now(UTC)`。新欄位 MUST 為 nullable 以支援 pre-migration 舊資料。

#### Scenario: 建立 staging 紀錄
- **WHEN** 建立一筆 `StagedAttachment`
- **THEN** `created_at` 會自動設定為 timezone-aware UTC datetime

#### Scenario: 新紀錄攜帶 part_id
- **WHEN** ingestion job 建立一筆由 Gmail attachment 來源的 `StagedAttachment`
- **THEN** `gmail_part_id` 欄位 SHALL 設定為對應 MIME part 的 `partId`（例如 `"1"`、`"0.1"`）

#### Scenario: 舊紀錄 part_id 可為空
- **WHEN** migration 套用到含有既有資料的 DB
- **THEN** 既有列的 `gmail_part_id` 欄位 SHALL 為 NULL，且系統不因此拒絕查詢或寫入

### Requirement: 附件層級審查狀態與帳單層級審查狀態為不同粒度

`StagedAttachment` 的 `status=manual_review_needed`（重試耗盡後由 worker 批次標記）與 `error_reason`（單一目前值的自由文字欄位）SHALL 只代表「ingestion／重試層級」需要人工介入的狀態，SHALL 不與 `Bill` 上新增的 `needs_review`/`review_reasons[]`（解析結果層級的審查旗標與原因，見 `parse-result-schema`）互相覆寫、合併或共用同一個欄位。被持久化的 `Bill` 已通過全域採用閘門，因此其 `review_reasons[]` 若非空，內容只能是非阻擋審查原因，不會包含低信心或交叉檢查失敗原因。兩者屬於不同粒度，須各自獨立記錄與查詢；`error_reason` 不被當作重試歷史資料庫。

#### Scenario: 只有附件層級需要人工介入

- **WHEN** 某附件因解密或抓取重試多次仍失敗，被 worker 標記 `status=manual_review_needed`
- **THEN** 該附件對應的 `Bill`（若尚未成功建立）SHALL 不因此被賦予 `needs_review=True`——因為根本沒有解析結果可供評估信心

#### Scenario: 只有非阻擋審查原因時保留帳單層級審查狀態

- **WHEN** 某附件成功完成 ingestion／解密／解析，且被採用的解析結果僅帶有非阻擋審查原因
- **THEN** 該附件的 `StagedAttachmentStatus` SHALL 維持 `parsed`（或既有對應成功狀態），不得因帳單解析結果需要檢視而回頭標記為 `manual_review_needed`；審查需求改由對應 `Bill.needs_review`/`review_reasons[]` 表達

#### Scenario: 兩種狀態可同時存在但各自獨立

- **WHEN** 某附件成功完成解析，但該解析結果帶有 `needs_review=True` 且只有非阻擋審查原因
- **THEN** 系統 SHALL 允許該附件目前的 ingestion 狀態與對應 `Bill` 的 `needs_review`/`review_reasons[]` 同時存在；查詢其中一方不 SHALL 影響或清除另一方的資料，且不得假設 `error_reason` 保存完整重試歷史

### Requirement: 使用者可忽略與還原待注意附件

系統 SHALL 允許使用者單筆或批次忽略待注意的帳單附件，並可還原。忽略 SHALL 保留原紀錄與狀態作為去重依據。批次請求中任一筆不存在或不可忽略時，系統 SHALL 整批不變更。

#### Scenario: 忽略後再次收信

- **WHEN** 已忽略的附件在後續一般收信中再次被找到
- **THEN** 系統 SHALL NOT 建立新紀錄或重新提示

#### Scenario: 強制重新處理

- **WHEN** 以 `--force` 執行帳單處理，且範圍內有已忽略的附件
- **THEN** 系統 SHALL NOT 重新下載、解密或解析該附件；使用者還原後才可重新處理

#### Scenario: 處理期間忽略

- **WHEN** 帳單處理執行正在下載、解密或解析某附件時，使用者忽略它
- **THEN** 系統 SHALL NOT 覆寫該附件的紀錄與檔案，也不建立其帳單

#### Scenario: 還原

- **WHEN** 使用者還原已忽略的附件
- **THEN** 該附件 SHALL 重新列為待注意，並可再次重試

### Requirement: 標示被同期帳單取代的網銀項目

網銀抓取而沒有檔案的附件，若同銀行在信件日期前後 7 天內剛好有一份已解析的帳單，系統 SHALL 在查詢時標示為被該帳單取代。系統 SHALL NOT 因此修改附件紀錄。

#### Scenario: 對應不明確

- **WHEN** 期間內沒有或有多份已解析的帳單
- **THEN** 系統 SHALL 維持待注意，不自動判定

### Requirement: 單筆重試

系統 SHALL 允許只重試一筆帳單附件：依保存的來源信件重新下載，再只對該附件執行後續階段，不受收信回溯期限制。

#### Scenario: 不影響其他附件

- **WHEN** 使用者重試一筆附件，且該次執行最終失敗
- **THEN** 系統 SHALL NOT 變更其他附件的狀態

#### Scenario: 無法重試

- **WHEN** 附件已忽略、狀態不支援重試，或已有 pipeline 排隊或執行中
- **THEN** 系統 SHALL 拒絕並說明原因

### Requirement: 失敗原因可據以處理

系統 SHALL 將 OCR 未安裝、OCR 執行失敗與 OCR 未產出文字記錄為不同原因。超出收信回溯期的附件 SHALL 提示可行的重試方式，SHALL NOT 提示下一次收信會自動重試。

#### Scenario: OCR 未安裝

- **WHEN** 解析需要 OCR 但系統沒有安裝
- **THEN** 錯誤原因 SHALL 指出 OCR 不可用，與沒有辨識出文字不同
