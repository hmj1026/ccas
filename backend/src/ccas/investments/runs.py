"""Run lifecycle and concurrency control for broker statement collection."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import anyio
from google.auth.exceptions import RefreshError
from rq.timeouts import BaseTimeoutException
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ccas.config import Settings
from ccas.ingestor.auth import GmailAuthError
from ccas.ingestor.gmail_client import safe_error_label
from ccas.investments import run_lock
from ccas.investments.collector import (
    CollectionResult,
    collect_broker_statements,
)
from ccas.investments.config import BrokersConfigError, load_brokers_config
from ccas.storage.models import InvestmentRun, PipelineRunStatus

logger = logging.getLogger(__name__)

#: Age after which a QUEUED row's job is presumed lost. RQ counts its timeout from the
#: start of the job, not from enqueueing, so this is a guess; a wrong one only makes
#: two runs execute one after the other.
ACTIVE_QUEUED_WINDOW = timedelta(seconds=run_lock.BROKER_JOB_TIMEOUT_SECONDS)

CollectorFn = Callable[..., Awaitable[CollectionResult]]

_LOCK_TIMEOUT_MESSAGE = (
    "Broker collection gave up waiting for the previous run; nothing was collected."
)
# Their DEBUG output has PDF content, the request URL with the Gmail filter, and SQL
# parameters such as subjects.
_CONTENT_LOGGERS = ("pdfminer", "googleapiclient", "aiosqlite")


class InvestmentRunInProgressError(RuntimeError):
    """Another broker collection run is still active."""


class InvestmentRunNotFoundError(LookupError):
    """Referenced investment_runs row does not exist."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _has_queued_run(session: AsyncSession) -> bool:
    cutoff = _utcnow() - ACTIVE_QUEUED_WINDOW
    created = await session.scalars(
        select(InvestmentRun.created_at).where(
            InvestmentRun.status == PipelineRunStatus.QUEUED
        )
    )
    return any(_as_utc(value) >= cutoff for value in created)


async def _shielded[T](operation: Awaitable[T]) -> T:
    """Finish *operation* although the caller was cancelled.

    anyio cancels every further await in a cancelled scope, so without this a
    cancelled MCP call could never write the terminal status.
    """
    with anyio.CancelScope(shield=True):
        return await operation
    raise AssertionError("unreachable: only the outer scope is ever cancelled")


async def _begin_immediate(session: AsyncSession) -> None:
    """Take SQLite's write lock before reading; needs no open transaction."""
    await session.execute(text("BEGIN IMMEDIATE"))


async def create_queued_run(
    session: AsyncSession,
    *,
    triggered_by: str,
    params: dict[str, Any],
) -> InvestmentRun:
    """Create and commit a QUEUED run unless one is already waiting.

    A RUNNING run does not count: the broker lock, not this row, says whether a
    collection is under way, and a queued job waits for it. *session* must have
    no open transaction.
    """
    await _begin_immediate(session)
    try:
        if await _has_queued_run(session):
            raise InvestmentRunInProgressError(
                "Another broker collection run is already in progress."
            )
        # Not str(uuid4()): its hyphenated digit groups can look like a card number,
        # and the Agent payload check would then reject the finished run's result.
        run_id = uuid4().hex
        run = InvestmentRun(
            id=run_id,
            job_id=run_id,
            status=PipelineRunStatus.QUEUED,
            triggered_by=triggered_by,
            params=params,
            source_summary=[],
        )
        session.add(run)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return run


def _silence_content_loggers() -> None:
    for name in _CONTENT_LOGGERS:
        library_logger = logging.getLogger(name)
        if library_logger.level < logging.WARNING:
            library_logger.setLevel(logging.WARNING)


async def _persist_terminal(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    status: PipelineRunStatus,
    source_summary: list[dict[str, Any]] | None = None,
    error_message: str | None = None,
    session: AsyncSession | None = None,
) -> InvestmentRun:
    """Persist a terminal status in a fresh session even after a failed transaction."""
    if session is not None:
        try:
            await session.rollback()
        except Exception as exc:
            logger.warning(
                "Session rollback before terminal persist failed (%s)",
                safe_error_label(exc),
            )
    completed_at = _utcnow()
    async with session_factory() as fresh:
        run = await fresh.get(InvestmentRun, run_id)
        if run is None:
            raise InvestmentRunNotFoundError(f"InvestmentRun not found: {run_id}")
        run.status = status
        if source_summary is not None:
            run.source_summary = source_summary
        run.error_message = error_message
        run.completed_at = completed_at
        await fresh.commit()
        return run


async def mark_run_failed(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    error_message: str,
    source_summary: list[dict[str, Any]] | None = None,
    session: AsyncSession | None = None,
) -> InvestmentRun:
    """Record a FAILED terminal state safely after any transaction error."""
    return await _shielded(
        _persist_terminal(
            session_factory,
            run_id,
            status=PipelineRunStatus.FAILED,
            source_summary=source_summary,
            error_message=error_message,
            session=session,
        )
    )


async def mark_queued_run_failed(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    error_message: str,
) -> bool:
    """Mark the run FAILED only while it is still QUEUED; report whether it was."""

    async def _write() -> bool:
        async with session_factory() as session:
            rejected = await session.scalar(
                update(InvestmentRun)
                .where(
                    InvestmentRun.id == run_id,
                    InvestmentRun.status == PipelineRunStatus.QUEUED,
                )
                .values(
                    status=PipelineRunStatus.FAILED,
                    error_message=error_message,
                    completed_at=_utcnow(),
                )
                .returning(InvestmentRun.id)
            )
            await session.commit()
            return rejected is not None

    return await _shielded(_write())


async def _get_run(
    session_factory: async_sessionmaker[AsyncSession], run_id: str
) -> InvestmentRun:
    async with session_factory() as session:
        run = await session.get(InvestmentRun, run_id)
    if run is None:
        raise InvestmentRunNotFoundError(f"InvestmentRun not found: {run_id}")
    # A loaded row carries the column's plain string; callers read ``.value``.
    run.status = PipelineRunStatus(run.status)
    return run


async def _is_queued(
    session_factory: async_sessionmaker[AsyncSession], run_id: str
) -> bool:
    async with session_factory() as session:
        status = await session.scalar(
            select(InvestmentRun.status).where(InvestmentRun.id == run_id)
        )
    return status == PipelineRunStatus.QUEUED


async def _claim(session: AsyncSession, run_id: str) -> bool:
    """Move the run from QUEUED to RUNNING; False when it is not QUEUED any more."""
    claimed = await session.scalar(
        update(InvestmentRun)
        .where(
            InvestmentRun.id == run_id,
            InvestmentRun.status == PipelineRunStatus.QUEUED,
        )
        .values(status=PipelineRunStatus.RUNNING, started_at=_utcnow())
        .returning(InvestmentRun.id)
    )
    await session.commit()
    return claimed is not None


async def execute_investment_run(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    run_id: str | None = None,
    triggered_by: str = "cli",
    source_code: str | None = None,
    statement_id: int | None = None,
    force: bool = False,
    year: int | None = None,
    month: int | None = None,
    collector: CollectorFn | None = None,
    gmail_service: Any = None,
) -> InvestmentRun:
    """Execute a broker collection run while holding the broker lock.

    With *run_id* (the worker) the queued run waits for the lock; a run that is no
    longer QUEUED is returned as it is. Without it (CLI, MCP) the run is created
    once the lock is held.

    Raises:
        InvestmentRunInProgressError: No *run_id* and another collection is active.
        InvestmentRunNotFoundError: *run_id* does not exist.
    """
    _silence_content_loggers()
    options: dict[str, Any] = {
        "source_code": source_code,
        "statement_id": statement_id,
        "force": force,
        "year": year,
        "month": month,
        "gmail_service": gmail_service,
    }
    run_collector = collector or collect_broker_statements

    if run_id is None:
        params = {
            key: options[key]
            for key in ("source_code", "statement_id", "year", "month")
            if options[key] is not None
        }
        if force:
            params["force"] = True
        try:
            async with run_lock.hold_broker_lock(
                session_factory, wait_seconds=run_lock.SHORT_WAIT_SECONDS
            ) as lease:
                async with session_factory() as session:
                    row = await _shielded(
                        create_queued_run(
                            session, triggered_by=triggered_by, params=params
                        )
                    )
                    return await _run_locked(
                        session,
                        session_factory,
                        settings,
                        row.id,
                        lease,
                        run_collector,
                        options,
                    )
        except run_lock.BrokerCollectionRunningError:
            raise InvestmentRunInProgressError(
                "Another broker collection run is already in progress."
            ) from None

    try:
        async with run_lock.hold_broker_lock(
            session_factory,
            wait_seconds=run_lock.WORKER_WAIT_SECONDS,
            keep_waiting=lambda: _is_queued(session_factory, run_id),
        ) as lease:
            async with session_factory() as session:
                return await _run_locked(
                    session,
                    session_factory,
                    settings,
                    run_id,
                    lease,
                    run_collector,
                    options,
                )
    except run_lock.BrokerCollectionRunningError:
        # Returns normally: the run was rejected meanwhile, or the wait ran out.
        if await mark_queued_run_failed(
            session_factory, run_id, error_message=_LOCK_TIMEOUT_MESSAGE
        ):
            logger.error("Broker collection run %s gave up waiting", run_id)
        return await _get_run(session_factory, run_id)
    except InvestmentRunNotFoundError:
        raise
    except (BaseTimeoutException, asyncio.CancelledError) as exc:
        await mark_queued_run_failed(
            session_factory,
            run_id,
            error_message=f"Broker collection failed ({safe_error_label(exc)})",
        )
        raise
    except Exception as exc:
        label = safe_error_label(exc)
        logger.error("Broker collection run failed (%s)", label)
        # ``from None`` below: RQ stores the traceback, and earlier errors in the
        # chain may quote broker text.
        try:
            await mark_queued_run_failed(
                session_factory,
                run_id,
                error_message=f"Broker collection failed ({label})",
            )
            run = await _get_run(session_factory, run_id)
        except InvestmentRunNotFoundError:
            raise
        except Exception as write_exc:
            logger.error(
                "Could not record the broker collection failure (%s)",
                safe_error_label(write_exc),
            )
            raise exc from None
        if run.status == PipelineRunStatus.RUNNING:
            # No terminal status could be written: RQ must not record success.
            raise exc from None
        return run


async def _run_locked(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    run_id: str,
    lease: run_lock.BrokerCollectionLease,
    run_collector: CollectorFn,
    options: dict[str, Any],
) -> InvestmentRun:
    """Claim and execute one run, guaranteeing a terminal status."""
    partial_summary: list[dict[str, Any]] = []
    try:
        if await session.get(InvestmentRun, run_id) is None:
            raise InvestmentRunNotFoundError(f"InvestmentRun not found: {run_id}")
        if not await _claim(session, run_id):
            logger.warning(
                "Broker collection run %s is not queued any more; not running it",
                run_id,
            )
            return await _get_run(session_factory, run_id)

        config = load_brokers_config(settings)
        if not config.enabled or not any(source.enabled for source in config.sources):
            return await _shielded(
                _persist_terminal(
                    session_factory,
                    run_id,
                    status=PipelineRunStatus.SUCCEEDED,
                    source_summary=[],
                    error_message=None,
                    session=session,
                )
            )

        result = await run_collector(
            session,
            settings,
            config,
            lease=lease,
            source_summary=partial_summary,
            **options,
        )
        terminal_status = (
            PipelineRunStatus.FAILED
            if result.has_source_error
            else PipelineRunStatus.SUCCEEDED
        )
        return await _shielded(
            _persist_terminal(
                session_factory,
                run_id,
                status=terminal_status,
                source_summary=result.source_summary,
                error_message=None,
                session=session,
            )
        )
    except InvestmentRunNotFoundError:
        raise
    except (BaseTimeoutException, asyncio.CancelledError) as exc:
        await mark_run_failed(
            session_factory,
            run_id,
            error_message=f"Broker collection failed ({safe_error_label(exc)})",
            source_summary=partial_summary,
            session=session,
        )
        raise
    except BrokersConfigError as exc:
        return await mark_run_failed(
            session_factory,
            run_id,
            error_message=str(exc),
            source_summary=partial_summary,
            session=session,
        )
    except (GmailAuthError, RefreshError) as exc:
        label = safe_error_label(exc)
        logger.error("Broker collection Gmail auth failed (%s)", label)
        return await mark_run_failed(
            session_factory,
            run_id,
            error_message=f"Gmail authentication failed ({label})",
            source_summary=partial_summary,
            session=session,
        )
    except Exception as exc:
        label = safe_error_label(exc)
        logger.error("Broker collection run failed (%s)", label)
        return await mark_run_failed(
            session_factory,
            run_id,
            error_message=f"Broker collection failed ({label})",
            source_summary=partial_summary,
            session=session,
        )
