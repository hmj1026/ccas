# bank-parser-contract Specification

## Purpose
TBD - created by archiving change parser-engine. Update Purpose after archive.
## Requirements
### Requirement: 定義統一的 bank parser 介面
系統 SHALL 為所有 bank parser 定義統一介面，至少包含 `can_parse(pdf)` 與 `parse(pdf)` 兩個方法。

#### Scenario: `can_parse()` 僅負責格式辨識
- **WHEN** parser 收到某份 PDF 輸入
- **THEN** `can_parse()` 只回應該 parser 是否支援該格式，而不負責資料持久化

#### Scenario: `parse()` 回傳結構化結果
- **WHEN** 某個 parser 確認自己可以處理輸入 PDF
- **THEN** `parse()` 會回傳一個結構化 `ParseResult`，供後續 orchestrator 使用

### Requirement: `ParseResult` 必須包含帳單摘要與交易明細
系統 SHALL 定義 `ParseResult`，至少包含帳單月份、應繳總額、到期日與交易明細列表；每筆交易明細需帶有日期、商家、金額與其他可用欄位。

#### Scenario: 解析結果包含帳單主資料
- **WHEN** parser 成功解析一份帳單 PDF
- **THEN** `ParseResult` 會包含足以建立 `Bill` 的主資料欄位

#### Scenario: 解析結果包含多筆交易
- **WHEN** 帳單 PDF 內含多筆消費明細
- **THEN** `ParseResult` 的交易列表會包含所有可辨識交易，供後續建立 `Transaction` 紀錄

### Requirement: `due_date` 必須從 PDF 內容解析取得
系統 SHALL 要求每個 bank parser 從帳單 PDF 中提取繳費截止日（`due_date`），作為 `ParseResult` 的必要欄位。此欄位是 Telegram 到期提醒與 `/upcoming` 功能的資料來源。唯一例外是銀行註明「無需繳款」的信用卡帳單（見下一個 Requirement 與 `docs/adr/0005-bill-without-due-date.md`）。

#### Scenario: 成功從 PDF 提取到期日
- **WHEN** 帳單 PDF 中包含明確的繳費截止日資訊
- **THEN** parser 會將該日期正規化後填入 `ParseResult.due_date`

#### Scenario: PDF 中無法找到到期日
- **WHEN** 帳單 PDF 中的到期日資訊無法辨識或不存在，且不符合「無需繳款」的完整證據
- **THEN** parser 會嘗試使用 `bank_configs` 中的 fallback 規則推算到期日；若仍無法判定，則將該附件標記為 `parse_failed` 並記錄缺少到期日的原因（`DueDateNotFoundError`，訊息 `找不到繳費截止日`）

### Requirement: 銀行註明無需繳款的帳單可沒有 `due_date`
系統 SHALL 僅在三項證據同時成立時接受 `ParseResult.due_date` 為 `None`：bank parser 在帳單上讀到銀行的「無需繳款」通知（`SummaryLayout.no_payment_due`，結果記為 `ParseResult.no_payment_due=True`）、應繳總額小於或等於 0、且至少解析出一筆消費交易。通用解析品質檢查（`必要欄位 due_date 無效`）SHALL 強制這三項證據，使任何 bank parser 都無法把擷取失敗的截止日變成沒有截止日的帳單。OCR 與 LLM fallback 候選 SHALL 仍必須帶有截止日。Bank parser SHALL 以例外型別（`DueDateNotFoundError`）而非例外訊息文字判斷缺少截止日。

#### Scenario: 無需繳款且有交易的帳單成為沒有截止日的信用卡帳單
- **WHEN** 帳單印有「無需繳款」、應繳總額為 0 或負數、讀不到繳費截止日，且解析出至少一筆消費交易
- **THEN** parser SHALL 回傳 `due_date=None`、`no_payment_due=True` 的 `ParseResult`，並通過解析 gate

#### Scenario: 無需繳款但沒有交易
- **WHEN** 帳單印有「無需繳款」、應繳總額為 0、讀不到繳費截止日，且沒有消費交易
- **THEN** 若也沒有被略過的外幣消費列，附件 SHALL 判定為零結帳單並略過；否則 SHALL 以 `找不到繳費截止日` 解析失敗

#### Scenario: 仍有應繳金額
- **WHEN** 帳單印有「無需繳款」字樣但應繳總額大於 0，且讀不到繳費截止日
- **THEN** parser SHALL 以 `找不到繳費截止日` 解析失敗

#### Scenario: 缺少截止日但沒有銀行通知
- **WHEN** 結果 `due_date=None` 但沒有 `no_payment_due`、應繳總額大於 0 或沒有交易
- **THEN** 通用解析品質檢查 SHALL 產生阻擋性的 `必要欄位 due_date 無效`，候選不得持久化

