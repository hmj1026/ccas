import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from google.auth.exceptions import RefreshError

from ccas.gmail_auth_alerts import (
    deliver_gmail_auth_notifications,
    run_gmail_auth_check,
)
from ccas.ingestor.auth import (
    auth_status_path,
    clear_gmail_auth_error,
    read_gmail_auth_alert_state,
    read_gmail_auth_error,
    record_gmail_auth_error,
)
from ccas.outbox import Outbox
from tests.conftest import build_test_settings
from tests.unit.conftest import FakeTransport


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "token.json"
    path.write_text(
        json.dumps(
            dict(
                email="alice@example.com",
                token="ya29",
                refresh_token="1//fake-refresh",
                client_secret="GOCSPX-fake-secret",
                authorized_at=(
                    datetime.now(UTC) - timedelta(days=6, hours=1)
                ).isoformat(),
            )
        )
    )
    return build_test_settings(
        gmail_token_path=str(path), master_key_path=tmp_path / "secrets" / "master.key"
    )


@pytest.fixture
def transport():
    return FakeTransport()


@pytest.fixture
def outbox(db_session, transport):
    return Outbox(db_session, transport)


@pytest.fixture
def invalid_grant():
    with patch("ccas.ingestor.auth.Credentials.from_authorized_user_info") as factory:
        factory.return_value.refresh.side_effect = RefreshError("invalid_grant: ya29")
        yield


async def test_scheduled_check_records_invalid_grant_without_ingest(
    settings, outbox, transport, invalid_grant, db_session
):
    with patch(
        "ccas.ingestor.job.build_gmail_service", side_effect=AssertionError
    ) as build:
        result = await run_gmail_auth_check(settings, outbox)
        build.assert_not_called()
    assert read_gmail_auth_error(settings.gmail_token_path)[0] == "invalid_grant"
    assert result and result.sent == len(transport.sent) == 1


async def test_first_invalid_grant_sends_one_alert_and_repeat_checks_send_none(
    settings, outbox, transport, invalid_grant, db_session
):
    for _ in range(3):
        await run_gmail_auth_check(settings, outbox)
    assert len(transport.sent) == 1


async def test_rejected_send_is_retried_on_next_check(
    settings, outbox, transport, invalid_grant, db_session
):
    transport = FakeTransport(fail_times=1)
    outbox = Outbox(db_session, transport)
    first = await run_gmail_auth_check(settings, outbox)
    assert first and first.failed == 1 and not transport.sent
    second = await run_gmail_auth_check(settings, outbox)
    assert second and second.sent == len(transport.sent) == 1


async def test_unconfirmed_send_holds_claim_without_resend(
    settings, outbox, transport, invalid_grant, db_session
):
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")

    async def timeout(text: str) -> None:
        raise RuntimeError

    assert (
        await deliver_gmail_auth_notifications(settings, Outbox(db_session, timeout))
    ).failed == 1
    assert (await deliver_gmail_auth_notifications(settings, outbox)).failed == 1
    assert not transport.sent


async def test_unconfigured_outbox_leaves_alert_unclaimed_then_sends_once_configured(
    settings, outbox, transport, invalid_grant, db_session
):
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    await deliver_gmail_auth_notifications(settings, Outbox(db_session, None))
    assert not read_gmail_auth_alert_state(settings.gmail_token_path).alert_claimed
    assert (await deliver_gmail_auth_notifications(settings, outbox)).sent == 1


async def test_recovery_clears_alert_and_next_failure_notifies_again(
    settings, outbox, transport, invalid_grant, db_session
):
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    await deliver_gmail_auth_notifications(settings, outbox)
    clear_gmail_auth_error(settings.gmail_token_path)
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    await deliver_gmail_auth_notifications(settings, outbox)
    assert len(transport.sent) == 2


async def test_transient_failures_alert_only_at_threshold(
    settings, outbox, transport, invalid_grant, db_session
):
    for expected in (0, 0, 1):
        record_gmail_auth_error(settings.gmail_token_path, "refresh_failed")
        assert (
            await deliver_gmail_auth_notifications(settings, outbox)
        ).sent == expected


async def test_alert_text_and_logs_have_no_mailbox_or_credentials(
    caplog, settings, outbox, transport, invalid_grant, db_session
):
    caplog.set_level("INFO")
    await run_gmail_auth_check(settings, outbox)
    assert "/setup/gmail" in transport.sent[0]
    for secret in (
        "alice@example.com",
        "1//fake-refresh",
        "GOCSPX-fake-secret",
        "ya29",
    ):
        assert secret not in transport.sent[0] + caplog.text


async def test_scheduled_check_skips_when_gmail_not_connected(
    settings, outbox, transport, invalid_grant, db_session
):
    path = Path(settings.gmail_token_path)
    path.unlink()
    assert await run_gmail_auth_check(settings, outbox) is None
    assert not transport.sent and not auth_status_path(path).exists()


async def test_expiry_reminder_sent_once_in_testing_mode_before_expiry(
    settings, outbox, transport, invalid_grant, db_session
):
    settings.gmail_oauth_testing_mode = True
    authorized_at = datetime.fromisoformat(
        json.loads(Path(settings.gmail_token_path).read_text())["authorized_at"]
    )
    expires_at = authorized_at + timedelta(days=7)
    assert (
        await deliver_gmail_auth_notifications(
            settings, outbox, now=expires_at - timedelta(seconds=1)
        )
    ).sent == 1
    assert (
        await deliver_gmail_auth_notifications(
            settings, outbox, now=expires_at - timedelta(seconds=1)
        )
    ).sent == 0
    assert len(transport.sent) == 1 and "Testing" in transport.sent[0]


async def test_expiry_reminder_not_sent_after_expected_expiry(
    settings, outbox, transport, invalid_grant, db_session
):
    settings.gmail_oauth_testing_mode = True
    authorized_at = datetime.fromisoformat(
        json.loads(Path(settings.gmail_token_path).read_text())["authorized_at"]
    )
    expires_at = authorized_at + timedelta(days=7)
    assert (
        await deliver_gmail_auth_notifications(
            settings, outbox, now=expires_at + timedelta(seconds=1)
        )
    ).sent == 0
    assert not transport.sent


async def test_expiry_reminder_not_sent_when_testing_mode_off_or_authorized_at_unknown(
    settings, outbox, transport, invalid_grant, db_session
):
    assert (await deliver_gmail_auth_notifications(settings, outbox)).sent == 0
    settings.gmail_oauth_testing_mode = True
    Path(settings.gmail_token_path).write_text('{"token":"old"}')
    assert (
        await deliver_gmail_auth_notifications(settings, outbox)
    ).sent == 0 and not transport.sent


async def test_expiry_reminder_suppressed_while_auth_alert_active(
    settings, outbox, transport, invalid_grant, db_session
):
    settings.gmail_oauth_testing_mode = True
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    await deliver_gmail_auth_notifications(settings, outbox)
    await deliver_gmail_auth_notifications(settings, outbox)
    assert len(transport.sent) == 1 and "invalid_grant" in transport.sent[0]
