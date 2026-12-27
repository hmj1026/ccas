#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
ENV_FILE="$ROOT_DIR/.env"
BANKS_FILE="$ROOT_DIR/config/banks.yaml"
BANKS_EXAMPLE_FILE="$ROOT_DIR/config/banks.example.yaml"
REGISTRY_FILE="$ROOT_DIR/config/bank-code-registry.yaml"
REGISTRY_EXAMPLE_FILE="$ROOT_DIR/config/bank-code-registry.example.yaml"
CATEGORIES_FILE="$ROOT_DIR/config/categories.yaml"
CATEGORIES_EXAMPLE_FILE="$ROOT_DIR/config/categories.example.yaml"
UV_CACHE_DIR="${UV_CACHE_DIR:-${TMPDIR:-/tmp}/uv-cache}"

step() {
  printf '\n==> %s\n' "$1"
}

fail() {
  printf '\n[ERROR] %s\n' "$1" >&2
  exit 1
}

warn_env() {
  local var_name="$1"
  local fix_message="$2"
  if [[ -z "${!var_name:-}" ]]; then
    printf '\n[WARN] %s 未設定：%s\n' "$var_name" "$fix_message" >&2
  fi
}

require_file() {
  local file_path="$1"
  local fix_message="$2"
  [[ -f "$file_path" ]] || fail "$fix_message"
}

require_env() {
  local var_name="$1"
  local fix_message="$2"
  [[ -n "${!var_name:-}" ]] || fail "$fix_message"
}

require_file "$ENV_FILE" "找不到 $ENV_FILE。請先執行: cp .env.example .env"

# 自動複製預設設定檔（若不存在）
if [[ ! -f "$REGISTRY_FILE" ]]; then
  cp "$REGISTRY_EXAMPLE_FILE" "$REGISTRY_FILE"
  echo "-> 已從範本建立 $REGISTRY_FILE"
fi

if [[ ! -f "$CATEGORIES_FILE" ]]; then
  cp "$CATEGORIES_EXAMPLE_FILE" "$CATEGORIES_FILE"
  echo "-> 已從範本建立 $CATEGORIES_FILE"
fi

if [[ ! -f "$BANKS_FILE" ]]; then
  cp "$BANKS_EXAMPLE_FILE" "$BANKS_FILE"
  fail "已建立 $BANKS_FILE。請先編輯這個檔案，再重新執行 ./scripts/setup.sh"
fi

cd "$BACKEND_DIR"

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

require_env "API_TOKEN" "缺少 API_TOKEN。請編輯 $ENV_FILE 後重試。"
warn_env "TELEGRAM_BOT_TOKEN" "Telegram bot 與通知功能將停用（選填）。如需啟用請向 BotFather 申請 token 並編輯 $ENV_FILE。"
warn_env "TELEGRAM_CHAT_ID" "notify stage 將無法發送 Telegram 通知，其他 stage 不受影響。執行 ./scripts/get-telegram-chat-id.sh 取得 chat ID。"
warn_env "TELEGRAM_ALLOWED_CHAT_IDS" "Telegram Bot 命令功能將受限。執行 ./scripts/get-telegram-chat-id.sh 取得 chat ID（多個用逗號分隔）。"
require_env "GMAIL_CREDENTIALS_PATH" "缺少 GMAIL_CREDENTIALS_PATH。請編輯 $ENV_FILE 後重試。"
require_env "GMAIL_TOKEN_PATH" "缺少 GMAIL_TOKEN_PATH。請編輯 $ENV_FILE 後重試。"
require_env "STAGING_DIR" "缺少 STAGING_DIR。請編輯 $ENV_FILE 後重試。"

require_file "$GMAIL_CREDENTIALS_PATH" "找不到 credentials.json：$GMAIL_CREDENTIALS_PATH。請把 Google Cloud 下載的 OAuth 憑證放到這個路徑，或修改 .env 的 GMAIL_CREDENTIALS_PATH。"

mkdir -p "$(dirname "$GMAIL_TOKEN_PATH")" "$STAGING_DIR"

step "檢查系統相依性"
command -v tesseract >/dev/null 2>&1 || fail "需要 tesseract OCR（解析 PDF 用）。macOS: brew install tesseract；Linux: apt-get install tesseract-ocr"
if ! grep -Fxq "chi_tra" <<< "$(tesseract --list-langs 2>/dev/null || true)"; then
  fail "需要 Tesseract Traditional Chinese 語言包 (chi_tra)。macOS: brew install tesseract-lang；Linux: apt-get install tesseract-ocr-chi-tra"
fi

step "安裝後端依賴"
UV_CACHE_DIR="$UV_CACHE_DIR" uv sync --frozen

step "產生或確認 Gmail token"
UV_CACHE_DIR="$UV_CACHE_DIR" uv run python -m ccas.tools.gmail_auth

step "套用資料庫 migration"
UV_CACHE_DIR="$UV_CACHE_DIR" uv run alembic upgrade head

step "預覽 bank configs 同步內容"
UV_CACHE_DIR="$UV_CACHE_DIR" uv run python -m ccas.tools.bank_configs \
  --config ../config/banks.yaml \
  --registry ../config/bank-code-registry.yaml

step "寫入 bank configs 到資料庫"
UV_CACHE_DIR="$UV_CACHE_DIR" uv run python -m ccas.tools.bank_configs \
  --config ../config/banks.yaml \
  --registry ../config/bank-code-registry.yaml \
  --apply

step "寫入分類關鍵字（categories）到資料庫"
UV_CACHE_DIR="$UV_CACHE_DIR" uv run python -m ccas.tools.categories \
  --config ../config/categories.yaml \
  --apply

step "初始化 bank_settings 預設值"
UV_CACHE_DIR="$UV_CACHE_DIR" uv run python -m ccas.tools.seed_bank_settings

step "安裝 Git hooks"
"$ROOT_DIR/scripts/setup-hooks.sh"

printf '\n[OK] 初始化完成。\n'
printf '下一步：執行 ./scripts/start.sh 啟動後端。\n'
