<!-- Verified: 2026-09-15 | Canonical details: ../current-implementation.md -->

# Data

> 先看 [目前實作總覽](./current-implementation.md) 取得資料流；本文件只保留
> 資料表、狀態值、索引與 migration 的細節。

## Database

SQLite + aiosqlite, WAL mode + `PRAGMA busy_timeout=30000`（per-connection on `connect`，避開 scheduler heartbeat / worker / backend GET 的 WAL 寫入競爭），async sessions (`expire_on_commit=False`)

ORM: SQLAlchemy 2.0 (`Mapped[T]` style) in `backend/src/ccas/storage/models.py`
SQLite triggers 同步維護 `updated_at`（避開 ORM `onupdate=` 在 Core-style bulk UPDATE 不觸發的問題）。

## Tables

### bills
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | autoincrement |
| bank_code | str | |
| billing_month | str | |
| total_amount | int | TWD（整數元） |
| min_payment | int? | Minimum payment；TWD 整數元，未擷取時為 NULL |
| closing_date | date? | Closing date；未擷取時為 NULL |
| due_date | date? | NULL 僅用於銀行註明「無需繳款」、應繳 <= 0 且有交易的帳單；此類帳單建立時即 `is_paid=1`（ADR-0005） |
| due_date_estimated | bool | default 0；CTBC 部分帳單繳款期為估計值，不直接列於 PDF（v0.4.0+） |
| is_paid | bool | |
| is_notified | bool | default False, set after Telegram notify |
| file_path | str? | |
| created_at | datetime | |
| parse_method | str? | parser／OCR 使用方式；解析 metadata migration 後可為 NULL |
| parse_confidence | float? | parser 對結果的信心分數 |
| needs_review | bool? | 是否需要人工複核；低信心、交叉檢查失敗等情況都可能觸發，CTBC 商家名稱無法辨識時也會標示 |
| review_reasons | JSON? | 人工複核原因清單；CTBC 會記錄商家名稱無法辨識的交易筆數 |
| **UQ** | (bank_code, billing_month) | |

#### Bank parser support for summary metadata

未支援或無法從帳單文字層可靠擷取的欄位保留為 `NULL`。

CTBC 民國年格式的商家名稱多半是內嵌的 1-bit 點陣圖，同一描述在各列共用位元組相同的點陣圖。Parser 以 `image_mask_bitmap()` 取出點陣圖本身交給 Tesseract：先加 10 px 白邊辨識，空白時改讀未加邊的點陣圖，兩者皆空白才退回該列 300 dpi 頁面渲染的裁切（舊路徑）。同一份帳單內相同點陣圖只辨識一次，因此同一描述的各列得到同一段文字；頁面渲染會在每列以不同的次像素位置重新取樣，曾使同一描述讀成多種文字（#250）。無法解碼點陣圖的圖片（含以 JBIG2、JPX、DCT、CCITT 等不產生原始位元列的濾鏡儲存者，或測試替身）直接走頁面渲染。點陣圖讀出的文字再經 `banks/ctbc/merchant_bitmap.py` 以點陣圖本身校正：字型把全形破折號 `－` 畫成 24×3 px、數字「一」畫成 30×2 px 的橫槓，Tesseract 兩者都讀成「一」；橫槓數與文字中橫槓類字元數相符時依序比對，短槓改為 `－`，橫槓黏到鄰字、長度不明或數量不符時保留原文。文字結尾是接在其他文字後的英文字母時，另取 Tesseract 字框計算墨跡塊：字框下的墨跡塊與前一字字框右側（須落在空白欄）的墨跡塊都恰好比字母少一個，且不合併 1 px 間隙時塊數不變（間隙可能在字母內也可能在兩字母之間，合併後數目改變就無法判定），才刪除最後一個字母；Tesseract 偶爾把兩個字母框疊在同一墨跡塊上，只看字框範圍會誤刪真實字母。頁面渲染讀法沒有點陣圖可比對，不套用這些校正。

CTBC 會用既有 Tesseract 路徑 OCR 文字層缺少描述的渲染欄位，裁切範圍取同列入帳日右緣至金額左緣；每頁只渲染一次，再逐列裁切。裁切範圍為單行文字，描述若換行至第二行，只會辨識第一行。OCR 有文字時以清理後的文字作為商家名稱；OCR 不可用、失敗或沒有結果時，保留「商家名稱無法辨識」佔位並在 `review_reasons` 記錄未辨識筆數。只有仍有佔位商家的交易會觸發這項複核原因，該提示不降低信心分數。

| 銀行 | `min_payment`（最低應繳） | `closing_date`（結帳日） |
|------|--------------------------|--------------------------|
| CATHAY | 支援 — 同行格式 `CATHAY_REAL_OLD_TEXT` 有「本期最低應繳總額 2,715」；也支援 `$N元` 金額列於「新臺幣最低應繳」標籤上方，見 `CATHAY_SHORT_DATE_PAYMENT_SLIP_TEXT`。 | 支援 — 優先擷取「帳單結帳日」標示值；未標示時取第 1 頁第一列「完整民國日期後僅接一筆金額」的日期，且須早於繳費截止日。此格式由維護者依 #191 回報者對照帳單影像的確認採納（先例：#180）。 |
| CTBC | 支援 — page 1 `( ) <total> <rate>%` 下一行的金額，須與總額相符；最後一頁有 `$<total>( ) $<min>( )` 時也須相符。 | 支援 — 先讀「帳單結帳日」標籤，否則讀頁 2 `<日期> <五個金額> +<總額>` 列；`+` 金額須與總額相符。裸欄位位置經回報者對照渲染帳單影像確認（#192）。 |
| ESUN | 支援 — `ESUN_REAL_PAGE1_TEXT` 與 #120 樣本有最低應繳欄位及金額。 | 支援 — 標籤為點陣圖，讀第 1 頁「`<日期> <預借現金額度> / <信用額度> 元`」列的日期，且須早於到期日 45 天內（#281）。 |
| FUBON | 不支援 — fixture 沒有最低應繳金額。 | 支援 — `FUBON_REAL_PAGE1_TEXT` 以「帳單結帳日」表頭及欄位位置擷取。 |
| SINOPAC | 支援 — `SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT` 有「本期最低應繳金額」欄。 | 支援 — 同 fixture 有「您的結帳日 2026/03/12」。 |
| TAISHIN | 支援 — `TAISHIN_REAL_SUMMARY_TEXT` 有「本期最低應繳金額 5,234」。 | 支援 — `TAISHIN_REAL_SUMMARY_TEXT` 有「帳單結帳日 109/01/12」。 |
| UBOT | 支援 — 擷取頁面 1 與應繳總額同一「優惠注意事項」列的第二金額；維護者已對照帳單影像確認此未標籤位置（#190，先例：#180）。 | 支援 — 擷取緊接「已申請自動轉帳」列、同列接著利率的民國日期；維護者已對照帳單影像確認其為結帳日。 |

### transactions
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | |
| bill_id | int FK(bills) | cascade delete |
| trans_date | date | |
| posting_date | date? | |
| merchant | str | 商家名稱；有商家名稱更正時為更正後的名稱 |
| parsed_merchant | str? | 解析商家文字；只有套用商家名稱更正的交易才有值（ADR-0006） |
| amount | int | TWD（整數元） |
| kind | str | `spending` / `payment` / `installment_principal`；解析時計算一次，消費彙總只查 `spending` |
| currency | str | default "TWD" |
| original_amount | int? | foreign currency |
| card_last4 | str? | |
| installment_current/total | int? | |
| category | str? | filled by classifier or manual override |
| note | str? | |
| manual_category_override | bool | default 0；true 時 classifier 不再覆寫 category |
| tags | JSON | default `[]` |
| merchant_alias | str | default ""；使用者自訂顯示名 |
| created_at | datetime | |
| updated_at | datetime | trigger 維護 |
| **IX** | (category, trans_date), trans_date | analytics filter + bill detail list 加速（v0.4.0+） |

### categories
keyword (str, UQ) -> category (str), source (str, `"seed"` / `"user"`)

### bank_configs
bank_code (str, UQ), bank_name, gmail_filter, pdf_password_rule?, active_parser_version, is_active

### staged_attachments
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | |
| bank_code | str | |
| source_type | str | `attachment` / `web_fetch` |
| gmail_message_id | str | |
| gmail_attachment_id | str | legacy, 舊資料保留 |
| gmail_part_id | str? | dedupe key（Gmail MIME part），舊列 NULL 時 fallback 檔名 |
| message_date | datetime | |
| original_filename | str | |
| staged_path | str? | 相對 STAGING_DIR 路徑 |
| status | str | staged/decrypted/decrypt_failed/parsed/parse_skipped/parse_failed/manual_review_needed/failed/fetch_expired/fetch_credentials_missing |
| error_reason | str? | |
| failure_notified_at | datetime? | 解析失敗通知的送達確認 |
| failure_delivery_claimed_at | datetime? | 發送前的認領，保留供查核 |
| **UQ** | (gmail_message_id, gmail_part_id) | |

### payment_reminders
bill_id (FK), reminder_type, sent_at, delivery_claimed_at? | **UQ** (bill_id, reminder_type)

### reminder_settings  *(每張 bill 可選擇覆寫預設提醒策略)*
| Column | Type | Notes |
|--------|------|-------|
| bill_id | int PK FK(bills) | |
| enabled | bool | default 1 |
| days_before | JSON | default `[3, 1]`；提醒提前天數 |
| channel | str | default `telegram`；`telegram` / `ui_banner` / `both` / `none`（`none` 等同停用） |
| created_at / updated_at | datetime | trigger 維護 |

### reminder_banners  *(總覽頁付款提醒橫幅)*
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | |
| bill_id | int FK(bills) | |
| kind | str | `"{d}day"`（排程）或 `test`（設定頁測試） |
| created_at | datetime | |
| expires_at | datetime | 排程 1 天、測試 10 分鐘 |
| **UQ** | (bill_id, kind) | 重寫時延長 `expires_at` |

### classification_rules  *(使用者自訂分類規則，優先於 keyword categories)*
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | |
| pattern | str | |
| pattern_type | str | `keyword` / `exact` / `regex` |
| category_id | int FK(categories.id) | |
| priority | int | default 0；DESC 排序 |
| enabled | bool | default 1 |
| created_at / updated_at | datetime | trigger 維護 |
| **IX** | (priority DESC, enabled) | classifier 熱路徑 |

### merchant_corrections  *(商家名稱更正，ADR-0006)*
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | |
| bank_code | str | 與 `bills.bank_code` 相同的純文字，無 FK |
| parsed_text | str | 解析商家文字原樣，完全相等比對 |
| corrected_text | str | 更正後的商家名稱 |
| created_at / updated_at | datetime | trigger 維護 |
| **UQ** | (bank_code, parsed_text) | `uq_merchant_corrections_bank_parsed_text` |
| **CK** | parsed_text <> corrected_text | `ck_merchant_corrections_changes_text` |

解析寫入交易時套用（`services/merchant_corrections.correct_merchant`）；建立、修改、刪除更正時以 `services/merchant_corrections.sync_transactions` 比對 `COALESCE(parsed_merchant, merchant)` 改寫既有交易，所以更正不會接續。

### budgets
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | |
| scope | str | `monthly_total` / `monthly_bank` / `monthly_category` |
| scope_ref | str? | bank_code 或 category 名；scope=`monthly_total` 時 NULL |
| amount_ntd | int | NTD 整數元（不乘 100，無單位換算） |
| alert_threshold_percent | int | default 80 |
| enabled | bool | default 1 |
| created_at / updated_at | datetime | trigger 維護 |
| **IX** | (scope, scope_ref) | |

### budget_alerts
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | |
| budget_id | int FK(budgets) | |
| period_year_month | str(7) | `YYYY-MM` |
| threshold_breached_percent | int | |
| current_amount_ntd | int | NTD 整數元 |
| triggered_at | datetime | |
| acknowledged_at | datetime? | UI ack 後寫入 |
| notified | bool | default 0；告警是否已送出通知 |

### pipeline_runs  *(pipeline-operations-center)*
| Column | Type | Notes |
|--------|------|-------|
| id | str(36) PK | UUID |
| job_id | str(64) | RQ job id |
| status | str(16) | `queued` / `running` / `succeeded` / `failed` / `cancelled` |
| triggered_by | str(32) | UI 使用者 / scheduler / cli |
| params | JSON | PipelineOptions 序列化 |
| current_stage | str(16)? | ingest / decrypt / parse / classify / notify |
| current_stage_processed | int | default 0 |
| current_stage_total | int | default 0 |
| stage_summary | JSON | 各 stage `{stage, ok, fail, elapsed_ms, counts, errors}` |
| error_message | text? | |
| terminal_reason | str(32)? | retry exhaustion / manual review reason；nullable，無 default |
| started_at / completed_at | datetime? | |
| created_at / updated_at | datetime | trigger 維護 |
| **IX** | created_at DESC、status | |

> `DbProgressReporter.stage_finished` 對 `database is locked` 自動重試 3 次（0.1 / 0.5 / 2 秒 backoff），保護 `stage_summary` RMW 不被 WAL 寫入競爭中斷（PR #6 / #11）。

### bank_settings  *(setup wizard — 取代 bank_configs.is_active 的細項)*
code(PK), enabled, display_name?, notes?, created_at, updated_at（trigger 維護）

### bank_secrets  *(setup wizard — 加密的 PDF 密碼)*
bank_code(PK), encrypted_password, created_at, updated_at（trigger 維護）

### gmail_oauth_state  *(setup wizard — OAuth PKCE state)*
state(PK), code_verifier, created_at

### bank_login_credentials  *(setup wizard — 銀行網銀登入憑證)*
composite PK `(bank_code, credential_key)`、encrypted_value、created_at、updated_at

## Relationships

```
Bill 1--* Transaction      (cascade delete)
Bill 1--* PaymentReminder
Bill 1--1 ReminderSetting  (per-bill override)
Budget 1--* BudgetAlert
Category 1--* classification_rules
PipelineRun (no FK，獨立紀錄)
```

## Migrations (依 down_revision 鏈序)

| Rev | Description |
|-----|-------------|
| 2b407df3b1b5 | Initial tables (bills, transactions, categories, bank_configs) |
| 08828cd4e8ca | Add staged_attachments |
| c3a1f5e8d9b2 | Add payment_reminders |
| ca5a1f05744d | Add bill.is_notified column |
| 11ca9b74b00c | Add staged_attachment.source_type (`attachment` / `web_fetch`) |
| 1334f4fe5f73 | Add staged_attachment.gmail_part_id + switch UQ to `(message_id, part_id)` |
| 066eb5d1c70c | Add categories.source (`"seed"` / `"user"`) |
| 2570bbdebf54 | Add setup tables (bank_settings、bank_secrets、gmail_oauth_state) + updated_at triggers |
| 0a2c400f1179 | Add pipeline_runs（含 stage_summary、created_at DESC index、updated_at trigger） |
| b72e619af430 | Add pipeline_runs.terminal_reason（nullable） |
| a4b8c2d6e0f1 | Add transactions user fields (manual_category_override、tags、merchant_alias、updated_at) + (category, trans_date) index |
| 5f9d4a7b3c8e | Add classification_rules、budgets、budget_alerts（含 priority DESC index） |
| 9b3e2c8a4f10 | Add reminder_settings（per-bill override，含 updated_at trigger） |
| ec74b5138c9f | Add missing supporting indexes |
| f3a9d8c1b2e4 | Rename budget amount columns to NTD units |
| c1d2e3f4a5b6 | Add transactions category and merchant indexes |
| 65070f49fd2d | Add transactions.trans_date index（bill detail list 加速查詢，v0.4.0） |
| a344841591e6 | Add bills.due_date_estimated（CTBC estimated due date marker，v0.4.0） |
| 413739f494ff | Add budget_alerts.notified |
| 7f3ae66246a3 | Add bank_login_credentials |
| d4e7f2a1b9c3 | Add bills parse metadata (`parse_method`, `parse_confidence`, `needs_review`, `review_reasons`) |
| a8c3f1d7e520 | Add staged_attachments.failure_notified_at（既有 parse_failed 回填為已通知） |
| 076d4249c6f3 | Persist unconfirmed notification claims on reminders, alerts and attachments |
| c7e2a9d4b6f1 | Add reminder_banners（付款提醒橫幅，UQ (bill_id, kind)） |
| e91a72c4d608 | Add nullable bills.min_payment and bills.closing_date |
| f21a8c4d9b73 | Add transactions.kind and backfill from bank-specific classification rules |
| a9c4e7f2b1d8 | Add bill_foreign_balances（雙幣卡外幣應繳餘額，ADR-0004） |
| b8e5d2c41f07 | Make bills.due_date nullable（無需繳款的帳單，batch 重建；downgrade 回填帳單月份最後一天） |
| c4f7a2e9d1b3 | Add merchant_corrections 與 nullable transactions.parsed_merchant（原生 ADD COLUMN，不重建 transactions；downgrade 先把 merchant 改回 parsed_merchant） |
| d6e8f0a2b4c6 | 恢復 transactions、budgets updated_at triggers 與 budget_alerts 降冪索引，不重建資料表 |
