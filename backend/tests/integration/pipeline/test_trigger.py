"""Pipeline API 觸發端點整合測試。

5.5: 驗證 API 端點能正確呼叫 run_pipeline() 並回傳摘要。
"""

from unittest.mock import MagicMock, patch

import pytest
from httpx import AsyncClient
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.routers import pipeline as pipeline_module
from ccas.storage.models import PipelineRun, PipelineRunStatus
from tests.integration.conftest import auth_headers


@pytest.fixture(autouse=True)
def _reset_redis_singleton():
    """Reset the module-level Redis singleton so each test re-resolves it."""
    pipeline_module._redis_pool = None
    yield
    pipeline_module._redis_pool = None


class TestPipelineTriggerEndpoint:
    """5.5: POST /api/pipeline/trigger 整合測試。"""

    @pytest.mark.asyncio
    async def test_trigger_returns_job_id(self, client: AsyncClient):
        """成功觸發 pipeline 應回傳 job ID。"""
        mock_job = MagicMock()
        mock_job.id = "test-job-123"

        mock_queue = MagicMock()
        mock_queue.enqueue.return_value = mock_job

        with (
            patch("ccas.api.routers.pipeline.Redis") as mock_redis_cls,
            patch("ccas.api.routers.pipeline.Queue", return_value=mock_queue),
        ):
            response = await client.post(
                "/api/pipeline/trigger",
                headers=auth_headers(),
            )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["data"]["job_id"] == "test-job-123"
        kwargs = mock_redis_cls.from_url.call_args.kwargs
        assert kwargs["socket_connect_timeout"] > 0
        assert kwargs["socket_timeout"] > 0

    @pytest.mark.asyncio
    async def test_trigger_requires_auth(self, client: AsyncClient):
        """無認證 token 應回傳 401 (HTTPBearer)。"""
        response = await client.post("/api/pipeline/trigger")
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_trigger_rejects_invalid_token(self, client: AsyncClient):
        """錯誤 token 應回傳 401。"""
        response = await client.post(
            "/api/pipeline/trigger",
            headers=auth_headers("wrong-token"),
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_trigger_with_force_body(self, client: AsyncClient):
        """帶 force=true body 應成功觸發並傳遞 opts。"""
        mock_job = MagicMock()
        mock_job.id = "force-job-456"

        mock_queue = MagicMock()
        mock_queue.enqueue.return_value = mock_job

        with (
            patch("ccas.api.routers.pipeline.Redis"),
            patch("ccas.api.routers.pipeline.Queue", return_value=mock_queue),
        ):
            response = await client.post(
                "/api/pipeline/trigger",
                headers=auth_headers(),
                json={"force": True, "bank_code": "CTBC"},
            )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["data"]["job_id"] == "force-job-456"

        # Verify opts dict was passed as first positional arg
        enqueue_call = mock_queue.enqueue.call_args
        opts_arg = enqueue_call[0][1]  # Second positional arg (after fn)
        assert opts_arg["force"] is True
        assert opts_arg["bank_code"] == "CTBC"

    @pytest.mark.asyncio
    async def test_trigger_with_empty_body(self, client: AsyncClient):
        """空 JSON body 應等同無 body，使用預設值。"""
        mock_job = MagicMock()
        mock_job.id = "default-job-789"

        mock_queue = MagicMock()
        mock_queue.enqueue.return_value = mock_job

        with (
            patch("ccas.api.routers.pipeline.Redis"),
            patch("ccas.api.routers.pipeline.Queue", return_value=mock_queue),
        ):
            response = await client.post(
                "/api/pipeline/trigger",
                headers=auth_headers(),
                json={},
            )

        assert response.status_code == 200

        enqueue_call = mock_queue.enqueue.call_args
        opts_arg = enqueue_call[0][1]
        assert opts_arg["force"] is False
        assert opts_arg["bank_code"] is None
        assert opts_arg["year"] is None
        assert opts_arg["month"] is None

    @pytest.mark.asyncio
    async def test_trigger_invalid_month_returns_422(self, client: AsyncClient):
        """month 超出 1-12 範圍應回傳 422。"""
        mock_queue = MagicMock()

        with (
            patch("ccas.api.routers.pipeline.Redis"),
            patch("ccas.api.routers.pipeline.Queue", return_value=mock_queue),
        ):
            response = await client.post(
                "/api/pipeline/trigger",
                headers=auth_headers(),
                json={"month": 13},
            )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_trigger_unknown_field_returns_422(self, client: AsyncClient):
        """打錯欄位名（如 bank_codes）應回 422，而非靜默觸發全銀行 pipeline。"""
        mock_queue = MagicMock()

        with (
            patch("ccas.api.routers.pipeline.Redis"),
            patch("ccas.api.routers.pipeline.Queue", return_value=mock_queue),
        ):
            response = await client.post(
                "/api/pipeline/trigger",
                headers=auth_headers(),
                json={"bank_codes": ["CTBC"], "force": True},
            )

        assert response.status_code == 422
        mock_queue.enqueue.assert_not_called()


class TestPipelineTriggerEnqueueFailure:
    """P1: enqueue 失敗（Redis 不可達等）不得留下 orphan QUEUED row。"""

    @pytest.mark.asyncio
    async def test_redis_error_returns_503_and_marks_run_failed(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        """enqueue 拋 RedisError → 503、success=false、row 終態 FAILED。"""
        mock_queue = MagicMock()
        mock_queue.enqueue.side_effect = RedisError("Connection refused")

        with (
            patch("ccas.api.routers.pipeline.Redis"),
            patch("ccas.api.routers.pipeline.Queue", return_value=mock_queue),
        ):
            response = await client.post(
                "/api/pipeline/trigger",
                headers=auth_headers(),
            )

        assert response.status_code == 503
        body = response.json()
        assert body["success"] is False
        assert body["data"] is None

        rows = (await db_session.execute(select(PipelineRun))).scalars().all()
        assert len(rows) == 1
        # No orphan QUEUED row: the run ends FAILED with an error message.
        assert rows[0].status == PipelineRunStatus.FAILED
        assert rows[0].error_message

    @pytest.mark.asyncio
    async def test_generic_error_returns_503_and_marks_run_failed(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        """enqueue 拋 RuntimeError（非 redis）也須 503 + row FAILED。"""
        mock_queue = MagicMock()
        mock_queue.enqueue.side_effect = RuntimeError("boom")

        with (
            patch("ccas.api.routers.pipeline.Redis"),
            patch("ccas.api.routers.pipeline.Queue", return_value=mock_queue),
        ):
            response = await client.post(
                "/api/pipeline/trigger",
                headers=auth_headers(),
            )

        assert response.status_code == 503
        body = response.json()
        assert body["success"] is False

        rows = (await db_session.execute(select(PipelineRun))).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == PipelineRunStatus.FAILED
        # No QUEUED row left behind.
        queued = [r for r in rows if r.status == PipelineRunStatus.QUEUED]
        assert queued == []
