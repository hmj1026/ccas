import pytest

from ccas.bot.job import run_notify_job
from ccas.gmail_auth_alerts import run_gmail_auth_check
from ccas.ingestor.auth import record_gmail_auth_error
from tests.unit.test_gmail_auth_alerts import invalid_grant as invalid_grant
from tests.unit.test_gmail_auth_alerts import outbox as outbox
from tests.unit.test_gmail_auth_alerts import settings as settings
from tests.unit.test_gmail_auth_alerts import transport as transport


async def test_notify_stage_delivers_pending_gmail_auth_alert_once(
    db_session, settings, outbox, transport
):
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    assert (
        await run_notify_job(db_session, outbox=outbox, settings=settings)
    ).sent_count == 1
    assert (
        await run_notify_job(db_session, outbox=outbox, settings=settings)
    ).sent_count == 0
    assert len(transport.sent) == 1


@pytest.mark.parametrize("notify_first", [True, False])
async def test_notify_stage_and_scheduled_check_share_one_alert(
    db_session, settings, outbox, transport, invalid_grant, notify_first
):
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    if notify_first:
        await run_notify_job(db_session, outbox=outbox, settings=settings)
    await run_gmail_auth_check(settings, outbox)
    if not notify_first:
        await run_notify_job(db_session, outbox=outbox, settings=settings)
    assert len(transport.sent) == 1
