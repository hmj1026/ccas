# Gmail OAuth 設定指南

CCAS 從 Gmail 收取信用卡帳單 PDF，需要使用者授權 OAuth。本文件說明如何在 Google
Cloud Console 取得 `credentials.json`，並使用 `/setup/gmail` Web flow 完成 token 授權。

---

## A. 在 Google Cloud Console 建立 OAuth 憑證

### A.1 建立或選擇 GCP project

1. 前往 [Google Cloud Console](https://console.cloud.google.com/)
2. 頂部專案下拉 → 「**新增專案**」
3. 名稱填 `ccas-personal`（或任意），組織留空，點建立

### A.2 啟用 Gmail API

1. 左側選單 → APIs & Services → **Library**
2. 搜尋「Gmail API」→ 點進去 → **啟用**

### A.3 設定 OAuth consent screen

1. APIs & Services → **OAuth consent screen**
2. User Type 選 **External**（個人 Google 帳號用此）→ 建立
3. App information：
   - App name: `CCAS`
   - User support email: 你自己的信箱
   - Developer contact: 同上
4. Scopes 區段：點 **Add or remove scopes**，搜尋並勾選：
   - `https://www.googleapis.com/auth/gmail.readonly`

   只需要這一個 scope：CCAS 只讀取信件，不會修改、標記或刪除任何信件。
5. **Test users**：點「+ Add Users」→ 填入要授權的 Gmail（即你自己），存檔
   - 若發布狀態停留在 **Testing**，Google 簽發的 refresh token 會在 **7 天後失效**（詳見下方 A.3.1）

### A.3.1 發布狀態：Testing 與 In production

- OAuth 應用程式為 **External** 且發布狀態為 **Testing** 時，Google 簽發的 refresh token **7 天後失效**（`gmail.readonly` 也受限），CCAS 會在約一週後無法匯入帳單。
- **長期使用請改為 In production**：Google Cloud Console → APIs & Services → OAuth consent screen（新版介面為 Google Auth Platform → Audience）→ Publishing status → **Publish app** → 確認。個人使用不需送審。
- 未送審的應用程式授權時會出現「Google 尚未驗證這個應用程式」警告畫面：點 **Advanced（進階）** → **Go to CCAS (unsafe)（前往 CCAS（不安全））** 繼續。
- **切換為 In production 後，建議重新授權一次**（到 `/setup/gmail` 解除連線後重新授權）。Google 說明 Testing 模式的授權自同意時起 7 天失效，但並未說明切換後既有 token 是否會延長，因此重新授權最保險。
- 若暫時維持 **Testing**：在 `.env` 設定 `GMAIL_OAUTH_TESTING_MODE=true`，CCAS 會依記錄的授權時間在到期前一天以 Telegram（若已設定）與 Web 橫幅提醒重新授權；v0.22.1 以前完成的授權沒有記錄授權時間，需重新授權一次才會開始提醒。
- 官方說明連結：
  - [Refresh token 失效條件](https://developers.google.com/identity/protocols/oauth2#expiration)
  - [OAuth consent screen 的 User type 與 Publishing status](https://support.google.com/cloud/answer/15549945)
  - [未驗證的應用程式](https://support.google.com/cloud/answer/7454865)

### A.4 建立 OAuth client ID（Web flow 推薦）

1. APIs & Services → **Credentials** → 點上方「+ Create Credentials」→ **OAuth client ID**
2. Application type: **Web application**
3. Name: `CCAS Web`
4. Authorized redirect URIs 加入你的 CCAS callback：
   - 根目錄 dev Compose（override，前端 5173）：`http://localhost:5173/setup/gmail/callback`
   - self-build／pull-only production：`http://localhost:8080/setup/gmail/callback`
   - 若 `.env` 設 `CCAS_PORT=12283`：`http://localhost:12283/setup/gmail/callback`
   - 若使用網域：`https://ccas.example.com/setup/gmail/callback`，並同步設定 `.env` 的 `PUBLIC_BASE_URL`
5. 建立後下載 JSON → 存成 `credentials.json`

> CLI fallback 可另外建立 **Desktop app** client；Web flow 建議使用 Web application，redirect URI
> 才能明確綁到 `/setup/gmail/callback`。

> 無 Docker（supervisord）安裝的 redirect URI 與 `PUBLIC_BASE_URL` 設定，見
> [`non-docker-agent-host.md` 的 Onboarding UI](non-docker-agent-host.md#onboarding-ui)。

---

## B. 取得 `token.json`（首次 OAuth 授權）

### 方式 1：Web flow（推薦）

1. 啟動 CCAS 並登入 Web UI
2. 開啟設定頁：根目錄 dev Compose 使用 `http://localhost:5173/setup/gmail`；self-build／pull-only
   使用 `http://localhost:${CCAS_PORT:-8080}/setup/gmail`
3. 上傳從 Google Cloud Console 下載的 `credentials.json`
4. 確認 OAuth client 的 Authorized redirect URIs 含有頁面顯示的 redirect URI；後端會以
   `PUBLIC_BASE_URL` 加 `/setup/gmail/callback` 組成並回傳這個值
5. 點「授權 Google」，在 Google consent 頁同意 Gmail 權限
6. Google 會導回 `/setup/gmail/callback`，成功後頁面顯示 connected

Web flow 會把 token 寫入 `GMAIL_TOKEN_PATH`（prod 預設 `/data/token.json`），不用在 host
機器執行 Python CLI。

> **必須先登入 CCAS 再點授權**：步驟 1 的「登入 Web UI」是 web flow 的硬性前置。
> 若你直接在外部瀏覽器貼 OAuth URL（例如把 `/api/setup/gmail/authorize` 回傳的
> `authorize_url` 複製到全新瀏覽器），Google consent 後會跳回 `/setup/gmail/callback`，
> 但 SPA 的 `/setup/*` 路由受 auth guard 保護 — 沒登入就會被踢回 `/login`，前端 callback
> 元件來不及把 `?code/state` 轉發給 backend，token.json 不會寫入，DB 裡的 state row 也
> 不會被消化。**正確流程**：先到 `/login` 用 API token 完成登入，再從 `/setup/gmail` 點
> 「授權 Google」按鈕觸發整段流程。

### 方式 2：CLI fallback

```bash
# 在 repo 根目錄
cp /path/to/downloaded.json backend/data/credentials.json
cd backend
uv run python -m ccas.tools.gmail_auth
```

腳本會：
1. 開啟瀏覽器至 Google 授權頁
2. 你選擇 Gmail 帳號 → 同意 readonly + modify scope
3. 瀏覽器導回 localhost，token 落地至 `backend/data/token.json`

CLI 適用於無 GUI 或暫時無法設定 Web redirect URI 的環境；一般安裝請優先使用 Web flow。

---

## C. 部署到 Docker

使用 Web flow 時只需要在 `/setup/gmail` 上傳 `credentials.json`。若使用 CLI fallback，請將兩個檔案放入 `${CCAS_DATA_LOCATION}`（預設 `./data`）：

```bash
mkdir -p ./data
cp credentials.json ./data/credentials.json
cp token.json ./data/token.json   # 由方式 1 產生
chmod 600 ./data/credentials.json ./data/token.json
```

在 `.env` 確認路徑（多數情況不需要動，使用預設）：

```env
GMAIL_CREDENTIALS_PATH=/data/credentials.json
GMAIL_TOKEN_PATH=/data/token.json
```

> 路徑為**容器內**絕對路徑；`/data` 由 compose 掛載至 host 端的 `${CCAS_DATA_LOCATION}`。

---

## D. 常見問題

### Q: token.json 過期了

常見失效原因包括：OAuth 應用程式仍為 **Testing**（授權自同意起 7 天失效）、使用者在 Google 帳號撤銷授權、refresh token 連續 6 個月未使用，或變更 Google 帳號密碼（見 [Google 官方說明](https://developers.google.com/identity/protocols/oauth2#expiration)）。若約一週就失效一次，請依上方 A.3.1 改為 **In production**。

CCAS 現在會主動通知授權失效並在所有登入後頁面頂端顯示橫幅（見下方 Q）。過期後建議進
`/setup/gmail` 點 revoke 後重新授權；CLI fallback 可執行：

```bash
rm backend/data/token.json   # 或 ${CCAS_DATA_LOCATION}/token.json
cd backend && uv run python -m ccas.tools.gmail_auth   # 重跑
```

### Q: 授權失效時 CCAS 怎麼通知我？

scheduler 會在啟動時立即驗證一次，之後每 6 小時驗證 Gmail 授權。確認永久失效（`invalid_grant`、`token_invalid`）或暫時性錯誤連續 3 次時，若已設定 Telegram 會發送一次通知，且所有登入後頁面頂端都會顯示警示橫幅（未設定 Telegram 時仍會顯示橫幅）。完成重新授權並驗證成功後，告警與橫幅會自動清除。

### Q: OAuth 授權頁出現「未驗證的 app」警告

這是 External + 未送審的正常行為（改為 **In production** 後未送審仍會出現，屬正常現象）。點「Advanced（進階）→ Go to CCAS (unsafe)（前往 CCAS（不安全））」即可。
個人使用沒問題；若要對外提供，需走 OAuth verification 流程（含安全審查）。

### Q: 換了 Google 帳號要重新授權？

是。token.json 綁定特定帳號。要改用另一個 Gmail：進 `/setup/gmail` revoke 後重新授權；
CLI fallback 則刪除 token.json + 重跑 `gmail_auth`。

### Q: scope 改了之後 token 是否要重新產生？

是。Gmail API scope 變動會讓既有 token invalid，須透過 `/setup/gmail` 重新授權。

### Q: 出現 `redirect_uri_mismatch`

代表 Google OAuth client 沒有加入 Gmail 設定頁顯示的 redirect URI。回到
Google Cloud Console → APIs & Services → Credentials → 你的 OAuth client →
Authorized redirect URIs，加入頁面顯示的完整 URI。

這個 URI 由後端的 `PUBLIC_BASE_URL` 加 `/setup/gmail/callback` 組成；頁面顯示的值就是
授權請求送給 Google 的值。若 URI 不正確，請確認 `PUBLIC_BASE_URL` 設定後重新載入設定頁。

---

## E. 安全性提醒

- **`credentials.json`** 含 OAuth client_secret，不應 commit 到任何 repo（CCAS 已 gitignore）
- **`token.json`** 含 refresh token，等同 Gmail 完整存取權；嚴守 0600 權限、不外傳
- 兩份檔案皆隨 `${CCAS_DATA_LOCATION}` 一同備份，使用 [upgrade-guide.md](upgrade-guide.md)
  的 tar 備份流程即可保留 OAuth 狀態
