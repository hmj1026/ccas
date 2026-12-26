# parse-result-schema Specification

## Purpose
TBD - created by archiving change harden-bill-parsing-pipeline. Update Purpose after archive.
## Requirements
### Requirement: 解析結果攜帶方法與信心欄位

系統 SHALL 讓 `ParseResult`（及其序列化後的帳單資料）攜帶 `parse_method`（值為 `rules`｜`ocr`｜`llm`）與 `parse_confidence`（0.0～1.0 浮點數）欄位。所有路徑共用 `0.85` 作為「信心足夠」的固定契約閾值。候選通過全域採用閘門的條件 SHALL 為：信心在 `0.0`～`1.0` 範圍內且 `parse_confidence >= 0.85`，並且符合以下其一：`needs_review=False` 且 `review_reasons[]` 為空；或 `needs_review=True` 且 `review_reasons[]` 非空，每項原因對應的 `QualityFinding` 皆為 `blocking=False`。信心分數 SHALL 以可重現的欄位證據計算：`field_score = 有效必要帳單欄位數 / 4`（`bank_code`、`billing_month`、`total_amount`、`due_date`），`check_score = 通過的適用交叉檢查數 / 適用交叉檢查總數`，最後以小數點後兩位的 decimal `ROUND_HALF_UP` 規則四捨五入 `0.7 * field_score + 0.3 * check_score`；必要欄位或阻擋性交叉檢查無法通過時仍須依結果標記 `needs_review` 與原因。適用檢查包含有 `statement_balance` 時的一項摘要勾稽（交易為零筆時仍執行）、可判定時的日期區間與有末四碼時的格式。Rules 結果沒有摘要且有交易時不執行金額檢查，並附不降低信心的非阻擋審查原因；沒有摘要、零筆交易且應繳總額非零時， SHALL 附阻擋原因。OCR／LLM 結果沒有摘要時，僅在有交易時執行既有的消費交易加總檢查。沒有適用檢查時 `check_score` SHALL 為 `1.0`。非阻擋審查原因本身不降低 `parse_confidence`。既有規則解析（未經 OCR／LLM）在所有必要欄位及適用交叉檢查通過時 SHALL 產生 `parse_method="rules"`、`parse_confidence=1.0` 作為預設值。摘要勾稽 SHALL 排除帳單繳款列，並將其餘交易（含退款及分期本金）計入明細；帳單繳款列僅在銀行代碼、修剪後完整商家文字與負金額符合共享判定表時識別。日期區間與卡號格式檢查仍涵蓋全部交易。

#### Scenario: 既有規則解析的預設值

- **WHEN** 某筆帳單透過既有銀行 parser 規則成功解析，未觸發 OCR 或 LLM
- **THEN** 該筆 `ParseResult` SHALL 帶有 `parse_method="rules"` 且 `parse_confidence=1.0`

#### Scenario: OCR fallback 解析的方法標記

- **WHEN** 某筆帳單透過 OCR fallback 路徑解析成功
- **THEN** 該筆 `ParseResult` SHALL 帶有 `parse_method="ocr"`，且 `parse_confidence` SHALL 反映該次辨識的信心程度（非固定 1.0）

#### Scenario: 低信心分數的計算可重現

- **WHEN** 某候選有 3 個有效必要帳單欄位，且所有適用交叉檢查通過
- **THEN** `field_score` SHALL 為 `0.75`、`check_score` SHALL 為 `1.0`、`parse_confidence` SHALL 為 `0.83`，因此該候選低於 `0.85` 閾值，不得視為最終結果

### Requirement: 需要人工審查的解析結果附帶原因清單

系統 SHALL 讓解析信心低於 `0.85`、未通過交叉檢查，或 parser 附加非阻擋審查原因的結果帶有 `needs_review=True` 與非空的 `review_reasons[]`，每個原因為可讀的字串描述。全域採用閘門 SHALL 以 `ParseResult.findings` 中每筆 `QualityFinding` 的 `blocking` 旗標識別非阻擋審查原因；`review_reasons[]` 僅為其可讀文字，不參與判定。非阻擋審查原因是 parser 提供、需保留給使用者檢視但不質疑解析欄位且不要求另一解析候選的原因；目前範例為 CTBC 無法辨識一筆交易的商家名稱。非阻擋審查原因本身不降低信心分數；若結果另有低信心或交叉檢查等阻擋原因，則不通過全域採用閘門。被採用的結果 SHALL 將 `needs_review` 與 `review_reasons[]` 持久化至 `Bill`。

#### Scenario: 摘要勾稽的任一子條件不符時附帶阻擋原因

- **WHEN** 摘要自洽、非繳款明細合計或摘要已繳金額與解析結果不一致
- **THEN** 該筆結果 SHALL 帶有 `needs_review=True`，且 `review_reasons[]` SHALL 逐一列出以「摘要勾稽不符」開頭並包含兩側金額的原因

#### Scenario: 摘要勾稽在零筆交易時仍執行

- **WHEN** `statement_balance` 存在、交易明細為空，且摘要本期新增為非零
- **THEN** 明細完整性 SHALL 不通過並產生阻擋性的摘要勾稽原因

#### Scenario: Rules 結果有交易但沒有摘要

- **WHEN** Rules parser 解析出交易，但沒有取得 `statement_balance`
- **THEN** 結果 SHALL 保留 `parse_confidence`，並在 `review_reasons[]` 中包含「讀不到帳單摘要，未執行摘要勾稽」，其 `QualityFinding` 為 `blocking=False`

#### Scenario: Rules 結果沒有摘要且應繳總額非零

- **WHEN** Rules parser 沒有取得 `statement_balance`、沒有解析出交易，且 `total_amount > 0`
- **THEN** 結果 SHALL 帶有阻擋原因「讀不到帳單摘要且沒有交易明細」

#### Scenario: OCR 或 LLM 結果沒有摘要時保留明細加總檢查

- **WHEN** OCR 或 LLM 結果沒有 `statement_balance` 且有交易
- **THEN** 排除帳單繳款列後的消費交易加總 SHALL 與 `total_amount` 比較並在不符時產生阻擋原因

#### Scenario: 通過所有檢查的結果不需審查

- **WHEN** 解析結果通過 schema 驗證與全部交叉檢查
- **THEN** 該筆結果 SHALL 帶有 `needs_review=False` 且 `review_reasons[]` 為空陣列

#### Scenario: 低於固定閾值附帶原因

- **WHEN** 候選的 `parse_confidence` 為 `0.83`，且沒有其他更高信心候選
- **THEN** 該筆結果 SHALL 帶有 `needs_review=True`，且 `review_reasons[]` SHALL 包含可讀的低信心原因

#### Scenario: 無審查原因且信心達標時通過全域採用閘門

- **WHEN** 候選的 `parse_confidence` 在 `0.0`～`1.0` 範圍內且至少為 `0.85`，`needs_review=False` 且 `review_reasons[]` 為空
- **THEN** 該候選 SHALL 通過全域採用閘門

#### Scenario: 僅有非阻擋審查原因時保留旗標但不降低信心

- **WHEN** parser 為結果標記一個非阻擋審查原因，例如 CTBC 有一筆交易的商家名稱無法辨識，且必要欄位與適用交叉檢查皆有效
- **THEN** 該筆結果 SHALL 保留 `needs_review=True` 與 `review_reasons[]`，`parse_confidence` SHALL 依欄位與交叉檢查證據計算而不因該非阻擋審查原因降低，該原因的 `QualityFinding` 為 `blocking=False`
- **AND** 該候選 SHALL 通過全域採用閘門

#### Scenario: 非阻擋審查原因與其他審查原因並存時不通過全域採用閘門

- **WHEN** 結果同時有非阻擋審查原因及低信心或交叉檢查失敗原因
- **THEN** `review_reasons[]` 含阻擋原因，該候選 SHALL 不通過全域採用閘門

#### Scenario: 非阻擋審查原因隨採用結果持久化

- **WHEN** 只有非阻擋審查原因且信心達標的候選通過全域採用閘門並建立 `Bill`
- **THEN** `Bill.needs_review` SHALL 為 `True`，且 `Bill.review_reasons[]` SHALL 保留所有該原因

### Requirement: JSON Schema 以 Pydantic model 衍生，並鎖定同步

系統 SHALL 保留內部 `ParseResult`／`TransactionItem` 的 dataclass 邊界，並提供一個專責的 Pydantic `BillParseResultSchema` model（包含帳單欄位、四個解析中繼資料欄位與巢狀交易欄位）。`schemas/bill_parse_result.schema.json` SHALL 由 `BillParseResultSchema.model_json_schema()` 產生，並以自動化測試保證 checked-in 檔案內容與目前 model 產生的 schema 一致。

#### Scenario: Model 變更後 schema 檔案過期

- **WHEN** `BillParseResultSchema` 或其對應的 `ParseResult` 欄位新增或修改，但 `schemas/bill_parse_result.schema.json` 未同步更新
- **THEN** 對應的同步鎖定測試 SHALL 失敗，阻止該變更在未更新 schema 檔案的情況下通過

### Requirement: 新增欄位不改變既有 parser 呼叫方式

系統 SHALL 讓 `parse_method`/`parse_confidence`/`needs_review`/`findings` 四個欄位皆有預設值（`review_reasons` 為由 `findings` 衍生的唯讀屬性），既有 7 家銀行 parser 的 `parse()` 實作 SHALL 不需要修改即可通過既有測試。

#### Scenario: 既有 parser 測試不需修改

- **WHEN** 執行既有 7 家銀行 parser 的既有測試套件
- **THEN** 所有測試 SHALL 維持通過，不需要因新增欄位而修改 parser 實作或測試斷言
