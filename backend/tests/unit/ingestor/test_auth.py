"""OAuth 憑證載入與 token 自動刷新的單元測試。"""

import json
import multiprocessing
import stat
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from google.auth.exceptions import RefreshError, TransportError

from ccas.ingestor import auth
from ccas.ingestor.auth import (
    GmailAuthError,
    auth_status_path,
    clear_gmail_auth_error,
    load_credentials,
    read_gmail_auth_error,
    record_gmail_auth_error,
    verify_credentials,
)
from ccas.storage.oauth_secrets import write_encrypted_token_file
from ccas.storage.secrets import MasterKeyManager
from tests.hang_guard import HANG_GUARD_SECONDS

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
        assert set(payload.keys()) == {
            "last_auth_error",
            "last_auth_error_at",
            "consecutive_failures",
        }
        assert payload["last_auth_error"] == "invalid_grant"

    @patch("ccas.ingestor.auth.Credentials.from_authorized_user_info")
    def test_valid_access_token_keeps_recorded_auth_error(
        self, mock_from_info, tmp_path: Path, key_manager: MasterKeyManager
    ):
        """尚可使用的 access token 不代表授權已恢復。"""
        token_path = tmp_path / "token.json"
        write_encrypted_token_file(token_path, _TOKEN_JSON, key_manager)
        record_gmail_auth_error(token_path, "invalid_grant")
        assert auth_status_path(token_path).exists()

        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_from_info.return_value = mock_creds

        load_credentials("/creds.json", str(token_path), manager=key_manager)

        assert read_gmail_auth_error(token_path)[0] == "invalid_grant"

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


@pytest.fixture
def token(tmp_path: Path) -> Path:
    return tmp_path / "token.json"


def _claim(token: Path) -> str:
    result, key = auth.claim_auth_alert(token)
    assert result == "acquired" and key
    return key


def _lock_holder(token: Path, entered, release) -> None:
    with auth._auth_state_lock(token):
        entered.set()
        release.wait(timeout=30)


def _claim_waiter(token: Path, started, done, result_queue) -> None:
    started.set()
    result_queue.put(auth.claim_auth_alert(token))
    done.set()


class TestAuthAlertState:
    def test_permanent_error_activates_alert_immediately(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        assert auth.read_gmail_auth_alert_state(token).alert_active

    def test_transient_failures_activate_alert_only_at_threshold(self, token):
        for i in range(1, 4):
            record_gmail_auth_error(token, "refresh_failed")
            state = auth.read_gmail_auth_alert_state(token)
            assert state.consecutive_failures == i
            assert state.alert_active is (i == 3)

    def test_transient_failure_does_not_overwrite_recorded_permanent_error(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        assert record_gmail_auth_error(token, "refresh_failed") == "refresh_failed"
        assert read_gmail_auth_error(token)[0] == "invalid_grant"

    def test_repeated_same_error_keeps_alert_claim_fields(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        key = _claim(token)
        record_gmail_auth_error(token, "invalid_grant")
        assert auth.claim_auth_alert(token) == ("pending", None)
        auth.confirm_auth_alert(token, key)
        record_gmail_auth_error(token, "invalid_grant")
        assert auth.read_gmail_auth_alert_state(token).alert_notified

    def test_permanent_after_transient_resets_claim_fields(self, token):
        for _ in range(3):
            record_gmail_auth_error(token, "refresh_failed")
        auth.confirm_auth_alert(token, _claim(token))
        record_gmail_auth_error(token, "invalid_grant")
        assert auth.read_gmail_auth_alert_state(token).consecutive_failures == 1
        _claim(token)

    def test_claim_confirm_then_second_claim_reports_delivered(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        key = _claim(token)
        auth.confirm_auth_alert(token, key)
        assert auth.claim_auth_alert(token) == ("delivered", None)

    def test_claim_release_allows_reclaim(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        key = _claim(token)
        auth.release_auth_alert(token, key)
        _claim(token)

    def test_claim_reports_pending_while_unconfirmed(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        _claim(token)
        assert auth.claim_auth_alert(token) == ("pending", None)

    def test_claim_inactive_below_transient_threshold(self, token):
        record_gmail_auth_error(token, "refresh_failed")
        assert auth.claim_auth_alert(token) == ("inactive", None)

    def test_clear_resets_alert_so_next_failure_can_be_claimed_again(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        auth.confirm_auth_alert(token, _claim(token))
        clear_gmail_auth_error(token)
        record_gmail_auth_error(token, "invalid_grant")
        _claim(token)

    def test_confirm_after_clear_does_not_recreate_sidecar(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        key = _claim(token)
        clear_gmail_auth_error(token)
        auth.confirm_auth_alert(token, key)
        assert not auth_status_path(token).exists()

    def test_clear_keeps_expiry_reminder_record_and_read_error_is_silent(
        self, token, caplog
    ):
        record_gmail_auth_error(token, "invalid_grant")
        auth.claim_expiry_reminder(token, datetime.now(UTC))
        clear_gmail_auth_error(token)
        assert "expiry_reminder" in json.loads(auth_status_path(token).read_text())
        assert read_gmail_auth_error(token) == (None, None)
        assert not caplog.records

    def test_expiry_reminder_claim_is_once_per_authorized_at(self, token):
        stamp = datetime(2026, 1, 1, tzinfo=UTC)
        result, key = auth.claim_expiry_reminder(token, stamp)
        assert result == "acquired" and key
        auth.confirm_expiry_reminder(token, key)
        assert auth.claim_expiry_reminder(token, stamp) == ("delivered", None)
        assert auth.claim_expiry_reminder(token, stamp.replace(day=2))[0] == "acquired"

    def test_claim_auth_alert_waits_for_cross_process_lock(self, token):
        record_gmail_auth_error(token, "invalid_grant")
        ctx = multiprocessing.get_context("spawn")
        holder_entered = ctx.Event()
        release_holder = ctx.Event()
        waiter_started = ctx.Event()
        waiter_done = ctx.Event()
        result_queue = ctx.Queue()

        holder = ctx.Process(
            target=_lock_holder, args=(token, holder_entered, release_holder)
        )
        waiter = ctx.Process(
            target=_claim_waiter,
            args=(token, waiter_started, waiter_done, result_queue),
        )
        holder.start()
        try:
            assert holder_entered.wait(timeout=HANG_GUARD_SECONDS)
            waiter.start()
            assert waiter_started.wait(timeout=HANG_GUARD_SECONDS)
            assert not waiter_done.wait(timeout=0.3)
        finally:
            release_holder.set()
            holder.join(timeout=HANG_GUARD_SECONDS)
            if waiter.pid is not None:
                waiter.join(timeout=HANG_GUARD_SECONDS)
        assert waiter_done.is_set()
        assert result_queue.get(timeout=HANG_GUARD_SECONDS)[0] == "acquired"
        assert holder.exitcode == 0
        assert waiter.exitcode == 0

    @pytest.mark.parametrize(
        "op",
        [
            lambda t: auth.record_gmail_auth_error(t, "invalid_grant"),
            lambda t: auth.clear_gmail_auth_error(t),
            lambda t: auth.claim_auth_alert(t),
            lambda t: auth.release_auth_alert(t, "cid"),
            lambda t: auth.confirm_auth_alert(t, "cid"),
            lambda t: auth.claim_expiry_reminder(t, datetime(2026, 1, 1, tzinfo=UTC)),
            lambda t: auth.release_expiry_reminder(t, "cid"),
            lambda t: auth.confirm_expiry_reminder(t, "cid"),
        ],
        ids=[
            "record_gmail_auth_error",
            "clear_gmail_auth_error",
            "claim_auth_alert",
            "release_auth_alert",
            "confirm_auth_alert",
            "claim_expiry_reminder",
            "release_expiry_reminder",
            "confirm_expiry_reminder",
        ],
    )
    def test_all_sidecar_mutators_acquire_auth_state_lock(self, token, op):
        entered = 0
        real_lock = auth._auth_state_lock

        def spy_lock(path: Path):
            nonlocal entered
            entered += 1
            return real_lock(path)

        with patch.object(auth, "_auth_state_lock", side_effect=spy_lock):
            op(token)
        assert entered == 1

    @pytest.mark.parametrize("mutation", ["replaced", "deleted"])
    def test_load_refresh_success_does_not_clobber_changed_or_deleted_token(
        self, token, key_manager, mutation
    ):
        write_encrypted_token_file(token, _TOKEN_JSON, key_manager)
        record_gmail_auth_error(token, "invalid_grant")
        replacement = json.dumps(
            dict(json.loads(_TOKEN_JSON), refresh_token="1//new-refresh")
        )

        def fake_refresh(_request):
            if mutation == "deleted":
                token.unlink()
            else:
                write_encrypted_token_file(token, replacement, key_manager)

        with patch.object(auth.Credentials, "from_authorized_user_info") as factory:
            creds = factory.return_value
            creds.valid = False
            creds.expired = True
            creds.refresh_token = "1//fake-refresh"
            creds.refresh.side_effect = fake_refresh
            creds.to_json.return_value = json.dumps(
                dict(json.loads(_TOKEN_JSON), token="ya29.stale-refreshed")
            )
            assert (
                load_credentials("/creds.json", str(token), manager=key_manager)
                is creds
            )

        if mutation == "deleted":
            assert not token.exists()
        else:
            assert (
                auth.read_token_payload(token, key_manager)["refresh_token"]
                == "1//new-refresh"
            )
        assert read_gmail_auth_error(token)[0] == "invalid_grant"

    @pytest.mark.parametrize("mutation", ["replaced", "deleted"])
    def test_load_refresh_failure_does_not_record_error_for_changed_or_deleted_token(
        self, token, key_manager, mutation
    ):
        write_encrypted_token_file(token, _TOKEN_JSON, key_manager)
        replacement = json.dumps(
            dict(json.loads(_TOKEN_JSON), refresh_token="1//new-refresh")
        )

        def fake_refresh(_request):
            if mutation == "deleted":
                token.unlink()
            else:
                write_encrypted_token_file(token, replacement, key_manager)
            raise RefreshError("invalid_grant: old token revoked")

        with patch.object(auth.Credentials, "from_authorized_user_info") as factory:
            creds = factory.return_value
            creds.valid = False
            creds.expired = True
            creds.refresh_token = "1//fake-refresh"
            creds.refresh.side_effect = fake_refresh
            with pytest.raises(GmailAuthError, match="invalid_grant"):
                load_credentials("/creds.json", str(token), manager=key_manager)

        assert not auth_status_path(token).exists()
        if mutation == "deleted":
            assert not token.exists()
        else:
            assert (
                auth.read_token_payload(token, key_manager)["refresh_token"]
                == "1//new-refresh"
            )

    def test_expiry_reminder_due_window_stops_at_expiry(self):
        from datetime import timedelta

        authorized_at = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
        expires_at = auth.testing_authorization_expires_at(authorized_at)
        assert auth.expiry_reminder_due(
            authorized_at, expires_at - timedelta(seconds=1)
        )
        assert not auth.expiry_reminder_due(
            authorized_at, expires_at + timedelta(seconds=1)
        )

    @pytest.mark.parametrize("mutation", ["replaced", "deleted"])
    def test_verify_success_does_not_clobber_changed_or_deleted_token(
        self, token, key_manager, mutation
    ):
        write_encrypted_token_file(token, _TOKEN_JSON, key_manager)
        record_gmail_auth_error(token, "invalid_grant")
        replacement = json.dumps(
            dict(json.loads(_TOKEN_JSON), refresh_token="1//new-refresh")
        )

        def fake_refresh(_request):
            if mutation == "deleted":
                token.unlink()
            else:
                write_encrypted_token_file(token, replacement, key_manager)

        with patch.object(auth.Credentials, "from_authorized_user_info") as factory:
            creds = factory.return_value
            creds.valid = True
            creds.refresh_token = "1//fake-refresh"
            creds.refresh.side_effect = fake_refresh
            creds.to_json.return_value = json.dumps(
                dict(json.loads(_TOKEN_JSON), token="ya29.stale-refreshed")
            )
            assert verify_credentials("", str(token), key_manager) is False

        if mutation == "deleted":
            assert not token.exists()
        else:
            assert (
                auth.read_token_payload(token, key_manager)["refresh_token"]
                == "1//new-refresh"
            )
        assert read_gmail_auth_error(token)[0] == "invalid_grant"

    @pytest.mark.parametrize("mutation", ["replaced", "deleted"])
    def test_verify_failure_does_not_record_error_for_changed_or_deleted_token(
        self, token, key_manager, mutation
    ):
        write_encrypted_token_file(token, _TOKEN_JSON, key_manager)
        replacement = json.dumps(
            dict(json.loads(_TOKEN_JSON), refresh_token="1//new-refresh")
        )

        def fake_refresh(_request):
            if mutation == "deleted":
                token.unlink()
            else:
                write_encrypted_token_file(token, replacement, key_manager)
            raise RefreshError("invalid_grant: old token revoked")

        with patch.object(auth.Credentials, "from_authorized_user_info") as factory:
            creds = factory.return_value
            creds.valid = True
            creds.refresh_token = "1//fake-refresh"
            creds.refresh.side_effect = fake_refresh
            assert verify_credentials("", str(token), key_manager) is False

        assert not auth_status_path(token).exists()
        if mutation == "deleted":
            assert not token.exists()
        else:
            assert (
                auth.read_token_payload(token, key_manager)["refresh_token"]
                == "1//new-refresh"
            )

    def test_verify_transport_error_records_refresh_failed(self, token, key_manager):
        write_encrypted_token_file(token, _TOKEN_JSON, key_manager)
        with patch.object(auth.Credentials, "from_authorized_user_info") as factory:
            factory.return_value.refresh.side_effect = TransportError("offline")
            assert verify_credentials("", str(token), key_manager) is False
        assert read_gmail_auth_error(token)[0] == "refresh_failed"

    def test_refresh_stamps_last_verified_at_and_preserves_authorized_at(
        self, token, key_manager
    ):
        stamp = "2026-01-01T00:00:00+00:00"
        write_encrypted_token_file(
            token,
            json.dumps(dict(json.loads(_TOKEN_JSON), authorized_at=stamp)),
            key_manager,
        )
        with patch.object(auth.Credentials, "from_authorized_user_info") as factory:
            factory.return_value.to_json.return_value = _TOKEN_JSON
            assert verify_credentials("", str(token), key_manager)
        payload = auth.read_token_payload(token, key_manager)
        assert payload["authorized_at"] == stamp
        assert datetime.fromisoformat(payload["last_verified_at"]).tzinfo == UTC

    def test_sidecar_and_lock_never_contain_token_material(self, token):
        record_gmail_auth_error(token, "invalid_grant " + _TOKEN_JSON)
        auth.confirm_auth_alert(token, _claim(token))
        auth.claim_expiry_reminder(token, datetime.now(UTC))
        for path in (auth_status_path(token), auth.auth_status_lock_path(token)):
            for secret in ("1//fake-refresh", "GOCSPX-fake-secret", "ya29"):
                assert secret not in path.read_text()
