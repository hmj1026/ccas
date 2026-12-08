# sinopac-parser Specification

## Purpose
TBD - created by archiving change add-sinopac-bank-support. Update Purpose after archive.
## Requirements
### Requirement: SinopacV1Parser 實作 BankParser 介面

系統 SHALL 提供 `SinopacV1Parser` 類別，繼承 `BankParser`，設定 `bank_code = "SINOPAC"` 與 `version = "v1"`，並實作 `can_parse()` 與 `parse()` 方法。

#### Scenario: parser 宣告正確的 bank_code 與 version
- **WHEN** 檢查 `SinopacV1Parser` 的屬性
- **THEN** `bank_code` SHALL 為 `"SINOPAC"`，`version` SHALL 為 `"v1"`

### Requirement: can_parse 正確辨識永豐帳單 PDF

`SinopacV1Parser.can_parse()` SHALL 透過 PDF 首頁文字特徵辨識永豐銀行信用卡帳單。

#### Scenario: 辨識永豐銀行帳單 PDF
- **WHEN** 輸入 PDF 首頁包含「永豐銀行」與「信用卡」關鍵字
- **THEN** `can_parse()` SHALL 回傳 `True`

#### Scenario: 拒絕非永豐帳單 PDF
- **WHEN** 輸入 PDF 首頁不包含永豐銀行特徵關鍵字
- **THEN** `can_parse()` SHALL 回傳 `False`

#### Scenario: 損壞 PDF 不導致例外
- **WHEN** 輸入 PDF 無法開啟或讀取
- **THEN** `can_parse()` SHALL 回傳 `False`，不拋出例外

### Requirement: parse 提取帳單摘要

`SinopacV1Parser.parse()` SHALL 從永豐帳單 PDF 提取帳單月份（billing_month）、應繳總額（total_amount）、繳費截止日（due_date）。

#### Scenario: 成功提取帳單摘要
- **WHEN** 輸入有效的永豐帳單 PDF
- **THEN** `ParseResult` SHALL 包含格式為 `"YYYY-MM"` 的 billing_month、整數型 total_amount、date 型 due_date

#### Scenario: 摘要欄位缺失時拋出 ParseError
- **WHEN** PDF 中找不到必要的摘要欄位（月份、金額或到期日）
- **THEN** SHALL 拋出 `ParseError`，包含缺失欄位的說明

### Requirement: parse 提取交易明細

`SinopacV1Parser.parse()` SHALL 將已辨識的消費、退款、回饋及繳款交易列保留在 `ParseResult.transactions`。現有 `_is_refund_row` 關鍵字與負值判斷 SHALL 將退款／回饋／自扣列的金額正規化為負數，不得因此丟棄交易列；此行為不變。帳單繳款列仍供交易列表與對帳使用，消費彙總及適用的解析品質加總則依共享 payment-row 判定排除。

#### Scenario: 成功提取多筆消費

- **WHEN** 帳單 PDF 包含多筆正常消費行
- **THEN** `ParseResult.transactions` SHALL 包含對應數量的 `TransactionItem`

#### Scenario: MM/DD 外幣交易附註不污染商家或臺幣金額
- **GIVEN** PDF 文字含 `"11/03 11/05 1234 SHOP TOKYO 1,234 11/04 JPY12,345.00"`
- **WHEN** parser 處理該行
- **THEN** `transactions` SHALL 包含 `trans_date=2026-11-03`、`posting_date=2026-11-05`、`card_last4="1234"`、`merchant="SHOP TOKYO"`、`amount=1234` 的 `TransactionItem`

#### Scenario: 沒有卡號時仍解析 MM/DD 外幣交易列
- **GIVEN** PDF 文字含 `"11/03 11/05 SHOP TOKYO 1,234 11/04 JPY12,345.00"`
- **WHEN** parser 處理該行
- **THEN** `transactions` SHALL 包含 `merchant="SHOP TOKYO"`、`amount=1234` 且 `card_last4` 為 `None` 的 `TransactionItem`

#### Scenario: 退款 keyword 行保留為負數交易

- **GIVEN** PDF 文字含有效交易列 `"05/10 05/11 退款-網路購物 1,234"`
- **WHEN** parser 處理該行
- **THEN** 該 row SHALL 出現在 `transactions` 且 `amount=-1234`

#### Scenario: 負金額行保留為負數交易

- **GIVEN** PDF 文字含有效交易列 `"05/12 05/13 7-ELEVEN -120"`
- **WHEN** parser 處理該行
- **THEN** 該 row SHALL 出現在 `transactions` 且 `amount=-120`

#### Scenario: 行首負號標記保留為負數交易

- **GIVEN** `_is_refund_row` 收到 raw line `"-05/15 XX商店 500"`
- **WHEN** parser 處理該行
- **THEN** 該列若被交易版面解析，SHALL 保留在 `transactions` 並以負數金額表示

#### Scenario: 正常消費不被誤殺

- **GIVEN** PDF 文字含 `"05/20 全家便利商店 85"`
- **WHEN** parser 處理該行
- **THEN** 該 row SHALL 出現在 `transactions`

#### Scenario: 商家中段含「退」字不被誤殺

- **GIVEN** 商家字串 `"退一步咖啡"`（refund keyword 不在前綴）
- **WHEN** `_is_refund_row` 判斷
- **THEN** 回傳 `False`

### Requirement: parser 自動註冊至 registry

`sinopac_v1` 模組載入時 SHALL 自動將 `SinopacV1Parser` 實例註冊至 `ParserRegistry`。

#### Scenario: import 後 registry 包含 SINOPAC parser
- **WHEN** `ccas.parser.banks.sinopac_v1` 模組被 import
- **THEN** `registry.resolve("SINOPAC", "v1")` SHALL 回傳包含 `SinopacV1Parser` 的候選列表

#### Scenario: banks/__init__.py 自動 import sinopac_v1
- **WHEN** `ccas.parser.banks` 套件被 import
- **THEN** `sinopac_v1` 模組 SHALL 被自動載入，確保 parser 註冊生效

