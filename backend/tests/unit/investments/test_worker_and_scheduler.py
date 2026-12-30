"""Unit tests for broker collection RQ worker and scheduler job."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.investments.config import BrokersConfigError
from ccas.investments.run_lock import BROKER_JOB_TIMEOUT_SECONDS
from ccas.investments.worker import collect_investments_sync
from ccas.scheduler.jobs import trigger_broker_collection_via_rq
from ccas.storage.models import Base, InvestmentRun, PipelineRunStatus
from tests.conftest import build_test_settings
from tests.hang_guard import HANG_GUARD_SECONDS


def _write_cfg(
    tmp_path: Path, *, enabled: bool = True, source_enabled: bool = True
) -> Path:
    path = tmp_path / "brokers.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "enabled": enabled,
                "lookback_days": 120,
                "sources": [
                    {
                        "source_code": "YUANTA_SEC_MONTHLY",
                        "enabled": source_enabled,
                        "broker_code": "YUANTA_SEC",
                        "broker_name": "Synthetic Broker",
                        "document_type": "monthly_statement",
                        "content": "pdf",
                        "gmail_filter": "from:broker@example.invalid subject:synth",
                        "password_ref": "YUANTA_SEC",
                        "password_rule_hint": "synth hint",
                        "parser": "text_export",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("mode",),
    [("missing",), ("global_off",), ("no_enabled_source",)],
)
def test_scheduler_disabled_touches_neither_redis_nor_db(
    tmp_path: Path, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    if mode == "missing":
        cfg_path = tmp_path / "nonexistent.yaml"
    elif mode == "global_off":
        cfg_path = _write_cfg(tmp_path, enabled=False, source_enabled=True)
    else:
        cfg_path = _write_cfg(tmp_path, enabled=True, source_enabled=False)

    settings = build_test_settings(brokers_config_path=cfg_path)
    with (
        patch("ccas.scheduler.jobs.get_settings", return_value=settings),
        patch("ccas.scheduler.jobs.Redis.from_url") as mock_redis,
        patch("ccas.storage.database.get_session_factory") as mock_factory,
        caplog.at_level(logging.INFO),
    ):
        result = trigger_broker_collection_via_rq()

    assert result is None
    mock_redis.assert_not_called()
    mock_factory.assert_not_called()
    assert any(r.levelno == logging.INFO for r in caplog.records)


def test_scheduler_invalid_config_raises_without_redis_or_db(tmp_path: Path) -> None:
    bad_cfg = tmp_path / "brokers.yaml"
    bad_cfg.write_text("enabled: [broken", encoding="utf-8")
    settings = build_test_settings(brokers_config_path=bad_cfg)
    with (
        patch("ccas.scheduler.jobs.get_settings", return_value=settings),
        patch("ccas.scheduler.jobs.Redis.from_url") as mock_redis,
        patch("ccas.storage.database.get_session_factory") as mock_factory,
        pytest.raises(BrokersConfigError),
    ):
        trigger_broker_collection_via_rq()

    mock_redis.assert_not_called()
    mock_factory.assert_not_called()


@pytest.mark.asyncio
async def test_scheduler_enqueues_on_default_queue_with_job_timeout_no_retry(
    tmp_path: Path,
) -> None:
    cfg_path = _write_cfg(tmp_path)
    db_path = tmp_path / "sched.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    settings = build_test_settings(brokers_config_path=cfg_path)

    mock_redis = MagicMock()
    mock_queue = MagicMock()
    mock_job = MagicMock()
    mock_job.id = "rq-job-42"
    mock_queue.enqueue.return_value = mock_job

    try:
        import asyncio

        def _call() -> str | None:
            with (
                patch("ccas.scheduler.jobs.get_settings", return_value=settings),
                patch("ccas.scheduler.jobs.Redis.from_url", return_value=mock_redis),
                patch(
                    "ccas.scheduler.jobs.Queue", return_value=mock_queue
                ) as queue_cls,
                patch(
                    "ccas.storage.database.get_session_factory", return_value=factory
                ),
                patch("ccas.storage.database.get_engine", return_value=engine),
            ):
                job_id = trigger_broker_collection_via_rq()
                queue_cls.assert_called_once_with(connection=mock_redis)
                return job_id

        job_id = await asyncio.to_thread(_call)
        assert job_id == "rq-job-42"
        mock_queue.enqueue.assert_called_once()
        call = mock_queue.enqueue.call_args
        assert call.args[0] is collect_investments_sync
        assert call.kwargs["job_timeout"] == BROKER_JOB_TIMEOUT_SECONDS
        assert "retry" not in call.kwargs
        assert "on_failure" not in call.kwargs
        assert "params" not in call.kwargs
        assert "from:" not in str(call)
        assert "password" not in str(call).lower()
        mock_redis.close.assert_called_once()

        async with factory() as session:
            run = (await session.scalars(select(InvestmentRun))).one()
            assert call.kwargs["job_id"] == run.id
            assert run.job_id == run.id
            assert run.status == PipelineRunStatus.QUEUED
            assert run.triggered_by == "scheduler"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_scheduler_enqueue_failure_marks_run_failed_and_reraises(
    tmp_path: Path,
) -> None:
    cfg_path = _write_cfg(tmp_path)
    db_path = tmp_path / "sched_fail.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    settings = build_test_settings(brokers_config_path=cfg_path)

    mock_redis = MagicMock()
    mock_queue = MagicMock()
    mock_queue.enqueue.side_effect = RuntimeError("redis down")

    try:
        import asyncio

        def _call() -> None:
            with (
                patch("ccas.scheduler.jobs.get_settings", return_value=settings),
                patch("ccas.scheduler.jobs.Redis.from_url", return_value=mock_redis),
                patch("ccas.scheduler.jobs.Queue", return_value=mock_queue),
                patch(
                    "ccas.storage.database.get_session_factory", return_value=factory
                ),
                patch("ccas.storage.database.get_engine", return_value=engine),
                pytest.raises(RuntimeError),
            ):
                trigger_broker_collection_via_rq()

        await asyncio.to_thread(_call)
        mock_redis.close.assert_called_once()
        async with factory() as session:
            run = (await session.scalars(select(InvestmentRun))).one()
            assert run.status == PipelineRunStatus.FAILED
            assert run.completed_at is not None
    finally:
        await engine.dispose()


def test_worker_disposes_engine_and_returns_serializable_result(
    tmp_path: Path,
) -> None:
    settings = build_test_settings(
        brokers_config_path=_write_cfg(tmp_path, enabled=False)
    )
    mock_engine = MagicMock()
    mock_engine.dispose = AsyncMock()
    mock_factory = MagicMock()
    fake_run = InvestmentRun(
        id="run-1",
        job_id="job-1",
        status=PipelineRunStatus.SUCCEEDED,
        triggered_by="scheduler",
        params={},
        source_summary=[],
    )
    with (
        patch("ccas.investments.worker.get_settings", return_value=settings),
        patch("ccas.storage.database.get_session_factory", return_value=mock_factory),
        patch("ccas.storage.database.get_engine", return_value=mock_engine),
        patch(
            "ccas.investments.worker.execute_investment_run",
            new=AsyncMock(return_value=fake_run),
        ),
    ):
        result = collect_investments_sync(run_id="run-1")

    assert result == {
        "run_id": "run-1",
        "status": "succeeded",
        "source_summary": [],
        "error_message": None,
    }
    mock_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_scheduler_queued_run_warns_and_skips_without_redis(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from datetime import UTC, datetime

    cfg_path = _write_cfg(tmp_path)
    db_path = tmp_path / "sched_active.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    settings = build_test_settings(brokers_config_path=cfg_path)

    try:
        async with factory() as session:
            session.add(
                InvestmentRun(
                    id="queued-now",
                    job_id="job-now",
                    status=PipelineRunStatus.QUEUED,
                    triggered_by="cli",
                    params={},
                    source_summary=[],
                    created_at=datetime.now(UTC),
                )
            )
            await session.commit()

        import asyncio

        def _call() -> str | None:
            with (
                patch("ccas.scheduler.jobs.get_settings", return_value=settings),
                patch("ccas.scheduler.jobs.Redis.from_url") as mock_redis,
                patch(
                    "ccas.storage.database.get_session_factory", return_value=factory
                ),
                patch("ccas.storage.database.get_engine", return_value=engine),
                caplog.at_level(logging.WARNING),
            ):
                res = trigger_broker_collection_via_rq()
                mock_redis.assert_not_called()
                return res

        assert await asyncio.to_thread(_call) is None
        assert any(r.levelno == logging.WARNING for r in caplog.records)
        async with factory() as session:
            assert len((await session.scalars(select(InvestmentRun))).all()) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_scheduler_redis_from_url_failure_marks_run_failed(
    tmp_path: Path,
) -> None:
    cfg_path = _write_cfg(tmp_path)
    db_path = tmp_path / "sched_redis_fail.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    settings = build_test_settings(brokers_config_path=cfg_path)

    try:
        import asyncio

        def _call() -> None:
            with (
                patch("ccas.scheduler.jobs.get_settings", return_value=settings),
                patch(
                    "ccas.scheduler.jobs.Redis.from_url",
                    side_effect=RuntimeError("bad redis url"),
                ),
                patch(
                    "ccas.storage.database.get_session_factory", return_value=factory
                ),
                patch("ccas.storage.database.get_engine", return_value=engine),
                pytest.raises(RuntimeError),
            ):
                trigger_broker_collection_via_rq()

        await asyncio.to_thread(_call)
        async with factory() as session:
            run = (await session.scalars(select(InvestmentRun))).one()
            assert run.status == PipelineRunStatus.FAILED
            assert run.completed_at is not None
            assert run.error_message is not None
            assert "RuntimeError" in run.error_message
    finally:
        await engine.dispose()


def test_worker_real_rq_death_penalty_fails_run_and_stops_later_items(
    tmp_path: Path,
) -> None:
    import asyncio
    import signal
    import threading

    if not hasattr(signal, "SIGALRM"):
        pytest.skip("SIGALRM not available on this platform")

    from rq.timeouts import JobTimeoutException, UnixSignalDeathPenalty

    from ccas.storage.models import InvestmentStatement, InvestmentStatementStatus

    cfg_path = _write_cfg(tmp_path)
    db_path = tmp_path / "rq_signal.db"
    settings = build_test_settings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )

    async def _seed() -> str:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        try:
            async with factory() as session:
                run = InvestmentRun(
                    id="rq-signal-run",
                    job_id="rq-signal-job",
                    status=PipelineRunStatus.QUEUED,
                    triggered_by="scheduler",
                    params={},
                    source_summary=[],
                )
                session.add_all(
                    [
                        run,
                        InvestmentStatement(
                            source_code="YUANTA_SEC_MONTHLY",
                            broker_code="YUANTA_SEC",
                            document_type="monthly_statement",
                            gmail_message_id="m-1",
                            gmail_part_id="1",
                            status=InvestmentStatementStatus.PENDING,
                        ),
                        InvestmentStatement(
                            source_code="YUANTA_SEC_MONTHLY",
                            broker_code="YUANTA_SEC",
                            document_type="monthly_statement",
                            gmail_message_id="m-2",
                            gmail_part_id="1",
                            status=InvestmentStatementStatus.PENDING,
                        ),
                    ]
                )
                await session.commit()
            return "rq-signal-run"
        finally:
            await engine.dispose()

    run_id = asyncio.run(_seed())
    entered = threading.Event()
    release = threading.Event()
    fetched: list[str] = []

    def _blocking_get_message(_service: object, msg_id: str) -> object:
        fetched.append(msg_id)
        entered.set()
        release.wait(timeout=HANG_GUARD_SECONDS)
        raise RuntimeError("should have timed out")

    from ccas.storage.database import get_engine, get_session_factory

    get_engine.cache_clear()
    get_session_factory.cache_clear()
    try:
        with (
            patch("ccas.investments.worker.get_settings", return_value=settings),
            patch("ccas.storage.database.get_settings", return_value=settings),
            patch(
                "ccas.investments.collector.resolve_pdf_passwords",
                new=AsyncMock(return_value=("pw-1",)),
            ),
            patch(
                "ccas.investments.collector._ensure_gmail_service",
                new=AsyncMock(return_value=object()),
            ),
            patch(
                "ccas.investments.collector.search_messages",
                return_value=[],
            ),
            patch(
                "ccas.investments.collector.get_message",
                side_effect=_blocking_get_message,
            ),
        ):
            release_timer = threading.Timer(1.2, release.set)
            release_timer.daemon = True
            release_timer.start()
            try:
                with (
                    pytest.raises(JobTimeoutException),
                    UnixSignalDeathPenalty(1, JobTimeoutException),
                ):
                    collect_investments_sync(run_id=run_id)
            finally:
                release_timer.cancel()
                release.set()
    finally:
        get_engine.cache_clear()
        get_session_factory.cache_clear()

    assert entered.is_set()
    assert fetched == ["m-1"]

    async def _check() -> tuple[InvestmentRun, list[InvestmentStatement]]:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        factory = async_sessionmaker(engine, class_=AsyncSession)
        try:
            async with factory() as session:
                run = await session.get(InvestmentRun, run_id)
                assert run is not None
                stmts = list(
                    (
                        await session.scalars(
                            select(InvestmentStatement).order_by(InvestmentStatement.id)
                        )
                    ).all()
                )
                return run, stmts
        finally:
            await engine.dispose()

    run, stmts = asyncio.run(_check())
    assert run.status == PipelineRunStatus.FAILED
    assert run.completed_at is not None
    assert stmts[1].status == InvestmentStatementStatus.PENDING
