# payment-reminders Specification

## Purpose
TBD - created by archiving change pipeline-scheduler. Update Purpose after archive.
## Requirements
### Requirement: 於帳單到期前 3 天發送付款提醒
系統 SHALL 每日執行一次排程工作，依各帳單的提醒設定決定提前天數。帳單沒有自訂設定時，SHALL 採預設提前天數 3 天與 1 天；查詢 `due_date` 等於今日加 3 天的未付帳單，並透過 Telegram Bot 發送付款提醒通知。

#### Scenario: 找到到期前 3 天的未付帳單時發送提醒
- **WHEN** 排程工作執行，且資料庫中存在 `due_date` 等於今日加 3 天、尚未付款且未自訂提醒設定的帳單
- **THEN** 系統對每張符合條件的帳單觸發 Telegram 通知，包含銀行名稱、應繳金額與到期日

#### Scenario: 無符合條件的帳單時工作靜默完成
- **WHEN** 排程工作執行，但資料庫中無符合條件的未付帳單
- **THEN** 工作靜默完成，不發送任何通知，不記錄錯誤

#### Scenario: 自訂提前天數取代預設值
- **WHEN** 某帳單的提醒設定 `days_before=[5]`，且其 `due_date` 等於今日加 3 天
- **THEN** 系統 SHALL NOT 對該帳單發送 3 天提醒；當 `due_date` 等於今日加 5 天時 SHALL 發送提醒

### Requirement: 於帳單到期前 1 天發送付款提醒
帳單沒有自訂提醒設定時，系統 SHALL 查詢 `due_date` 等於今日加 1 天的未付帳單，並透過 Telegram Bot 發送緊急付款提醒通知。

#### Scenario: 找到到期前 1 天的未付帳單時發送緊急提醒
- **WHEN** 排程工作執行，且資料庫中存在 `due_date` 等於今日加 1 天、尚未付款且未自訂提醒設定的帳單
- **THEN** 系統對每張符合條件的帳單觸發 Telegram 緊急通知，包含銀行名稱、應繳金額、到期日與明日到期的提示

#### Scenario: 無符合條件的帳單時工作靜默完成
- **WHEN** 排程工作執行，但資料庫中無符合條件的未付帳單
- **THEN** 工作靜默完成，不發送任何通知，不記錄錯誤

### Requirement: 防止同一帳單重複收到同類型提醒
系統 SHALL 以 `(bill_id, reminder_type)` 識別提醒事件，`reminder_type` 為 `"{提前天數}day"`（例如 `3day`、`1day`、`5day`），確保同一張帳單不會因同一提醒類型在重複執行或系統重啟後收到超過一次的 Telegram 提醒。

#### Scenario: 已發送過 3 天提醒的帳單不再重複發送
- **WHEN** 排程工作再次執行，且某張帳單已收到過 3 天提醒
- **THEN** 該帳單不會再次觸發 3 天提醒通知，工作略過該筆記錄

#### Scenario: 發送前帳單已繳
- **WHEN** 提醒列出後、認領或寫入橫幅前，帳單被標記已繳或已刪除
- **THEN** 系統 SHALL NOT 發送該提醒或寫入橫幅，並計為略過

#### Scenario: 不同提前天數的提醒互相獨立
- **WHEN** 某張帳單已收到 3 天提醒通知
- **THEN** 當 1 天提醒的條件符合時，該帳單仍會收到 1 天提醒通知，不受 3 天提醒狀態影響

### Requirement: 付款提醒資料表模型
系統 SHALL 維持 `PaymentReminder` 資料模型的既有欄位與唯一約束，且 `sent_at` 的 Python 端預設值 SHALL 由 naive `datetime.utcnow()` 改為 timezone-aware 的 `datetime.now(UTC)`。

#### Scenario: 建立提醒紀錄
- **WHEN** 建立一筆 `PaymentReminder`
- **THEN** `sent_at` 會自動設定為 timezone-aware UTC datetime

### Requirement: Notify stage 在 chat_id 未設定時優雅跳過
`run_notify_job()` SHALL 在處理任何帳單前檢查 `settings.telegram_chat_id`，若為空則不嘗試發送任何 Telegram 訊息。

#### Scenario: telegram_chat_id 為空
- **WHEN** `TELEGRAM_CHAT_ID` 環境變數未設定或為空字串
- **THEN** notify job SHALL 立即回傳 `NotifySummary(sent_count=0, failed_count=0, errors=[])`
- **THEN** SHALL 寫入 INFO log 說明跳過原因
- **THEN** pipeline exit code SHALL 為 0（無失敗）

### Requirement: Notify stage 單個帳單失敗不影響後續帳單
`run_notify_job()` SHALL 確保在單個帳單通知失敗並 rollback session 後，後續帳單仍能繼續處理，不因 ORM lazy loading 問題而 crash。

#### Scenario: 第一個帳單通知失敗，後續帳單繼續處理
- **WHEN** 第一個帳單的 `send_message` 拋出 exception
- **THEN** `run_notify_job()` SHALL 在 summary.failed_count 記錄該失敗
- **THEN** 後續帳單 SHALL 繼續嘗試發送，不拋出 `MissingGreenlet` exception

