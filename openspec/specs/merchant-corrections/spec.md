# merchant-corrections Specification

## Purpose
商家名稱更正：使用者確認某家銀行的某段解析商家文字應改為哪個商家名稱，系統立即套用於既有消費交易，並在之後每次解析時再次套用。決策與取捨見 `docs/adr/0006-merchant-corrections-applied-at-parse-time.md`。

## Requirements
### Requirement: 商家名稱更正資料模型

系統 SHALL 以 `merchant_corrections` 資料表保存商家名稱更正，欄位為 `id`、`bank_code`（TEXT，not null）、`parsed_text`（TEXT，not null，解析商家文字原樣，不正規化）、`corrected_text`（TEXT，not null）、`created_at`、`updated_at`；`(bank_code, parsed_text)` SHALL 唯一，且 `parsed_text` SHALL 不等於 `corrected_text`。`transactions` SHALL 新增 nullable 欄位 `parsed_merchant`：只有套用更正的交易保存解析商家文字，其餘為 NULL。

#### Scenario: 未套用更正的交易

- **WHEN** 某筆交易的商家文字沒有對應的商家名稱更正
- **THEN** 該交易的 `parsed_merchant` SHALL 為 NULL，`merchant` 為解析商家文字

#### Scenario: migration 降版還原商家名稱

- **WHEN** 資料庫降版到本功能之前的版本
- **THEN** 系統 SHALL 先把 `parsed_merchant` 非 NULL 的交易的 `merchant` 改回 `parsed_merchant`，再移除 `parsed_merchant` 欄位與 `merchant_corrections` 資料表

### Requirement: 解析時套用商家名稱更正

解析寫入交易時，系統 SHALL 以帳單銀行與解析商家文字完全相等比對商家名稱更正；符合時 `merchant` SHALL 寫入更正後的商家名稱、`parsed_merchant` SHALL 寫入解析商家文字，且交易性質 SHALL 依更正後的商家名稱判定。解析品質檢查與摘要勾稽 SHALL 仍使用解析商家文字。force 重解析 SHALL 再次套用目前的更正。

#### Scenario: 符合的更正

- **WHEN** 銀行 A 有更正「解析商家文字 X → 商家名稱 Y」，且銀行 A 的帳單解析出商家文字 X
- **THEN** 新交易的 `merchant` SHALL 為 Y，`parsed_merchant` SHALL 為 X

#### Scenario: 其他銀行的更正不套用

- **WHEN** 只有銀行 B 有「X → Y」的更正，且銀行 A 的帳單解析出商家文字 X
- **THEN** 新交易的 `merchant` SHALL 為 X，`parsed_merchant` SHALL 為 NULL

#### Scenario: 商家名稱無法辨識不被更正

- **WHEN** 交易的商家為商家名稱無法辨識的佔位文字
- **THEN** 系統 SHALL NOT 改寫該交易的商家名稱

#### Scenario: force 重解析再次套用

- **WHEN** 已有更正的帳單附件被 force 重解析
- **THEN** 重建的交易 SHALL 套用同一筆更正

### Requirement: 套用並記住

系統 SHALL 提供 `/api/merchant-corrections`（需 API 認證）：`GET /texts` 依銀行與解析商家文字分組列出交易筆數與目前的更正（可依銀行與至少 2 字元的關鍵字篩選，排除商家名稱無法辨識）；`GET ""` 列出已保存的更正與目前套用筆數；`POST ""` 建立更正並同步既有交易；`PUT /{id}` 修改更正後的商家名稱並重新同步；`DELETE /{id}` 先把交易還原為解析商家文字再刪除更正。同步 SHALL 比對 `COALESCE(parsed_merchant, merchant)`，與更正在同一個資料庫交易提交，並重新判定交易性質與消費類別；手動分類覆寫的交易 SHALL 保留使用者設定的消費類別。目前沒有交易的解析商家文字 SHALL 仍可建立更正。

#### Scenario: 建立更正同步既有交易

- **WHEN** 使用者為銀行 A 的解析商家文字 X 建立「X → Y」
- **THEN** 銀行 A 所有解析商家文字為 X 的交易 SHALL 改為商家名稱 Y，並依 Y 重新判定消費類別，回應 SHALL 含更新筆數與保留手動分類的筆數

#### Scenario: 更正不接續

- **WHEN** 同時存在「A → B」與「B → C」
- **THEN** 解析商家文字為 A 的交易 SHALL 為 B，不是 C

#### Scenario: 刪除更正還原交易

- **WHEN** 使用者刪除「X → Y」
- **THEN** 套用該更正的交易 SHALL 還原為商家名稱 X，`parsed_merchant` 為 NULL，並重新判定消費類別

#### Scenario: 拒絕無效的更正

- **WHEN** 更正後的商家名稱為空白、等於解析商家文字、含敏感資料，或解析商家文字為商家名稱無法辨識，或同銀行同解析商家文字已有更正
- **THEN** 系統 SHALL 回應 422 與不含資料表結構的訊息，且不改變任何交易

### Requirement: 商家名稱更正設定頁

前端 SHALL 在設定區提供「商家名稱更正」頁（`/settings/merchant-corrections`）：可依銀行與關鍵字列出解析商家文字、筆數與目前更正，輸入商家名稱後按「套用並記住」並在確認對話框看到將更新的筆數；下方列出已保存的更正，刪除前的確認對話框 SHALL 說明交易會還原為解析商家文字。套用或刪除成功後 SHALL 重新載入更正、交易與洞察資料，並保留搜尋條件。

#### Scenario: 套用前確認筆數

- **WHEN** 使用者在某段解析商家文字輸入商家名稱並按「套用並記住」
- **THEN** 前端 SHALL 先顯示含交易筆數的確認對話框，確認後才送出建立請求
