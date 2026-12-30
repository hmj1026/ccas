# notification-delivery Specification

## Purpose

統一新帳單、付款提醒、預算告警、帳單附件解析失敗與 Gmail 授權通知的 Telegram 投遞規則。

## Requirements

### Requirement: 先認領，再確認投遞

系統 SHALL 在 Telegram 發送前持久化認領，收到成功回應後在同一交易清除認領並更新既有投遞標記。合併訊息 SHALL 只包含本次取得認領的事件。

#### Scenario: 已確認送達

- **WHEN** Telegram 確認接受訊息且本地交易成功
- **THEN** 後續執行 SHALL 略過這筆事件

#### Scenario: Telegram 明確拒絕

- **WHEN** Telegram 明確拒絕訊息，或訊息在發送前組裝失敗
- **THEN** 系統 SHALL 釋放認領，容許下一次符合條件時重試

#### Scenario: 投遞結果未確認

- **WHEN** Telegram 回應不明、行程中斷、已送出但確認提交失敗，或無法釋放認領
- **THEN** 系統 SHALL 保留尚未完成的認領供人工查核，且 SHALL NOT 自動重送

#### Scenario: 並行認領

- **WHEN** 多次執行同時選到同一事件
- **THEN** 只有取得認領的執行 SHALL 發送

### Requirement: Telegram 未設定時略過

當 Telegram token 或 chat ID 未設定，系統 SHALL 略過投遞且不留認領。

#### Scenario: Telegram 權杖或聊天室 ID 未設定

- **WHEN** Telegram token 或 chat ID 任一未設定，且有待投遞事件
- **THEN** 系統 SHALL 略過投遞、不呼叫 Telegram 且不建立認領；設定補齊後，該事件 SHALL 仍可由後續符合條件的執行認領

### Requirement: 既有紀錄相容

升級後，既有付款提醒列、解析失敗通知時間與預算告警已通知旗標 SHALL 延續原有判讀。投遞結果中的未確認狀態 SHALL 僅供內部處置，既有批次統計維持原有欄位。

#### Scenario: 既有付款提醒列視為已投遞

- **WHEN** 升級前已有相同 `(bill_id, reminder_type)` 的 `payment_reminders` 列，且沒有待確認認領
- **THEN** 系統 SHALL 判定該通知已投遞並略過，不再次呼叫 Telegram

#### Scenario: 升級前的解析失敗不重新通知

- **WHEN** 升級遷移執行時，既有 `status = 'parse_failed'` 的帳單附件尚無解析失敗通知時間
- **THEN** 遷移 SHALL 將其解析失敗通知時間回填為遷移時間，之後的通知查詢 SHALL 排除 `failure_notified_at` 非空的附件

#### Scenario: 預算告警沿用已通知旗標

- **WHEN** 既有預算告警的 `notified` 為 `true`，或為 `false` 且沒有待確認認領
- **THEN** 系統 SHALL 將 `true` 判讀為已投遞並略過；`false` SHALL 保持可認領投遞

#### Scenario: 未確認狀態不擴充批次統計

- **WHEN** Telegram 投遞結果未確認、送達後確認提交失敗，或先前執行留有待確認認領
- **THEN** 系統 SHALL 保留認領供內部查核且 SHALL NOT 自動重送；notify stage SHALL 將未確認結果計入既有失敗統計，`NotifySummary` SHALL 維持 `sent_count`、`failed_count` 與 `errors` 欄位，不新增未確認狀態欄位

### Requirement: Gmail 授權通知以檔案狀態認領

Gmail 授權告警與到期提醒 SHALL 遵守相同的認領、確認與釋放規則，但認領狀態 SHALL 保存在 token 檔旁的狀態檔並以跨程序檔案鎖保護，不使用資料庫。狀態檔 SHALL NOT 含 token 或其他憑證內容。

#### Scenario: 多個程序同時投遞

- **WHEN** 排程驗證與 pipeline notify stage 同時要投遞同一個授權告警
- **THEN** 只有取得認領的一方 SHALL 發送

#### Scenario: 授權恢復

- **WHEN** 重新授權或成功更新 token
- **THEN** 系統 SHALL 清除授權錯誤與告警認領，之後再次失效 SHALL 可重新告警
