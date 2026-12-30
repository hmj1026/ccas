"""Gmail OAuth against encrypted files and SQLite."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ccas.ingestor.auth import (
    auth_status_path,
    read_gmail_auth_error,
    record_gmail_auth_error,
)
from ccas.ingestor.gmail_connection import (
    AuthorizeError,
    AuthorizeResult,
    CallbackKind,
    GmailConnectionService,
    GmailOAuthConfig,
    GmailStatusService,
    TokenExchange,
    UploadError,
    UploadResult,
)
from ccas.storage.models import GmailOAuthState
from ccas.storage.oauth_secrets import read_token_payload
from ccas.storage.secrets import MasterKeyManager

_CLIENT_ID = "1234567890-abc.apps.googleusercontent.com"
_CLIENT_SECRET = "GOCSPX-test-secret"  # noqa: S105


def _valid_credentials_payload() -> dict[str, Any]:
    return {
        "web": {
            "client_id": _CLIENT_ID,
            "client_secret": _CLIENT_SECRET,
            "redirect_uris": ["http://localhost:8080/setup/gmail/callback"],
        }
    }


class FakeGoogleOAuth:
    """In-memory ``GoogleOAuthPort``."""

    def __init__(self) -> None:
        self.exchange_result = TokenExchange(
            ok=True,
            token={
                "access_token": "ya29.fake-access",  # noqa: S106
                "refresh_token": "1//fake-refresh",  # noqa: S106
                "scope": "https://www.googleapis.com/auth/gmail.readonly",
            },
        )
        self.email_result: str | None = "alice@example.com"
        self.revoked_tokens: list[str] = []

    async def exchange_code(
        self,
        code: str,
        client_id: str,
        client_secret: str,
        verifier: str,
        redirect_uri: str,
    ) -> TokenExchange:
        self.verifier = verifier
        return self.exchange_result

    async def fetch_email(self, access_token: str) -> str | None:
        return self.email_result

    async def revoke(self, token: str) -> None:
        self.revoked_tokens.append(token)


@pytest.fixture
def google() -> FakeGoogleOAuth:
    return FakeGoogleOAuth()


@pytest.fixture
def manager(tmp_path: Path) -> MasterKeyManager:
    return MasterKeyManager(tmp_path / "master.key")


@pytest.fixture
def status_service(tmp_path: Path, manager: MasterKeyManager) -> GmailStatusService:
    def unexpected_refresh() -> bool:
        raise AssertionError("Reading local Gmail status must not refresh credentials")

    return GmailStatusService(tmp_path / "token.json", manager, unexpected_refresh)


@pytest.fixture
def service(tmp_path: Path, manager, google) -> GmailConnectionService:
    return GmailConnectionService(
        credentials_path=tmp_path / "credentials.json",
        token_path=tmp_path / "token.json",
        manager=manager,
        google=google,
        config=GmailOAuthConfig(
            redirect_uri="http://localhost:8080/setup/gmail/callback",
            scopes=("https://www.googleapis.com/auth/gmail.readonly",),
            state_ttl=timedelta(minutes=10),
            token_uri="https://oauth2.googleapis.com/token",
        ),
    )


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"x" * 1_000_001, UploadError.OVERSIZED),
        (b"not json", UploadError.NOT_JSON),
        (b"[]", UploadError.NOT_OBJECT),
        (b"{}", UploadError.MISSING_BLOCK),
        (b'{"web":{"client_id":"abc"}}', UploadError.MISSING_CLIENT),
    ],
)
def test_invalid_upload(service, tmp_path, raw, error):
    assert service.prepare_upload(raw) is error
    assert not (tmp_path / "credentials.json").exists()


def test_upload(service, tmp_path, manager):
    payload = _valid_credentials_payload()
    result = service.prepare_upload(json.dumps(payload).encode())
    path = tmp_path / "credentials.json"
    assert result == UploadResult(str(path), _CLIENT_ID[-8:])
    assert path.stat().st_mode & 0o777 == 0o600
    assert _CLIENT_SECRET not in path.read_text()
    assert _CLIENT_SECRET not in repr(result)
    assert read_token_payload(path, manager) == payload


async def test_authorize_requires_valid_credentials(service, db_session, tmp_path):
    assert await service.authorize(db_session) is AuthorizeError.NO_CREDENTIALS
    (tmp_path / "credentials.json").write_text("{}")
    assert await service.authorize(db_session) is AuthorizeError.INVALID_CREDENTIALS


@pytest.fixture
async def authorization(service, db_session) -> AuthorizeResult:
    service.prepare_upload(json.dumps(_valid_credentials_payload()).encode())
    result = await service.authorize(db_session)
    assert isinstance(result, AuthorizeResult)
    return result


async def test_connect_and_revoke(
    service, status_service, authorization, db_session, tmp_path, manager, google
):
    assert authorization.authorize_url.startswith(
        "https://accounts.google.com/o/oauth2/v2/auth?"
    )
    assert "code_challenge=" in authorization.authorize_url
    assert "code_challenge_method=S256" in authorization.authorize_url
    assert _CLIENT_SECRET not in repr(authorization)
    state = authorization.state
    stored = await db_session.get(GmailOAuthState, state)
    assert stored and stored.code_verifier
    verifier = stored.code_verifier
    outcome = await service.handle_callback(db_session, "code", state, None)
    assert outcome.kind is CallbackKind.CONNECTED
    assert google.verifier == verifier
    assert outcome.email == "alice@example.com"
    assert await db_session.get(GmailOAuthState, state) is None
    replay = await service.handle_callback(db_session, "code", state, None)
    assert replay.kind is CallbackKind.UNKNOWN_STATE

    path = tmp_path / "token.json"
    assert path.stat().st_mode & 0o777 == 0o600
    data = read_token_payload(path, manager)
    assert data["token"] == "ya29.fake-access"  # noqa: S105
    assert data["refresh_token"] == "1//fake-refresh"  # noqa: S105
    assert data["email"] == outcome.email
    status = status_service.get_status()
    assert status.connected and status.email == outcome.email
    assert status.granted_scopes == ["https://www.googleapis.com/auth/gmail.readonly"]
    for secret in (data["token"], data["refresh_token"], _CLIENT_SECRET):
        assert secret not in path.read_text()
        assert secret not in repr((outcome, status))

    assert not (await service.revoke()).connected
    assert not path.exists()
    assert not (await service.revoke()).connected
    assert google.revoked_tokens == ["ya29.fake-access"]
    assert not status_service.get_status().connected
    assert status_service.get_status().email is None


@pytest.mark.parametrize(
    ("code", "state", "error", "kind"),
    [
        (None, None, "access_denied", CallbackKind.OAUTH_ERROR),
        (None, "state", None, CallbackKind.MISSING_CODE),
        ("code", None, None, CallbackKind.MISSING_CODE),
        ("code", "unknown", None, CallbackKind.UNKNOWN_STATE),
    ],
)
async def test_invalid_callback(service, db_session, code, state, error, kind):
    assert (await service.handle_callback(db_session, code, state, error)).kind is kind


@pytest.mark.parametrize("failure", ["expired", "exchange", "write", "credentials"])
async def test_failed_callback_consumes_state(
    service, db_session, authorization, google, tmp_path, failure
):
    state = authorization.state
    expected = CallbackKind.EXCHANGE_FAILED
    if failure == "expired":
        row = await db_session.get(GmailOAuthState, state)
        row.created_at = datetime.now(UTC) - timedelta(hours=1)
        await db_session.commit()
        expected = CallbackKind.EXPIRED_STATE
    elif failure == "exchange":
        google.exchange_result = TokenExchange(ok=False)
    elif failure == "credentials":
        (tmp_path / "credentials.json").write_text("{}")
    else:
        (tmp_path / "token.json").mkdir()
    outcome = await service.handle_callback(db_session, "code", state, None)
    assert outcome.kind is expected
    assert await db_session.get(GmailOAuthState, state) is None


async def test_profile_failure_still_connected(
    service, db_session, authorization, google, tmp_path, manager
):
    google.email_result = None
    outcome = await service.handle_callback(
        db_session, "code", authorization.state, None
    )
    assert outcome.kind is CallbackKind.CONNECTED
    assert outcome.email is None
    assert "email" not in read_token_payload(tmp_path / "token.json", manager)


async def test_corrupt_token_still_deleted(service, status_service, google, tmp_path):
    path = tmp_path / "token.json"
    path.write_text("not json")
    record_gmail_auth_error(path, "invalid_grant")
    assert not status_service.get_status().connected
    assert not (await status_service.verify_status()).connected
    assert not (await service.revoke()).connected
    assert not path.exists()
    assert not auth_status_path(path).exists()
    assert google.revoked_tokens == []


async def test_get_status_surfaces_sidecar_auth_error(
    service, status_service, authorization, db_session, tmp_path
):
    await service.handle_callback(db_session, "code", authorization.state, None)
    token_path = tmp_path / "token.json"
    fixed_now = datetime(2026, 4, 10, 8, 0, 0, tzinfo=UTC)
    record_gmail_auth_error(token_path, "invalid_grant", now=fixed_now)

    status = status_service.get_status()
    assert status.connected is True
    assert status.credential_valid is False
    assert status.last_auth_error == "invalid_grant"
    assert status.last_auth_error_at == fixed_now


async def test_handle_callback_and_revoke_clear_auth_error(
    service, status_service, authorization, db_session, tmp_path
):
    token_path = tmp_path / "token.json"
    record_gmail_auth_error(token_path, "invalid_grant")

    await service.handle_callback(db_session, "code", authorization.state, None)
    assert not auth_status_path(token_path).exists()
    status = status_service.get_status()
    assert status.connected is True
    assert status.credential_valid is True
    assert status.last_auth_error is None
    assert status.last_auth_error_at is None

    record_gmail_auth_error(token_path, "invalid_grant")
    revoked = await service.revoke()
    assert revoked.connected is False
    assert revoked.credential_valid is False
    assert revoked.last_auth_error is None
    assert revoked.last_auth_error_at is None
    assert not auth_status_path(token_path).exists()


async def test_verify_status_uses_verifier_and_reflects_sidecar(
    service, authorization, db_session, tmp_path, manager
):
    token_path = tmp_path / "token.json"
    calls = 0

    def failing_verifier() -> bool:
        nonlocal calls
        calls += 1
        record_gmail_auth_error(token_path, "invalid_grant")
        return False

    svc = GmailStatusService(token_path, manager, failing_verifier)
    # No token yet: verifier must not be called.
    missing = await svc.verify_status()
    assert missing.connected is False
    assert missing.credential_valid is False
    assert calls == 0

    await service.handle_callback(db_session, "code", authorization.state, None)
    verified = await svc.verify_status()
    assert calls == 1
    assert verified.connected is True
    assert verified.credential_valid is False
    assert verified.last_auth_error == "invalid_grant"
    assert verified.last_auth_error_at is not None
    assert read_gmail_auth_error(token_path)[0] == "invalid_grant"


async def test_authorize_prunes_expired_states_and_keeps_fresh(
    service, db_session
) -> None:
    service.prepare_upload(json.dumps(_valid_credentials_payload()).encode())
    now = datetime.now(UTC)
    db_session.add_all(
        [
            GmailOAuthState(
                state="expired-state",
                code_verifier="v-old",
                created_at=now - timedelta(hours=1),
            ),
            GmailOAuthState(
                state="fresh-state",
                code_verifier="v-new",
                created_at=now - timedelta(minutes=1),
            ),
        ]
    )
    await db_session.commit()

    result = await service.authorize(db_session)
    assert isinstance(result, AuthorizeResult)
    assert await db_session.get(GmailOAuthState, "expired-state") is None
    assert await db_session.get(GmailOAuthState, "fresh-state") is not None
    assert await db_session.get(GmailOAuthState, result.state) is not None


async def test_callback_handles_missing_or_wrong_key_credentials(
    service, db_session, authorization, tmp_path
) -> None:
    # Missing credentials file returns EXCHANGE_FAILED without crashing.
    (tmp_path / "credentials.json").unlink()
    outcome = await service.handle_callback(
        db_session, "code", authorization.state, None
    )
    assert outcome.kind is CallbackKind.EXCHANGE_FAILED

    # Master-key mismatch on credentials.json also returns EXCHANGE_FAILED.
    service.prepare_upload(json.dumps(_valid_credentials_payload()).encode())
    second = await service.authorize(db_session)
    assert isinstance(second, AuthorizeResult)
    other_manager = MasterKeyManager(tmp_path / "other.key")
    (tmp_path / "credentials.json").write_text(
        other_manager.encrypt(json.dumps(_valid_credentials_payload()))
    )
    outcome2 = await service.handle_callback(db_session, "code", second.state, None)
    assert outcome2.kind is CallbackKind.EXCHANGE_FAILED


async def test_callback_records_authorized_at_and_last_verified_at(
    service, authorization, db_session, tmp_path, manager
):
    await service.handle_callback(db_session, "code", authorization.state, None)
    payload = read_token_payload(tmp_path / "token.json", manager)
    assert payload["authorized_at"] == payload["last_verified_at"]
    assert datetime.fromisoformat(payload["authorized_at"]).tzinfo == UTC


def test_get_status_exposes_authorized_and_last_verified_at(status_service, tmp_path):
    (tmp_path / "token.json").write_text(
        json.dumps(
            {
                "authorized_at": "2026-01-01T08:00:00+08:00",
                "last_verified_at": "2026-01-02T00:00:00",
            }
        )
    )
    status = status_service.get_status()
    assert status.authorized_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert status.last_verified_at == datetime(2026, 1, 2, tzinfo=UTC)


def test_get_status_invalid_authorized_at_is_unknown_and_logged(
    status_service, tmp_path, caplog
):
    (tmp_path / "token.json").write_text('{"authorized_at":"bad"}')
    assert status_service.get_status().authorized_at is None
    assert "authorized_at 格式無效" in caplog.text


async def test_get_status_transient_failure_threshold(
    service, status_service, authorization, db_session, tmp_path
):
    await service.handle_callback(db_session, "code", authorization.state, None)
    token_path = tmp_path / "token.json"

    for attempt in (1, 2):
        record_gmail_auth_error(token_path, "refresh_failed")
        status = status_service.get_status()
        assert status.credential_valid is True, f"attempt {attempt} should stay valid"
        assert status.last_auth_error == "refresh_failed"
        assert status.last_auth_error_at is not None

    record_gmail_auth_error(token_path, "refresh_failed")
    status = status_service.get_status()
    assert status.credential_valid is False
    assert status.last_auth_error == "refresh_failed"
