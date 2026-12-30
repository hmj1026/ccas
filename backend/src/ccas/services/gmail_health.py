"""只讀本機授權狀態與帳單匯入紀錄。"""

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings
from ccas.ingestor.auth import (
    expiry_reminder_due,
    read_gmail_auth_alert_state,
    testing_authorization_expires_at,
)
from ccas.ingestor.gmail_connection import GmailStatusService
from ccas.services.schemas import GmailAuthSummary
from ccas.storage.agent_queries import get_last_successful_ingest_at


async def build_gmail_auth_summary(
    session: AsyncSession, settings: Settings, *, now: datetime | None = None
) -> GmailAuthSummary:
    now = now or datetime.now(UTC)
    status = GmailStatusService.from_settings(settings).get_status()
    alert = read_gmail_auth_alert_state(settings.gmail_token_path)
    last_ingest = await get_last_successful_ingest_at(session)
    testing = settings.gmail_oauth_testing_mode
    if not status.connected:
        return GmailAuthSummary(
            connected=False,
            credential_valid=False,
            alert_active=False,
            testing_mode=testing,
            last_successful_ingest_at=last_ingest,
        )
    attempts = (status.last_verified_at, status.last_auth_error_at)
    authorized = status.authorized_at
    expires = (
        testing_authorization_expires_at(authorized) if testing and authorized else None
    )
    return GmailAuthSummary(
        connected=True,
        credential_valid=status.credential_valid,
        alert_active=alert.alert_active,
        consecutive_failures=alert.consecutive_failures,
        last_auth_error=status.last_auth_error,
        last_auth_error_at=status.last_auth_error_at,
        last_verified_at=max((t for t in attempts if t is not None), default=None),
        authorized_at=authorized,
        testing_mode=testing,
        authorization_expires_at=expires,
        expiry_reminder_active=testing
        and authorized is not None
        and not alert.alert_active
        and expiry_reminder_due(authorized, now),
        last_successful_ingest_at=last_ingest,
    )
