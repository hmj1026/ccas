# notification-delivery Specification

## Purpose

統一新帳單、付款提醒、預算告警與帳單附件解析失敗的 Telegram 投遞規則。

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

### Requirement: 既有紀錄相容

升級後，既有付款提醒列、解析失敗通知時間與預算告警已通知旗標 SHALL 延續原有判讀。投遞結果中的未確認狀態 SHALL 僅供內部處置，既有批次統計維持原有欄位。
