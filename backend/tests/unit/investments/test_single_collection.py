"""同一時間最多一個券商對帳單收取（ADR-0008）。"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner
from rq.timeouts import JobTimeoutException
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.cli import cli
from ccas.config import Settings
from ccas.investments.collector import CollectionResult, collect_broker_statements
from ccas.investments.config import load_brokers_config
from ccas.investments.runs import (
    InvestmentRunInProgressError,
    create_queued_run,
    execute_investment_run,
)
from ccas.pipeline import run_lock as pipeline_lock
from ccas.scheduler.jobs import trigger_broker_collection_via_rq
from ccas.services.investments import retry_investment_statement
from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.storage.file_lock import is_file_lock_held
from ccas.storage.models import (
    Base,
    InvestmentRun,
    InvestmentStatement,
    InvestmentStatementStatus,
    PipelineRunStatus,
)
from tests.conftest import build_test_settings
from tests.hang_guard import HANG_GUARD_SECONDS, wait_until

Factory = async_sessionmaker[AsyncSession]

_LOCK_NAME = "broker-collection.lock"

# Takes the lock file directly, as any other process of the deployment would.
_HOLDER_SCRIPT = """
import fcntl
import os
import sys
import time
from pathlib import Path

fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
Path(sys.argv[2]).touch()
time.sleep(3600)
"""


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    config = tmp_path / "brokers.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "enabled": True,
                "lookback_days": 120,
                "sources": [
                    {
                        "source_code": "YUANTA_SEC_MONTHLY",
                        "enabled": True,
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
    return build_test_settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'ccas.db'}",
        brokers_config_path=config,
        master_key_path=tmp_path / "master.key",
    )


@pytest.fixture
async def factory(settings: Settings) -> AsyncIterator[Factory]:
    engine = create_async_engine(settings.database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@contextmanager
def _other_process_holds_lock(tmp_path: Path) -> Iterator[subprocess.Popen[bytes]]:
    script = tmp_path / "holder.py"
    script.write_text(_HOLDER_SCRIPT, encoding="utf-8")
    ready = tmp_path / "ready"
    child = subprocess.Popen(
        [sys.executable, "-I", str(script), str(tmp_path / _LOCK_NAME), str(ready)],
        cwd=tmp_path,
    )
    try:
        wait_until(
            lambda: ready.exists() or child.poll() is not None, "start of lock holder"
        )
        assert child.poll() is None, "the lock holder exited"
        yield child
    finally:
        child.kill()
        child.wait(timeout=HANG_GUARD_SECONDS)


@contextmanager
def _lock_taken(tmp_path: Path) -> Iterator[None]:
    fd = os.open(tmp_path / _LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _row(
    run_id: str,
    status: PipelineRunStatus,
    *,
    age: timedelta = timedelta(),
) -> InvestmentRun:
    created = datetime.now(UTC) - age
    return InvestmentRun(
        id=run_id,
        job_id=run_id,
        status=status,
        triggered_by="scheduler",
        params={},
        source_summary=[],
        created_at=created,
        started_at=created if status == PipelineRunStatus.RUNNING else None,
    )


async def _add(factory: Factory, *rows: InvestmentRun) -> None:
    async with factory() as session:
        session.add_all(rows)
        await session.commit()


async def _runs(factory: Factory) -> dict[str, InvestmentRun]:
    async with factory() as session:
        return {
            run.id: run for run in (await session.scalars(select(InvestmentRun))).all()
        }


async def _empty_collector(*_args: Any, **_kwargs: Any) -> CollectionResult:
    return CollectionResult(source_summary=[])


async def _forbidden_collector(*_args: Any, **_kwargs: Any) -> CollectionResult:
    raise AssertionError("the collector must not run")


async def test_only_one_of_two_simultaneous_creators_wins(
    settings: Settings, factory: Factory
) -> None:
    other = create_async_engine(settings.database_url)
    other_factory = async_sessionmaker(other, expire_on_commit=False)
    arrived = [asyncio.Event(), asyncio.Event()]

    async def _create(make: Factory, me: int) -> InvestmentRun:
        async with make() as session:
            commit = session.commit

            async def _commit_after_the_other_checked() -> None:
                arrived[me].set()
                # Without a database lock both get here before either commits;
                # with one the other is still waiting, so give up on it.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(arrived[1 - me].wait(), 0.5)
                await commit()

            session.commit = _commit_after_the_other_checked  # pyright: ignore[reportAttributeAccessIssue]
            return await create_queued_run(session, triggered_by="cli", params={})

    try:
        results = await asyncio.gather(
            _create(factory, 0), _create(other_factory, 1), return_exceptions=True
        )
    finally:
        await other.dispose()

    assert sorted(type(r).__name__ for r in results) == [
        "InvestmentRun",
        "InvestmentRunInProgressError",
    ]
    assert len(await _runs(factory)) == 1


async def test_inline_run_is_refused_without_a_row_while_another_process_collects(
    tmp_path: Path, settings: Settings, factory: Factory
) -> None:
    with _other_process_holds_lock(tmp_path):
        with pytest.raises(InvestmentRunInProgressError):
            await execute_investment_run(
                factory, settings, collector=_forbidden_collector
            )

    assert await _runs(factory) == {}


async def test_mcp_retry_is_refused_without_a_row_while_another_process_collects(
    tmp_path: Path, settings: Settings, factory: Factory
) -> None:
    async with factory() as session:
        statement = InvestmentStatement(
            source_code="YUANTA_SEC_MONTHLY",
            broker_code="YUANTA_SEC",
            document_type="monthly_statement",
            gmail_message_id="m-1",
            gmail_part_id="1",
            status=InvestmentStatementStatus.FAILED,
        )
        session.add(statement)
        await session.commit()

    with _other_process_holds_lock(tmp_path):
        with pytest.raises(AgentQueryError) as caught:
            await retry_investment_statement(
                factory,
                settings,
                statement_id=statement.id,
                confirm=True,
                collector=_forbidden_collector,
            )

    assert caught.value.kind == QueryErrorKind.INVESTMENT_RUN_ALREADY_RUNNING
    assert await _runs(factory) == {}


async def test_cli_is_refused_without_a_row_while_another_process_collects(
    tmp_path: Path, settings: Settings, factory: Factory
) -> None:
    def _invoke() -> Any:
        from ccas.storage.database import get_engine, get_session_factory

        with (
            patch("ccas.investments.cli.get_settings", return_value=settings),
            patch("ccas.config.get_settings", return_value=settings),
            patch("ccas.storage.database.get_settings", return_value=settings),
        ):
            get_engine.cache_clear()
            get_session_factory.cache_clear()
            try:
                return CliRunner().invoke(cli, ["collect-investments"])
            finally:
                get_engine.cache_clear()
                get_session_factory.cache_clear()

    with _other_process_holds_lock(tmp_path):
        result = await asyncio.to_thread(_invoke)

    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["code"] == "run_in_progress"
    assert await _runs(factory) == {}


async def test_lock_of_a_killed_process_is_free_and_its_run_is_closed(
    tmp_path: Path, settings: Settings, factory: Factory
) -> None:
    await _add(factory, _row("left-over", PipelineRunStatus.RUNNING))
    with _other_process_holds_lock(tmp_path) as child:
        child.kill()
        child.wait(timeout=HANG_GUARD_SECONDS)
        run = await execute_investment_run(
            factory, settings, collector=_empty_collector
        )

    assert run.status == PipelineRunStatus.SUCCEEDED
    left_over = (await _runs(factory))["left-over"]
    assert left_over.status == PipelineRunStatus.FAILED
    assert left_over.completed_at is not None
    assert "interrupted" in (left_over.error_message or "")


async def test_worker_waits_for_the_lock_and_then_runs(
    tmp_path: Path, settings: Settings, factory: Factory
) -> None:
    await _add(factory, _row("queued", PipelineRunStatus.QUEUED))
    with _lock_taken(tmp_path):
        task = asyncio.create_task(
            execute_investment_run(
                factory, settings, run_id="queued", collector=_empty_collector
            )
        )
        done, _ = await asyncio.wait({task}, timeout=0.2)
        assert not done
        assert (await _runs(factory))["queued"].status == PipelineRunStatus.QUEUED

    run = await asyncio.wait_for(task, HANG_GUARD_SECONDS)
    assert run.status == PipelineRunStatus.SUCCEEDED


async def test_worker_wait_timeout_marks_the_run_failed_and_returns(
    tmp_path: Path,
    settings: Settings,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ccas.investments import run_lock

    monkeypatch.setattr(run_lock, "WORKER_WAIT_SECONDS", 0.05)
    await _add(factory, _row("queued", PipelineRunStatus.QUEUED))
    with _lock_taken(tmp_path):
        run = await execute_investment_run(
            factory, settings, run_id="queued", collector=_forbidden_collector
        )

    assert run.status == PipelineRunStatus.FAILED
    assert run.completed_at is not None
    assert "waiting" in (run.error_message or "")


async def test_worker_stops_waiting_when_the_run_is_no_longer_queued(
    tmp_path: Path, settings: Settings, factory: Factory
) -> None:
    await _add(factory, _row("queued", PipelineRunStatus.QUEUED))
    with _lock_taken(tmp_path):
        task = asyncio.create_task(
            execute_investment_run(
                factory, settings, run_id="queued", collector=_forbidden_collector
            )
        )
        async with factory() as session:
            row = await session.get(InvestmentRun, "queued")
            assert row is not None
            row.status = PipelineRunStatus.FAILED
            row.error_message = "rejected at enqueue"
            await session.commit()
        run = await asyncio.wait_for(task, HANG_GUARD_SECONDS)

    assert run.status.value == "failed"
    assert run.error_message == "rejected at enqueue"


@pytest.mark.parametrize("interrupt", ["cancel", "rq_timeout"])
async def test_interrupted_while_waiting_marks_the_run_failed_and_propagates(
    tmp_path: Path,
    settings: Settings,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    interrupt: str,
) -> None:
    waiting = asyncio.Event()

    async def _still_queued(*_args: Any) -> bool:
        waiting.set()
        if interrupt == "rq_timeout":
            raise JobTimeoutException("job exceeded its timeout")
        return True

    monkeypatch.setattr("ccas.investments.runs._is_queued", _still_queued)
    expected: type[BaseException] = (
        asyncio.CancelledError if interrupt == "cancel" else JobTimeoutException
    )
    await _add(factory, _row("queued", PipelineRunStatus.QUEUED))

    with _lock_taken(tmp_path):
        task = asyncio.create_task(
            execute_investment_run(
                factory, settings, run_id="queued", collector=_forbidden_collector
            )
        )
        await asyncio.wait_for(waiting.wait(), HANG_GUARD_SECONDS)
        if interrupt == "cancel":
            task.cancel()
        with pytest.raises(expected):
            await asyncio.wait_for(task, HANG_GUARD_SECONDS)

    run = (await _runs(factory))["queued"]
    assert run.status == PipelineRunStatus.FAILED
    assert run.completed_at is not None
    assert expected.__name__ in (run.error_message or "")


async def test_failed_terminal_write_propagates_instead_of_returning_running(
    settings: Settings, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _broken_persist(*_args: Any, **_kwargs: Any) -> InvestmentRun:
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr("ccas.investments.runs._persist_terminal", _broken_persist)
    await _add(factory, _row("queued", PipelineRunStatus.QUEUED))

    with pytest.raises(OperationalError) as caught:
        await execute_investment_run(
            factory, settings, run_id="queued", collector=_empty_collector
        )

    # RQ stores the traceback: earlier errors may quote broker text.
    assert caught.value.__suppress_context__
    assert (await _runs(factory))["queued"].status == PipelineRunStatus.RUNNING


async def test_failure_to_close_left_over_runs_fails_the_run_and_frees_the_lock(
    tmp_path: Path,
    settings: Settings,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _broken_close(*_args: Any) -> None:
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    monkeypatch.setattr(
        "ccas.investments.run_lock._close_interrupted_runs", _broken_close
    )
    await _add(factory, _row("queued", PipelineRunStatus.QUEUED))

    run = await execute_investment_run(
        factory, settings, run_id="queued", collector=_forbidden_collector
    )

    assert run.status == PipelineRunStatus.FAILED
    assert "OperationalError" in (run.error_message or "")
    assert is_file_lock_held(tmp_path / _LOCK_NAME) is False


async def test_a_run_that_is_not_queued_is_not_executed(
    settings: Settings, factory: Factory
) -> None:
    rejected = _row("rejected", PipelineRunStatus.FAILED)
    rejected.error_message = "rejected at enqueue"
    await _add(factory, rejected)

    run = await execute_investment_run(
        factory, settings, run_id="rejected", collector=_forbidden_collector
    )

    # The worker serializes run.status.value.
    assert run.status.value == "failed"
    assert run.error_message == "rejected at enqueue"


async def test_broker_and_pipeline_locks_do_not_block_each_other(
    settings: Settings, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ccas.investments import run_lock

    monkeypatch.setattr(pipeline_lock, "get_settings", lambda: settings)
    async with pipeline_lock.hold_pipeline_lock(factory, wait_seconds=0):
        async with run_lock.hold_broker_lock(factory, wait_seconds=0):
            assert pipeline_lock.is_pipeline_lock_held() is True
    async with run_lock.hold_broker_lock(factory, wait_seconds=0):
        async with pipeline_lock.hold_pipeline_lock(factory, wait_seconds=0):
            pass


async def test_broker_lock_refuses_a_second_holder(factory: Factory) -> None:
    from ccas.investments import run_lock

    async with run_lock.hold_broker_lock(factory, wait_seconds=0):
        with pytest.raises(run_lock.BrokerCollectionRunningError):
            async with run_lock.hold_broker_lock(factory, wait_seconds=0.05):
                pytest.fail("two holders")


async def test_collector_refuses_a_pipeline_lease_and_a_released_lease(
    settings: Settings,
    factory: Factory,
    pipeline_lease: pipeline_lock.PipelineRunLease,
) -> None:
    from ccas.investments import run_lock

    config = load_brokers_config(settings)
    async with run_lock.hold_broker_lock(factory, wait_seconds=0) as lease:
        pass
    async with factory() as session:
        with pytest.raises(TypeError):
            await collect_broker_statements(
                session,
                settings,
                config,
                lease=pipeline_lease,  # pyright: ignore[reportArgumentType]
            )
        with pytest.raises(RuntimeError, match="released"):
            await collect_broker_statements(session, settings, config, lease=lease)
    with pytest.raises(TypeError):
        run_lock.BrokerCollectionLease(object())


def _schedule(settings: Settings, factory: Factory, queue: MagicMock) -> str | None:
    engine = factory.kw["bind"]
    with (
        patch("ccas.scheduler.jobs.get_settings", return_value=settings),
        patch("ccas.scheduler.jobs.Redis.from_url"),
        patch("ccas.scheduler.jobs.Queue", return_value=queue),
        patch("ccas.storage.database.get_session_factory", return_value=factory),
        patch("ccas.storage.database.get_engine", return_value=engine),
    ):
        return trigger_broker_collection_via_rq()


async def test_scheduler_enqueues_while_a_collection_is_only_running(
    settings: Settings, factory: Factory
) -> None:
    await _add(factory, _row("running", PipelineRunStatus.RUNNING))
    queue = MagicMock()
    queue.enqueue.return_value.id = "job-1"

    assert await asyncio.to_thread(_schedule, settings, factory, queue) == "job-1"
    assert queue.enqueue.call_args.kwargs["job_timeout"] == 50 * 60
    statuses = sorted(str(run.status) for run in (await _runs(factory)).values())
    assert statuses == ["queued", "running"]


async def test_enqueue_error_leaves_a_run_the_worker_already_has(
    settings: Settings, factory: Factory
) -> None:
    async def _claim(run_id: str) -> None:
        engine = create_async_engine(settings.database_url)
        async with async_sessionmaker(engine)() as session:
            row = await session.get(InvestmentRun, run_id)
            assert row is not None
            row.status = PipelineRunStatus.RUNNING
            await session.commit()
        await engine.dispose()

    def _accept_then_time_out(*_args: Any, **kwargs: Any) -> None:
        asyncio.run(_claim(kwargs["run_id"]))
        raise TimeoutError("reply lost")

    queue = MagicMock()
    queue.enqueue.side_effect = _accept_then_time_out

    job_id = await asyncio.to_thread(_schedule, settings, factory, queue)

    ((run_id, run),) = (await _runs(factory)).items()
    assert job_id == run_id
    assert run.status == PipelineRunStatus.RUNNING
    assert run.error_message is None
