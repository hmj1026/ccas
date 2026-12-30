"""Unit tests for investment run lifecycle, concurrency, and timeout handling."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from rq.timeouts import JobTimeoutException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.investments import runs
from ccas.investments.collector import UnknownBrokerSourceError
from ccas.investments.config import BrokersConfigError
from ccas.investments.runs import (
    InvestmentRunInProgressError,
    create_queued_run,
    execute_investment_run,
    mark_run_failed,
)
from ccas.storage.models import (
    Base,
    InvestmentRun,
    PipelineRun,
    PipelineRunStatus,
)
from tests.conftest import build_test_settings


async def _make_session_factory(
    db_path: Path,
) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


def _write_brokers_yaml(
    path: Path, *, enabled: bool = True, source_enabled: bool = True
) -> Path:
    data = {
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
                "gmail_filter": "from:broker@example.invalid subject:statement",
                "password_ref": "YUANTA_SEC",
                "password_rule_hint": "synthetic hint",
                "parser": "text_export",
            }
        ],
    }
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "age_minutes", "refused", "naive"),
    [
        (PipelineRunStatus.QUEUED, 49, True, False),
        (PipelineRunStatus.QUEUED, 51, False, False),
        (PipelineRunStatus.QUEUED, 49, True, True),
        (PipelineRunStatus.QUEUED, 51, False, True),
        (PipelineRunStatus.RUNNING, 1, False, False),
        (PipelineRunStatus.SUCCEEDED, 1, False, False),
        (PipelineRunStatus.FAILED, 1, False, False),
    ],
)
async def test_create_queued_run_counts_only_recent_queued_rows(
    tmp_path: Path,
    status: PipelineRunStatus,
    age_minutes: int,
    refused: bool,
    naive: bool,
) -> None:
    engine, factory = await _make_session_factory(tmp_path / "runs.db")
    try:
        now = datetime.now(UTC)
        ts = now - timedelta(minutes=age_minutes)
        if naive:
            ts = ts.replace(tzinfo=None)
        async with factory() as session:
            session.add(
                InvestmentRun(
                    id="existing-run",
                    job_id="existing-job",
                    status=status,
                    triggered_by="scheduler",
                    params={},
                    source_summary=[],
                    started_at=ts if status == PipelineRunStatus.RUNNING else None,
                    created_at=ts,
                )
            )
            await session.commit()

        async with factory() as session:
            if refused:
                with pytest.raises(InvestmentRunInProgressError):
                    await create_queued_run(session, triggered_by="cli", params={})
            else:
                await create_queued_run(session, triggered_by="cli", params={})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_create_queued_run_refuses_active_run_and_never_touches_pipeline_runs(
    tmp_path: Path,
) -> None:
    engine, factory = await _make_session_factory(tmp_path / "active.db")
    try:
        async with factory() as session:
            first = await create_queued_run(session, triggered_by="cli", params={})
            assert first.status == PipelineRunStatus.QUEUED

            with pytest.raises(InvestmentRunInProgressError):
                await create_queued_run(session, triggered_by="scheduler", params={})

            assert (await session.scalars(select(PipelineRun))).all() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_queued_run_closes_a_left_over_running_row_and_runs(
    tmp_path: Path,
) -> None:
    engine, factory = await _make_session_factory(tmp_path / "parallel.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )
    try:
        now = datetime.now(UTC)
        async with factory() as session:
            session.add(
                InvestmentRun(
                    id="other-running",
                    job_id="other-job",
                    status=PipelineRunStatus.RUNNING,
                    triggered_by="cli",
                    params={},
                    source_summary=[],
                    started_at=now - timedelta(minutes=10),
                    created_at=now - timedelta(minutes=10),
                )
            )
            queued = InvestmentRun(
                id="queued-run",
                job_id="queued-job",
                status=PipelineRunStatus.QUEUED,
                triggered_by="scheduler",
                params={},
                source_summary=[],
                created_at=now,
            )
            session.add(queued)
            await session.commit()

        async def _collector(*_args: Any, **_kwargs: Any) -> Any:
            from ccas.investments.collector import CollectionResult

            return CollectionResult(source_summary=[])

        run = await execute_investment_run(
            factory,
            settings,
            run_id="queued-run",
            collector=_collector,
        )
        assert run.status == PipelineRunStatus.SUCCEEDED
        async with factory() as session:
            left_over = await session.get(InvestmentRun, "other-running")
            assert left_over is not None
            assert left_over.status == PipelineRunStatus.FAILED
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_disabled_config_ends_queued_run_as_succeeded_without_gmail(
    tmp_path: Path,
) -> None:
    engine, factory = await _make_session_factory(tmp_path / "disabled.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml", enabled=False)
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )
    try:
        async with factory() as session:
            queued = await create_queued_run(
                session, triggered_by="scheduler", params={}
            )
            run_id = queued.id

        called = False

        async def _collector(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal called
            called = True
            raise AssertionError("collector should not be called when disabled")

        run = await execute_investment_run(
            factory,
            settings,
            run_id=run_id,
            collector=_collector,
        )
        assert not called
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert run.source_summary == []
        assert run.completed_at is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_invalid_config_ends_queued_run_as_failed(tmp_path: Path) -> None:
    engine, factory = await _make_session_factory(tmp_path / "invalid.db")
    bad_path = tmp_path / "brokers.yaml"
    bad_path.write_text("enabled: [broken", encoding="utf-8")
    settings = build_test_settings(
        brokers_config_path=bad_path,
        master_key_path=tmp_path / "master.key",
    )
    try:
        async with factory() as session:
            queued = await create_queued_run(
                session, triggered_by="scheduler", params={}
            )
            run_id = queued.id

        run = await execute_investment_run(factory, settings, run_id=run_id)
        assert run.status == PipelineRunStatus.FAILED
        assert run.completed_at is not None
        assert run.error_message is not None
        assert "brokers.yaml" in run.error_message
        assert not isinstance(run.error_message, BrokersConfigError)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rq_timeout_marks_run_failed_and_propagates(tmp_path: Path) -> None:
    engine, factory = await _make_session_factory(tmp_path / "timeout.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )
    try:
        async with factory() as session:
            queued = await create_queued_run(
                session, triggered_by="scheduler", params={}
            )
            run_id = queued.id

        async def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise JobTimeoutException("job exceeded 30m")

        with pytest.raises(JobTimeoutException):
            await execute_investment_run(
                factory,
                settings,
                run_id=run_id,
                collector=_boom,
            )

        async with factory() as session:
            stored = await session.get(InvestmentRun, run_id)
            assert stored is not None
            assert stored.status == PipelineRunStatus.FAILED
            assert stored.completed_at is not None
            assert stored.error_message is not None
            assert "JobTimeoutException" in stored.error_message
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_mark_run_failed_recovers_from_failed_session_transaction(
    tmp_path: Path,
) -> None:
    engine, factory = await _make_session_factory(tmp_path / "recover.db")
    try:
        async with factory() as session:
            run = await create_queued_run(session, triggered_by="cli", params={})
            run_id = run.id
            # Put the session in a failed state via a SQL constraint error.
            from sqlalchemy import text

            with pytest.raises(Exception):
                await session.execute(
                    text("INSERT INTO investment_runs (id) VALUES (:id)"),
                    {"id": run_id},
                )

            await mark_run_failed(
                factory,
                run_id,
                error_message="sanitized failure",
                session=session,
            )

        async with factory() as session:
            stored = await session.get(InvestmentRun, run_id)
            assert stored is not None
            assert stored.status == PipelineRunStatus.FAILED
            assert stored.error_message == "sanitized failure"
            assert stored.completed_at is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_running_commit_operational_error_marks_run_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    engine, factory = await _make_session_factory(tmp_path / "op_err.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )
    try:
        async with factory() as session:
            queued = await create_queued_run(
                session, triggered_by="scheduler", params={}
            )
            run_id = queued.id

        real_claim = runs._claim

        async def _failing_commit() -> None:
            raise OperationalError("UPDATE", {}, Exception("database is locked"))

        async def _claim_with_failing_commit(
            session: AsyncSession, claimed_id: str
        ) -> bool:
            with monkeypatch.context() as patched:
                patched.setattr(session, "commit", _failing_commit)
                return await real_claim(session, claimed_id)

        monkeypatch.setattr(runs, "_claim", _claim_with_failing_commit)

        run = await execute_investment_run(factory, settings, run_id=run_id)
        assert run.status == PipelineRunStatus.FAILED
        assert run.completed_at is not None
        assert run.error_message is not None
        assert "OperationalError" in run.error_message
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: __import__(
            "ccas.ingestor.auth", fromlist=["GmailAuthError"]
        ).GmailAuthError("secret-auth-detail"),
        lambda: __import__("asyncio").CancelledError(),
    ],
    ids=["gmail_auth_error", "cancelled_error"],
)
async def test_run_level_failure_preserves_partial_source_summary(
    tmp_path: Path, exc_factory: Any
) -> None:
    import asyncio

    engine, factory = await _make_session_factory(tmp_path / "partial.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )
    partial = {
        "source_code": "YUANTA_SEC_MONTHLY",
        "found": 2,
        "new": 1,
        "skipped": 1,
        "status_counts": {"exported": 1},
        "error": None,
    }
    exc = exc_factory()

    async def _collector(
        *_args: Any, source_summary: list[dict[str, Any]] | None = None, **_kwargs: Any
    ) -> Any:
        assert source_summary is not None
        source_summary.append(partial)
        raise exc

    try:
        async with factory() as session:
            queued = await create_queued_run(session, triggered_by="cli", params={})
            run_id = queued.id

        if isinstance(exc, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await execute_investment_run(
                    factory, settings, run_id=run_id, collector=_collector
                )
        else:
            run = await execute_investment_run(
                factory, settings, run_id=run_id, collector=_collector
            )
            assert run.status == PipelineRunStatus.FAILED
            assert "secret-auth-detail" not in (run.error_message or "")

        async with factory() as session:
            stored = await session.get(InvestmentRun, run_id)
            assert stored is not None
            assert stored.status == PipelineRunStatus.FAILED
            assert stored.completed_at is not None
            assert stored.source_summary == [partial]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_cls",
    [KeyError, LookupError, UnknownBrokerSourceError],
    ids=["key", "lookup", "unknown_source"],
)
async def test_collector_lookup_error_subclass_marks_run_failed(
    tmp_path: Path, error_cls: type[Exception]
) -> None:
    engine, factory = await _make_session_factory(tmp_path / "lookup_err.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )

    async def _collector(*_args: Any, **_kwargs: Any) -> Any:
        raise error_cls("missing")

    try:
        async with factory() as session:
            queued = await create_queued_run(session, triggered_by="cli", params={})
            run_id = queued.id

        run = await execute_investment_run(
            factory, settings, run_id=run_id, collector=_collector
        )
        assert run.status == PipelineRunStatus.FAILED
        assert run.completed_at is not None
        assert run.error_message is not None
        assert error_cls.__name__ in run.error_message
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_missing_run_id_raises_lookup_error(tmp_path: Path) -> None:
    engine, factory = await _make_session_factory(tmp_path / "missing_run.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )
    try:
        with pytest.raises(LookupError):
            await execute_investment_run(factory, settings, run_id="no-such-run")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_first_run_get_operational_error_marks_run_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    engine, factory = await _make_session_factory(tmp_path / "get_op_err.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )
    try:
        async with factory() as session:
            queued = await create_queued_run(
                session, triggered_by="scheduler", params={}
            )
            run_id = queued.id

        real_get = AsyncSession.get
        failed_once = False

        async def _flaky_get(
            self: AsyncSession, entity: Any, ident: Any, *args: Any, **kwargs: Any
        ) -> Any:
            nonlocal failed_once
            if entity is InvestmentRun and ident == run_id and not failed_once:
                failed_once = True
                raise OperationalError("SELECT", {}, Exception("database is locked"))
            return await real_get(self, entity, ident, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "get", _flaky_get)

        run = await execute_investment_run(factory, settings, run_id=run_id)
        assert run.status == PipelineRunStatus.FAILED
        assert run.completed_at is not None
        assert run.error_message is not None
        assert "OperationalError" in run.error_message
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_anyio_cancel_scope_marks_run_failed_and_propagates(
    tmp_path: Path,
) -> None:
    import anyio

    engine, factory = await _make_session_factory(tmp_path / "anyio_cancel.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
    )
    try:
        async with factory() as session:
            queued = await create_queued_run(
                session, triggered_by="mcp", params={"statement_id": 1}
            )
            run_id = queued.id

        started = anyio.Event()

        async def _blocking_collector(*_args: Any, **_kwargs: Any) -> Any:
            started.set()
            await anyio.sleep_forever()

        scope = anyio.CancelScope()
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tg:

                async def _runner() -> None:
                    with scope:
                        await execute_investment_run(
                            factory,
                            settings,
                            run_id=run_id,
                            collector=_blocking_collector,
                        )

                tg.start_soon(_runner)
                await started.wait()
                scope.cancel()

        assert scope.cancelled_caught is True
        async with factory() as session:
            stored = await session.get(InvestmentRun, run_id)
            assert stored is not None
            assert stored.status == PipelineRunStatus.FAILED
            assert stored.completed_at is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancel_while_creating_run_records_it_as_failed(tmp_path: Path) -> None:
    import anyio

    engine, factory = await _make_session_factory(tmp_path / "early_cancel.db")
    settings = build_test_settings(
        brokers_config_path=_write_brokers_yaml(tmp_path / "brokers.yaml"),
        master_key_path=tmp_path / "master.key",
    )
    try:
        scope = anyio.CancelScope()
        with scope:
            scope.cancel()
            await execute_investment_run(factory, settings, triggered_by="mcp")

        assert scope.cancelled_caught is True
        async with factory() as session:
            runs = (await session.scalars(select(InvestmentRun))).all()
            assert [run.status for run in runs] == [PipelineRunStatus.FAILED]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_run_id_never_looks_like_a_card_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import UUID

    from ccas.services.identity import contains_sensitive_data

    unlucky = UUID("60a6376b-dcf4-4dd6-4111-111111111111")
    assert contains_sensitive_data(str(unlucky))
    monkeypatch.setattr("ccas.investments.runs.uuid4", lambda: unlucky)
    engine, factory = await _make_session_factory(tmp_path / "run_id.db")
    try:
        async with factory() as session:
            run = await create_queued_run(session, triggered_by="mcp", params={})
        assert not contains_sensitive_data(run.id)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_collection_clamps_pdfminer_and_googleapiclient_loggers(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    engine, factory = await _make_session_factory(tmp_path / "loggers.db")
    config_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        brokers_config_path=config_path,
        master_key_path=tmp_path / "master.key",
        log_level="DEBUG",
    )
    pdfminer_logger = logging.getLogger("pdfminer.pdfinterp")
    google_logger = logging.getLogger("googleapiclient.http")
    pdfminer_parent = logging.getLogger("pdfminer")
    google_parent = logging.getLogger("googleapiclient")
    prev_levels = (pdfminer_parent.level, google_parent.level)
    pdfminer_parent.setLevel(logging.DEBUG)
    google_parent.setLevel(logging.DEBUG)
    try:

        async def _noisy_collector(*_args: Any, **_kwargs: Any) -> Any:
            from ccas.investments.collector import CollectionResult

            pdfminer_logger.debug("PDF_CONTENT_SECRET_SENTINEL")
            google_logger.debug("https://example.invalid?q=from:secret@example.invalid")
            return CollectionResult(source_summary=[])

        with caplog.at_level(logging.DEBUG):
            run = await execute_investment_run(
                factory, settings, triggered_by="mcp", collector=_noisy_collector
            )
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert pdfminer_parent.level >= logging.WARNING
        assert google_parent.level >= logging.WARNING
        assert "PDF_CONTENT_SECRET_SENTINEL" not in caplog.text
        assert "from:secret@example.invalid" not in caplog.text
    finally:
        pdfminer_parent.setLevel(prev_levels[0])
        google_parent.setLevel(prev_levels[1])
        await engine.dispose()
