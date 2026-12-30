import json
from unittest.mock import AsyncMock, patch

import pytest

from ccas.ingestor.auth import record_gmail_auth_error
from ccas.storage.models import PipelineRun
from tests.integration.conftest import auth_headers
from tests.integration.test_setup_gmail import gmail_paths as gmail_paths


@pytest.fixture
def invalid_auth(gmail_paths):
    _, path = gmail_paths
    path.write_text(
        json.dumps(
            {
                "email": "alice@example.com",
                "token": "ya29",
                "client_secret": "GOCSPX",
                "refresh_token": "1//fake",
            }
        )
    )
    record_gmail_auth_error(path, "invalid_grant")


async def test_system_status_requires_auth(client, gmail_paths):
    assert (await client.get("/api/system/status")).status_code == 401


async def test_system_status_reports_gmail_auth_failure_without_mailbox_or_secrets(
    client, invalid_auth
):
    resp = await client.get("/api/system/status", headers=auth_headers())
    assert resp.status_code == 200
    gmail = resp.json()["data"]["gmail"]
    assert gmail["alert_active"] is True and gmail["credential_valid"] is False
    for secret in ("alice@example.com", "1//", "ya29", "GOCSPX"):
        assert secret not in resp.text


async def test_system_status_not_connected_without_token(client, gmail_paths):
    resp = await client.get("/api/system/status", headers=auth_headers())
    assert resp.json()["data"]["gmail"]["connected"] is False


async def test_health_ready_unchanged_when_gmail_auth_invalid(client, invalid_auth):
    with patch("ccas.api.app.AsyncRedis") as redis:
        redis.from_url.return_value = AsyncMock()
        resp = await client.get("/health/ready")
    assert resp.status_code == 200
    assert set(resp.json()) == {"status", "version", "db", "redis"}


async def test_pipeline_status_rest_includes_gmail_auth_summary(
    client, db_session, invalid_auth
):
    db_session.add(PipelineRun(id="run", job_id="job", triggered_by="api"))
    await db_session.commit()
    resp = await client.get("/api/pipeline/status", headers=auth_headers())
    summary = resp.json()["data"]["gmail_auth"]
    assert summary["alert_active"] is True and "email" not in summary
