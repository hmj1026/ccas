"""Gmail OAuth 憑證載入與 token 自動刷新。

負責從本地 token 檔案載入已授權的 OAuth 憑證，
並在 access token 過期時自動刷新。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from ccas.errors import IngestError
from ccas.storage.atomic import atomic_write_bytes
from ccas.storage.oauth_secrets import (
    read_token_payload,
    write_encrypted_token_file,
)

if TYPE_CHECKING:
    from ccas.storage.secrets import MasterKeyManager

logger = logging.getLogger(__name__)

GMAIL_SCOPES = ("https://www.googleapis.com/auth/gmail.readonly",)
_AUTH_STATUS_FILE_MODE = 0o600
_KNOWN_AUTH_ERROR_CODES = frozenset(
    {"invalid_grant", "token_invalid", "refresh_failed"}
)


def write_private_token_file(path: Path, content: str) -> None:
    """以 0600 權限原子建檔寫入 token，避免 write→chmod 之間的 race window。

    對照 ``storage.secrets.MasterKeyManager``：直接用 ``os.open`` 帶
    ``0o600`` mode 建檔，讓檔案從一開始就是 owner-only，而非先以預設
    umask 落地再 chmod（後者有短暫世界可讀的時間窗,可能洩漏 OAuth token）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except OSError, UnicodeEncodeError:
        # fdopen / write 失敗時 fd 可能尚未被接管，需手動關閉避免洩漏。
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    # 防禦性 chmod：對抗少數系統下 umask 仍影響 os.open mode 的情況。
    os.chmod(path, 0o600)


class GmailAuthError(IngestError):
    """Gmail OAuth 驗證失敗。"""

    def __init__(self, reason: str = "", **ctx: object) -> None:
        super().__init__("Gmail OAuth 驗證失敗", reason=reason, **ctx)


def auth_status_path(token_path: Path) -> Path:
    """回傳與 *token_path* 相鄰的 non-secret auth status sidecar 路徑。"""
    return token_path.with_name(f"{token_path.name}.status.json")


def _normalize_auth_error(error: str | BaseException) -> str:
    """將錯誤正規化為不含敏感資訊的短代碼（allowlist）。"""
    raw = error if isinstance(error, str) else str(error)
    lowered = raw.strip().lower()
    if "invalid_grant" in lowered:
        return "invalid_grant"
    if isinstance(error, str) and lowered in _KNOWN_AUTH_ERROR_CODES:
        return lowered
    return "refresh_failed"


def record_gmail_auth_error(
    token_path: Path | str,
    error: str | BaseException,
    *,
    now: datetime | None = None,
) -> str:
    """以 0600 原子寫入 non-secret 授權失敗狀態至 sidecar，並回傳正規化代碼。"""
    code = _normalize_auth_error(error)
    timestamp = now if now is not None else datetime.now(UTC)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    else:
        timestamp = timestamp.astimezone(UTC)

    payload = json.dumps(
        {
            "last_auth_error": code,
            "last_auth_error_at": timestamp.isoformat(),
        }
    )
    atomic_write_bytes(
        auth_status_path(Path(token_path)),
        payload.encode("utf-8"),
        mode=_AUTH_STATUS_FILE_MODE,
    )
    return code


def clear_gmail_auth_error(token_path: Path | str) -> None:
    """刪除既有的 Gmail auth status sidecar（若不存在則忽略）。"""
    auth_status_path(Path(token_path)).unlink(missing_ok=True)


def read_gmail_auth_error(
    token_path: Path | str,
) -> tuple[str | None, datetime | None]:
    """讀取 sidecar 中的授權錯誤代碼與時間；缺檔或損毀時回傳 ``(None, None)``。"""
    status_file = auth_status_path(Path(token_path))
    try:
        raw = status_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError:
        logger.warning("讀取 Gmail auth status sidecar 失敗；視為無錯誤")
        return None, None

    try:
        data = json.loads(raw)
    except json.JSONDecodeError, UnicodeDecodeError:
        logger.warning("Gmail auth status sidecar 格式損毀；視為無錯誤")
        return None, None

    if not isinstance(data, dict):
        logger.warning("Gmail auth status sidecar 結構無效；視為無錯誤")
        return None, None

    error_code = data.get("last_auth_error")
    if not isinstance(error_code, str) or not error_code.strip():
        logger.warning("Gmail auth status sidecar 缺少有效錯誤代碼；視為無錯誤")
        return None, None

    normalized_code = error_code.strip().lower()
    if normalized_code not in _KNOWN_AUTH_ERROR_CODES:
        logger.warning("Gmail auth status sidecar 包含未知錯誤代碼；視為無錯誤")
        return None, None

    error_at: datetime | None = None
    error_at_raw = data.get("last_auth_error_at")
    if isinstance(error_at_raw, str):
        try:
            parsed = datetime.fromisoformat(error_at_raw)
        except ValueError:
            logger.warning("Gmail auth status sidecar 時間格式無效；略過時間欄位")
        else:
            error_at = (
                parsed.replace(tzinfo=UTC)
                if parsed.tzinfo is None
                else parsed.astimezone(UTC)
            )
    return normalized_code, error_at


def _save_refreshed_credentials(
    token_file: Path,
    creds: Credentials,
    key_manager: MasterKeyManager,
    original_info: dict[str, Any],
) -> None:
    """回寫加密後的 refreshed token，保留既有的非 OAuth ``email`` 欄位。"""
    refreshed_payload = json.loads(creds.to_json())
    email = original_info.get("email")
    if isinstance(email, str) and email and "email" not in refreshed_payload:
        refreshed_payload["email"] = email
    write_encrypted_token_file(token_file, json.dumps(refreshed_payload), key_manager)


def _resolve_master_key_manager(
    manager: MasterKeyManager | None,
) -> MasterKeyManager:
    """Return *manager* if given, else the process Settings' manager."""
    if manager is not None:
        return manager
    from ccas.config import get_settings

    return get_settings().master_key_manager


def load_credentials(
    credentials_path: str,
    token_path: str,
    manager: MasterKeyManager | None = None,
) -> Credentials:
    """從 token.json 載入 OAuth Credentials，必要時自動刷新。

    token.json 以 master.key Fernet 加密落檔（envelope 格式）；本函式讀取時
    解密，並向後相容既有 plaintext token.json。刷新成功後回寫 **加密** token，
    確保下一次刷新不會把 refresh_token 重新明文化（spec Stage 6 A3）。

    Args:
        credentials_path: OAuth 應用程式憑證 JSON 檔路徑（首次授權時使用）。
        token_path: 授權後保存的 token JSON 檔路徑。
        manager: ``MasterKeyManager``；省略時由 ``get_settings`` 取得（注入便於測試）。

    Returns:
        有效的 Credentials 實例。

    Raises:
        GmailAuthError: token 不存在、已失效且無法刷新，或密文無法解密。
    """
    token_file = Path(token_path)
    if not token_file.exists():
        msg = (
            f"Token 檔案不存在：{token_path}。請先執行 OAuth 授權流程產生 token.json。"
        )
        raise GmailAuthError(msg)

    key_manager = _resolve_master_key_manager(manager)
    try:
        token_info = read_token_payload(token_file, key_manager)
    except json.JSONDecodeError as exc:
        # Corrupt/garbled token.json (or undecryptable plaintext-looking JSON).
        # A genuine master.key mismatch raises MasterKeyMismatchError, which is
        # intentionally NOT caught here so the job fails loud with the
        # "restore data/secrets" guidance rather than a misleading re-auth hint.
        msg = (
            f"Token 檔案無法解析：{token_path}。"
            "請刪除 token.json 後重新執行 OAuth 授權流程。"
        )
        raise GmailAuthError(msg) from exc

    creds = Credentials.from_authorized_user_info(token_info, list(GMAIL_SCOPES))

    if creds.valid:
        clear_gmail_auth_error(token_file)
        return creds

    if not creds.expired or not creds.refresh_token:
        record_gmail_auth_error(token_file, "token_invalid")
        msg = "Token 無效且無法刷新。請刪除 token.json 後重新執行 OAuth 授權流程。"
        raise GmailAuthError(msg)

    try:
        creds.refresh(Request())
        logger.info("Gmail OAuth token 已自動刷新")
    except RefreshError as exc:
        code = record_gmail_auth_error(token_file, exc)
        msg = (
            f"Gmail OAuth token 刷新失敗：{code}。"
            "請刪除 token.json 後重新執行 OAuth 授權流程。"
        )
        raise GmailAuthError(msg) from exc

    # 刷新成功後回寫 **加密** token 檔案，避免下次刷新再度明文化。
    _save_refreshed_credentials(token_file, creds, key_manager, token_info)
    clear_gmail_auth_error(token_file)

    return creds


def verify_credentials(
    credentials_path: str,
    token_path: str,
    manager: MasterKeyManager | None = None,
) -> bool:
    """主動刷新 Gmail OAuth token 驗證是否仍有效，並更新 auth status sidecar。

    即便 ``creds.valid`` 為 True（例如缺少 ``expiry`` 欄位），只要有
    ``refresh_token`` 仍會執行一次 refresh 以偵測 ``invalid_grant``。
    """
    del credentials_path  # 保留簽名與 load_credentials 一致。
    token_file = Path(token_path)
    if not token_file.exists():
        return False

    key_manager = _resolve_master_key_manager(manager)
    try:
        token_info = read_token_payload(token_file, key_manager)
    except json.JSONDecodeError:
        logger.warning("Gmail token.json 無法解析；略過主動驗證")
        return False

    creds = Credentials.from_authorized_user_info(token_info, list(GMAIL_SCOPES))
    if not creds.refresh_token:
        record_gmail_auth_error(token_file, "token_invalid")
        return False

    try:
        creds.refresh(Request())
        logger.info("Gmail OAuth token 主動驗證成功")
    except RefreshError as exc:
        record_gmail_auth_error(token_file, exc)
        return False

    _save_refreshed_credentials(token_file, creds, key_manager, token_info)
    clear_gmail_auth_error(token_file)
    return True
