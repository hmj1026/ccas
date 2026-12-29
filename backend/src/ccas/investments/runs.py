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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ccas.config import Settings
from ccas.ingestor.auth import GmailAuthError
from ccas.ingestor.gmail_client import safe_error_label
from ccas.investments.collector import (
    CollectionResult,
    collect_broker_statements,
)
from ccas.investments.config import BrokersConfigError, load_brokers_config
from ccas.storage.models import InvestmentRun, PipelineRunStatus

logger = logging.getLogger(__name__)

ACTIVE_RUNNING_WINDOW = timedelta(minutes=60)
ACTIVE_QUEUED_WINDOW = timedelta(minutes=30)

CollectorFn = Callable[..., Awaitable[CollectionResult]]

_CREATE_LOCK = asyncio.Lock()
# Their DEBUG output has PDF content, the request URL with the Gmail filter, and SQL
# parameters such as subjects.
_CONTENT_LOGGERS = ("pdfminer", "googleapiclient", "aiosqlite")


class InvestmentRunInProgressError(RuntimeError):
    """Another broker collection run is still active."""


class InvestmentRunNotFoundError(LookupError):
    """Referenced investment_runs row does not exist."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _find_active_runs(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    exclude_run_id: str | None = None,
    running_only: bool = False,
) -> bool:
    current = _as_utc(now) or _utcnow()
    running_cutoff = current - ACTIVE_RUNNING_WINDOW
    queued_cutoff = current - ACTIVE_QUEUED_WINDOW

    statuses = (
        (PipelineRunStatus.RUNNING,)
        if running_only
        else (PipelineRunStatus.RUNNING, PipelineRunStatus.QUEUED)
    )
    stmt = select(
        InvestmentRun.id,
        InvestmentRun.status,
        InvestmentRun.started_at,
        InvestmentRun.created_at,
    ).where(InvestmentRun.status.in_(statuses))
    if exclude_run_id is not None:
        stmt = stmt.where(InvestmentRun.id != exclude_run_id)

    for _run_id, status, started_at, created_at in (await session.execute(stmt)).all():
        if status == PipelineRunStatus.RUNNING:
            started_utc = _as_utc(started_at)
            if started_utc is not None and started_utc >= running_cutoff:
                return True
        elif status == PipelineRunStatus.QUEUED:
            created_utc = _as_utc(created_at)
            if created_utc is not None and created_utc >= queued_cutoff:
                return True
    return False


async def has_active_run(session: AsyncSession, *, now: datetime | None = None) -> bool:
    """Return True when a RUNNING (<=60m) or QUEUED (<=30m) run exists."""
    return await _find_active_runs(session, now=now)


async def has_other_running_run(
    session: AsyncSession, run_id: str, *, now: datetime | None = None
) -> bool:
    """Return True when another RUNNING run started within 60 minutes."""
    return await _find_active_runs(
        session, now=now, exclude_run_id=run_id, running_only=True
    )


async def _shielded[T](operation: Awaitable[T]) -> T:
    """Finish *operation* although the caller was cancelled.

    anyio cancels every further await in a cancelled scope, so without this a
    cancelled MCP call could never write the terminal status.
    """
    with anyio.CancelScope(shield=True):
        return await operation
    raise AssertionError("unreachable: only the outer scope is ever cancelled")


async def _create_run_exclusively(
    session: AsyncSession, *, triggered_by: str, params: dict[str, Any]
) -> InvestmentRun:
    """Keep the active-run check and the insert together within this process."""
    async with _CREATE_LOCK:
        return await create_queued_run(
            session, triggered_by=triggered_by, params=params
        )


async def create_queued_run(
    session: AsyncSession,
    *,
    triggered_by: str,
    params: dict[str, Any],
) -> InvestmentRun:
    """Create and commit a QUEUED run unless another run is still active."""
    if await has_active_run(session):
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
    """Execute a broker collection run and guarantee a terminal status."""
    _silence_content_loggers()
    params: dict[str, Any] = {}
    if source_code is not None:
        params["source_code"] = source_code
    if statement_id is not None:
        params["statement_id"] = statement_id
    if force:
        params["force"] = True
    if year is not None:
        params["year"] = year
    if month is not None:
        params["month"] = month

    async with session_factory() as session:
        if run_id is None:
            row = await _shielded(
                _create_run_exclusively(
                    session, triggered_by=triggered_by, params=params
                )
            )
            active_run_id = row.id
        else:
            row = None
            active_run_id = run_id

        partial_summary: list[dict[str, Any]] = []
        try:
            if row is None:
                row = await session.get(InvestmentRun, active_run_id)
                if row is None:
                    raise InvestmentRunNotFoundError(
                        f"InvestmentRun not found: {active_run_id}"
                    )
                if await has_other_running_run(session, active_run_id):
                    return await mark_run_failed(
                        session_factory,
                        active_run_id,
                        error_message=(
                            "Another broker collection run is already running"
                        ),
                        session=session,
                    )

            row.status = PipelineRunStatus.RUNNING
            row.started_at = _utcnow()
            await session.commit()

            config = load_brokers_config(settings)
            if not config.enabled or not any(
                source.enabled for source in config.sources
            ):
                return await _shielded(
                    _persist_terminal(
                        session_factory,
                        active_run_id,
                        status=PipelineRunStatus.SUCCEEDED,
                        source_summary=[],
                        error_message=None,
                        session=session,
                    )
                )

            run_collector = collector or collect_broker_statements
            result = await run_collector(
                session,
                settings,
                config,
                source_code=source_code,
                statement_id=statement_id,
                force=force,
                year=year,
                month=month,
                gmail_service=gmail_service,
                source_summary=partial_summary,
            )
            terminal_status = (
                PipelineRunStatus.FAILED
                if result.has_source_error
                else PipelineRunStatus.SUCCEEDED
            )
            return await _shielded(
                _persist_terminal(
                    session_factory,
                    active_run_id,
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
                active_run_id,
                error_message=f"Broker collection failed ({safe_error_label(exc)})",
                source_summary=partial_summary,
                session=session,
            )
            raise
        except BrokersConfigError as exc:
            return await mark_run_failed(
                session_factory,
                active_run_id,
                error_message=str(exc),
                source_summary=partial_summary,
                session=session,
            )
        except (GmailAuthError, RefreshError) as exc:
            label = safe_error_label(exc)
            logger.error("Broker collection Gmail auth failed (%s)", label)
            return await mark_run_failed(
                session_factory,
                active_run_id,
                error_message=f"Gmail authentication failed ({label})",
                source_summary=partial_summary,
                session=session,
            )
        except Exception as exc:
            label = safe_error_label(exc)
            logger.error("Broker collection run failed (%s)", label)
            return await mark_run_failed(
                session_factory,
                active_run_id,
                error_message=f"Broker collection failed ({label})",
                source_summary=partial_summary,
                session=session,
            )
