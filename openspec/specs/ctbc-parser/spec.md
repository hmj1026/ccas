# ctbc-parser Specification

## Purpose
TBD - created by archiving change ctbc-parser-v1. Update Purpose after archive.
## Requirements
### Requirement: CTBC v1 parser 可辨識中國信託帳單格式

系統 SHALL 提供 CTBC v1 parser，透過 `can_parse()` 判斷已解密 PDF 是否為中國信託信用卡帳單。辨識基於第一頁文字中的特徵標記（須同時包含「中國信託」與「信用卡」相關關鍵字），不執行完整解析。

#### Scenario: 辨識 CTBC 帳單

- **WHEN** 收到一份已解密的中國信託信用卡帳單 PDF
- **THEN** `can_parse()` SHALL 回傳 `True`

#### Scenario: 排除非 CTBC 帳單

- **WHEN** 收到一份非中國信託的帳單 PDF（如國泰世華、玉山）
- **THEN** `can_parse()` SHALL 回傳 `False`

#### Scenario: 處理無法開啟的 PDF

- **WHEN** 收到一份損毀或無法開啟的 PDF
- **THEN** `can_parse()` SHALL 回傳 `False`，不拋出例外

### Requirement: CTBC v1 parser 可提取帳單摘要

系統 SHALL 從 CTBC 帳單 PDF 提取帳單月份、應繳總額、繳費截止日三項摘要資訊。

#### Scenario: 成功提取帳單摘要

- **WHEN** 解析一份標準 CTBC 帳單 PDF
- **THEN** `ParseResult` SHALL 包含：
  - `bank_code` 為 `"CTBC"`
  - `billing_month` 為 `"YYYY-MM"` 格式
  - `total_amount` 為正整數（元為單位）
  - `due_date` 為有效日期

#### Scenario: 帳單摘要缺失

- **WHEN** PDF 中找不到繳費截止日或應繳總額
- **THEN** parser SHALL 拋出 `ParseError`，訊息中包含缺失欄位名稱

#### Scenario: 真實 CTBC 帳單端到端解析驗證

- **WHEN** 透過真實 pipeline 從 Gmail 下載並解密 CTBC 帳單 PDF 後進行解析
- **THEN** DB 中 SHALL 建立 `Bill` 記錄（`bank_code=CTBC`），且對應的 `Transaction` 記錄筆數大於 0，每筆交易的 `amount` 為正整數。`merchant` 可為空字串（真實 CTBC PDF 的商家名稱為圖片，無法由 pdfplumber 提取）

### Requirement: CTBC v1 parser 可提取交易明細

系統 SHALL 從 CTBC 帳單 PDF 提取所有交易明細行。ROC 格式交易列若在入帳日期與金額間含有文字，該文字 SHALL 作為商戶名稱並優先於圖片 OCR；否則 SHALL 依交易列的垂直位置配對商戶圖片，tesseract 可用時透過 OCR 提取，找不到圖片或 tesseract 不可用時 fallback 為空字串。商戶圖片為內嵌 1-bit image mask 時，OCR SHALL 讀取點陣圖本身（墨跡為深色、加 10 px 白邊），該讀法為空時改讀未加邊的點陣圖，仍為空時才讀該列頁面渲染的裁切；同一份帳單中位元組相同的點陣圖 SHALL 只辨識一次並得到相同文字。

#### Scenario: 商戶圖片以內嵌點陣圖辨識
- **WHEN** ROC 交易列配對到可解碼的內嵌點陣圖且 tesseract 可用
- **THEN** OCR SHALL 讀取加白邊的點陣圖而非頁面渲染

#### Scenario: 相同點陣圖的列得到相同商戶名稱
- **WHEN** 同一份帳單有多列配對到位元組相同的點陣圖
- **THEN** 該點陣圖 SHALL 只辨識一次，各列 `merchant` SHALL 相同

#### Scenario: 點陣圖讀不到文字時退回頁面渲染
- **WHEN** 加白邊與未加邊的點陣圖讀法皆為空
- **THEN** 該列 SHALL 改用頁面渲染裁切的 OCR 結果，與未讀點陣圖時相同

#### Scenario: 依點陣圖橫槓長度區分全形破折號與「一」
- **WHEN** 點陣圖讀法含「一」，且點陣圖中孤立橫槓的數量與文字中橫槓類字元（`一`、`-`、`－`）數量相同
- **THEN** 依序對應後，畫成短槓的「一」SHALL 改為 `－`（U+FF0D），畫成長槓者 SHALL 保留；前後皆為 ASCII 英數字的「一」SHALL 留給 hyphen 正規化

#### Scenario: 依點陣圖墨跡塊刪除多讀的結尾英文字母
- **WHEN** 點陣圖讀法以接在其他文字後的英文字母結尾，字框中的結尾字母與文字一一對應，且字框下與前一字右側（邊界落在空白欄）的墨跡塊數都恰好比字母數少一，且不合併 1 px 間隙時塊數仍相同
- **THEN** 最後一個英文字母 SHALL 被刪除；任一條件不成立或該列文字來自頁面渲染時，文字 SHALL 保持不變

#### Scenario: 橫槓幾何無法判定時保留原文
- **WHEN** 橫槓黏到鄰近字形、長度不屬於任一已知字形，或數量與文字不符，或該列文字來自頁面渲染
- **THEN** 商戶名稱 SHALL 不因橫槓規則改變

#### Scenario: 成功提取交易明細
- **WHEN** 解析一份含有 N 筆交易的 CTBC 帳單
- **THEN** `ParseResult.transactions` SHALL 包含 N 筆 `TransactionItem`，每筆包含：
  - `trans_date`：交易日期
  - `merchant`：商家名稱（OCR 提取或空字串）
  - `amount`：金額（整數，元為單位）

#### Scenario: ROC 格式商戶名稱 OCR 提取
- **WHEN** 解析 ROC 格式帳單且 tesseract 可用
- **THEN** `TransactionItem.merchant` SHALL 包含從商戶圖片 OCR 辨識的文字

#### Scenario: ROC 格式列內含單字元商戶名稱
- **WHEN** 解析 `114/09/03 114/09/05 A 123 5678 TW` 交易列
- **THEN** SHALL 建立一筆 `TransactionItem`，`merchant` 為 `A`，且日期、金額與 `card_last4` 正確

#### Scenario: ROC 格式列內含多字元商戶名稱
- **WHEN** 解析入帳日期與金額間含有多字元商戶文字的 ROC 交易列
- **THEN** SHALL 建立一筆 `TransactionItem`，並將該文字作為 `merchant`

#### Scenario: ROC 商戶圖片依交易列位置配對
- **WHEN** 兩筆有商戶圖片的 ROC 交易列之間有一筆無圖片、但列內含商戶文字的交易
- **THEN** 各交易 SHALL 保留自身商戶名稱；中間交易採用列內文字，前後交易採用各自位置的圖片 OCR 結果

#### Scenario: ROC 格式 OCR 不可用 fallback
- **WHEN** 解析沒有列內商戶文字的 ROC 格式帳單且 tesseract 不可用
- **THEN** `TransactionItem.merchant` SHALL 為空字串 `""`，不影響其他欄位提取

#### Scenario: 交易包含卡號末四碼
- **WHEN** 帳單交易明細中包含卡號資訊
- **THEN** `TransactionItem.card_last4` SHALL 填入對應的四位數字字串

#### Scenario: 交易包含入帳日期
- **WHEN** 帳單交易明細中包含入帳日期
- **THEN** `TransactionItem.posting_date` SHALL 填入對應日期

### Requirement: CTBC v1 parser 可處理多頁表格

系統 SHALL 正確處理跨頁的交易明細表格，將所有頁面的交易合併為單一 transactions tuple。

#### Scenario: 跨頁交易明細

- **WHEN** 帳單交易明細跨越 2 頁以上
- **THEN** `ParseResult.transactions` SHALL 包含所有頁面的交易，不遺漏跨頁行

### Requirement: CTBC v1 parser 輸出不可變資料

`parse()` 回傳的 `ParseResult` 與其中的 `TransactionItem` SHALL 為不可變物件（frozen dataclass）。

#### Scenario: ParseResult 不可變性

- **WHEN** 嘗試修改 `ParseResult` 或 `TransactionItem` 的屬性
- **THEN** SHALL 拋出 `FrozenInstanceError`

### Requirement: CTBC v1 parser 自動註冊到 registry

CTBC v1 parser 模組被 import 時 SHALL 自動將 parser 實例註冊到全域 registry。

#### Scenario: import 後可被 registry 發現

- **WHEN** import `ccas.parser.banks.ctbc_v1` 模組
- **THEN** `registry.resolve("CTBC")` SHALL 回傳包含 CtbcV1Parser 的候選列表

### Requirement: CTBC OCR 後處理校正商家名稱

系統 SHALL 對 CTBC parser 從 tesseract OCR 取得的商家名稱字串套用字元校正，至少涵蓋兩類：(1) ASCII 字元之間的「一」字正規化為 hyphen `-`；(2) 品牌關鍵字白名單替換（如「百鋼」→「百貨」、「鐵包」→「購物卡」等 CTBC 常見誤辨）。校正 MUST 僅影響 CTBC parser，MUST NOT 變更其他銀行 parser 或 shared OCR helper。

#### Scenario: ASCII-anchored hyphen 正規化

- **GIVEN** OCR 回傳字串 `"ICP一統一超商"` 或 `"網路家庭分期01一06"`
- **WHEN** `normalize_ocr_merchant` 處理該字串
- **THEN** 回傳值 SHALL 為 `"ICP-統一超商"` / `"網路家庭分期01-06"`

#### Scenario: 中文 context 的「一」字不被動到

- **GIVEN** OCR 回傳字串 `"統一超商門市"`
- **WHEN** `normalize_ocr_merchant` 處理該字串
- **THEN** 回傳值 SHALL 仍為 `"統一超商門市"`（「一」兩側非 ASCII，不替換）

#### Scenario: 品牌白名單替換

- **GIVEN** OCR 回傳字串 `"統一時代百鋼台北店"`
- **WHEN** `normalize_ocr_merchant` 處理該字串
- **THEN** 回傳值 SHALL 為 `"統一時代百貨台北店"`

#### Scenario: 白名單先於 hyphen 正規化

- **GIVEN** 白名單含 `"X一Mart" → "X-Mart"` 同時 hyphen 規則也會 match
- **WHEN** `normalize_ocr_merchant` 處理 `"X一Mart"`
- **THEN** 最終結果 SHALL 只命中白名單一次，不疊加雙重轉換

#### Scenario: 空字串不變

- **GIVEN** OCR fallback 回傳 `""`
- **WHEN** `normalize_ocr_merchant` 處理該字串
- **THEN** 回傳值 SHALL 仍為 `""`，且不拋例外

#### Scenario: CTBC parser 呼叫點

- **WHEN** `CtbcV1Parser.parse()` 從 OCR 取得 merchant 字串並即將構造 `TransactionItem`
- **THEN** 字串 SHALL 先經 `normalize_ocr_merchant` 處理再寫入 `TransactionItem.merchant`

#### Scenario: 其他銀行不受影響

- **WHEN** `CathayV1Parser.parse()` 處理 merchant 字串
- **THEN** `normalize_ocr_merchant` SHALL NOT 被呼叫，該字串 SHALL 不經 CTBC 專屬校正

