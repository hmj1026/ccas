# ADR-0007: 券商對帳單與信用卡帳單分開儲存

## Status

Accepted（2026-12-29，issue #320 的 maintainer 決議。）

## Context

Issue #320 要求使用者可自行啟用券商對帳單收取。投資交易不應計入信用卡消費或預算，
收取失敗也不應影響信用卡帳單匯入。第一版先保存可供外部代理整理的文字。
部分券商以身分證字號作為 PDF 密碼，解密後的文件也可能印有完整字號。

## Decision

券商對帳單與 App 查看通知記入 `investment_statements`，以 Gmail message 和 part
跨券商來源去重。每次收取另記入 `investment_runs`，與信用卡執行紀錄分開。

PDF 僅在記憶體內下載、解密與擷取文字，不保留檔案。以 `master.key`（Fernet）加密
未遮罩的原文，將密文與處理狀態一併寫入資料庫，日後可調整遮罩規則。

依 [ADR-0001](0001-agent-notion-trust-boundary.md) 第 5 點，CLI 與 MCP 對外輸出前，
先將所有長度至少六個字元的已存 PDF 密碼替換為 `[REDACTED_SECRET]`，再將符合
`[A-Z]\d{9}` 的字串替換為 `[REDACTED_ID]`，最後套用 `sanitize_text`。
密碼庫讀取失敗時停止輸出。

## Considered Options

- **共用 `staged_attachments`**：信用卡流程可能取走券商文件或將其標記為待人工審查。
- **另存加密文字檔**：檔案與資料庫狀態無法一併提交，中斷後還需清理孤兒檔案。
- **保留加密 PDF**：[ADR-0003](0003-statement-pdfs-encrypted-at-rest.md) 為了下載、
  強制重解析與一次性連結而保留信用卡帳單 PDF。券商附件可從原信重新下載，
  因此選擇不留存，仍遵守明文 PDF 不落檔的要求。

## Consequences

- 信用卡消費統計、預算、付款提醒及既有 MCP 查詢均不含投資資料。
- CCAS 無法提供券商 PDF 下載。遺失 `master.key` 時必須重新收取，原信已刪除時無法重抓。
- 各券商的交易與持股結構化解析留待後續 issue。
