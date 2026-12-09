# llm-reference-parsing Specification

## Purpose
TBD - created by archiving change harden-bill-parsing-pipeline. Update Purpose after archive.
## Requirements
### Requirement: LLM 參考路徑預設關閉，且由獨立開關控制

系統 SHALL 提供設定項 `BILL_PARSE_LLM_REFERENCE_ENABLED`（預設 `False`），只有在此開關開啟時，規則／OCR 候選未通過 `parse-result-schema` 定義的全域採用閘門或解析失敗後，才呼叫 LLM 參考路徑；規則／OCR 路徑通過全域採用閘門的候選（包括僅帶非阻擋審查原因者）SHALL 停止後續路徑。LLM 參考路徑的前置檢查 SHALL 拒絕任何 `needs_review=True` 的輸出，因此 LLM 候選不會帶有非阻擋審查原因。此開關關閉時規則／OCR route 仍須繼續。

#### Scenario: 開關關閉時不呼叫 LLM

- **WHEN** `BILL_PARSE_LLM_REFERENCE_ENABLED=False` 且某筆帳單規則／OCR 解析失敗或候選未通過全域採用閘門
- **THEN** 系統 SHALL 不對外發起任何 LLM 呼叫；若沒有任何候選通過全域採用閘門，intake SHALL 將附件標記為 `parse_failed` 並記錄錯誤原因，且不得將被拒絕的候選寫入 `Bill`／`Transaction`

#### Scenario: 開關開啟時於全域採用閘門未通過時觸發

- **WHEN** `BILL_PARSE_LLM_REFERENCE_ENABLED=True` 且規則／OCR 解析失敗或候選未通過 `parse-result-schema` 的全域採用閘門
- **THEN** 系統 SHALL 呼叫 LLM 參考路徑取得候選解析結果

### Requirement: LLM 輸出需通過 schema 與交叉檢查才可採用

系統 SHALL 讓 LLM 參考路徑的輸出先通過 `parse-result-schema` 定義的 schema 驗證及交叉檢查（排除帳單繳款列後的明細加總 vs 帳單欄位、日期區間合理性、末四碼格式；日期與卡號檢查仍涵蓋全部交易），並且必須通過 `parse-result-schema` 定義的全域採用閘門。未通過 schema 驗證、前置檢查、交叉檢查或全域採用閘門的輸出 SHALL 直接丟棄並記錄拒絕事件，不得保留為候選或寫入 `Bill`／`Transaction` 正式欄位；若所有路徑皆無候選通過全域採用閘門，intake SHALL 將附件標記為 `parse_failed` 並記錄錯誤原因。帳單繳款列依 `ccas.shared.payment_rows` 的精確銀行、商家與負金額條件辨識；退款仍抵減加總。

#### Scenario: LLM 輸出通過驗證

- **WHEN** LLM 參考路徑回傳的結構化資料通過 schema 驗證、全部交叉檢查及全域採用閘門
- **THEN** 系統 SHALL 將其視為 `parse_method="llm"` 的正式解析結果並寫入

#### Scenario: LLM 輸出未通過驗證

- **WHEN** LLM 參考路徑回傳的資料未通過交叉檢查（例如明細加總與帳單總額不符）
- **THEN** 系統 SHALL 丟棄該輸出、記錄拒絕事件，且不得將其保留為候選或寫入 `Bill`／`Transaction` 正式欄位
- **AND** 若沒有其他候選通過全域採用閘門，intake SHALL 將附件標記為 `parse_failed` 並記錄錯誤原因

### Requirement: 沿用既有雲端憑證，不新增第二組秘密

系統 SHALL 讓 LLM 參考路徑沿用既有 `anthropic_api_key`（`SecretStr`）設定，不得新增獨立於既有憑證管理之外的第二組 API 金鑰設定。

#### Scenario: 憑證缺失時的行為

- **WHEN** `BILL_PARSE_LLM_REFERENCE_ENABLED=True` 但 `anthropic_api_key` 未設定
- **THEN** 系統 SHALL 在啟動或首次呼叫時明確記錄設定錯誤，並讓解析流程退回規則／OCR 路徑而非中斷整個 pipeline

### Requirement: 每次呼叫需留下不含內容的稽核紀錄

系統 SHALL 為每次 LLM 參考呼叫記錄一筆結構化 log，至少包含帳單識別資訊與時間戳，SHALL 不包含帳單內容或個資，並沿用既有 `RedactingFilter` 保護。

#### Scenario: 稽核紀錄可回答「哪一筆帳單、何時送出」

- **WHEN** 稽核人員查詢某段時間內的 LLM 參考呼叫紀錄
- **THEN** 系統 SHALL 能提供足以回答「哪些帳單、何時」的結構化 log，且該 log 不含帳單原始內容

### Requirement: LLM 呼叫使用獨立逾時預算

系統 SHALL 為 LLM 參考路徑設定獨立於既有 `PDF_PARSE_TIMEOUT_SECONDS` 的逾時預算。逾時 SHALL 視為 LLM 參考失敗，回傳無 LLM 候選並記錄逾時；parse orchestration SHALL 依既有 fallback 順序使用通過全域採用閘門的候選，若沒有候選通過全域採用閘門，則將附件標記為 `parse_failed` 並保存錯誤原因。逾時不得拖慢或阻塞其他帳單的處理。

#### Scenario: LLM 呼叫逾時

- **WHEN** LLM 參考呼叫超過其獨立逾時預算
- **THEN** 系統 SHALL 將該次呼叫視為失敗、回傳無 LLM 候選，且不得阻塞其他帳單的處理
- **AND** parse orchestration SHALL 依既有 fallback 順序使用通過全域採用閘門的候選；若沒有候選通過全域採用閘門，則將附件標記為 `parse_failed` 並保存錯誤原因
