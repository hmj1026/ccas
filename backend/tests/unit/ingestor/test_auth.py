"""OAuth 憑證載入與 token 自動刷新的單元測試。"""

import json
import stat
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from google.auth.exceptions import RefreshError

from ccas.ingestor.auth import (
    GmailAuthError,
    auth_status_path,
    clear_gmail_auth_error,
    load_credentials,
    read_gmail_auth_error,
    record_gmail_auth_error,
    verify_credentials,
    write_private_token_file,
)
from ccas.storage.oauth_secrets import write_encrypted_token_file
from ccas.storage.secrets import MasterKeyManager

_TOKEN_JSON = json.dumps(
    {
        "token": "ya29.fake-access",
        "refresh_token": "1//fake-refresh",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "abc.apps.googleusercontent.com",
        "client_secret": "GOCSPX-fake-secret",
        "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
    }
)


@pytest.fixture
def key_manager(tmp_path: Path) -> MasterKeyManager:
    """A MasterKeyManager backed by a fresh per-test master.key."""
    return MasterKeyManager(tmp_path / "secrets" / "master.key")


class TestWritePrivateTokenFile:
    """R15：token 檔須一落地即為 owner-only（0600），無 race window。"""

    def test_writes_content_with_owner_only_mode(self, tmp_path: Path) -> None:
        target = tmp_path / "nested" / "token.json"
        write_private_token_file(target, '{"token": "abc"}')

        assert target.read_text(encoding="utf-8") == '{"token": "abc"}'
        mode = stat.S_IMODE(target.stat().st_mode)
        assert mode == 0o600, f"預期 0600，實得 {oct(mode)}"

    def test_overwrites_existing_token_and_keeps_mode(self, tmp_path: Path) -> None:
        target = tmp_path / "token.json"
        write_private_token_file(target, "old")
        write_private_token_file(target, "new")

        assert target.read_text(encoding="utf-8") == "new"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


class TestLoadCredentials:
    """load_credentials() 的測試案例（含 Stage 6 A3 加密 token 讀寫）。"""

    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_valid_token_returns_credentials(
        self, mock_from_info, tmp_path: Path, key_manager: MasterKeyManager
    ):
        """token 有效時直接回傳 credentials，不呼叫 refresh。"""
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_from_info.return_value = mock_creds

        result = load_credentials("/creds.json", str(token_path), manager=key_manager)

        assert result is mock_creds
        # Decryption fed the parsed dict (not the encryption envelope) to google-auth.
        passed_info = mock_from_info.call_args.args[0]
        assert passed_info["refresh_token"] == "1//fake-refresh"
        mock_creds.refresh.assert_not_called()

    def test_reads_legacy_plaintext_token(
        self, tmp_path: Path, key_manager: MasterKeyManager
    ):
        """既有 plaintext token.json 仍可載入（向後相容）。"""
        token_path = tmp_path / "token.json"
        token_path.write_text(_TOKEN_JSON, encoding="utf-8")  # plaintext, no envelope

        with patch(
            "ccas.ingestor.auth.Credentials.from_authorized_user_info"
        ) as mock_from_info:
            mock_creds = MagicMock()
            mock_creds.valid = True
            mock_from_info.return_value = mock_creds

            result = load_credentials(
                "/creds.json", str(token_path), manager=key_manager
            )

        assert result is mock_creds
        assert mock_from_info.call_args.args[0]["refresh_token"] == "1//fake-refresh"

    @patch("ccas.ingestor.auth.Request")
    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_expired_token_auto_refreshes_and_rewrites_encrypted(
        self,
        mock_from_info,
        mock_request_cls,
        tmp_path: Path,
        key_manager: MasterKeyManager,
    ):
        """token 過期時自動 refresh() 並以加密格式回寫（refresh_token 不再明文）。"""
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)

        refreshed_json = json.dumps(
            {"token": "ya29.refreshed", "refresh_token": "1//fake-refresh"}
        )
        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = "1//fake-refresh"
        mock_creds.to_json.return_value = refreshed_json
        mock_from_info.return_value = mock_creds

        result = load_credentials("/creds.json", str(token_path), manager=key_manager)

        assert result is mock_creds
        mock_creds.refresh.assert_called_once_with(mock_request_cls.return_value)
        # On-disk file is the encryption envelope, NOT plaintext refresh_token.
        on_disk = token_path.read_text(encoding="utf-8")
        assert "1//fake-refresh" not in on_disk
        assert json.loads(on_disk).get("ccas_enc") is not None
        assert mode_is_0600(token_path)

    @patch("ccas.ingestor.auth.Request")
    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_refresh_failure_raises_gmail_auth_error(
        self, mock_from_info, mock_request_cls, tmp_path, key_manager
    ):
        """refresh 失敗時拋出 GmailAuthError，訊息包含重新授權指引。"""
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)

        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = "1//fake-refresh"
        mock_creds.refresh.side_effect = RefreshError("token revoked")
        mock_from_info.return_value = mock_creds

        with pytest.raises(GmailAuthError, match="刷新失敗"):
            load_credentials("/creds.json", str(token_path), manager=key_manager)

        error_code, error_at = read_gmail_auth_error(token_path)
        assert error_code == "refresh_failed"
        assert error_at is not None

    @patch("ccas.ingestor.auth.Request")
    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_invalid_grant_records_sanitized_sidecar_and_omits_secrets(
        self, mock_from_info, mock_request_cls, tmp_path: Path, key_manager
    ):
        """invalid_grant 失敗時寫入 0600 sidecar，且不得記錄 token 或原始 payload。"""
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)

        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = "1//fake-refresh"
        mock_creds.refresh.side_effect = RefreshError(
            "invalid_grant: Token has been expired or revoked.",
            {"error": "invalid_grant", "refresh_token": "1//fake-refresh"},
        )
        mock_from_info.return_value = mock_creds

        with pytest.raises(GmailAuthError, match="刷新失敗") as exc_info:
            load_credentials("/creds.json", str(token_path), manager=key_manager)

        assert "1//fake-refresh" not in str(exc_info.value)
        sidecar = auth_status_path(token_path)
        assert sidecar.exists()
        assert mode_is_0600(sidecar)
        raw = sidecar.read_text(encoding="utf-8")
        assert "1//fake-refresh" not in raw
        assert "GOCSPX-fake-secret" not in raw
        payload = json.loads(raw)
        assert set(payload.keys()) == {"last_auth_error", "last_auth_error_at"}
        assert payload["last_auth_error"] == "invalid_grant"

    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_valid_token_clears_existing_auth_error(
        self, mock_from_info, tmp_path: Path, key_manager: MasterKeyManager
    ):
        """credentials 再次有效時清除既有的 auth error sidecar。"""
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)
        record_gmail_auth_error(token_path, "invalid_grant")
        assert auth_status_path(token_path).exists()

        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_from_info.return_value = mock_creds

        load_credentials("/creds.json", str(token_path), manager=key_manager)

        assert not auth_status_path(token_path).exists()

    @patch("ccas.ingestor.auth.Request")
    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_successful_refresh_clears_existing_auth_error_and_preserves_email(
        self,
        mock_from_info,
        mock_request_cls,
        tmp_path: Path,
        key_manager: MasterKeyManager,
    ):
        """refresh 成功時清除 sidecar 並保留原有 email 欄位。"""
        token_path = tmp_path / "token.json"
        token_with_email = json.loads(_TOKEN_JSON)
        token_with_email["email"] = "alice@example.com"
        write_encrypted_token_file(
            token_path, json.dumps(token_with_email), key_manager
        )
        record_gmail_auth_error(token_path, "invalid_grant")

        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = "1//fake-refresh"
        mock_creds.to_json.return_value = json.dumps(
            {"token": "ya29.refreshed", "refresh_token": "1//fake-refresh"}
        )
        mock_from_info.return_value = mock_creds

        load_credentials("/creds.json", str(token_path), manager=key_manager)

        assert not auth_status_path(token_path).exists()
        from ccas.storage.oauth_secrets import read_token_payload

        saved = read_token_payload(token_path, key_manager)
        assert saved["email"] == "alice@example.com"

    def test_token_not_found_raises_gmail_auth_error(self, key_manager):
        """token 檔案不存在時拋出 GmailAuthError。"""
        with pytest.raises(GmailAuthError, match="不存在"):
            load_credentials(
                "/creds.json", "/nonexistent/token.json", manager=key_manager
            )

    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_invalid_token_no_refresh_token_raises_error(
        self, mock_from_info, tmp_path, key_manager
    ):
        """token 無效且沒有 refresh_token 時拋出 GmailAuthError。"""
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)

        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = None
        mock_from_info.return_value = mock_creds

        with pytest.raises(GmailAuthError, match="無法刷新"):
            load_credentials("/creds.json", str(token_path), manager=key_manager)

        error_code, error_at = read_gmail_auth_error(token_path)
        assert error_code == "token_invalid"
        assert error_at is not None


class TestAuthStatusSidecar:
    """sidecar 讀寫、正規化、損毀容錯與清除。"""

    def test_record_read_clear_roundtrip(self, tmp_path: Path) -> None:
        token_path = tmp_path / "token.json"
        fixed_now = datetime(2026, 4, 10, 12, 30, 0, tzinfo=UTC)

        record_gmail_auth_error(token_path, "invalid_grant", now=fixed_now)
        sidecar = auth_status_path(token_path)
        assert sidecar.name == "token.json.status.json"
        assert mode_is_0600(sidecar)
        assert read_gmail_auth_error(token_path) == ("invalid_grant", fixed_now)

        clear_gmail_auth_error(token_path)
        assert read_gmail_auth_error(token_path) == (None, None)

    def test_record_normalizes_unknown_error_without_leaking_text(
        self, tmp_path: Path
    ) -> None:
        token_path = tmp_path / "token.json"
        record_gmail_auth_error(token_path, "unexpected secret=1//leak")

        raw = auth_status_path(token_path).read_text(encoding="utf-8")
        assert "1//leak" not in raw
        error_code, _ = read_gmail_auth_error(token_path)
        assert error_code == "refresh_failed"

    def test_read_corrupt_sidecar_logs_warning_and_returns_none(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        token_path = tmp_path / "token.json"
        sidecar = auth_status_path(token_path)
        sidecar.write_text("{not valid json secret=1//bad", encoding="utf-8")

        with caplog.at_level("WARNING"):
            assert read_gmail_auth_error(token_path) == (None, None)

        assert caplog.records
        assert "1//bad" not in caplog.text

    def test_read_missing_sidecar_returns_none(self, tmp_path: Path) -> None:
        assert read_gmail_auth_error(tmp_path / "missing-token.json") == (None, None)

    def test_read_unknown_error_code_logs_warning_and_returns_none(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        token_path = tmp_path / "token.json"
        sidecar = auth_status_path(token_path)
        sidecar.write_text(
            json.dumps(
                {
                    "last_auth_error": "tampered_secret_1//leak",
                    "last_auth_error_at": "2026-04-10T12:30:00+00:00",
                }
            ),
            encoding="utf-8",
        )

        with caplog.at_level("WARNING"):
            assert read_gmail_auth_error(token_path) == (None, None)

        assert caplog.records
        assert "tampered_secret_1//leak" not in caplog.text


class TestVerifyCredentials:
    """verify_credentials() 主動刷新檢查。"""

    @patch("ccas.ingestor.auth.Request")
    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_verify_forces_refresh_even_when_creds_appear_valid(
        self,
        mock_from_info,
        mock_request_cls,
        tmp_path: Path,
        key_manager: MasterKeyManager,
    ) -> None:
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)
        record_gmail_auth_error(token_path, "invalid_grant")

        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.refresh_token = "1//fake-refresh"
        mock_creds.to_json.return_value = json.dumps(
            {"token": "ya29.fresh", "refresh_token": "1//fake-refresh"}
        )
        mock_from_info.return_value = mock_creds

        assert (
            verify_credentials("/creds.json", str(token_path), manager=key_manager)
            is True
        )
        mock_creds.refresh.assert_called_once_with(mock_request_cls.return_value)
        assert not auth_status_path(token_path).exists()

    @patch("ccas.ingestor.auth.Request")
    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_verify_records_invalid_grant_and_returns_false(
        self,
        mock_from_info,
        mock_request_cls,
        tmp_path: Path,
        key_manager: MasterKeyManager,
    ) -> None:
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)

        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.refresh_token = "1//fake-refresh"
        mock_creds.refresh.side_effect = RefreshError("INVALID_GRANT: revoked")
        mock_from_info.return_value = mock_creds

        assert (
            verify_credentials("/creds.json", str(token_path), manager=key_manager)
            is False
        )
        error_code, error_at = read_gmail_auth_error(token_path)
        assert error_code == "invalid_grant"
        assert error_at is not None

    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_verify_without_refresh_token_records_token_invalid(
        self,
        mock_from_info,
        tmp_path: Path,
        key_manager: MasterKeyManager,
    ) -> None:
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)

        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.refresh_token = None
        mock_from_info.return_value = mock_creds

        assert (
            verify_credentials("/creds.json", str(token_path), manager=key_manager)
            is False
        )
        error_code, _ = read_gmail_auth_error(token_path)
        assert error_code == "token_invalid"

    def test_verify_missing_token_returns_false_without_sidecar(
        self, tmp_path: Path, key_manager: MasterKeyManager
    ) -> None:
        token_path = tmp_path / "token.json"
        assert (
            verify_credentials("/creds.json", str(token_path), manager=key_manager)
            is False
        )
        assert not auth_status_path(token_path).exists()


def mode_is_0600(path: Path) -> bool:
    """True when *path* has owner-only 0600 permission bits."""
    return stat.S_IMODE(path.stat().st_mode) == 0o600
