"""Gmail OAuth 流程、加密檔案與一次性 PKCE state。"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import logging
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from functools import partial
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings
from ccas.ingestor.auth import (
    GmailAuthError,
    clear_gmail_auth_error,
    new_authorization_stamp,
    read_gmail_auth_alert_state,
    verify_credentials,
)
from ccas.storage.models import GmailOAuthState
from ccas.storage.oauth_secrets import read_token_payload, write_encrypted_token_file
from ccas.storage.secrets import MasterKeyManager, MasterKeyMismatchError

logger = logging.getLogger(__name__)

_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


@dataclasses.dataclass(frozen=True, slots=True)
class TokenExchange:
    """Result of exchanging an authorization code for tokens."""

    ok: bool
    token: dict[str, Any] | None = None


class GoogleOAuthPort(Protocol):
    """Network calls against Google's OAuth / Gmail endpoints."""

    async def exchange_code(
        self,
        code: str,
        client_id: str,
        client_secret: str,
        verifier: str,
        redirect_uri: str,
    ) -> TokenExchange:
        """Exchange an authorization code for an access/refresh token pair."""
        ...

    async def fetch_email(self, access_token: str) -> str | None:
        """Best-effort fetch of the connected mailbox address."""
        ...

    async def revoke(self, token: str) -> None:
        """Best-effort revoke of an access/refresh token."""
        ...


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class GmailOAuthConfig:
    """Wiring configuration for :class:`GmailConnectionService`."""

    redirect_uri: str
    scopes: tuple[str, ...]
    state_ttl: timedelta
    token_uri: str


# ---------------------------------------------------------------------------
# Outcome dataclasses (secret-safe: never carry tokens/client_secret/ciphertext)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class UploadResult:
    """Successful ``credentials.json`` upload outcome."""

    saved_path: str
    client_id_last8: str


class UploadError(Enum):
    """Reasons ``prepare_upload`` can fail."""

    OVERSIZED = auto()
    NOT_JSON = auto()
    NOT_OBJECT = auto()
    MISSING_BLOCK = auto()  # no 'web' or 'installed' object
    MISSING_CLIENT = auto()  # block present but client_id/secret missing/invalid


@dataclasses.dataclass(frozen=True, slots=True)
class AuthorizeResult:
    """Successful ``authorize()`` outcome."""

    authorize_url: str
    state: str


class AuthorizeError(Enum):
    """Reasons ``authorize()`` can fail."""

    NO_CREDENTIALS = auto()
    INVALID_CREDENTIALS = auto()


class CallbackKind(Enum):
    """Discriminator for ``handle_callback`` outcomes."""

    CONNECTED = auto()
    OAUTH_ERROR = auto()
    EXCHANGE_FAILED = auto()
    MISSING_CODE = auto()
    UNKNOWN_STATE = auto()
    EXPIRED_STATE = auto()


@dataclasses.dataclass(frozen=True, slots=True)
class CallbackOutcome:
    """Result of ``handle_callback``."""

    kind: CallbackKind
    email: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class ConnectionStatus:
    """Result of ``get_status`` / ``verify_status`` / ``revoke``."""

    connected: bool
    email: str | None = None
    granted_scopes: list[str] = dataclasses.field(default_factory=list)
    credential_valid: bool = False
    last_auth_error: str | None = None
    last_auth_error_at: datetime | None = None
    authorized_at: datetime | None = None
    last_verified_at: datetime | None = None


def _token_time(data: dict[str, Any], field_name: str) -> datetime | None:
    if field_name not in data:
        return None
    try:
        value = datetime.fromisoformat(data[field_name])
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    except ValueError, TypeError, OverflowError:
        logger.warning("Gmail token 的 %s 格式無效；視為未知", field_name)
        return None


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def _read_token(token_path: Path, manager: MasterKeyManager) -> dict[str, Any] | None:
    try:
        return read_token_payload(token_path, manager)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError, MasterKeyMismatchError:
        logger.warning("Gmail token.json unreadable; reporting disconnected")
        return None


class GmailStatusService:
    """Read local connection state or explicitly verify the stored credentials."""

    def __init__(
        self,
        token_path: Path,
        manager: MasterKeyManager,
        credential_verifier: Callable[[], bool],
    ) -> None:
        self._token_path = token_path
        self._manager = manager
        self._credential_verifier = credential_verifier

    @classmethod
    def from_settings(cls, settings: Settings) -> GmailStatusService:
        return cls(
            token_path=Path(settings.gmail_token_path),
            manager=settings.master_key_manager,
            credential_verifier=partial(
                verify_credentials,
                settings.gmail_credentials_path,
                settings.gmail_token_path,
                manager=settings.master_key_manager,
            ),
        )

    def get_status(self) -> ConnectionStatus:
        """Return token status, granted scopes, and any recorded auth error."""
        token_data = _read_token(self._token_path, self._manager)
        if token_data is None:
            return ConnectionStatus(connected=False)

        scopes = token_data.get("scopes")
        if not isinstance(scopes, list):
            scopes = []
        email = token_data.get("email")
        if not isinstance(email, str) or not email:
            email = None
        alert_state = read_gmail_auth_alert_state(self._token_path)
        return ConnectionStatus(
            connected=True,
            authorized_at=_token_time(token_data, "authorized_at"),
            last_verified_at=_token_time(token_data, "last_verified_at"),
            email=email,
            granted_scopes=list(scopes),
            credential_valid=not alert_state.alert_active,
            last_auth_error=alert_state.error_code,
            last_auth_error_at=alert_state.error_at,
        )

    async def verify_status(self) -> ConnectionStatus:
        """Actively probe the stored refresh token in a worker thread."""
        if _read_token(self._token_path, self._manager) is None:
            return ConnectionStatus(connected=False)

        try:
            await asyncio.to_thread(self._credential_verifier)
        except GmailAuthError:
            logger.warning("Gmail OAuth 憑證驗證失敗")
        except MasterKeyMismatchError:
            logger.warning("Gmail token.json 無法以目前 master.key 解密；回報未連線")
            return ConnectionStatus(connected=False)
        return self.get_status()


class GmailConnectionService:
    def __init__(
        self,
        credentials_path: Path,
        token_path: Path,
        manager: MasterKeyManager,
        google: GoogleOAuthPort,
        config: GmailOAuthConfig,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._credentials_path = credentials_path
        self._token_path = token_path
        self._manager = manager
        self._google = google
        self._config = config
        self._now = now

    # -- upload ---------------------------------------------------------

    def _save(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_encrypted_token_file(path, json.dumps(payload, indent=2), self._manager)

    def prepare_upload(self, raw: bytes) -> UploadResult | UploadError:
        """Validate an uploaded ``credentials.json`` and persist it."""
        if len(raw) > 1_000_000:
            return UploadError.OVERSIZED
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return UploadError.NOT_JSON
        if not isinstance(payload, dict):
            return UploadError.NOT_OBJECT
        extracted = _extract_oauth_client(payload)
        if extracted is None:
            return UploadError.MISSING_BLOCK
        client_id, client_secret = extracted
        if client_id is None or client_secret is None:
            return UploadError.MISSING_CLIENT

        self._save(self._credentials_path, payload)
        return UploadResult(
            saved_path=str(self._credentials_path), client_id_last8=client_id[-8:]
        )

    # -- authorize --------------------------------------------------------

    async def authorize(
        self, session: AsyncSession
    ) -> AuthorizeResult | AuthorizeError:
        """Generate PKCE + state, persist verifier, return the authorize URL."""
        if not self._credentials_path.exists():
            return AuthorizeError.NO_CREDENTIALS
        try:
            payload = read_token_payload(self._credentials_path, self._manager)
        except FileNotFoundError:
            return AuthorizeError.NO_CREDENTIALS
        except json.JSONDecodeError, MasterKeyMismatchError:
            return AuthorizeError.INVALID_CREDENTIALS
        extracted = _extract_oauth_client(payload)
        client_id = extracted[0] if extracted else None
        if client_id is None or extracted is None or extracted[1] is None:
            return AuthorizeError.INVALID_CREDENTIALS

        verifier, challenge = _gen_pkce()
        state_token = secrets.token_urlsafe(32)
        now = self._now()
        cutoff = now - self._config.state_ttl
        await session.execute(
            delete(GmailOAuthState).where(GmailOAuthState.created_at < cutoff)
        )
        session.add(
            GmailOAuthState(
                state=state_token,
                code_verifier=verifier,
                created_at=now,
            )
        )

        await session.commit()

        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self._config.redirect_uri,
            "scope": " ".join(self._config.scopes),
            "state": state_token,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
        }
        url = f"{_GOOGLE_AUTH_URL}?{urlencode(params)}"
        return AuthorizeResult(authorize_url=url, state=state_token)

    # -- callback -----------------------------------------------------------

    async def handle_callback(
        self,
        session: AsyncSession,
        code: str | None,
        state: str | None,
        error: str | None,
    ) -> CallbackOutcome:
        """Exchange ``code`` + stored verifier for tokens; persist token.json."""
        if error:
            safe_error = error.replace("\r", "").replace("\n", "")[:200]
            logger.warning("OAuth error from Google: %s", safe_error)
            return CallbackOutcome(kind=CallbackKind.OAUTH_ERROR)
        if not code or not state:
            return CallbackOutcome(kind=CallbackKind.MISSING_CODE)

        # Atomically consume the verifier before contacting Google.
        result = await session.execute(
            delete(GmailOAuthState)
            .where(GmailOAuthState.state == state)
            .returning(GmailOAuthState.code_verifier, GmailOAuthState.created_at)
        )
        record = result.one_or_none()
        await session.commit()
        if record is None:
            return CallbackOutcome(kind=CallbackKind.UNKNOWN_STATE)
        verifier, created_at = record
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        if self._now() - created_at > self._config.state_ttl:
            return CallbackOutcome(kind=CallbackKind.EXPIRED_STATE)

        try:
            payload = read_token_payload(self._credentials_path, self._manager)
            extracted = _extract_oauth_client(payload)
        except FileNotFoundError, json.JSONDecodeError, MasterKeyMismatchError:
            logger.warning("Gmail credentials.json unreadable during OAuth callback")
            extracted = None
        client_id, client_secret = extracted if extracted else (None, None)
        if client_id is None or client_secret is None:
            return CallbackOutcome(kind=CallbackKind.EXCHANGE_FAILED)

        exchange = await self._google.exchange_code(
            code=code,
            client_id=client_id,
            client_secret=client_secret,
            verifier=verifier,
            redirect_uri=self._config.redirect_uri,
        )
        if not exchange.ok or exchange.token is None:
            return CallbackOutcome(kind=CallbackKind.EXCHANGE_FAILED)
        token = exchange.token

        if not token.get("refresh_token"):
            # Without a refresh token the ingestor cannot renew access later;
            # surface it for operators (prompt=consent should normally
            # guarantee one).
            logger.warning(
                "Google 未回傳 refresh_token；token 將無法自動更新，請重新授權"
            )

        access_token = token.get("access_token")
        email = await self._google.fetch_email(access_token) if access_token else None

        token_record: dict[str, Any] = {
            "token": access_token,
            "refresh_token": token.get("refresh_token"),
            "token_uri": self._config.token_uri,
            "client_id": client_id,
            "client_secret": client_secret,
            "scopes": token.get("scope", "").split() or list(self._config.scopes),
        }
        if email:
            token_record["email"] = email

        try:
            token_record.update(new_authorization_stamp(self._now()))
            self._save(self._token_path, token_record)
        except MasterKeyMismatchError, OSError:
            logger.error("寫入 Gmail token 檔失敗", exc_info=True)
            return CallbackOutcome(kind=CallbackKind.EXCHANGE_FAILED)

        clear_gmail_auth_error(self._token_path)
        return CallbackOutcome(kind=CallbackKind.CONNECTED, email=email)

    # -- revoke ---------------------------------------------------------

    async def revoke(self) -> ConnectionStatus:
        """Delete local token.json and best-effort revoke it with Google."""
        if self._token_path.exists():
            token_data = _read_token(self._token_path, self._manager)
            if token_data is not None:
                access_or_refresh = token_data.get("token") or token_data.get(
                    "refresh_token"
                )
                if isinstance(access_or_refresh, str) and access_or_refresh:
                    await self._google.revoke(access_or_refresh)
            # Delete is authoritative regardless of readability: a corrupt or
            # undecryptable token file must not silently persist as if the
            # account were still connected — "stop using it" wins even when
            # the best-effort Google revoke above could not run.
            self._token_path.unlink(missing_ok=True)
        clear_gmail_auth_error(self._token_path)

        return ConnectionStatus(connected=False)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_oauth_client(
    payload: dict[str, Any],
) -> tuple[str | None, str | None] | None:
    """Pull (client_id, client_secret) from a web/installed credentials block.

    Returns ``None`` when neither a ``web`` nor ``installed`` object is
    present (distinct 422 message from the case where the block exists but
    lacks valid ``client_id``/``client_secret`` strings, in which case the
    tuple's element(s) are ``None``).
    """
    block = payload.get("web") or payload.get("installed")
    if not isinstance(block, dict):
        return None
    client_id = block.get("client_id")
    client_secret = block.get("client_secret")
    return (
        client_id if isinstance(client_id, str) else None,
        client_secret if isinstance(client_secret, str) else None,
    )


def _gen_pkce() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) per RFC 7636 S256."""
    verifier = secrets.token_urlsafe(64)  # 86 url-safe chars, well within RFC bounds
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


__all__ = [
    "AuthorizeError",
    "AuthorizeResult",
    "CallbackKind",
    "CallbackOutcome",
    "ConnectionStatus",
    "GmailConnectionService",
    "GmailOAuthConfig",
    "GmailStatusService",
    "GoogleOAuthPort",
    "TokenExchange",
    "UploadError",
    "UploadResult",
]
