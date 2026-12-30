"""Retries of a failed pipeline job, run by a real RQ worker on an in-memory Redis."""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from time import time
from typing import Any

import pytest
from fakeredis import FakeStrictRedis
from rq import Queue, SimpleWorker
from rq.executions import Execution
from rq.job import JobStatus
from rq.timeouts import JobTimeoutException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.pipeline import run_lock
from ccas.pipeline.submission import RqPipelineQueue
from ccas.pipeline.summary import PipelineSummary
from ccas.storage.file_lock import file_lock
from ccas.storage.models import (
    Base,
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
    StagedAttachment,
    StagedAttachmentStatus,
)

Factory = async_sessionmaker[AsyncSession]


class Harness:
    """Submit one run, let a worker empty the queue, and look at the result."""

    def __init__(self, factory: Factory, monkeypatch: pytest.MonkeyPatch) -> None:
        self.factory = factory
        self.queue = Queue(connection=FakeStrictRedis())
        self.attempts = 0
        self.waits: list[float] = []
        self.outcomes: list[BaseException | None] = []
        self.on_attempt: Callable[[], None] = lambda: None

        async def run_pipeline(*_args: Any, **_kwargs: Any) -> PipelineSummary:
            outcome = self.outcomes[min(self.attempts, len(self.outcomes) - 1)]
            self.attempts += 1
            self.on_attempt()
            if outcome is not None:
                raise outcome
            return PipelineSummary(stages=(), total_seconds=0.0)

        monkeypatch.setattr("ccas.pipeline.orchestrator.run_pipeline", run_pipeline)
        monkeypatch.setattr("ccas.pipeline.worker.sleep", self.waits.append)

    def add(self, *rows: Any) -> None:
        async def _add() -> None:
            async with self.factory() as session:
                session.add_all(rows)
                await session.commit()

        asyncio.run(_add())

    def submit(self, params: dict[str, Any]) -> None:
        self.add(
            PipelineRun(
                id="run-1",
                job_id="run-1",
                status=PipelineRunStatus.QUEUED,
                triggered_by="api",
                params=params,
                stage_summary=[],
            )
        )
        RqPipelineQueue(self.queue).enqueue(params, run_id="run-1")

    def worker(self) -> SimpleWorker:
        return SimpleWorker([self.queue], connection=self.queue.connection)

    def work(self, params: dict[str, Any], *outcomes: BaseException | None) -> None:
        self.outcomes = list(outcomes)
        self.submit(params)
        self.worker().work(burst=True)

    def run(self) -> PipelineRun:
        async def _get() -> PipelineRun:
            async with self.factory() as session:
                return await session.get_one(PipelineRun, "run-1")

        return asyncio.run(_get())

    def statuses(self) -> dict[str, str]:
        async def _get() -> dict[str, str]:
            async with self.factory() as session:
                rows = await session.scalars(select(StagedAttachment))
                return {row.gmail_message_id: str(row.status) for row in rows}

        return asyncio.run(_get())


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ccas.db'}")

    async def _create() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(_create())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("ccas.storage.database.get_engine", lambda: engine)
    monkeypatch.setattr("ccas.storage.database.get_session_factory", lambda: factory)
    yield Harness(factory, monkeypatch)
    asyncio.run(engine.dispose())


def _attachment(message_id: str, **values: Any) -> StagedAttachment:
    return StagedAttachment(
        **{
            "bank_code": "CTBC",
            "gmail_message_id": message_id,
            "gmail_attachment_id": message_id,
            "message_date": datetime(2026, 3, 10),
            "original_filename": "bill.pdf",
            "staged_path": f"CTBC/{message_id}.pdf",
            "status": StagedAttachmentStatus.STAGED,
            **values,
        }
    )


def test_failed_job_runs_again_and_the_same_run_succeeds(harness: Harness) -> None:
    harness.add(_attachment("m1"))

    harness.work({}, RuntimeError("database is locked"), None)

    assert (harness.attempts, harness.waits) == (2, [1])
    run = harness.run()
    assert (run.status, run.error_message) == (PipelineRunStatus.SUCCEEDED, None)
    assert harness.statuses() == {"m1": "staged"}


def test_attachments_need_a_person_only_after_the_last_retry(harness: Harness) -> None:
    harness.add(
        _attachment("in-scope"),
        _attachment("other-bank", bank_code="ESUN"),
        _attachment("other-month", message_date=datetime(2026, 4, 10)),
        _attachment("ignored", ignored_at=datetime(2026, 3, 11)),
    )
    seen: list[dict[str, str]] = []

    def remember() -> None:
        # The job runs inside an event loop, so read from another thread.
        with ThreadPoolExecutor(1) as pool:
            seen.append(pool.submit(harness.statuses).result())

    harness.on_attempt = remember

    harness.work(
        {"bank_code": "CTBC", "year": 2026, "month": 3}, RuntimeError("disk full")
    )

    assert (harness.attempts, harness.waits) == (4, [1, 2, 4])
    assert all(set(statuses.values()) == {"staged"} for statuses in seen)
    assert harness.statuses() == {
        "in-scope": "manual_review_needed",
        "other-bank": "staged",
        "other-month": "staged",
        "ignored": "staged",
    }
    run = harness.run()
    assert run.status == PipelineRunStatus.FAILED
    assert run.terminal_reason == PipelineRunTerminalReason.RETRIES_EXHAUSTED
    assert len(harness.queue.failed_job_registry) == 1


def test_attachments_are_left_to_a_run_that_started_meanwhile(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.add(_attachment("m1"))
    monkeypatch.setattr(run_lock, "SHORT_WAIT_SECONDS", 0.0)
    real_hold = run_lock.hold_pipeline_lock
    refused = 0

    @asynccontextmanager
    async def hold(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        """Another run takes the lock right after the last attempt."""
        nonlocal refused
        if harness.attempts < 4:
            async with real_hold(*args, **kwargs) as lease:
                yield lease
            return
        async with file_lock(run_lock.pipeline_lock_path(), wait_seconds=0) as held:
            assert held
            refused += 1
            async with real_hold(*args, **kwargs) as lease:
                yield lease

    monkeypatch.setattr(run_lock, "hold_pipeline_lock", hold)

    harness.work({}, RuntimeError("disk full"))

    assert (harness.attempts, refused) == (4, 1)
    assert harness.statuses() == {"m1": "staged"}
    assert harness.run().terminal_reason == PipelineRunTerminalReason.RETRIES_EXHAUSTED


def test_timed_out_job_does_not_run_again(harness: Harness) -> None:
    harness.add(_attachment("m1"))

    harness.work({}, JobTimeoutException("Task exceeded maximum timeout value"))

    assert (harness.attempts, harness.waits) == (1, [])
    # Nothing is wrong with the attachments; the next run continues with them.
    assert harness.statuses() == {"m1": "staged"}
    run = harness.run()
    assert run.status == PipelineRunStatus.FAILED
    assert run.terminal_reason == PipelineRunTerminalReason.WORKER_EXCEPTION
    assert run.error_message is not None and "timeout" in run.error_message.lower()
    assert len(harness.queue.failed_job_registry) == 1


@pytest.mark.parametrize(
    "status", [PipelineRunStatus.QUEUED, PipelineRunStatus.RUNNING]
)
@pytest.mark.parametrize("killed", ["work horse", "worker"])
def test_killed_attempt_does_not_run_again(
    harness: Harness, status: PipelineRunStatus, killed: str
) -> None:
    """RQ requeues a job whose own process was killed without calling the handler."""
    harness.add(_attachment("m1"))
    harness.outcomes = [None]
    harness.submit({})

    async def _start() -> None:
        async with harness.factory() as session:
            run = await session.get_one(PipelineRun, "run-1")
            run.status = status
            await session.commit()

    asyncio.run(_start())
    dequeued = Queue.dequeue_any(
        [harness.queue], timeout=None, connection=harness.queue.connection
    )
    assert dequeued is not None
    job = dequeued[0]
    if killed == "worker":
        # The whole worker is gone; the next one cleans up what it left behind.
        with harness.queue.connection.pipeline() as pipeline:
            job.set_status(JobStatus.STARTED, pipeline=pipeline)
            Execution.create(job, ttl=60, pipeline=pipeline)
            pipeline.execute()
        harness.queue.started_job_registry.cleanup(timestamp=time() + 100)
    else:
        harness.worker().handle_job_failure(job, queue=harness.queue)
        assert len(harness.queue) == 1  # RQ did requeue it

    harness.worker().work(burst=True)

    assert (harness.attempts, harness.waits, len(harness.queue)) == (0, [], 0)
    assert harness.statuses() == {"m1": "staged"}
    run = harness.run()
    assert run.status == PipelineRunStatus.FAILED
    assert run.terminal_reason == PipelineRunTerminalReason.INTERRUPTED


def test_retry_runs_before_other_queued_jobs(harness: Harness) -> None:
    waiting: list[int] = []
    harness.on_attempt = lambda: waiting.append(len(harness.queue))
    harness.outcomes = [RuntimeError("database is locked"), None]
    harness.submit({})
    harness.queue.enqueue("time.time")

    harness.worker().work(burst=True)

    assert waiting == [1, 1]  # the other job is still queued at the retry


@pytest.mark.parametrize(
    ("params", "marked"),
    [
        ({"to_stage": "ingest"}, set()),
        ({"from_stage": "decrypt", "to_stage": "decrypt"}, {"staged"}),
        ({"from_stage": "parse"}, {"decrypted"}),
        ({"from_stage": "classify"}, set()),
    ],
)
def test_only_attachments_of_the_requested_stages_need_a_person(
    harness: Harness, params: dict[str, Any], marked: set[str]
) -> None:
    before = {
        "staged": StagedAttachmentStatus.STAGED,
        "decrypted": StagedAttachmentStatus.DECRYPTED,
    }
    harness.add(*(_attachment(name, status=s) for name, s in before.items()))

    harness.work(params, RuntimeError("disk full"))

    assert harness.statuses() == {
        name: "manual_review_needed" if name in marked else name for name in before
    }
