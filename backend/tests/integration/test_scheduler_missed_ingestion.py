"""Integration tests for missed daily ingestion detection and catch-up (#339)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from ccas.pipeline.run_lock import hold_pipeline_lock
from ccas.scheduler.__main__ import _on_job_missed
from ccas.scheduler.missed import detect_and_record, run_missed_ingestion_check
from ccas.services.pipeline import list_pipeline_runs, pipeline_status
from ccas.storage.models import (
    Base,
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)
from tests.conftest import build_test_settings
from tests.hang_guard import HANG_GUARD_SECONDS

_TW_TZ = timezone(timedelta(hours=8))
_NOW = datetime(2026, 12, 30, 10, 0, tzinfo=_TW_TZ)
_SLOT = datetime(2026, 12, 30, 0, 0, tzinfo=_TW_TZ)
_SLOT_UTC = _SLOT.astimezone(UTC)
_TWO_DAYS_AGO_UTC = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)


class _EngineDisposalProbe:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.dispose_calls = 0

    async def dispose(self) -> None:
        self.dispose_calls += 1
        await self.engine.dispose()


@dataclass
class _SchedulerDatabase:
    session_factory: async_sessionmaker[AsyncSession]
    disposal_probe: _EngineDisposalProbe


@pytest.fixture
async def _scheduler_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_SchedulerDatabase]:
    database_path = tmp_path / "scheduler-missed.sqlite3"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{database_path}", poolclass=NullPool
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    disposal_probe = _EngineDisposalProbe(engine)
    monkeypatch.setattr(
        "ccas.storage.database.get_session_factory", lambda: session_factory
    )
    monkeypatch.setattr("ccas.storage.database.get_engine", lambda: disposal_probe)
    yield _SchedulerDatabase(session_factory, disposal_probe)
    await engine.dispose()


def _mock_scheduler_queue(
    monkeypatch: pytest.MonkeyPatch,
    *,
    job_id: str,
    enqueue_error: Exception | None = None,
) -> tuple[MagicMock, MagicMock, MagicMock]:
    queue = MagicMock()
    if enqueue_error is None:
        queue.enqueue.return_value = SimpleNamespace(id=job_id)
    else:
        queue.enqueue.side_effect = enqueue_error

    redis_client = MagicMock()
    from_url = MagicMock(return_value=redis_client)

    monkeypatch.setattr(
        "ccas.scheduler.jobs.get_settings",
        lambda: build_test_settings(redis_url="redis://test.invalid/0"),
    )
    monkeypatch.setattr("ccas.scheduler.jobs.Redis.from_url", from_url)
    monkeypatch.setattr("ccas.scheduler.jobs.Queue", lambda **_kwargs: queue)
    return queue, redis_client, from_url


async def _seed_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: str,
    triggered_by: str,
    status: PipelineRunStatus,
    created_at: datetime,
    terminal_reason: PipelineRunTerminalReason | None = None,
) -> None:
    async with session_factory() as session:
        session.add(
            PipelineRun(
                id=run_id,
                job_id=run_id,
                status=status,
                terminal_reason=terminal_reason,
                triggered_by=triggered_by,
                params={},
                stage_summary=[],
                created_at=created_at,
                completed_at=created_at,
            )
        )
        await session.commit()


async def _saved_runs(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[PipelineRun]:
    async with session_factory() as session:
        result = await session.execute(select(PipelineRun))
        return list(result.scalars().all())


async def test_missed_slot_is_recorded_as_a_failed_scheduler_run(
    _scheduler_database: _SchedulerDatabase,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )

    async with _scheduler_database.session_factory() as session:
        missed = await detect_and_record(session, now=_NOW, catch_up_enabled=False)

    assert missed is not None
    assert missed.slot == _SLOT
    assert missed.catch_up is False

    runs = await _saved_runs(_scheduler_database.session_factory)
    created = next(r for r in runs if r.id == missed.run_id)
    assert created.status == PipelineRunStatus.FAILED
    assert created.terminal_reason == PipelineRunTerminalReason.MISSED_SCHEDULE
    assert created.triggered_by == "scheduler"
    assert created.error_message is not None
    assert _SLOT.isoformat() in created.error_message
    assert "2026-12-28T00:00:00Z" in created.error_message
    assert created.created_at == _SLOT_UTC.replace(tzinfo=None)
    assert created.completed_at == _NOW.astimezone(UTC).replace(tzinfo=None)


async def test_missed_record_is_visible_through_the_pipeline_run_list(
    _scheduler_database: _SchedulerDatabase,
    tmp_path: Path,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    settings = build_test_settings(
        master_key_path=tmp_path / "master.key",
        gmail_credentials_path=str(tmp_path / "credentials.json"),
        gmail_token_path=str(tmp_path / "token.json"),
    )

    async with _scheduler_database.session_factory() as session:
        missed = await detect_and_record(session, now=_NOW, catch_up_enabled=False)
        assert missed is not None
        page = await list_pipeline_runs(session)
        status_proj = await pipeline_status(session, settings=settings)

    assert any(r.id == missed.run_id for r in page.runs)
    assert status_proj.payload.data.error_message == (
        "Scheduled daily ingestion did not run at its scheduled time; "
        "trigger a pipeline run or enable catch-up."
    )


async def test_no_record_when_scheduler_already_ran_for_the_slot(
    _scheduler_database: _SchedulerDatabase,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="slot-run",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_SLOT_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )

    async with _scheduler_database.session_factory() as session:
        missed = await detect_and_record(session, now=_NOW, catch_up_enabled=True)

    assert missed is None
    runs = await _saved_runs(_scheduler_database.session_factory)
    assert [r.id for r in runs] == ["slot-run"]


async def test_no_record_on_a_database_without_scheduler_runs(
    _scheduler_database: _SchedulerDatabase,
) -> None:
    async with _scheduler_database.session_factory() as session:
        assert await detect_and_record(session, now=_NOW, catch_up_enabled=True) is None

    await _seed_run(
        _scheduler_database.session_factory,
        run_id="api-only",
        triggered_by="api",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )

    async with _scheduler_database.session_factory() as session:
        assert await detect_and_record(session, now=_NOW, catch_up_enabled=True) is None


async def test_second_start_does_not_record_or_catch_up_again(
    _scheduler_database: _SchedulerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    settings = build_test_settings(scheduler_catchup_missed_pipeline=True)
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue, _redis_client, _from_url = _mock_scheduler_queue(
        monkeypatch, job_id="catchup-job-1"
    )

    first = await asyncio.to_thread(run_missed_ingestion_check, _NOW)
    second = await asyncio.to_thread(run_missed_ingestion_check, _NOW)

    assert first is not None and first.catch_up is True
    assert second is None
    assert queue.enqueue.call_count == 1
    runs = await _saved_runs(_scheduler_database.session_factory)
    new_runs = [r for r in runs if r.id != "older-sched"]
    assert len(new_runs) == 2
    missed_runs = [
        r
        for r in new_runs
        if r.terminal_reason == PipelineRunTerminalReason.MISSED_SCHEDULE
    ]
    assert len(missed_runs) == 1
    assert _scheduler_database.disposal_probe.dispose_calls == 3


async def test_catch_up_disabled_by_default_creates_no_pipeline_run(
    _scheduler_database: _SchedulerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    settings = build_test_settings()
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue, _redis_client, _from_url = _mock_scheduler_queue(
        monkeypatch, job_id="unused-job"
    )

    missed = await asyncio.to_thread(run_missed_ingestion_check, _NOW)

    assert missed is not None and missed.catch_up is False
    queue.enqueue.assert_not_called()
    runs = await _saved_runs(_scheduler_database.session_factory)
    new_runs = [r for r in runs if r.id != "older-sched"]
    assert len(new_runs) == 1
    assert new_runs[0].terminal_reason == PipelineRunTerminalReason.MISSED_SCHEDULE
    assert _scheduler_database.disposal_probe.dispose_calls == 1


async def test_catch_up_enabled_creates_exactly_one_pipeline_run(
    _scheduler_database: _SchedulerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    settings = build_test_settings(scheduler_catchup_missed_pipeline=True)
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue, _redis_client, _from_url = _mock_scheduler_queue(
        monkeypatch, job_id="catchup-job-1"
    )

    missed = await asyncio.to_thread(run_missed_ingestion_check, _NOW)

    assert missed is not None and missed.catch_up is True
    queue.enqueue.assert_called_once()
    runs = await _saved_runs(_scheduler_database.session_factory)
    catchup_runs = [
        r
        for r in runs
        if r.id != "older-sched"
        and r.terminal_reason != PipelineRunTerminalReason.MISSED_SCHEDULE
    ]
    assert len(catchup_runs) == 1
    assert catchup_runs[0].triggered_by == "scheduler"
    assert catchup_runs[0].params == {}


async def test_catch_up_skipped_when_a_run_already_exists_since_the_slot(
    _scheduler_database: _SchedulerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="api-since-slot",
        triggered_by="api",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_SLOT_UTC + timedelta(minutes=10),
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    settings = build_test_settings(scheduler_catchup_missed_pipeline=True)
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue, _redis_client, _from_url = _mock_scheduler_queue(
        monkeypatch, job_id="unused-job"
    )

    missed = await asyncio.to_thread(run_missed_ingestion_check, _NOW)

    assert missed is not None and missed.catch_up is False
    queue.enqueue.assert_not_called()
    runs = await _saved_runs(_scheduler_database.session_factory)
    assert any(r.id == missed.run_id for r in runs)


async def test_catch_up_enqueue_failure_leaves_one_failed_run(
    _scheduler_database: _SchedulerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    settings = build_test_settings(scheduler_catchup_missed_pipeline=True)
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue_error = RedisError("redis down")
    _mock_scheduler_queue(monkeypatch, job_id="unused-job", enqueue_error=queue_error)

    with pytest.raises(RedisError) as raised:
        await asyncio.to_thread(run_missed_ingestion_check, _NOW)

    assert raised.value is queue_error
    runs = await _saved_runs(_scheduler_database.session_factory)
    catchup_runs = [
        r
        for r in runs
        if r.id != "older-sched"
        and r.terminal_reason != PipelineRunTerminalReason.MISSED_SCHEDULE
    ]
    assert len(catchup_runs) == 1
    assert catchup_runs[0].terminal_reason == PipelineRunTerminalReason.ENQUEUE_FAILURE
    assert _scheduler_database.disposal_probe.dispose_calls == 2


async def test_missed_record_after_three_days_down_names_last_non_missed_run(
    _scheduler_database: _SchedulerDatabase,
    caplog: pytest.LogCaptureFixture,
) -> None:
    real_run_at = datetime(2026, 12, 26, 0, 0, tzinfo=UTC)
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="real-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=real_run_at,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    first_check_now = datetime(2026, 12, 27, 10, 0, tzinfo=_TW_TZ)

    async with _scheduler_database.session_factory() as session:
        first_missed = await detect_and_record(
            session, now=first_check_now, catch_up_enabled=False
        )
        assert first_missed is not None

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ccas.scheduler.missed"):
        async with _scheduler_database.session_factory() as session:
            second_missed = await detect_and_record(
                session, now=_NOW, catch_up_enabled=False
            )

    assert second_missed is not None
    runs = await _saved_runs(_scheduler_database.session_factory)
    created = next(r for r in runs if r.id == second_missed.run_id)
    assert created.error_message is not None
    assert "Last scheduler-triggered run: 2026-12-26T00:00:00Z." in (
        created.error_message
    )
    assert "2026-12-26T16:00:00Z" not in created.error_message
    warnings = [
        rec.getMessage()
        for rec in caplog.records
        if "Scheduler missed daily ingestion" in rec.getMessage()
    ]
    assert len(warnings) == 1
    assert "last_scheduler_run=2026-12-26T00:00:00Z" in warnings[0]


async def test_missed_record_uses_none_when_only_earlier_missed_row_exists(
    _scheduler_database: _SchedulerDatabase,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="earlier-missed",
        triggered_by="scheduler",
        status=PipelineRunStatus.FAILED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.MISSED_SCHEDULE,
    )

    async with _scheduler_database.session_factory() as session:
        missed = await detect_and_record(session, now=_NOW, catch_up_enabled=False)

    assert missed is not None
    runs = await _saved_runs(_scheduler_database.session_factory)
    created = next(r for r in runs if r.id == missed.run_id)
    assert created.error_message is not None
    assert "Last scheduler-triggered run: none." in created.error_message


async def test_missed_record_does_not_hide_newer_running_run_from_pipeline_status(
    _scheduler_database: _SchedulerDatabase,
    tmp_path: Path,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    settings = build_test_settings(
        master_key_path=tmp_path / "master.key",
        gmail_credentials_path=str(tmp_path / "credentials.json"),
        gmail_token_path=str(tmp_path / "token.json"),
    )

    async with hold_pipeline_lock(_scheduler_database.session_factory, wait_seconds=0):
        await _seed_run(
            _scheduler_database.session_factory,
            run_id="newer-running",
            triggered_by="api",
            status=PipelineRunStatus.RUNNING,
            created_at=_SLOT_UTC + timedelta(minutes=10),
        )
        async with _scheduler_database.session_factory() as session:
            missed = await detect_and_record(session, now=_NOW, catch_up_enabled=True)
            assert missed is not None
            assert missed.catch_up is False
            status_proj = await pipeline_status(session, settings=settings)

    assert status_proj.payload.data.id == "newer-running"
    assert status_proj.payload.data.status == "running"


@pytest.mark.parametrize(
    "blocking_status",
    [PipelineRunStatus.QUEUED, PipelineRunStatus.RUNNING],
    ids=["queued", "running"],
)
async def test_catch_up_skipped_for_queued_and_running_runs_since_slot(
    _scheduler_database: _SchedulerDatabase,
    monkeypatch: pytest.MonkeyPatch,
    blocking_status: PipelineRunStatus,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    settings = build_test_settings(scheduler_catchup_missed_pipeline=True)
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue, _redis_client, _from_url = _mock_scheduler_queue(
        monkeypatch, job_id="unused-job"
    )
    # A RUNNING row means a live run only while its process holds the lock.
    live_run = (
        hold_pipeline_lock(_scheduler_database.session_factory, wait_seconds=0)
        if blocking_status == PipelineRunStatus.RUNNING
        else contextlib.nullcontext()
    )

    async with live_run:
        await _seed_run(
            _scheduler_database.session_factory,
            run_id="blocking-run",
            triggered_by="api",
            status=blocking_status,
            created_at=_SLOT_UTC + timedelta(minutes=5),
        )
        missed = await asyncio.to_thread(run_missed_ingestion_check, _NOW)

    assert missed is not None and missed.catch_up is False
    queue.enqueue.assert_not_called()
    assert _scheduler_database.disposal_probe.dispose_calls == 1


async def test_catch_up_runs_over_a_running_row_left_by_a_killed_process(
    _scheduler_database: _SchedulerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="left-over",
        triggered_by="api",
        status=PipelineRunStatus.RUNNING,
        created_at=_SLOT_UTC + timedelta(minutes=5),
    )
    settings = build_test_settings(scheduler_catchup_missed_pipeline=True)
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue, _redis_client, _from_url = _mock_scheduler_queue(
        monkeypatch, job_id="catchup-after-kill"
    )

    missed = await asyncio.to_thread(run_missed_ingestion_check, _NOW)

    assert missed is not None and missed.catch_up is True
    queue.enqueue.assert_called_once()


async def test_catch_up_runs_when_only_failed_run_exists_since_slot(
    _scheduler_database: _SchedulerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="failed-since-slot",
        triggered_by="api",
        status=PipelineRunStatus.FAILED,
        created_at=_SLOT_UTC + timedelta(minutes=5),
        terminal_reason=PipelineRunTerminalReason.STAGE_FAILURE,
    )
    settings = build_test_settings(scheduler_catchup_missed_pipeline=True)
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue, _redis_client, _from_url = _mock_scheduler_queue(
        monkeypatch, job_id="catchup-after-fail"
    )

    missed = await asyncio.to_thread(run_missed_ingestion_check, _NOW)

    assert missed is not None and missed.catch_up is True
    queue.enqueue.assert_called_once()
    assert _scheduler_database.disposal_probe.dispose_calls == 2


async def test_second_check_with_catch_up_disabled_does_not_record_again(
    _scheduler_database: _SchedulerDatabase,
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
        terminal_reason=PipelineRunTerminalReason.SUCCEEDED,
    )

    async with _scheduler_database.session_factory() as session:
        first = await detect_and_record(session, now=_NOW, catch_up_enabled=False)
    async with _scheduler_database.session_factory() as session:
        second = await detect_and_record(session, now=_NOW, catch_up_enabled=False)

    assert first is not None
    assert second is None
    runs = await _saved_runs(_scheduler_database.session_factory)
    missed_runs = [
        r
        for r in runs
        if r.terminal_reason == PipelineRunTerminalReason.MISSED_SCHEDULE
    ]
    assert len(missed_runs) == 1


@pytest.mark.parametrize("has_earlier_run", [True, False])
async def test_slot_missed_by_a_running_scheduler_is_recorded_once(
    _scheduler_database: _SchedulerDatabase, has_earlier_run: bool
) -> None:
    if has_earlier_run:
        await _seed_run(
            _scheduler_database.session_factory,
            run_id="older-sched",
            triggered_by="scheduler",
            status=PipelineRunStatus.SUCCEEDED,
            created_at=_TWO_DAYS_AGO_UTC,
        )
    results = []
    # The live event first, then the startup check after a restart.
    for missed_slot in (_SLOT, None):
        async with _scheduler_database.session_factory() as session:
            results.append(
                await detect_and_record(
                    session, now=_NOW, catch_up_enabled=True, missed_slot=missed_slot
                )
            )

    assert results[0] is not None and results[0].catch_up is True
    assert results[1] is None
    runs = await _saved_runs(_scheduler_database.session_factory)
    [missed] = [
        r
        for r in runs
        if r.terminal_reason == PipelineRunTerminalReason.MISSED_SCHEDULE
    ]
    assert missed.created_at.replace(tzinfo=UTC) == _SLOT_UTC
    assert missed.error_message is not None
    assert "the scheduler could not start it in time" in missed.error_message


async def test_two_schedulers_detecting_at_once_record_and_catch_up_once(
    _scheduler_database: _SchedulerDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_run(
        _scheduler_database.session_factory,
        run_id="older-sched",
        triggered_by="scheduler",
        status=PipelineRunStatus.SUCCEEDED,
        created_at=_TWO_DAYS_AGO_UTC,
    )
    # Both finish every query before either commits.
    barrier = asyncio.Barrier(2)
    real_commit = AsyncSession.commit

    async def commit_together(self: AsyncSession) -> None:
        await barrier.wait()
        await real_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", commit_together)

    async def detect():
        async with _scheduler_database.session_factory() as session:
            return await detect_and_record(session, now=_NOW, catch_up_enabled=True)

    results = await asyncio.wait_for(
        asyncio.gather(detect(), detect()), HANG_GUARD_SECONDS
    )

    assert [r.catch_up for r in results if r is not None] == [True]
    runs = await _saved_runs(_scheduler_database.session_factory)
    assert len(runs) == 2


async def test_missed_event_without_history_is_recorded_and_caught_up(
    _scheduler_database: _SchedulerDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = build_test_settings(scheduler_catchup_missed_pipeline=True)
    monkeypatch.setattr("ccas.scheduler.missed.get_settings", lambda: settings)
    queue, _redis_client, _from_url = _mock_scheduler_queue(
        monkeypatch, job_id="catchup-job-1"
    )
    event = MagicMock(job_id="daily_pipeline", scheduled_run_time=_SLOT)

    await asyncio.to_thread(_on_job_missed, event)

    queue.enqueue.assert_called_once()
    runs = await _saved_runs(_scheduler_database.session_factory)
    [missed] = [
        r
        for r in runs
        if r.terminal_reason == PipelineRunTerminalReason.MISSED_SCHEDULE
    ]
    assert missed.created_at.replace(tzinfo=UTC) == _SLOT_UTC
    assert "could not start it in time" in (missed.error_message or "")
