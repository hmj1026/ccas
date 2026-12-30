"""同一時間最多一個帳單處理執行：CLI、MCP、worker 與送出端（ADR-0008）。"""

from __future__ import annotations

import asyncio
import fcntl
import os
import sys
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import ccas.pipeline.__main__ as pipeline_main
from ccas.pipeline import run_lock
from ccas.pipeline.lifecycle import run_tracked_pipeline
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.orchestrator import run_pipeline
from ccas.pipeline.submission import submit_pipeline
from ccas.pipeline.summary import PipelineSummary
from ccas.pipeline.worker import run_pipeline_sync
from ccas.services.operations import active_pipeline_run_id, trigger_bank_pipeline
from ccas.services.pipeline import _derive_pipeline_error_message
from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.storage.models import (
    BankConfig,
    Base,
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
    StagedAttachment,
    StagedAttachmentStatus,
)
from tests.hang_guard import HANG_GUARD_SECONDS, wait_until

Factory = async_sessionmaker[AsyncSession]

_HOLDER_ID = "0b7c2a9e-51d4-4f3a-9c1e-6a8d2b4f7e10"


@pytest.fixture
def factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Factory]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/runs.db")
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _create_schema() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(_create_schema())
    monkeypatch.setattr(
        "ccas.storage.database.get_session_factory", lambda: session_factory
    )
    monkeypatch.setattr("ccas.storage.database.get_engine", lambda: engine)
    monkeypatch.setattr(pipeline_main, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(pipeline_main, "get_engine", lambda: engine)
    monkeypatch.setattr(run_lock, "SHORT_WAIT_SECONDS", 0.05)
    yield session_factory
    asyncio.run(engine.dispose())


@contextmanager
def _lock_held_elsewhere() -> Iterator[Any]:
    """Hold the lock through a second open file, as another process would."""
    path = run_lock.pipeline_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    released = False

    def _release() -> None:
        nonlocal released
        if not released:
            released = True
            os.close(fd)

    try:
        yield _release
    finally:
        _release()


async def _add_run(
    factory: Factory,
    run_id: str,
    status: PipelineRunStatus,
    reason: PipelineRunTerminalReason | None = None,
) -> None:
    async with factory() as session:
        session.add(
            PipelineRun(
                id=run_id,
                job_id=run_id,
                status=status,
                triggered_by="api",
                params={},
                stage_summary=[],
                terminal_reason=reason,
            )
        )
        await session.commit()


async def _runs(factory: Factory) -> dict[str, PipelineRun]:
    async with factory() as session:
        return {run.id: run for run in await session.scalars(select(PipelineRun))}


async def _add_bank(factory: Factory) -> None:
    async with factory() as session:
        session.add(
            BankConfig(bank_code="CTBC", bank_name="中國信託", gmail_filter="from:ctbc")
        )
        await session.commit()


@pytest.fixture
def pipeline_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def _fake(
        session: AsyncSession,
        options: PipelineOptions | None = None,
        progress_reporter: Any = None,
        **_kwargs: Any,
    ) -> PipelineSummary:
        calls.append("run")
        return PipelineSummary(stages=(), total_seconds=0.1)

    monkeypatch.setattr("ccas.pipeline.orchestrator.run_pipeline", _fake)
    monkeypatch.setattr(pipeline_main, "run_pipeline", _fake)
    return calls


class TestTrackedRuns:
    async def _refused_while_running(
        self, tmp_path: Path, second: Any
    ) -> tuple[list[str], BaseException]:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/two.db")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await _add_bank(factory)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _blocking(*_args: Any, **_kwargs: Any) -> PipelineSummary:
            entered.set()
            await release.wait()
            return PipelineSummary(stages=(), total_seconds=0.1)

        first = asyncio.create_task(
            run_tracked_pipeline(
                factory,
                PipelineOptions(),
                triggered_by="cli",
                notify_job=AsyncMock(),
                pipeline_runner=_blocking,
            )
        )
        await asyncio.wait_for(entered.wait(), HANG_GUARD_SECONDS)
        try:
            with pytest.raises(Exception) as caught:
                await asyncio.wait_for(second(factory), HANG_GUARD_SECONDS)
        finally:
            release.set()
            await first
        runs = list(await _runs(factory))
        await engine.dispose()
        return runs, caught.value

    async def test_second_cli_run_is_refused_and_leaves_no_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(run_lock, "SHORT_WAIT_SECONDS", 0.05)

        async def _second(factory: Factory) -> None:
            await run_tracked_pipeline(
                factory,
                PipelineOptions(),
                triggered_by="cli",
                notify_job=AsyncMock(),
                pipeline_runner=AsyncMock(
                    return_value=PipelineSummary(stages=(), total_seconds=0.1)
                ),
            )

        runs, error = await self._refused_while_running(tmp_path, _second)

        assert isinstance(error, run_lock.PipelineAlreadyRunningError)
        assert runs == [error.run_id]

    async def test_second_mcp_run_is_refused_and_names_the_running_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(run_lock, "SHORT_WAIT_SECONDS", 0.05)
        # A few random UUIDs read as a card number and are not shown.
        monkeypatch.setattr("ccas.pipeline.lifecycle.uuid4", lambda: UUID(_HOLDER_ID))

        async def _second(factory: Factory) -> None:
            await trigger_bank_pipeline(
                factory,
                bank_code="CTBC",
                confirm=True,
                pipeline_runner=AsyncMock(),
                notify_job=AsyncMock(),
            )

        runs, error = await self._refused_while_running(tmp_path, _second)

        assert isinstance(error, AgentQueryError)
        assert error.kind is QueryErrorKind.PIPELINE_ALREADY_RUNNING
        assert runs == [_HOLDER_ID]
        assert _HOLDER_ID in error.message

    def test_cli_reports_the_running_run_and_exits_one(
        self,
        factory: Factory,
        pipeline_calls: list[str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        asyncio.run(_add_run(factory, _HOLDER_ID, PipelineRunStatus.RUNNING))
        monkeypatch.setattr(pipeline_main, "configure_logging", lambda: None)
        monkeypatch.setattr(sys, "argv", ["python -m ccas.pipeline"])

        with _lock_held_elsewhere(), pytest.raises(SystemExit) as caught:
            pipeline_main.main()

        output = capsys.readouterr()
        assert caught.value.code == 1
        assert output.out == ""
        assert _HOLDER_ID in output.err
        assert "Traceback" not in output.err
        assert pipeline_calls == []
        assert list(asyncio.run(_runs(factory))) == [_HOLDER_ID]

    async def test_mcp_runs_over_a_left_over_running_row(self, tmp_path: Path) -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/left.db")
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await _add_bank(factory)
        await _add_run(factory, "left-over", PipelineRunStatus.RUNNING)

        await trigger_bank_pipeline(
            factory,
            bank_code="CTBC",
            confirm=True,
            pipeline_runner=AsyncMock(
                return_value=PipelineSummary(stages=(), total_seconds=0.1)
            ),
            notify_job=AsyncMock(),
        )

        runs = await _runs(factory)
        assert runs["left-over"].terminal_reason == (
            PipelineRunTerminalReason.INTERRUPTED
        )
        assert len(runs) == 2
        await engine.dispose()


class TestWorker:
    def test_waits_for_the_holder_then_runs(
        self,
        factory: Factory,
        pipeline_calls: list[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        asyncio.run(_add_run(factory, "queued", PipelineRunStatus.QUEUED))
        refused = threading.Event()
        real_flock = fcntl.flock

        def _flock(fd: int, operation: int) -> None:
            try:
                real_flock(fd, operation)
            except BlockingIOError:
                refused.set()
                raise

        errors: list[BaseException] = []

        def _work() -> None:
            try:
                run_pipeline_sync({}, run_id="queued")
            except BaseException as exc:
                errors.append(exc)

        with _lock_held_elsewhere() as release:
            monkeypatch.setattr(run_lock.fcntl, "flock", _flock)
            worker = threading.Thread(target=_work)
            worker.start()
            wait_until(
                lambda: refused.is_set() or not worker.is_alive(),
                "the worker trying the lock",
            )
            status_while_waiting = asyncio.run(_runs(factory))["queued"].status
            calls_while_waiting = list(pipeline_calls)
            release()
            worker.join(HANG_GUARD_SECONDS)

        assert not worker.is_alive()
        assert errors == []
        assert status_while_waiting == PipelineRunStatus.QUEUED
        assert calls_while_waiting == []
        assert pipeline_calls == ["run"]
        run = asyncio.run(_runs(factory))["queued"]
        assert run.status == PipelineRunStatus.SUCCEEDED

    def test_wait_timeout_fails_the_run_without_raising(
        self,
        factory: Factory,
        pipeline_calls: list[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(run_lock, "WORKER_WAIT_SECONDS", 0.05)

        async def _seed() -> None:
            await _add_run(factory, "queued", PipelineRunStatus.QUEUED)
            async with factory() as session:
                session.add(
                    StagedAttachment(
                        bank_code="CTBC",
                        gmail_message_id="m",
                        gmail_attachment_id="a",
                        gmail_part_id="1",
                        message_date=datetime.now(UTC),
                        original_filename="m.pdf",
                        status=StagedAttachmentStatus.STAGED,
                    )
                )
                await session.commit()

        asyncio.run(_seed())

        with _lock_held_elsewhere():
            result = run_pipeline_sync({}, run_id="queued")

        async def _attachment_status() -> str:
            async with factory() as session:
                return (await session.scalars(select(StagedAttachment))).one().status

        run = asyncio.run(_runs(factory))["queued"]
        assert result["stages"] == []
        assert pipeline_calls == []
        assert run.status == PipelineRunStatus.FAILED
        assert run.terminal_reason == PipelineRunTerminalReason.LOCK_TIMEOUT
        assert run.completed_at is not None
        assert run.error_message
        assert asyncio.run(_attachment_status()) == StagedAttachmentStatus.STAGED

    @pytest.mark.parametrize("held", [False, True], ids=["claim", "wait-timeout"])
    def test_run_rejected_at_enqueue_is_left_alone(
        self,
        held: bool,
        factory: Factory,
        pipeline_calls: list[str],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(run_lock, "WORKER_WAIT_SECONDS", 0.05)
        asyncio.run(
            _add_run(
                factory,
                "rejected",
                PipelineRunStatus.FAILED,
                PipelineRunTerminalReason.ENQUEUE_FAILURE,
            )
        )

        with caplog.at_level("WARNING", logger="ccas.pipeline.worker"):
            if held:
                with _lock_held_elsewhere():
                    run_pipeline_sync({}, run_id="rejected")
            else:
                run_pipeline_sync({}, run_id="rejected")

        run = asyncio.run(_runs(factory))["rejected"]
        assert pipeline_calls == []
        assert run.status == PipelineRunStatus.FAILED
        assert run.terminal_reason == PipelineRunTerminalReason.ENQUEUE_FAILURE
        assert "rejected" in caplog.text

    @pytest.mark.parametrize(
        "reason",
        [
            PipelineRunTerminalReason.WORKER_EXCEPTION,
            PipelineRunTerminalReason.INTERRUPTED,
        ],
    )
    def test_rq_retry_of_a_failed_run_still_runs(
        self,
        reason: PipelineRunTerminalReason,
        factory: Factory,
        pipeline_calls: list[str],
    ) -> None:
        asyncio.run(_add_run(factory, "retry", PipelineRunStatus.FAILED, reason))

        run_pipeline_sync({}, run_id="retry")

        assert pipeline_calls == ["run"]
        run = asyncio.run(_runs(factory))["retry"]
        assert run.status == PipelineRunStatus.SUCCEEDED


class _ClaimedThenTimedOutQueue:
    """Redis took the job and a worker claimed it, but the reply timed out."""

    def __init__(self, database: Path) -> None:
        self.database = database

    def enqueue(self, params: dict[str, Any], *, run_id: str) -> str:
        async def _claim() -> None:
            engine = create_async_engine(f"sqlite+aiosqlite:///{self.database}")
            async with engine.begin() as connection:
                await connection.execute(
                    update(PipelineRun)
                    .where(PipelineRun.id == run_id)
                    .values(status=PipelineRunStatus.RUNNING)
                )
            await engine.dispose()

        asyncio.run(_claim())
        raise TimeoutError("Timeout reading from socket")


async def test_submission_is_accepted_when_the_worker_already_has_the_run(
    tmp_path: Path,
) -> None:
    database = tmp_path / "submit.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        result = await submit_pipeline(
            session, _ClaimedThenTimedOutQueue(database), {}, triggered_by="api"
        )

    run = (await _runs(factory))[result.run_id]
    assert result.job_id == run.job_id
    assert run.status == PipelineRunStatus.RUNNING
    assert run.terminal_reason is None
    assert run.error_message is None
    await engine.dispose()


@pytest.fixture
async def session(tmp_path: Path) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/active.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as active:
        yield active
    await engine.dispose()


async def test_running_row_counts_only_while_the_lock_is_held(
    session: AsyncSession,
) -> None:
    session.add(
        PipelineRun(
            id="r",
            job_id="r",
            status=PipelineRunStatus.RUNNING,
            triggered_by="api",
            params={},
            stage_summary=[],
        )
    )
    await session.commit()

    assert await active_pipeline_run_id(session) is None
    with _lock_held_elsewhere():
        assert await active_pipeline_run_id(session) == "r"


async def test_run_pipeline_refuses_a_released_lease(
    session: AsyncSession, pipeline_lease: run_lock.PipelineRunLease
) -> None:
    pipeline_lease._release()

    with pytest.raises(RuntimeError, match="hold_pipeline_lock"):
        await run_pipeline(session, lease=pipeline_lease, notify_job=AsyncMock())


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (PipelineRunTerminalReason.INTERRUPTED, "interrupted"),
        (PipelineRunTerminalReason.LOCK_TIMEOUT, "pipeline lock"),
    ],
)
def test_new_terminal_reasons_have_their_own_public_text(
    reason: PipelineRunTerminalReason, expected: str
) -> None:
    message = _derive_pipeline_error_message("failed", reason.value, True)

    assert message is not None
    assert expected in message
