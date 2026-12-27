"""Gmail OAuth Web flow 的 HTTP 路由與 Google HTTP adapter。"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.schemas import (
    ApiResponse,
    GmailAuthorizeUrl,
    GmailConnectionStatus,
    GmailCredentialsUploadResult,
)
from ccas.config import Settings, get_settings
from ccas.ingestor.auth import GMAIL_SCOPES
from ccas.ingestor.gmail_connection import (
    AuthorizeError,
    CallbackKind,
    ConnectionStatus,
    GmailConnectionService,
    GmailOAuthConfig,
    GmailStatusService,
    TokenExchange,
    UploadError,
)
from ccas.storage.database import get_db_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/setup/gmail", tags=["setup-gmail"])

_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105
_GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
# Gmail's own getProfile returns ``emailAddress`` under the existing
# ``gmail.readonly`` scope, so no extra OAuth scope / re-consent is needed
# (unlike the generic Google userinfo endpoint, which requires
# ``userinfo.email``). See setup/gmail callback for the non-blocking call.
_GMAIL_PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
_STATE_TTL_MINUTES = 10
_CALLBACK_PATH = "/setup/gmail/callback"
_FRONTEND_RESULT_PATH = "/setup/gmail"


def _build_gmail_redirect_uri(settings: Settings) -> str:
    return f"{settings.get_public_base_url()}{_CALLBACK_PATH}"


class _HttpxGoogleOAuth:
    """``GoogleOAuthPort`` backed by ``httpx.AsyncClient`` calls to Google."""

    async def exchange_code(
        self,
        code: str,
        client_id: str,
        client_secret: str,
        verifier: str,
        redirect_uri: str,
    ) -> TokenExchange:
        try:
            async with httpx.AsyncClient(timeout=30.0) as http:
                resp = await http.post(
                    _GOOGLE_TOKEN_URL,
                    data={
                        "code": code,
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "code_verifier": verifier,
                        "grant_type": "authorization_code",
                        "redirect_uri": redirect_uri,
                    },
                )
        except httpx.HTTPError:
            logger.warning("Gmail token exchange request failed", exc_info=True)
            return TokenExchange(ok=False)
        if resp.status_code != 200:
            logger.warning(
                "Gmail token exchange failed: status=%d body_len=%d",
                resp.status_code,
                len(resp.text),
            )
            return TokenExchange(ok=False)
        try:
            payload = resp.json()
        except ValueError, UnicodeDecodeError:
            logger.warning("Gmail token exchange returned non-JSON body")
            return TokenExchange(ok=False)
        if not isinstance(payload, dict):
            logger.warning("Gmail token exchange returned non-object JSON body")
            return TokenExchange(ok=False)
        return TokenExchange(ok=True, token=payload)

    async def fetch_email(self, access_token: str) -> str | None:
        """Best-effort fetch of the connected mailbox address via Gmail getProfile.

        Uses the existing ``gmail.readonly`` scope (no extra consent). Any
        failure (network, non-200, malformed body) is swallowed and returns
        ``None`` — the address is advisory and must never block the OAuth
        callback.
        """
        try:
            async with httpx.AsyncClient(timeout=10.0) as http:
                resp = await http.get(
                    _GMAIL_PROFILE_URL,
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.HTTPError:
            logger.warning("Gmail getProfile request failed", exc_info=True)
            return None
        if resp.status_code != 200:
            logger.warning("Gmail getProfile returned status=%d", resp.status_code)
            return None
        try:
            email = resp.json().get("emailAddress")
        except ValueError, UnicodeDecodeError:
            # Malformed/odd-encoding body — advisory only, never block the callback.
            logger.warning("Gmail getProfile returned non-JSON body")
            return None
        return email if isinstance(email, str) and email else None

    async def revoke(self, token: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=10.0) as http:
                revoke_resp = await http.post(
                    _GOOGLE_REVOKE_URL,
                    data={"token": token},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            # Best-effort: log non-2xx responses from Google. We still delete
            # the local token (the revoke call is advisory; the local file is
            # the authoritative record of "we no longer use this token").
            # Operators may need to revoke manually at
            # https://myaccount.google.com/permissions if the remote revoke
            # failed.
            if revoke_resp.status_code >= 400:
                logger.warning(
                    "Gmail revoke endpoint returned non-2xx: status=%d",
                    revoke_resp.status_code,
                )
        except httpx.HTTPError as exc:
            logger.warning("Gmail revoke remote call failed: %s", exc)


def _build_service(settings: Settings) -> GmailConnectionService:
    redirect_uri = _build_gmail_redirect_uri(settings)
    config = GmailOAuthConfig(
        redirect_uri=redirect_uri,
        scopes=GMAIL_SCOPES,
        state_ttl=timedelta(minutes=_STATE_TTL_MINUTES),
        token_uri=_GOOGLE_TOKEN_URL,
    )
    return GmailConnectionService(
        credentials_path=Path(settings.gmail_credentials_path),
        token_path=Path(settings.gmail_token_path),
        manager=settings.master_key_manager,
        google=_HttpxGoogleOAuth(),
        config=config,
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/credentials",
    response_model=ApiResponse[GmailCredentialsUploadResult],
)
async def upload_credentials(
    file: UploadFile = File(...),
    settings: Settings = Depends(get_settings),
) -> ApiResponse[GmailCredentialsUploadResult]:
    """Upload Google OAuth ``credentials.json``, encrypt, persist 0600."""
    raw = await file.read(1_000_001)
    service = _build_service(settings)
    result = service.prepare_upload(raw)
    if result is UploadError.OVERSIZED:
        raise HTTPException(
            status_code=413, detail="檔案過大，credentials.json 應小於 1 MB"
        )
    if result is UploadError.NOT_JSON:
        raise HTTPException(status_code=422, detail="上傳檔案不是合法 JSON")
    if result is UploadError.NOT_OBJECT:
        raise HTTPException(status_code=422, detail="credentials.json 頂層必須為物件")
    if result is UploadError.MISSING_BLOCK:
        raise HTTPException(
            status_code=422,
            detail="credentials.json 必須包含 'web' 或 'installed' 物件",
        )
    if result is UploadError.MISSING_CLIENT:
        raise HTTPException(
            status_code=422, detail="credentials.json 缺少 client_id 或 client_secret"
        )

    return ApiResponse(
        data=GmailCredentialsUploadResult(
            saved_path=result.saved_path,
            client_id_last8=result.client_id_last8,
        )
    )


@router.get(
    "/authorize",
    response_model=ApiResponse[GmailAuthorizeUrl],
)
async def authorize(
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[GmailAuthorizeUrl]:
    """Generate PKCE + state, persist verifier, return Google authorize URL."""
    service = _build_service(settings)
    result = await service.authorize(session)
    if result is AuthorizeError.NO_CREDENTIALS:
        raise HTTPException(
            status_code=400,
            detail=(
                "Gmail credentials.json 尚未上傳；"
                "請先呼叫 POST /api/setup/gmail/credentials"
            ),
        )
    if result is AuthorizeError.INVALID_CREDENTIALS:
        raise HTTPException(
            status_code=422,
            detail="credentials.json 解析失敗（格式不正確）",
        )

    return ApiResponse(
        data=GmailAuthorizeUrl(authorize_url=result.authorize_url, state=result.state)
    )


@router.get("/callback")
async def callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> RedirectResponse:
    """Exchange ``code`` + stored verifier for tokens; write token.json.

    ``code`` / ``state`` are optional so the user-denied redirect (which carries
    ``error`` instead of ``code``) reaches this handler rather than tripping
    FastAPI's required-parameter validation (422).
    """
    service = _build_service(settings)
    outcome = await service.handle_callback(
        session, code=code, state=state, error=error
    )

    if outcome.kind is CallbackKind.MISSING_CODE:
        raise HTTPException(
            status_code=400,
            detail="OAuth callback 缺少 code 或 state",
        )
    if outcome.kind is CallbackKind.UNKNOWN_STATE:
        raise HTTPException(status_code=422, detail="未知或已使用的 OAuth state")
    if outcome.kind is CallbackKind.EXPIRED_STATE:
        raise HTTPException(
            status_code=422,
            detail="OAuth state 已過期，請重新點擊授權按鈕",
        )
    if outcome.kind in (CallbackKind.OAUTH_ERROR, CallbackKind.EXCHANGE_FAILED):
        return RedirectResponse(
            url=f"{_FRONTEND_RESULT_PATH}?status=error", status_code=303
        )

    return RedirectResponse(
        url=f"{_FRONTEND_RESULT_PATH}?status=connected",
        status_code=303,
    )


def _status_response(
    result: ConnectionStatus,
    settings: Settings,
) -> ApiResponse[GmailConnectionStatus]:
    return ApiResponse(
        data=GmailConnectionStatus(
            connected=result.connected,
            email=result.email,
            granted_scopes=result.granted_scopes,
            redirect_uri=_build_gmail_redirect_uri(settings),
            credential_valid=result.credential_valid,
            last_auth_error=result.last_auth_error,
            last_auth_error_at=result.last_auth_error_at,
        )
    )


@router.get(
    "/status",
    response_model=ApiResponse[GmailConnectionStatus],
)
async def status(
    settings: Settings = Depends(get_settings),
) -> ApiResponse[GmailConnectionStatus]:
    """Return local Gmail connection status without calling Google."""
    service = GmailStatusService.from_settings(settings)
    result = service.get_status()
    return _status_response(result, settings)


@router.post(
    "/verify",
    response_model=ApiResponse[GmailConnectionStatus],
)
async def verify(
    settings: Settings = Depends(get_settings),
) -> ApiResponse[GmailConnectionStatus]:
    """Actively probe refresh token validity and update the auth status sidecar."""
    service = GmailStatusService.from_settings(settings)
    result = await service.verify_status()
    return _status_response(result, settings)


@router.post(
    "/revoke",
    response_model=ApiResponse[GmailConnectionStatus],
)
async def revoke(
    settings: Settings = Depends(get_settings),
) -> ApiResponse[GmailConnectionStatus]:
    """Delete local token.json and best-effort POST to Google's revoke endpoint."""
    service = _build_service(settings)
    result = await service.revoke()
    return _status_response(result, settings)
