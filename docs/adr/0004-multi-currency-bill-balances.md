# ADR-0004: 雙幣卡外幣應繳以附屬餘額掛載於單一信用卡帳單

## Status

Accepted（2026-12-11，issue #245 的 triage 決議。）

## Context

雙幣卡（例如玉山銀行、永豐銀行）會在同一份帳單月份 PDF 的摘要表中，同時列出臺幣與一或多個外幣的本期應繳總金額與最低應繳金額（例如 `TWD -63` 搭配 `JPY 6,000.00`）。

CCAS 現有的領域模型與外部契約建立在「一家銀行在一個帳單月份對應唯一一張**信用卡帳單（Bill）**」之上：資料庫以 `(bank_code, billing_month)` 為唯一鍵，外部代理（Agent）與 Notion 對帳用的**穩定識別鍵（Reconciliation identity）**也以此為基礎，且總覽、分析、付款提醒與預算皆假設 `Bill.total_amount` 為臺幣整數。

## Decision

維持「一銀行一帳單月份唯一一張**信用卡帳單（Bill）**」，不依幣別拆分 `Bill`。非臺幣的本期應繳金額與最低應繳金額以附屬的**外幣應繳餘額（Foreign currency balance）**結構掛載於 `Bill` 之下：

- `Bill.total_amount` 與 `Bill.min_payment` 維持為臺幣（TWD）的單一真相來源，外幣應繳餘額僅存非 TWD 幣別，不重複儲存 TWD。
- 外幣金額以精確十進位（`Decimal`／十進位字串）儲存與傳輸，避免 SQLite 浮點誤差，也不要求各呼叫端維護 ISO-4217 小數位表。
- 整張信用卡帳單維持單一 `is_paid` 狀態，不逐幣別拆分付款狀態機。

## Considered Options

- **依幣別拆帳單，將唯一鍵改為 `(bank_code, billing_month, currency)`**：模型表面上較對稱，但會破壞既有的 `(bank_code, billing_month)` 唯一性與外部代理對帳用的穩定識別鍵，且所有既有的 `SUM(Bill.total_amount)` 總覽與統計查詢都必須加幣別過濾，否則會將不同幣別金額直接相加。
- **以最小單位整數（minor units）存外幣金額**：如 `USD 12.34` 存 `1234`、`JPY 6000` 存 `6000`，但前端、CLI、Telegram 通知與外部代理都必須各自查表換算小數位，增加不一致風險。
- **每個外幣餘額獨立追蹤 `is_paid`**：較貼近雙幣卡分帳戶扣款，但會大幅複雜化付款提醒、總覽待繳計算與既有標記已繳 API；在確認有實際核銷痛點前不引入。

## Consequences

- 既有穩定識別鍵、帳單唯一性約束、總覽與分析頁的臺幣加總查詢皆維持向後相容，無幣別混算風險。
- 帳單列表、詳情、MCP／CLI 與 Telegram 通知需額外呈現附屬的 `foreign_balances`，讓使用者與外部代理能看見外幣應繳金額。
- 若未來需要將外幣交易明細入庫分類或逐幣別追蹤已繳狀態，可在此結構上以獨立 issue 擴充，無需推翻既有帳單主鍵。
