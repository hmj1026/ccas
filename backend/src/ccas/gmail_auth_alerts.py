"""排程驗證與通知階段共用的 Gmail 授權通知。"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings
from ccas.ingestor import auth
from ccas.ingestor.gmail_connection import GmailStatusService
from ccas.messaging import render_gmail_auth_alert, render_gmail_expiry_reminder
from ccas.outbox import DeliveryStatus, Outbox, UnconfirmedClaimError

logger = logging.getLogger(__name__)


@dataclass
class GmailAuthAlertClaim:
    """以 sidecar 檔案鎖認領 Gmail 授權告警投遞。"""

    token_path: Path

    _claim_id: str | None = field(default=None, init=False, repr=False)

    async def acquire(self, session: AsyncSession) -> bool:
        result, self._claim_id = auth.claim_auth_alert(self.token_path)
        if result == "pending":
            raise UnconfirmedClaimError
        return result == "acquired"

    async def release(self, session: AsyncSession) -> None:
        if self._claim_id:
            auth.release_auth_alert(self.token_path, self._claim_id)

    async def confirm(self, session: AsyncSession) -> None:
        if self._claim_id:
            auth.confirm_auth_alert(self.token_path, self._claim_id)


@dataclass
class GmailExpiryReminderClaim:
    """以 sidecar 檔案鎖認領 Google OAuth Testing 模式到期提醒投遞。"""

    token_path: Path
    authorized_at: datetime
    _claim_id: str | None = field(default=None, init=False, repr=False)

    async def acquire(self, session: AsyncSession) -> bool:
        result, self._claim_id = auth.claim_expiry_reminder(
            self.token_path, self.authorized_at
        )
        if result == "pending":
            raise UnconfirmedClaimError
        return result == "acquired"

    async def release(self, session: AsyncSession) -> None:
        if self._claim_id:
            auth.release_expiry_reminder(self.token_path, self._claim_id)

    async def confirm(self, session: AsyncSession) -> None:
        if self._claim_id:
            auth.confirm_expiry_reminder(self.token_path, self._claim_id)


@dataclass(frozen=True, slots=True)
class GmailAuthNotifyResult:
    """Gmail 授權相關通知的投遞統計結果。"""

    sent: int = 0
    failed: int = 0
    errors: tuple[str, ...] = ()


async def deliver_gmail_auth_notifications(
    settings: Settings, outbox: Outbox, *, now: datetime | None = None
) -> GmailAuthNotifyResult:
    """依目前 sidecar 狀態透過 outbox 投遞 Gmail 授權告警或到期提醒。"""
    now = now or datetime.now(UTC)
    token_path = Path(settings.gmail_token_path)
    state = auth.read_gmail_auth_alert_state(token_path)
    if state.alert_active:
        if state.alert_notified or not state.error_code:
            return GmailAuthNotifyResult()
        kind = "Gmail 授權告警"
        code = state.error_code
        outcome = await outbox.deliver(
            GmailAuthAlertClaim(token_path),
            partial(render_gmail_auth_alert, code, state.consecutive_failures),
        )
    elif settings.gmail_oauth_testing_mode:
        status = GmailStatusService.from_settings(settings).get_status()
        stamp = status.authorized_at
        if (
            not status.connected
            or stamp is None
            or not auth.expiry_reminder_due(stamp, now)
        ):
            return GmailAuthNotifyResult()
        kind = "Gmail 授權到期提醒"
        code = "-"
        outcome = await outbox.deliver(
            GmailExpiryReminderClaim(token_path, stamp),
            partial(
                render_gmail_expiry_reminder,
                auth.testing_authorization_expires_at(stamp),
            ),
        )
    else:
        return GmailAuthNotifyResult()
    match outcome.status:
        case DeliveryStatus.SENT:
            logger.info("%s已送出 (code=%s)", kind, code)
            return GmailAuthNotifyResult(sent=1)
        case DeliveryStatus.FAILED:
            logger.error(
                "%s發送失敗，下次檢查時重試 (code=%s): %s", kind, code, outcome.error
            )
            return GmailAuthNotifyResult(
                failed=1, errors=(f"{kind}發送失敗 (code={code})",)
            )
        case DeliveryStatus.UNCONFIRMED:
            logger.warning("%s投遞結果未確認，保留認領待人工查核 (code=%s)", kind, code)
            return GmailAuthNotifyResult(
                failed=1, errors=(f"{kind}投遞結果未確認 (code={code})",)
            )
        case DeliveryStatus.SKIPPED_UNCONFIGURED:
            logger.info("Telegram 未設定，%s僅顯示於 Web UI 橫幅 (code=%s)", kind, code)
    return GmailAuthNotifyResult()


async def run_gmail_auth_check(
    settings: Settings,
    outbox: Outbox,
    *,
    status_service: GmailStatusService | None = None,
    now: datetime | None = None,
) -> GmailAuthNotifyResult | None:
    """主動驗證 Gmail 授權並投遞必要通知；未連線時回傳 ``None``。"""
    now = now or datetime.now(UTC)
    service = status_service or GmailStatusService.from_settings(settings)
    status = await service.verify_status()
    if not status.connected:
        logger.info("Gmail 尚未連線，略過排程授權驗證")
        return None
    logger.info(
        "Gmail 排程授權驗證完成: credential_valid=%s error=%s",
        status.credential_valid,
        status.last_auth_error or "-",
    )
    return await deliver_gmail_auth_notifications(settings, outbox, now=now)
