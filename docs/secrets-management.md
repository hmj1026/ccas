# Secrets Management

本文件說明 CCAS 的本機 secrets 儲存、備份與 rotate 行為。

## 檔案與資料表

| 項目 | 預設位置 | 用途 |
|---|---|---|
| `master.key` | `${CCAS_DATA_LOCATION}/secrets/master.key` | Fernet 對稱金鑰，用來解密 `bank_secrets`、Gmail OAuth 憑證、staging 帳單 PDF 與券商對帳單文字 |
| API token | `${CCAS_DATA_LOCATION}/secrets/api-token` | Web UI / API 的登入 token |
| API token version | `${CCAS_DATA_LOCATION}/secrets/api-token-version` | cookie session 失效控制 |
| Gmail credentials | `${CCAS_DATA_LOCATION}/credentials.json` | OAuth client（含 `client_secret`）— 以 `master.key` 加密落檔 |
| Gmail token | `${CCAS_DATA_LOCATION}/token.json` | Gmail OAuth refresh token — 以 `master.key` 加密落檔 |
| `bank_secrets` | SQLite DB | 各銀行與券商的主 PDF 密碼密文 |
| `bank_secret_candidates` | SQLite DB | 各銀行與券商的多組備用 PDF 密碼密文（Issue #312） |
| `investment_statements` | SQLite DB | 券商對帳單文字的密文；解密後是未遮罩的原文（Issue #320） |

`master.key`、API token 與 Gmail token 都不應 commit。prod compose 會把
`${CCAS_DATA_LOCATION}` 掛到容器內 `/data`。

## master.key

entrypoint 首次啟動會自動產生 `master.key`，權限為 `0600`。既有檔案不會被覆寫。

`/setup/secrets` 寫入 PDF 密碼時，後端會用 `master.key` 加密後存進 `bank_secrets`。
DB 內不會保存明文密碼。

Decrypt stage 解開銀行 PDF 密碼後，解密結果只存在記憶體中，再以同一把
`master.key` 加密後原子寫回 staging。完成 decrypt stage 的 PDF 在 staging 內是
Fernet 密文；解析與帳單 PDF 下載會在記憶體解密。

這項保護有明確邊界：

- Ingestion 到 decrypt stage 之間，Statement attachment 會以銀行寄來的原貌存於
  staging；通常有銀行密碼，有時沒有密碼。`decrypt_failed` 的附件也維持原貌，尚未
  進入 at-rest 加密階段。
- FUBON 手動 staging fallback 會把操作人員放入 manual-staging 的 PDF 移到
  `staging/FUBON/`。`fetch_pdf` 會回傳手動檔的 bytes，Ingestion 再寫入另一份 staged
  attachment；手動放入的原檔沒有 `staged_attachments` row，因此 decrypt stage 不會處理
  它。下一次 converter 會加密可直接開啟的未加密 PDF；需要銀行密碼的檔案則以銀行寄來的
  原貌保留，並在每次 converter 執行時列為 `pending_decrypt`。
- OCR 使用 pytesseract 時，轉出的頁面影像與辨識文字會在執行期間寫入系統暫存目錄，
  正常結束後會移除；若程序被強制終止，暫存檔可能殘留。`parser/ocr.py` 與
  `banks/ctbc_v1.py` 都會走這段 OCR。需要降低此風險時，操作人員可將服務使用的系統
  暫存目錄設在 tmpfs；Docker Compose 不會替你設定此項。
- Converter 會列出舊版留下的 dot-prefixed `*.tmp` staging 檔供操作人員檢查，但不會
  自動刪除；這些檔案可能含有舊版解密時寫出的明文 PDF。

遺失 `master.key` 後，即使 SQLite DB 還在，既有 `bank_secrets` 與已儲存的帳單 PDF
都無法解密。converter 的 key guard 會保留尚未加密的 PDF 並警告，但不會阻止服務啟動，
因此仍可進入設定中心處理復原。資料庫內已解析的信用卡帳單與消費交易不受影響。

有兩種處理方式：

1. **復原舊資料**：先停止服務，從同一份備份還原原本的
   `${CCAS_DATA_LOCATION}/secrets/master.key`，再啟動服務。既有帳單 PDF、銀行密碼與
   OAuth 憑證便可用原金鑰讀取。
2. **放棄舊密文並採用目前金鑰**：已用舊金鑰加密的 statement PDF 與 stored secrets
   會繼續無法讀取；此選擇不能復原它們。重新輸入銀行密碼、登入憑證與 Gmail 授權，並
   重新匯入 statements。停止 decrypt stage 後，在 `backend/` 執行明確接受旗標的轉換：

   ```bash
   uv run python -m ccas.tools.encrypt_statement_pdfs --accept-current-key
   ```

   這個旗標只跳過既有密文的金鑰比對，並以目前有效的 `master.key` 加密等待轉換的明文 PDF；
   預設執行不會接受目前金鑰。

## PDF 密碼來源優先序

密碼解析順序固定為：

1. `bank_secrets` 主 DB row
2. `bank_secret_candidates` 備用 DB 候選密碼（依 `id ASC` 嘗試）
3. `.env` 的 `PDF_PASSWORD_<BANK_CODE>`（及其 `_LEGACY_N`）
4. 無密碼

因此，從 `/setup/secrets` 設定密碼後，DB 主密碼與備用候選密碼都會優先於 env。刪除 `bank_secrets` 主密碼後，若仍有備用候選密碼，有效來源仍為 `db`；兩者皆無且 env 仍有值時，系統才會 fallback 到 env。

`/setup/secrets` 的「匯入 env 密碼」只會把 env 值加密寫入 DB，不會修改 `.env`。確認 DB 生效後，可在下次維護時手動移除 `.env` 的明文密碼。

### 券商對帳單密碼

券商密碼與銀行密碼存在相同的資料表，以 `config/brokers.yaml` 的 `password_ref` 作為代碼，
例如 `YUANTA_SEC`；env 對應 `PDF_PASSWORD_YUANTA_SEC`。優先序與上方相同，並有兩項限制：

- 每個券商來源只使用自己的 `password_ref`，不會嘗試其他代碼的密碼。
- `password_ref` 不可與信用卡的 `bank_code` 相同，包括停用中的銀行；相同時該來源會停止收取。
  富邦證券請用 `FUBON_SEC`，不要用 `FUBON`。

券商 PDF 只在記憶體內解密，不寫入 staging。擷取的文字未經遮罩，以 `master.key` 加密後存入
`investment_statements`，由 CLI 或 MCP 輸出時才遮罩。遺失 `master.key` 後這些文字無法解密。

遮罩需要讀取所有已儲存的 PDF 密碼。只要有一筆無法解密，券商對帳單查詢與
`ccas-agent decrypt-pdf --text` 都會拒絕輸出；請還原 `master.key`，或在 `/setup/secrets` 重新輸入該筆密碼。

## API token rotate

在 `/setup/admin` 點「產生新 token」後：

1. 後端產生新的 32-byte hex token。
2. 覆寫 `${CCAS_DATA_LOCATION}/secrets/api-token`，權限維持 `0600`。
3. `api-token-version` 加 1。
4. 回應只顯示一次完整新 token。
5. 舊 Bearer token 與舊 cookie session 立即失效。

請先複製新 token，再按「重新登入」。若關閉頁面後忘記 token，可在主機讀取：

```bash
cat "${CCAS_DATA_LOCATION:-./data}/secrets/api-token"
```

## Gmail credentials 與 token

`/setup/gmail` 會寫入 `GMAIL_CREDENTIALS_PATH` 與 `GMAIL_TOKEN_PATH` 指向的檔案。prod 預設為：

```env
GMAIL_CREDENTIALS_PATH=/data/credentials.json
GMAIL_TOKEN_PATH=/data/token.json
```

如果透過外部網域或非預設 port 使用 OAuth，請設定 `PUBLIC_BASE_URL`，例如：

```env
PUBLIC_BASE_URL=https://ccas.example.com
```

並在 Google Cloud Console 的 OAuth client 加入：

```text
https://ccas.example.com/setup/gmail/callback
```

`credentials.json` 與 `token.json` 皆以 `master.key`（與 `bank_secrets` 同一把）
加密落檔，權限 `0600`；磁碟上看到的是 `{"ccas_enc": 1, "ciphertext": "..."}`
信封而非明文 `client_secret` / `refresh_token`。為相容既有部署，讀取時若偵測到
舊版明文檔仍可載入，並在下一次寫入（OAuth 回呼 / token 自動刷新）時自動升級為密文。

## 備份與還原

完整備份至少包含 `${CCAS_DATA_LOCATION}`：

```bash
docker compose -f docker-compose.yml stop
tar -czf "ccas-data-$(date +%Y%m%d-%H%M%S).tar.gz" "${CCAS_DATA_LOCATION:-./data}"
docker compose -f docker-compose.yml start
```

建議另備份 `.env`，因為它可能含 Telegram token 與 env fallback 密碼。

還原時，解壓同一份 data 目錄並使用同一份 `.env` 啟動即可。只還原 SQLite、不還原
`secrets/master.key` 會造成 DB 內的 PDF 密碼密文、`token.json` /
`credentials.json` 加密 OAuth 憑證、券商對帳單文字與已通過 decrypt stage 的 staging PDF 無法解密。
這些 PDF 只能重新匯入；資料庫內已解析的 Bills 與 Transactions 仍可使用，但資料庫
本身不加密，這些資料可由 SQLite 備份直接讀取。未通過 decrypt stage、處於
`decrypt_failed` 或尚未轉換的 FUBON 手動 staging 檔案仍依上述邊界以原貌保存；因此，
沒有 `master.key` 的 data 目錄備份仍可能含有可讀的 Statement attachment。

> **金鑰分離備援**：`data/` 同時存放「加密後的 OAuth 憑證」與會解密它們的
> `secrets/master.key`。把整個 `data/` 打包外送（雲端硬碟、第三方備份）時，
> 兩者放在同一份壓縮檔等於把鎖和鑰匙一起寄出，加密形同虛設。建議將
> `master.key` 抽出、與 `data/` 備份**分開保存**（例如另存於密碼管理器或獨立的
> 金鑰保管庫），還原時再放回 `${CCAS_DATA_LOCATION}/secrets/`。
