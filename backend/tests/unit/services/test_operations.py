"""Unit tests for ccas.services.operations concurrency guards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ccas.pipeline.orchestrator import PipelineSummary
from ccas.services.operations import trigger_bank_pipeline
from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.storage.models import BankConfig, Base, PipelineRun, PipelineRunStatus


async def test_trigger_bank_pipeline_rejects_only_a_recently_queued_run() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        async with factory() as session:
            session.add(
                BankConfig(
                    bank_code="CTBC",
                    bank_name="中國信託",
                    gmail_filter="from:ctbc",
                )
            )
            session.add(
                PipelineRun(
                    id="queued-run-1",
                    job_id="queued-run-1",
                    status=PipelineRunStatus.QUEUED,
                    triggered_by="api",
                    params={},
                    stage_summary=[],
                )
            )
            await session.commit()

        runner = AsyncMock()
        with pytest.raises(AgentQueryError) as exc_info:
            await trigger_bank_pipeline(
                factory,
                bank_code="CTBC",
                confirm=True,
                pipeline_runner=runner,
                notify_job=AsyncMock(),
            )
        assert exc_info.value.kind is QueryErrorKind.PIPELINE_ALREADY_RUNNING
        runner.assert_not_awaited()

        # job 遺失而殘留的舊 QUEUED 列不得擋住觸發。
        async with factory() as session:
            run = await session.get_one(PipelineRun, "queued-run-1")
            run.created_at = datetime.now(UTC) - timedelta(minutes=51)
            await session.commit()
        runner.return_value = PipelineSummary(stages=(), total_seconds=0.0)
        await trigger_bank_pipeline(
            factory,
            bank_code="CTBC",
            confirm=True,
            pipeline_runner=runner,
            notify_job=AsyncMock(),
        )
        runner.assert_awaited_once()
    finally:
        await engine.dispose()


async def test_active_pipeline_run_id(db_session, monkeypatch):
    from ccas.services.operations import active_pipeline_run_id

    monkeypatch.setattr("ccas.services.operations.is_pipeline_lock_held", lambda: True)

    run = PipelineRun(
        id="r", job_id="r", triggered_by="api", params={}, stage_summary=[]
    )
    db_session.add(run)
    for status, age, expected in [
        ("running", 40, "r"),
        ("queued", 49, "r"),
        ("queued", 51, None),
        ("succeeded", 1, None),
    ]:
        run.status = status
        run.created_at = datetime.now(UTC) - timedelta(minutes=age)
        await db_session.flush()
        assert await active_pipeline_run_id(db_session) == expected
