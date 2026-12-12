# payment-reminders-management Specification

## Purpose
TBD - created by archiving change bills-management-and-insights. Update Purpose after archive.
## Requirements
### Requirement: GET /api/reminders/settings 列出付款提醒

系統 SHALL 提供 `GET /api/reminders/settings` 端點，回傳所有 `PaymentReminder`（既有 model）含關聯的 `Bill` 元資料（bank、period、due_date、total_amount）與當前提醒設定（enabled、days_before、channel）。Response SHALL 為陣列、按 due_date ASC 排序、僅包含「未來 60 天內 due 的 bills」（不含已過期）。

#### Scenario: 列出未到期帳單的提醒

- **WHEN** 前端呼叫 `GET /api/reminders/settings`
- **THEN** response SHALL 含未來 60 天內到期的 bill 對應 reminder、含完整 reminder 設定欄位

#### Scenario: 無需繳款的帳單不出現在列表

- **WHEN** 某 bill 因銀行註明無需繳款而沒有 `due_date`
- **THEN** SHALL 不出現在 `GET /api/reminders/settings` 回應中；`PUT /api/reminders/{bill_id}/settings` 與 `POST /api/reminders/{bill_id}/test` 對它 SHALL 回 409，因為沒有任何金額到期

#### Scenario: 過期 bill 不出現在列表

- **WHEN** 某 bill due_date 已過 7 天
- **THEN** SHALL 不出現在 `GET /api/reminders/settings` 回應中（避免列表噪音）

### Requirement: PUT /api/reminders/{bill_id}/settings 更新提醒

系統 SHALL 提供 `PUT /api/reminders/{bill_id}/settings` 端點 body `{enabled?, days_before?, channel?}`，partial upsert 該帳單在 `reminder_settings` 的設定列。`days_before` SHALL 為 0 到 30 之間整數的陣列（0 代表到期當天）。`channel` enum SHALL 含 `telegram`、`ui_banner`、`both`、`none`。

#### Scenario: 啟用 reminder

- **WHEN** body `{enabled: true, days_before: [3], channel: "telegram"}`
- **THEN** 系統 SHALL upsert 對應設定、回 200

#### Scenario: 不存在的 bill 回 404

- **WHEN** `PUT /api/reminders/99999/settings`、bill 不存在
- **THEN** SHALL 回 404

#### Scenario: 422 invalid days_before

- **WHEN** body `{days_before: [-5]}` 或 `{days_before: [31]}`
- **THEN** SHALL 回 422

#### Scenario: 422 invalid channel

- **WHEN** body `{channel: "email"}`（不在 enum 內）
- **THEN** SHALL 回 422

### Requirement: POST /api/reminders/{bill_id}/test 立即測試發送

系統 SHALL 提供 `POST /api/reminders/{bill_id}/test` 端點，依該帳單設定的 channel 立即測試一次（不影響真實排程、不寫入 `payment_reminders` 寄送紀錄）。回 `{sent: bool, channel: str, detail: str}`。

#### Scenario: 測試 telegram 推送

- **WHEN** channel="telegram"、Telegram bot 已設定、使用者點「測試發送」
- **THEN** 系統 SHALL 推一則測試訊息到設定的 chat_id、回 `sent: true`、訊息內容以「[測試] 」開頭

#### Scenario: telegram 未設定時錯誤訊息明確

- **WHEN** channel="telegram"、Telegram token 或 chat id 未設定
- **THEN** SHALL 回 `sent: false`，`detail` 說明 Telegram 未設定

#### Scenario: ui_banner 測試只觸發 ui 端

- **WHEN** channel="ui_banner"、使用者點測試
- **THEN** SHALL 寫入 `kind="test"`、10 分鐘 TTL 的橫幅紀錄、回 `sent: true`，且 SHALL NOT 推 Telegram；dashboard 載入時可見「[測試] ...」橫幅

#### Scenario: both 同時測試兩個管道

- **WHEN** channel="both"、使用者點測試
- **THEN** SHALL 寫入測試橫幅並推 Telegram 測試訊息

#### Scenario: none 不做任何事

- **WHEN** channel="none"、使用者點測試
- **THEN** SHALL 回 `sent: false`，不推 Telegram、不寫入橫幅

### Requirement: /settings/reminders 前端頁面

系統 SHALL 提供 `frontend/src/pages/settings/reminders.tsx`，路由 `/settings/reminders`。頁面 SHALL 為列表，每項含 bill 摘要（銀行 / 期別 / 到期日 / 金額）+ enabled toggle + days_before slider + channel select + 「測試發送」按鈕。

#### Scenario: 列表按到期日排序

- **WHEN** 頁面載入完成
- **THEN** 列表 SHALL 按到期日 ASC（最近到期在最上）

#### Scenario: enabled toggle 樂觀更新

- **WHEN** 使用者 toggle 某 reminder enabled
- **THEN** UI SHALL 立即顯示新狀態、同時送 PUT；API 失敗 SHALL revert + toast

#### Scenario: days_before slider 0-30

- **WHEN** 使用者調整 days_before slider
- **THEN** slider 範圍 SHALL 為 0-30、debounce 500ms 後送 PUT

#### Scenario: channel select 含四選項

- **WHEN** 使用者點 channel select
- **THEN** 選項 SHALL 為 `Telegram`、`UI Banner`、`兩者`、`停用`（對應 enum `telegram` / `ui_banner` / `both` / `none`）

#### Scenario: 測試按鈕回饋

- **WHEN** 使用者點「測試發送」、API 回 `{sent: true}`
- **THEN** 系統 SHALL toast 「測試訊息已發送至 Telegram」（依 channel 文案調整）

### Requirement: scheduler 提醒推送依設定執行

每日付款提醒排程 SHALL 依各帳單 `reminder_settings` 設定執行（無設定列時採預設：啟用、`[3, 1]`、`telegram`）：`enabled=false` 跳過、`days_before` 決定提前天數、`channel` 決定推送目的地（telegram / ui_banner / both）。`channel="none"` 等同 `enabled=false`。到期日為估算值的帳單，SHALL 以 `[今日+d, 今日+d+3]` 放寬比對。

#### Scenario: enabled=false 不推送

- **WHEN** 排程執行、某帳單設定 enabled=false 或 channel="none"
- **THEN** SHALL 不對該帳單推送任何訊息或寫入橫幅、log INFO 紀錄已跳過

#### Scenario: channel=both 同時推 Telegram + ui_banner

- **WHEN** 排程命中某帳單 channel="both"
- **THEN** SHALL 同時推 Telegram 訊息與寫入橫幅紀錄；任一失敗不阻斷另一

#### Scenario: ui_banner 紀錄寫入 dashboard 可見資料源

- **WHEN** 排程推 ui_banner 提醒
- **THEN** SHALL 寫入 `reminder_banners`（`(bill_id, kind)` 唯一、TTL 1 天），且 `GET /api/overview` 的 `reminder_banners` SHALL 回傳未過期且帳單未繳的橫幅

#### Scenario: Telegram 未設定時橫幅照常寫入

- **WHEN** Telegram token 或 chat id 未設定、某帳單 channel="ui_banner" 或 "both"
- **THEN** SHALL 略過 Telegram 並照常寫入橫幅

