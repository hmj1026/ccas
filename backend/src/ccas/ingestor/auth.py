"""Gmail OAuth 憑證載入與 token 自動刷新。

負責從本地 token 檔案載入已授權的 OAuth 憑證，
自動刷新過期的 access token，並以檔案鎖協調 token 寫入、授權告警與到期提醒。
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from google.auth.exceptions import RefreshError, TransportError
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


GMAIL_TESTING_TOKEN_LIFETIME = timedelta(days=7)
GMAIL_EXPIRY_REMINDER_LEAD = timedelta(days=1)
GMAIL_TRANSIENT_ALERT_THRESHOLD = 3
_PERMANENT_AUTH_ERROR_CODES = frozenset({"invalid_grant", "token_invalid"})
ClaimResult = Literal["acquired", "delivered", "pending", "inactive"]


def auth_status_lock_path(token_path: Path) -> Path:
    """回傳與 *token_path* 相鄰的授權狀態鎖檔路徑。"""
    return token_path.with_name(f"{token_path.name}.status.lock")


@contextmanager
def _auth_state_lock(token_path: Path) -> Iterator[None]:
    lock_path = auth_status_lock_path(token_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # 關閉即釋放 flock


def _load_state(token_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(auth_status_path(token_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError:
        logger.warning("讀取 Gmail auth status sidecar 失敗；視為無錯誤")
        return {}
    except ValueError, UnicodeDecodeError:
        logger.warning("Gmail auth status sidecar 格式損毀；視為無錯誤")
        return {}
    if not isinstance(data, dict):
        logger.warning("Gmail auth status sidecar 結構無效；視為無錯誤")
        return {}
    return data


def _write_state(token_path: Path, state: dict[str, Any]) -> None:
    path = auth_status_path(token_path)
    if not state:
        path.unlink(missing_ok=True)
        return
    atomic_write_bytes(path, json.dumps(state).encode(), mode=_AUTH_STATUS_FILE_MODE)


def _parse_error(data: dict[str, Any]) -> tuple[str | None, datetime | None]:
    if "last_auth_error" not in data:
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


def read_gmail_auth_error(token_path: Path | str) -> tuple[str | None, datetime | None]:
    """讀取 sidecar 中的授權錯誤代碼與時間；缺檔或損毀時回傳 ``(None, None)``。"""
    return _parse_error(_load_state(Path(token_path)))


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class GmailAuthAlertState:
    """Gmail 授權錯誤與告警認領狀態快照。"""

    error_code: str | None
    error_at: datetime | None
    consecutive_failures: int  # 無錯誤時為 0
    alert_active: bool  # 永久性錯誤，或 refresh_failed 且次數 >= 門檻
    alert_claimed: bool
    alert_notified: bool


def _alert_state(data: dict[str, Any]) -> GmailAuthAlertState:
    code, at = _parse_error(data)
    count = data.get("consecutive_failures", 1)
    if not isinstance(count, int) or count < 1:
        count = 1
    if not code:
        count = 0
    return GmailAuthAlertState(
        code,
        at,
        count,
        code in _PERMANENT_AUTH_ERROR_CODES or count >= GMAIL_TRANSIENT_ALERT_THRESHOLD,
        bool(data.get("alert_claimed_at")),
        bool(data.get("alert_notified_at")),
    )


def read_gmail_auth_alert_state(token_path: Path | str) -> GmailAuthAlertState:
    """讀取 sidecar 並計算目前授權告警狀態。"""
    return _alert_state(_load_state(Path(token_path)))


def record_gmail_auth_error(
    token_path: Path | str, error: str | BaseException, *, now: datetime | None = None
) -> str:
    """以 0600 原子寫入 non-secret 授權失敗狀態至 sidecar，並回傳正規化代碼。"""
    path = Path(token_path)
    with _auth_state_lock(path):
        return _record_error_locked(path, error, now)


def _record_error_locked(
    path: Path, error: str | BaseException, now: datetime | None = None
) -> str:
    """``record_gmail_auth_error`` 的本體；呼叫端須持有 ``_auth_state_lock``。"""
    now = now or datetime.now(UTC)
    code = _normalize_auth_error(error)
    data = _load_state(path)
    old = _alert_state(data)
    if old.error_code in _PERMANENT_AUTH_ERROR_CODES and code == "refresh_failed":
        logger.info("Gmail 授權暫時性錯誤未覆寫既有的 %s 狀態", old.error_code)
        return code
    count = old.consecutive_failures + 1
    if not old.error_code or (
        old.error_code == "refresh_failed" and code in _PERMANENT_AUTH_ERROR_CODES
    ):
        count = 1
        data.pop("alert_claimed_at", None)
        data.pop("alert_notified_at", None)
    data.update(
        last_auth_error=code,
        last_auth_error_at=_utc(now).isoformat(),
        consecutive_failures=count,
    )
    _write_state(path, data)
    return code


def clear_gmail_auth_error(token_path: Path | str) -> None:
    """清除授權錯誤與告警認領欄位（保留到期提醒紀錄）；結果為空時刪除 sidecar。"""
    path = Path(token_path)
    with _auth_state_lock(path):
        _clear_error_locked(path)


def _clear_error_locked(path: Path) -> None:
    """``clear_gmail_auth_error`` 的本體；呼叫端須持有 ``_auth_state_lock``。"""
    data = _load_state(path)
    reminder = data.get("expiry_reminder")
    _write_state(
        path, {"expiry_reminder": reminder} if isinstance(reminder, dict) else {}
    )
    if data.get("alert_notified_at"):
        logger.info("Gmail 授權已恢復，清除授權告警")


def _clear_error_after_token_change(path: Path) -> None:
    """token 已寫入或刪除後清除錯誤；失敗只記錄，不推翻已完成的 token 變更。"""
    try:
        _clear_error_locked(path)
    except OSError:
        logger.exception("清除 Gmail 授權錯誤狀態失敗；token 變更已完成")


def save_authorized_token(
    token_path: Path | str, token_json: str, manager: MasterKeyManager
) -> None:
    """在檔案鎖內加密寫入新授權的 token 並清除授權錯誤。"""
    path = Path(token_path)
    with _auth_state_lock(path):
        write_encrypted_token_file(path, token_json, manager)
        _clear_error_after_token_change(path)


def delete_token(token_path: Path | str) -> None:
    """在檔案鎖內刪除 token 並清除授權錯誤；檔案不存在時只清除錯誤。"""
    path = Path(token_path)
    with _auth_state_lock(path):
        path.unlink(missing_ok=True)
        _clear_error_after_token_change(path)


def new_authorization_stamp(now: datetime | None = None) -> dict[str, str]:
    """回傳包含 ``authorized_at`` 與 ``last_verified_at`` 的 UTC ISO-8601 戳記。"""
    now = now or datetime.now(UTC)
    stamp = _utc(now).isoformat()
    return {"authorized_at": stamp, "last_verified_at": stamp}


def testing_authorization_expires_at(authorized_at: datetime) -> datetime:
    """計算 Google OAuth Testing 模式的預計到期時間（授權時間加 7 天）。"""
    return _utc(authorized_at) + GMAIL_TESTING_TOKEN_LIFETIME


def expiry_reminder_due(authorized_at: datetime, now: datetime) -> bool:
    """回傳 *now* 是否落在到期前提醒視窗內（不含預期到期時間之後）。"""
    expires_at = testing_authorization_expires_at(authorized_at)
    current = _utc(now)
    return expires_at - GMAIL_EXPIRY_REMINDER_LEAD <= current < expires_at


def _claim(
    record: dict[str, Any], prefix: str, now: datetime
) -> tuple[ClaimResult, str | None]:
    if record.get(prefix + "notified_at"):
        return "delivered", None
    if record.get(prefix + "claimed_at"):
        return "pending", None
    key = _utc(now).isoformat()
    record[prefix + "claimed_at"] = key
    return "acquired", key


def claim_auth_alert(
    token_path: Path | str, *, now: datetime | None = None
) -> tuple[ClaimResult, str | None]:
    """在檔案鎖內認領授權告警發送權，回傳認領結果與 claim ID。"""
    now = now or datetime.now(UTC)
    path = Path(token_path)
    with _auth_state_lock(path):
        data = _load_state(path)
        if not _alert_state(data).alert_active:
            return "inactive", None
        result = _claim(data, "alert_", now)
        if result[0] == "acquired":
            _write_state(path, data)
        return result


def claim_expiry_reminder(
    token_path: Path | str, authorized_at: datetime, *, now: datetime | None = None
) -> tuple[ClaimResult, str | None]:
    """在檔案鎖內依 *authorized_at* 認領授權到期提醒發送權。"""
    now = now or datetime.now(UTC)
    path = Path(token_path)
    key = _utc(authorized_at).isoformat()
    with _auth_state_lock(path):
        data = _load_state(path)
        record = data.get("expiry_reminder")
        if not isinstance(record, dict) or record.get("authorized_at") != key:
            record = {"authorized_at": key}
            data["expiry_reminder"] = record
        result = _claim(record, "", now)
        if result[0] == "acquired":
            _write_state(path, data)
        return result


def _finish_claim(
    path: Path, claim_id: str, *, reminder: bool, confirmed_at: datetime | None = None
) -> None:
    with _auth_state_lock(path):
        data = _load_state(path)
        record = data.get("expiry_reminder") if reminder else data
        prefix = "" if reminder else "alert_"
        if (
            not isinstance(record, dict)
            or record.get(prefix + "claimed_at") != claim_id
        ):
            return
        del record[prefix + "claimed_at"]
        if confirmed_at:
            record[prefix + "notified_at"] = _utc(confirmed_at).isoformat()
        _write_state(path, data)


def release_auth_alert(token_path: Path | str, claim_id: str) -> None:
    """釋放與 *claim_id* 相符的授權告警認領，供下次重試。"""
    _finish_claim(Path(token_path), claim_id, reminder=False)


def confirm_auth_alert(
    token_path: Path | str, claim_id: str, *, now: datetime | None = None
) -> None:
    """確認 *claim_id* 對應的授權告警已送達。"""
    now = now or datetime.now(UTC)
    _finish_claim(Path(token_path), claim_id, reminder=False, confirmed_at=now)


def release_expiry_reminder(token_path: Path | str, claim_id: str) -> None:
    """釋放與 *claim_id* 相符的授權到期提醒認領，供下次重試。"""
    _finish_claim(Path(token_path), claim_id, reminder=True)


def confirm_expiry_reminder(
    token_path: Path | str, claim_id: str, *, now: datetime | None = None
) -> None:
    """確認 *claim_id* 對應的授權到期提醒已送達。"""
    now = now or datetime.now(UTC)
    _finish_claim(Path(token_path), claim_id, reminder=True, confirmed_at=now)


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
    if "authorized_at" in original_info:
        refreshed_payload["authorized_at"] = original_info["authorized_at"]
    refreshed_payload["last_verified_at"] = datetime.now(UTC).isoformat()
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
    expected_refresh_token = token_info.get("refresh_token")

    if creds.valid:
        return creds

    if not creds.expired or not creds.refresh_token:
        record_gmail_auth_error(token_file, "token_invalid")
        msg = "Token 無效且無法刷新。請刪除 token.json 後重新執行 OAuth 授權流程。"
        raise GmailAuthError(msg)

    try:
        creds.refresh(Request())
        logger.info("Gmail OAuth token 已自動刷新")
    except RefreshError as exc:
        code = _normalize_auth_error(exc)
        _record_refresh_error(token_file, key_manager, expected_refresh_token, exc)
        msg = (
            f"Gmail OAuth token 刷新失敗：{code}。"
            "請刪除 token.json 後重新執行 OAuth 授權流程。"
        )
        raise GmailAuthError(msg) from exc

    # 刷新成功後回寫 **加密** token 檔案，避免下次刷新再度明文化；
    # 若刷新期間 token 已被更換或刪除，則不覆寫也不清除狀態。
    _store_refreshed_token(token_file, creds, key_manager, token_info)
    return creds


def _store_refreshed_token(
    token_file: Path,
    creds: Credentials,
    key_manager: MasterKeyManager,
    token_info: dict[str, Any],
) -> bool:
    """在同一把鎖內比對並回寫刷新後的 token；期間已變更或刪除時不寫入。"""
    with _auth_state_lock(token_file):
        if not _token_matches_refresh_token(
            token_file, key_manager, token_info.get("refresh_token")
        ):
            logger.debug("Gmail token 在刷新期間已變更或刪除；略過回寫與清除告警")
            return False
        _save_refreshed_credentials(token_file, creds, key_manager, token_info)
        _clear_error_locked(token_file)
        return True


def _record_refresh_error(
    token_file: Path,
    key_manager: MasterKeyManager,
    expected_refresh_token: object,
    error: BaseException,
) -> None:
    """在同一把鎖內比對並記錄刷新錯誤；期間 token 已變更或刪除時不記錄。"""
    with _auth_state_lock(token_file):
        if _token_matches_refresh_token(
            token_file, key_manager, expected_refresh_token
        ):
            _record_error_locked(token_file, error)
        else:
            logger.debug("Gmail token 在刷新期間已變更或刪除；略過記錄錯誤")


def _token_matches_refresh_token(
    token_file: Path,
    key_manager: MasterKeyManager,
    expected_refresh_token: object,
) -> bool:
    """重新讀取 token 檔，確認未被刪除且 refresh token 與驗證時一致。"""
    if not isinstance(expected_refresh_token, str):
        return False
    try:
        current = read_token_payload(token_file, key_manager)
    except FileNotFoundError, json.JSONDecodeError, OSError:
        return False
    return current.get("refresh_token") == expected_refresh_token


def verify_credentials(
    credentials_path: str,
    token_path: str,
    manager: MasterKeyManager | None = None,
) -> bool:
    """主動刷新 Gmail OAuth token 驗證是否仍有效，並更新 auth status sidecar。

    即便 ``creds.valid`` 為 True（例如缺少 ``expiry`` 欄位），只要有
    ``refresh_token`` 仍會執行一次 refresh 以偵測 ``invalid_grant``。
    驗證結束前會重讀 token 檔，避免覆寫或誤記已更換／刪除的憑證。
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
    expected_refresh_token = token_info.get("refresh_token")
    if not creds.refresh_token or not isinstance(expected_refresh_token, str):
        record_gmail_auth_error(token_file, "token_invalid")
        return False

    try:
        creds.refresh(Request())
        logger.info("Gmail OAuth token 主動驗證成功")
    except (RefreshError, TransportError) as exc:
        _record_refresh_error(token_file, key_manager, expected_refresh_token, exc)
        return False

    return _store_refreshed_token(token_file, creds, key_manager, token_info)
