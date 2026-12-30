"""CLI (__main__) integration with pipeline_runs lifecycle tracking."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import ccas.pipeline.__main__ as pipeline_main
from ccas.pipeline.lifecycle import DbLifecycleStore, RunLifecycle
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.progress import DbProgressReporter
from ccas.pipeline.summary import FailedItem, PipelineSummary, StageSummary
from ccas.storage.agent_queries import get_latest_pipeline_run
from ccas.storage.models import (
    Base,
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)


class _DisposableEngine:
    """Wrap an AsyncEngine to record dispose calls while allowing post-run checks."""

    def __init__(self, engine) -> None:
        self._engine = engine
        self.dispose = AsyncMock(side_effect=engine.dispose)


@pytest.fixture
def cli_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "cli.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    wrapped_engine = _DisposableEngine(engine)
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    async def _create_schema() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_create_schema())

    monkeypatch.setattr(pipeline_main, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(pipeline_main, "get_engine", lambda: wrapped_engine)

    yield session_factory, wrapped_engine

    asyncio.run(engine.dispose())


async def _list_runs(session_factory) -> list[PipelineRun]:
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(PipelineRun).order_by(PipelineRun.created_at)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


async def _insert_prior_scheduler_run(session_factory) -> PipelineRun:
    older_time = datetime.now(UTC) - timedelta(hours=1)
    async with session_factory() as session:
        run = PipelineRun(
            id="scheduler-run-1",
            job_id="rq-job-1",
            status=PipelineRunStatus.SUCCEEDED,
            triggered_by="scheduler",
            params={},
            stage_summary=[],
            terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
            started_at=older_time,
            completed_at=older_time,
            created_at=older_time,
            updated_at=older_time,
        )
        session.add(run)
        await session.commit()
        return run


async def _latest_run(session_factory) -> PipelineRun | None:
    async with session_factory() as session:
        return await get_latest_pipeline_run(session)


class TestCliPipelineRunTracking:
    def test_succeeded_run_persists_cli_run_and_updates_latest(
        self,
        cli_db,
        monkeypatch: pytest.MonkeyPatch,
    ):
        session_factory, wrapped_engine = cli_db
        asyncio.run(_insert_prior_scheduler_run(session_factory))
        options = PipelineOptions(
            force=True,
            bank_code="CTBC",
            year=2026,
            month=3,
            from_stage="ingest",
            to_stage="notify",
        )
        observed: dict[str, object] = {}

        async def fake_run_pipeline(
            session, opts, progress_reporter=None, *, lease, notify_job
        ):
            assert opts == options
            assert isinstance(progress_reporter, DbProgressReporter)
            async with session_factory() as check_session:
                running_rows = (
                    (
                        await check_session.execute(
                            select(PipelineRun).where(PipelineRun.triggered_by == "cli")
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(running_rows) == 1
            observed["status_during_run"] = running_rows[0].status
            observed["started_at_during_run"] = running_rows[0].started_at
            observed["completed_at_during_run"] = running_rows[0].completed_at

            await progress_reporter.stage_started("ingest", 1)
            await progress_reporter.stage_finished(
                "ingest",
                ok=1,
                fail=0,
                elapsed_ms=12,
                counts={"staged": 1, "failed": 0},
                errors=[],
            )
            return PipelineSummary(
                stages=(
                    StageSummary(
                        stage="ingest",
                        counts={"staged": 1, "failed": 0},
                    ),
                ),
                total_seconds=0.12,
            )

        monkeypatch.setattr(pipeline_main, "run_pipeline", fake_run_pipeline)

        tracked = asyncio.run(pipeline_main._main(options))

        assert tracked.summary.total_seconds == 0.12
        assert observed["status_during_run"] == PipelineRunStatus.RUNNING
        assert observed["started_at_during_run"] is not None
        assert observed["completed_at_during_run"] is None

        runs = asyncio.run(_list_runs(session_factory))
        cli_runs = [run for run in runs if run.triggered_by == "cli"]
        assert len(cli_runs) == 1
        cli_run = cli_runs[0]
        assert tracked.run_id == cli_run.id
        assert tracked.lifecycle.status == cli_run.status
        assert cli_run.job_id == cli_run.id
        assert cli_run.status == PipelineRunStatus.SUCCEEDED
        assert cli_run.terminal_reason == PipelineRunTerminalReason.SUCCEEDED
        assert cli_run.error_message is None
        assert cli_run.params == options.to_dict()
        assert cli_run.started_at is not None
        assert cli_run.completed_at is not None
        assert cli_run.current_stage == "ingest"
        assert cli_run.current_stage_total == 1
        assert cli_run.current_stage_processed == 1
        assert cli_run.stage_summary == [
            {
                "stage": "ingest",
                "ok": 1,
                "fail": 0,
                "elapsed_ms": 12,
                "counts": {"staged": 1, "failed": 0},
                "errors": [],
            }
        ]

        latest = asyncio.run(_latest_run(session_factory))
        assert latest is not None
        assert latest.id == cli_run.id
        assert latest.triggered_by == "cli"
        wrapped_engine.dispose.assert_awaited_once()

    def test_failed_stage_persists_stage_failure_and_exits_one(
        self,
        cli_db,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        session_factory, wrapped_engine = cli_db

        async def fake_run_pipeline(
            session, opts, progress_reporter=None, *, lease, notify_job
        ):
            assert isinstance(progress_reporter, DbProgressReporter)
            await progress_reporter.stage_started("parse", 1)
            await progress_reporter.stage_finished(
                "parse",
                ok=0,
                fail=1,
                elapsed_ms=8,
                counts={"parsed": 0, "failed": 1},
                errors=["ParseError: bad pdf"],
            )
            return PipelineSummary(
                stages=(
                    StageSummary(
                        stage="parse",
                        counts={"parsed": 0, "failed": 1},
                        errors=["ParseError: bad pdf"],
                    ),
                ),
                total_seconds=0.05,
                failures=(FailedItem(item_id="parse:0", error="ParseError: bad pdf"),),
            )

        monkeypatch.setattr(pipeline_main, "configure_logging", lambda: None)
        monkeypatch.setattr(pipeline_main, "run_pipeline", fake_run_pipeline)
        monkeypatch.setattr(sys, "argv", ["python -m ccas.pipeline", "--bank", "CTBC"])

        with (
            patch.object(
                RunLifecycle, "classify", wraps=RunLifecycle.classify
            ) as classify,
            pytest.raises(SystemExit) as exc_info,
        ):
            pipeline_main.main()

        classify.assert_called_once()
        assert exc_info.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["stages"][0]["stage"] == "parse"
        assert payload["failures"] == [
            {"item_id": "parse:0", "error": "ParseError: bad pdf"}
        ]

        runs = asyncio.run(_list_runs(session_factory))
        assert len(runs) == 1
        run = runs[0]
        assert run.triggered_by == "cli"
        assert run.status == PipelineRunStatus.FAILED
        assert run.terminal_reason == PipelineRunTerminalReason.STAGE_FAILURE
        assert run.error_message is not None
        assert "parse" in run.error_message
        assert "ParseError: bad pdf" in run.error_message
        assert run.params == PipelineOptions(bank_code="CTBC").to_dict()
        assert run.started_at is not None
        assert run.completed_at is not None
        wrapped_engine.dispose.assert_awaited_once()

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("pipeline boom"),
            KeyboardInterrupt("interrupted"),
            asyncio.CancelledError("cancelled"),
        ],
    )
    def test_exception_persists_worker_exception_and_reraises(
        self,
        cli_db,
        monkeypatch: pytest.MonkeyPatch,
        exc: BaseException,
    ):
        session_factory, wrapped_engine = cli_db

        async def failing_run_pipeline(
            session, opts, progress_reporter=None, *, lease, notify_job
        ):
            raise exc

        monkeypatch.setattr(pipeline_main, "run_pipeline", failing_run_pipeline)

        with pytest.raises(type(exc), match=str(exc)):
            asyncio.run(pipeline_main._main(PipelineOptions()))

        runs = asyncio.run(_list_runs(session_factory))
        assert len(runs) == 1
        run = runs[0]
        assert run.triggered_by == "cli"
        assert run.status == PipelineRunStatus.FAILED
        assert run.terminal_reason == PipelineRunTerminalReason.WORKER_EXCEPTION
        assert run.error_message == f"{type(exc).__name__}: {exc}"
        assert run.started_at is not None
        assert run.completed_at is not None
        wrapped_engine.dispose.assert_awaited_once()

    def test_secondary_persist_failure_does_not_mask_original_exception(
        self,
        cli_db,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        _, wrapped_engine = cli_db

        async def failing_run_pipeline(
            session, opts, progress_reporter=None, *, lease, notify_job
        ):
            raise RuntimeError("primary boom")

        monkeypatch.setattr(pipeline_main, "run_pipeline", failing_run_pipeline)
        monkeypatch.setattr(
            DbLifecycleStore,
            "persist_terminal",
            AsyncMock(side_effect=RuntimeError("db down")),
        )

        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(RuntimeError, match="primary boom"),
        ):
            asyncio.run(pipeline_main._main(PipelineOptions()))

        assert "Failed to mark pipeline run" in caplog.text
        wrapped_engine.dispose.assert_awaited_once()
