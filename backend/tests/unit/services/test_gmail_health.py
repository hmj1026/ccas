import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ccas.ingestor.auth import new_authorization_stamp, record_gmail_auth_error
from ccas.services.gmail_health import build_gmail_auth_summary
from ccas.storage.models import PipelineRun
from tests.conftest import build_test_settings

NOW = datetime(2026, 12, 30, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "token.json"
    path.write_text(
        json.dumps({"email": "alice@example.com", **new_authorization_stamp(NOW)})
    )
    return build_test_settings(
        gmail_token_path=str(path), master_key_path=tmp_path / "secrets" / "master.key"
    )


async def test_summary_reports_alert_for_invalid_grant_without_email(
    db_session, settings
):
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    summary = await build_gmail_auth_summary(db_session, settings)
    assert summary.connected and not summary.credential_valid and summary.alert_active
    assert (
        summary.consecutive_failures == 1 and summary.last_auth_error == "invalid_grant"
    )
    assert (
        "email" not in summary.model_dump() and "alice" not in summary.model_dump_json()
    )


async def test_summary_not_connected_when_token_missing(db_session, settings):
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    Path(settings.gmail_token_path).unlink()
    summary = await build_gmail_auth_summary(db_session, settings)
    assert (
        not summary.connected
        and not summary.alert_active
        and not summary.credential_valid
    )
    assert summary.last_auth_error is None and summary.consecutive_failures == 0


async def test_summary_last_successful_ingest_skips_failed_ingest_runs(
    db_session, settings
):
    start = datetime(2026, 1, 1)
    for i, stage in enumerate(
        [
            {"stage": "ingest", "fail": 0},
            {"stage": "ingest", "fail": 0, "errors": ["bank search failed"]},
            {"stage": "ingest", "fail": 1},
            {"stage": "parse", "fail": 0},
        ]
    ):
        stamp = start + timedelta(days=i)
        db_session.add(
            PipelineRun(
                id=str(i),
                job_id=str(i),
                triggered_by="api",
                stage_summary=[stage],
                created_at=stamp,
                completed_at=stamp,
            )
        )
    await db_session.commit()
    summary = await build_gmail_auth_summary(db_session, settings)
    assert summary.last_successful_ingest_at == start


async def test_summary_testing_mode_expiry_fields(db_session, settings):
    settings.gmail_oauth_testing_mode = True
    summary = await build_gmail_auth_summary(
        db_session, settings, now=NOW + timedelta(days=6)
    )
    assert summary.authorization_expires_at == NOW + timedelta(days=7)
    assert summary.expiry_reminder_active and summary.testing_mode
    just_before = await build_gmail_auth_summary(
        db_session, settings, now=NOW + timedelta(days=7) - timedelta(seconds=1)
    )
    assert just_before.expiry_reminder_active is True
    just_after = await build_gmail_auth_summary(
        db_session, settings, now=NOW + timedelta(days=7) + timedelta(seconds=1)
    )
    assert just_after.expiry_reminder_active is False


async def test_summary_last_verified_at_is_latest_attempt(db_session, settings):
    for delta in (-1, 1):
        attempt = NOW + timedelta(hours=delta)
        record_gmail_auth_error(
            settings.gmail_token_path, "refresh_failed", now=attempt
        )
        summary = await build_gmail_auth_summary(db_session, settings)
        assert summary.last_verified_at == max(NOW, attempt)
