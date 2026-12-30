"""帳單處理執行的檔案鎖與 lease（ADR-0008）。"""

from __future__ import annotations

import asyncio
import errno
import os
import stat
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.pipeline import run_lock
from ccas.storage.models import (
    Base,
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)
from tests.conftest import build_test_settings
from tests.hang_guard import HANG_GUARD_SECONDS, wait_until

Factory = async_sessionmaker[AsyncSession]

_HOLDER_SCRIPT = """
import asyncio
import sys
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ccas.config import Settings
from ccas.pipeline import run_lock
from ccas.storage.models import PipelineRun, PipelineRunStatus


async def main(database: str, ready: str) -> None:
    url = f"sqlite+aiosqlite:///{database}"
    settings = Settings(_env_file=None, api_token="child-token", database_url=url)
    run_lock.get_settings = lambda: settings
    factory = async_sessionmaker(create_async_engine(url))
    async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
        async with factory() as session:
            session.add(
                PipelineRun(
                    id="child-run",
                    job_id="child-run",
                    status=PipelineRunStatus.RUNNING,
                    triggered_by="cli",
                    params={},
                    stage_summary=[],
                )
            )
            await session.commit()
        Path(ready).touch()
        await asyncio.sleep(3600)


asyncio.run(main(sys.argv[1], sys.argv[2]))
"""


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "lock.db"
    settings = build_test_settings(database_url=f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(run_lock, "get_settings", lambda: settings)
    return path


@pytest.fixture
async def factory(database: Path) -> AsyncIterator[Factory]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _add_run(factory: Factory, run_id: str, status: PipelineRunStatus) -> None:
    async with factory() as session:
        session.add(
            PipelineRun(
                id=run_id,
                job_id=run_id,
                status=status,
                triggered_by="api",
                params={},
                stage_summary=[],
            )
        )
        await session.commit()


async def _get_run(factory: Factory, run_id: str) -> PipelineRun:
    async with factory() as session:
        return await session.get_one(PipelineRun, run_id)


def test_lock_file_sits_next_to_the_database(tmp_path: Path) -> None:
    settings = build_test_settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/ccas.db"
    )

    assert run_lock.pipeline_lock_path(settings) == tmp_path / "pipeline-run.lock"


@pytest.mark.parametrize("url", ["sqlite+aiosqlite://", "sqlite+aiosqlite:///:memory:"])
def test_lock_path_requires_a_database_file(url: str) -> None:
    settings = build_test_settings(database_url=url)

    with pytest.raises(ValueError, match="database file"):
        run_lock.pipeline_lock_path(settings)


def test_lease_cannot_be_constructed_directly() -> None:
    with pytest.raises(TypeError, match="hold_pipeline_lock"):
        run_lock.PipelineRunLease(object())


async def test_lease_is_only_valid_while_the_lock_is_held(factory: Factory) -> None:
    async with run_lock.hold_pipeline_lock(factory, wait_seconds=0) as lease:
        lease.require_held()
        assert run_lock.is_pipeline_lock_held() is True

    assert run_lock.is_pipeline_lock_held() is False
    with pytest.raises(RuntimeError, match="hold_pipeline_lock"):
        lease.require_held()


def test_probe_without_lock_file_is_not_held_and_creates_nothing(
    database: Path,
) -> None:
    assert run_lock.is_pipeline_lock_held() is False
    assert not database.with_name("pipeline-run.lock").exists()


async def test_lock_file_is_private(database: Path, factory: Factory) -> None:
    async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
        mode = database.with_name("pipeline-run.lock").stat().st_mode

    assert stat.S_IMODE(mode) == 0o600


async def test_second_holder_is_refused_with_the_running_run_id(
    factory: Factory,
) -> None:
    async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
        await _add_run(factory, "first", PipelineRunStatus.RUNNING)
        with pytest.raises(run_lock.PipelineAlreadyRunningError) as caught:
            async with run_lock.hold_pipeline_lock(factory, wait_seconds=0.05):
                pytest.fail("the lock was given twice")

    assert caught.value.run_id == "first"


async def test_refusal_without_a_running_row_has_no_run_id(factory: Factory) -> None:
    async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
        with pytest.raises(run_lock.PipelineAlreadyRunningError) as caught:
            async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
                pytest.fail("the lock was given twice")

    assert caught.value.run_id is None


async def test_waiter_gets_the_lock_after_the_holder_releases(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = asyncio.Event()
    real_sleep = asyncio.sleep

    async def _sleep(seconds: float) -> None:
        waiting.set()
        await real_sleep(0.01)

    async def _wait_for_lock() -> bool:
        async with run_lock.hold_pipeline_lock(
            factory, wait_seconds=HANG_GUARD_SECONDS
        ) as lease:
            lease.require_held()
            return True

    async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
        monkeypatch.setattr(run_lock.asyncio, "sleep", _sleep)
        waiter = asyncio.create_task(_wait_for_lock())
        await asyncio.wait_for(waiting.wait(), HANG_GUARD_SECONDS)
        assert not waiter.done()

    assert await asyncio.wait_for(waiter, HANG_GUARD_SECONDS) is True


@pytest.mark.parametrize("error", [RuntimeError("boom"), asyncio.CancelledError()])
async def test_lock_is_released_when_the_body_fails(
    factory: Factory, error: BaseException
) -> None:
    with pytest.raises(type(error)):
        async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
            raise error

    assert run_lock.is_pipeline_lock_held() is False


async def test_lock_is_released_when_the_clean_up_fails(database: Path) -> None:
    def _broken_factory() -> AsyncSession:
        raise RuntimeError("database gone")

    with pytest.raises(RuntimeError, match="database gone"):
        async with run_lock.hold_pipeline_lock(_broken_factory, wait_seconds=0):
            pytest.fail("yielded although the clean-up failed")

    assert run_lock.is_pipeline_lock_held() is False


async def test_other_lock_errors_are_not_reported_as_running(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _flock(fd: int, operation: int) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(run_lock.fcntl, "flock", _flock)

    with pytest.raises(OSError, match="no locks available"):
        async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
            pytest.fail("yielded without the lock")


async def test_acquiring_closes_left_over_running_rows_only(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    await _add_run(factory, "left-over", PipelineRunStatus.RUNNING)
    await _add_run(factory, "waiting", PipelineRunStatus.QUEUED)

    with caplog.at_level("WARNING", logger="ccas.pipeline.run_lock"):
        async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
            left_over = await _get_run(factory, "left-over")
            waiting = await _get_run(factory, "waiting")

    assert left_over.status == PipelineRunStatus.FAILED
    assert left_over.terminal_reason == PipelineRunTerminalReason.INTERRUPTED
    assert left_over.completed_at is not None
    assert left_over.error_message is not None
    assert "中斷" in left_over.error_message
    assert waiting.status == PipelineRunStatus.QUEUED
    assert "left-over" in caplog.text


async def test_lock_of_a_killed_process_is_free_and_its_run_is_closed(
    tmp_path: Path, database: Path, factory: Factory
) -> None:
    script = tmp_path / "holder.py"
    script.write_text(_HOLDER_SCRIPT, encoding="utf-8")
    ready = tmp_path / "ready"
    child = subprocess.Popen(
        [sys.executable, "-P", str(script), str(database), str(ready)],
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", "")},
    )
    try:
        await asyncio.to_thread(
            wait_until,
            lambda: ready.exists() or child.poll() is not None,
            "start of the lock holder",
        )
        assert child.poll() is None, "the lock holder exited"
        assert run_lock.is_pipeline_lock_held() is True
        with pytest.raises(run_lock.PipelineAlreadyRunningError) as caught:
            async with run_lock.hold_pipeline_lock(factory, wait_seconds=0.05):
                pytest.fail("the lock was given while another process held it")
        assert caught.value.run_id == "child-run"
    finally:
        child.kill()
        child.wait(timeout=HANG_GUARD_SECONDS)

    assert run_lock.is_pipeline_lock_held() is False
    async with run_lock.hold_pipeline_lock(factory, wait_seconds=0):
        run = await _get_run(factory, "child-run")
    assert run.status == PipelineRunStatus.FAILED
    assert run.terminal_reason == PipelineRunTerminalReason.INTERRUPTED
