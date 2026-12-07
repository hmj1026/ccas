# taishin-parser Specification

## Purpose
TBD - created by archiving change add-taishin-bank-support. Update Purpose after archive.
## Requirements
### Requirement: TaishinV1Parser 實作 BankParser 介面

系統 SHALL 提供 `TaishinV1Parser` 類別，繼承 `BankParser`，設定 `bank_code = "TAISHIN"` 與 `version = "v1"`，並實作 `can_parse()` 與 `parse()` 方法。

#### Scenario: parser 宣告正確的 bank_code 與 version
- **WHEN** 檢查 `TaishinV1Parser` 的屬性
- **THEN** `bank_code` SHALL 為 `"TAISHIN"`，`version` SHALL 為 `"v1"`

### Requirement: can_parse 正確辨識台新帳單 PDF

`TaishinV1Parser.can_parse()` SHALL 透過 PDF 首頁文字特徵辨識台新銀行信用卡帳單。

#### Scenario: 辨識台新銀行帳單 PDF
- **WHEN** 輸入 PDF 首頁包含「台新」與「信用卡」關鍵字
- **THEN** `can_parse()` SHALL 回傳 `True`

#### Scenario: 拒絕非台新帳單 PDF
- **WHEN** 輸入 PDF 首頁不包含台新銀行特徵關鍵字
- **THEN** `can_parse()` SHALL 回傳 `False`

#### Scenario: 損壞 PDF 不導致例外
- **WHEN** 輸入 PDF 無法開啟或讀取
- **THEN** `can_parse()` SHALL 回傳 `False`，不拋出例外

### Requirement: parse 提取帳單摘要

`TaishinV1Parser.parse()` SHALL 從台新帳單 PDF 提取帳單月份（billing_month）、應繳總額（total_amount）、繳費截止日（due_date）。

#### Scenario: 成功提取帳單摘要
- **WHEN** 輸入有效的台新帳單 PDF
- **THEN** `ParseResult` SHALL 包含格式為 `"YYYY-MM"` 的 billing_month、整數型 total_amount、date 型 due_date

#### Scenario: 摘要欄位缺失時拋出 ParseError
- **WHEN** PDF 中找不到必要的摘要欄位（月份、金額或到期日）
- **THEN** SHALL 拋出 `ParseError`，包含缺失欄位的說明

### Requirement: TAISHIN 繳款截止日 SHALL 支援無冒號空白分隔

`_RE_DUE_DATE` 與 `_RE_ROC_DUE_DATE` MUST 接受「繳款截止日」後面僅有空白而無冒號的格式。

#### Scenario: 民國年日期無冒號
- **GIVEN** 文字含 `繳款截止日 113/11/27`
- **WHEN** 呼叫 `_extract_due_date`
- **THEN** 回傳 `date(2024, 11, 27)`

#### Scenario: 民國年日期有冒號
- **GIVEN** 文字含 `繳款截止日：113/11/27`
- **WHEN** 呼叫 `_extract_due_date`
- **THEN** 回傳 `date(2024, 11, 27)`（向後相容）

### Requirement: TAISHIN 應繳總額 SHALL 優先匹配本期累計應繳金額

`_extract_total_amount` MUST 優先匹配 `本期累計應繳金額`，避免誤抓出現在上方的 `上期應繳總額`。

#### Scenario: 文字同時含本期與上期總額
- **GIVEN** 文字包含 `上期應繳總額 43,642` 與 `本期累計應繳金額 35,366`
- **WHEN** 呼叫 `_extract_total_amount`
- **THEN** 回傳 `35366`

### Requirement: TAISHIN 交易解析 SHALL 支援 ROC 年文字格式

`_extract_transactions` MUST 以行為單位解析真實 PDF 的 ROC 年交易格式，支援 FX 尾綴、國別碼、負數金額與卡號末四碼追蹤。

#### Scenario: 一般 TW 交易含國別碼
- **GIVEN** 文字含 `108/12/13 108/12/18 全國加油站文心站 TAICHU 800 TW`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 產生一筆 `TransactionItem`，`amount=800`、`trans_date=date(2019,12,13)`、`posting_date=date(2019,12,18)`

#### Scenario: 商家缺失時仍保留交易明細
- **GIVEN** 文字含 `114/11/03 114/11/05 1,234 TW`，日期與金額之間沒有商家文字
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 產生一筆 `TransactionItem`，`merchant=""`、`amount=1234`、`trans_date=date(2025,11,3)`、`posting_date=date(2025,11,5)`

#### Scenario: 外幣交易含 FX 尾綴
- **GIVEN** 文字含 `109/01/02 109/01/06 ProDirectSoccer newt newton 3,496 0103 GB GBP 87.78`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 產生一筆 `TransactionItem`，`amount=3496`、`merchant` 含 `ProDirectSoccer`

#### Scenario: 負數退款交易
- **GIVEN** 文字含 `108/12/27 108/12/27 您的付款已收到，謝謝您！ -18,901`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 產生一筆 `TransactionItem`，`amount=-18901`

#### Scenario: 卡號末四碼跟隨 header 行
- **GIVEN** 文字中出現 `(卡號末四碼:1234)` header，隨後出現交易行
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 後續交易的 `card_last4` SHALL 為 `"1234"`

#### Scenario: 包裹交易從相鄰行恢復商家與城市
- **GIVEN** 文字含 `115/10/10 115/10/13 商家A 999 TW`、`商家B`、`115/10/10 115/10/13 9,999 TW`、`TAIPEI`、`商家C`、`115/10/28 115/10/30 999 TW`、`TAIPEI`、`115/11/03 115/11/04 商家D 99 TW`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 依序產生四筆交易，`merchant` 為 `商家A`、`商家B TAIPEI`、`商家C TAIPEI`、`商家D`，`amount` 為 `999`、`9999`、`999`、`99`
- **AND** 商家行與城市行不另外產生交易

#### Scenario: 包裹商家遵循卡片 header 與後續 header 切換
- **GIVEN** `GogoroRewards商務御璽卡 (卡號末四碼:9999)` 之後有 `商家E`、`115/10/23 115/10/27 999 TW`、`商家F`，接著出現 `遠傳 friDay 聯名鈦金卡(一卡通) (卡號末四碼:1111)` 與一筆商家文字位於交易行上的交易
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 包裹交易的 `merchant` 為 `商家E 商家F`、`card_last4` 為 `"9999"`；後續交易的 `card_last4` 為 `"1111"`

#### Scenario: 日期行與卡片 header 不作為缺少商家的前一行
- **GIVEN** 商家缺失的交易行前一行分別是另一筆日期交易行與 `(卡號末四碼:1234)` header
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 這兩筆交易的 `merchant` 都是空字串；header 後的交易仍使用 `card_last4="1234"`

#### Scenario: 已知帳單標籤不作為商家名稱或尾綴
- **GIVEN** `本期應繳總額`、`上期帳單結帳日`、`繳款截止日`、`循環信用利息` 或 `2026年03月份帳單` 緊鄰商家缺失的交易行；或前一行完整為 `台新銀行`、`信用卡帳單`、`信用卡電子帳單`、`Taishin Bank Credit Card Statement` 或 `帳務資訊`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** caption 標籤以子字串比對前一行與後一行；標題只在移除空白後整行完全相同時才被辨識
- **AND** 文字擷取在標題或 caption 字元間加入空白時仍會辨識；`台新銀行自動扣繳` 不因包含標題文字而被拒絕

#### Scenario: 交易欄位表頭與利息列不作為商家名稱
- **GIVEN** 商家缺失的日期交易行前一行是 `消費日 入帳起息日消費明細 新臺幣金額 外幣折算日 消費地 幣別 外幣金額` 或 `循環信用利息 322`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 交易的 `merchant` 為空字串；因沒有有效前置商家，不附加其後的 `TAIPEI`
- **AND** 欄位表頭依辨識到的欄位標籤判斷，不依賴完整字串或固定空格

#### Scenario: 前置文字含獨立金額樣式數字時不作為商家
- **GIVEN** 商家缺失的日期交易行前一行是 `商家 101`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** `merchant` 為空字串，即使該文字原本可能是商家名稱

#### Scenario: 下一筆交易只有在前置行有效時才取得名稱所有權
- **GIVEN** `商家A`、一筆商家缺失的交易行、欄位表頭行、另一筆商家缺失的交易行依序出現
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 欄位表頭不符合商家文字條件，因此既不歸屬下一筆，也不附加為第一筆尾綴；第二筆仍是空商家

#### Scenario: 金額與已知摘要標籤不作為商家尾綴
- **GIVEN** 前一行是有效商家名稱，商家缺失的交易行下一行含金額 `商品 123` 或摘要標籤 `本期累計應繳金額`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 金額行與摘要標籤不會附加到商家
- **AND** 後續行只有在符合商家名稱條件時才歸屬下一筆交易，否則依一般尾綴規則判斷

#### Scenario: 只附加一行符合條件的後續文字
- **GIVEN** 商家缺失的交易行前一行為 `商家A`，後續兩行依序為 `TAIPEI` 與 `商家B`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 交易的 `merchant` 為 `商家A TAIPEI`，且只產生一筆交易

#### Scenario: 負數交易恢復描述並保留退款判定
- **GIVEN** `自動扣款` 緊接在 `115/10/27 115/10/27 -9,999 TW` 前，且 `退款` 緊接在金額為正的商家缺失交易行前
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 前者的 `merchant="自動扣款"`、`amount=-9999`；後者恢復 `merchant="退款"` 並依退款規則轉為負數

#### Scenario: 交易行已有商家時不附加相鄰文字
- **GIVEN** 文字含商家行內已有商家文字的交易，且下一行是 `TAIPEI`
- **WHEN** 呼叫 `_extract_transactions`
- **THEN** 交易的商家與金額維持原值，`TAIPEI` 不會附加到交易

### Requirement: parse 提取交易明細

`TaishinV1Parser.parse()` SHALL 從台新帳單 PDF 提取所有消費交易明細。

#### Scenario: 成功提取多筆交易
- **WHEN** 帳單 PDF 包含多筆消費明細
- **THEN** `ParseResult.transactions` SHALL 包含對應數量的 `TransactionItem`，每筆含 trans_date、merchant、amount

#### Scenario: 可選欄位正確處理
- **WHEN** 交易行包含入帳日與卡號末四碼
- **THEN** `TransactionItem` SHALL 填入 `posting_date` 與 `card_last4`

#### Scenario: 無法解析的交易行被跳過
- **WHEN** 某些交易行格式異常無法解析
- **THEN** parser SHALL 記錄 warning 並跳過該行，不中斷整體解析

### Requirement: parser 自動註冊至 registry

`taishin_v1` 模組載入時 SHALL 自動將 `TaishinV1Parser` 實例註冊至 `ParserRegistry`。

#### Scenario: import 後 registry 包含 TAISHIN parser
- **WHEN** `ccas.parser.banks.taishin_v1` 模組被 import
- **THEN** `registry.resolve("TAISHIN", "v1")` SHALL 回傳包含 `TaishinV1Parser` 的候選列表

#### Scenario: banks/__init__.py 自動 import taishin_v1
- **WHEN** `ccas.parser.banks` 套件被 import
- **THEN** `taishin_v1` 模組 SHALL 被自動載入，確保 parser 註冊生效

