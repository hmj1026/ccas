"""Record and optionally catch up missed daily ingestion runs."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from apscheduler.schedulers.base import get_localzone
from apscheduler.util import astimezone as apscheduler_astimezone
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import get_settings
from ccas.pipeline.run_lock import is_pipeline_lock_held
from ccas.storage.models import (
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)

DAILY_PIPELINE_JOB_ID = "daily_pipeline"
DAILY_PIPELINE_HOUR = 0
DAILY_PIPELINE_MINUTE = 0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MissedIngestion:
    """Record of one missed daily ingestion slot."""

    slot: datetime
    run_id: str
    catch_up: bool


def latest_daily_slot(now: datetime) -> datetime:
    """Return the most recent scheduled daily slot at or before ``now``."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    tz = now.tzinfo
    slot_date = now.date()
    slot = datetime(
        slot_date.year,
        slot_date.month,
        slot_date.day,
        DAILY_PIPELINE_HOUR,
        DAILY_PIPELINE_MINUTE,
        tzinfo=tz,
        fold=0,
    )
    if slot > now:
        prev_date = slot_date - timedelta(days=1)
        slot = datetime(
            prev_date.year,
            prev_date.month,
            prev_date.day,
            DAILY_PIPELINE_HOUR,
            DAILY_PIPELINE_MINUTE,
            tzinfo=tz,
            fold=0,
        )
    return slot


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def missed_run_id(slot: datetime) -> str:
    """Return the run id of a missed slot; equal slots always share one id."""
    return str(
        uuid5(NAMESPACE_URL, f"ccas:missed-schedule:{slot.astimezone(UTC).isoformat()}")
    )


async def detect_and_record(
    session: AsyncSession,
    *,
    now: datetime,
    catch_up_enabled: bool,
    missed_slot: datetime | None = None,
) -> MissedIngestion | None:
    """Record a missed daily ingestion slot in ``pipeline_runs`` at most once.

    ``missed_slot`` is the slot a running scheduler reported as missed. Without
    it, the latest slot is inferred from ``now`` as part of the startup check.
    """
    slot = missed_slot if missed_slot is not None else latest_daily_slot(now)
    slot_utc = slot.astimezone(UTC)
    detected_at = now.astimezone(UTC)

    last_scheduler = await session.scalar(
        select(func.max(PipelineRun.created_at)).where(
            PipelineRun.triggered_by == "scheduler"
        )
    )
    if last_scheduler is None and missed_slot is None:
        logger.info(
            "Scheduler missed-ingestion check: no earlier scheduler-triggered run; "
            "nothing to compare"
        )
        return None

    if last_scheduler is not None and _as_utc(last_scheduler) >= slot_utc:
        return None

    # One read, so a run that changes status meanwhile cannot slip past.
    statuses = set(
        await session.scalars(
            select(PipelineRun.status)
            .where(
                PipelineRun.created_at >= slot_utc,
                PipelineRun.status.in_(
                    (
                        PipelineRunStatus.QUEUED,
                        PipelineRunStatus.RUNNING,
                        PipelineRunStatus.SUCCEEDED,
                    )
                ),
            )
            .distinct()
        )
    )
    # A RUNNING row without the lock is left over from a killed process.
    blocking = bool(statuses - {PipelineRunStatus.RUNNING}) or (
        PipelineRunStatus.RUNNING in statuses and is_pipeline_lock_held()
    )

    last_non_missed = await session.scalar(
        select(func.max(PipelineRun.created_at)).where(
            PipelineRun.triggered_by == "scheduler",
            or_(
                PipelineRun.terminal_reason.is_(None),
                PipelineRun.terminal_reason
                != PipelineRunTerminalReason.MISSED_SCHEDULE,
            ),
        )
    )
    last_run_text = (
        _as_utc(last_non_missed).isoformat().replace("+00:00", "Z")
        if last_non_missed is not None
        else "none"
    )

    run_id = missed_run_id(slot)
    reason = (
        "the scheduler was not running"
        if missed_slot is None
        else "the scheduler could not start it in time"
    )
    error_message = (
        f"Daily ingestion scheduled for {slot.isoformat()} did not run: "
        f"{reason}. "
        f"Last scheduler-triggered run: {last_run_text}."
    )
    session.add(
        PipelineRun(
            id=run_id,
            job_id=run_id,
            status=PipelineRunStatus.FAILED,
            terminal_reason=PipelineRunTerminalReason.MISSED_SCHEDULE,
            triggered_by="scheduler",
            params={},
            stage_summary=[],
            error_message=error_message,
            started_at=None,
            completed_at=detected_at,
            created_at=slot_utc,
        )
    )
    try:
        await session.commit()
    except IntegrityError:
        # The id is derived from the slot, so another scheduler recorded it first
        # and also owns the catch-up decision.
        await session.rollback()
        logger.info(
            "Scheduler missed ingestion already recorded: scheduled_run_time=%s",
            slot.isoformat(),
        )
        return None
    logger.warning(
        "Scheduler missed daily ingestion: scheduled_run_time=%s "
        "last_scheduler_run=%s recorded_run_id=%s",
        slot.isoformat(),
        last_run_text,
        run_id,
    )

    catch_up = catch_up_enabled and not blocking
    if not catch_up_enabled:
        logger.info(
            "Scheduler catch-up disabled (SCHEDULER_CATCHUP_MISSED_PIPELINE=false); "
            "the next run follows the regular schedule"
        )
    elif blocking:
        logger.info(
            "Scheduler catch-up skipped: a pipeline run already exists since %s",
            slot.isoformat(),
        )

    return MissedIngestion(slot=slot, run_id=run_id, catch_up=catch_up)


def run_missed_ingestion_check(
    now: datetime | None = None, *, missed_slot: datetime | None = None
) -> MissedIngestion | None:
    """Record a missed ingestion and enqueue at most one catch-up run.

    Called at startup, and with ``missed_slot`` when a running scheduler
    reports that the daily pipeline exceeded its misfire grace time.
    """
    from ccas.scheduler.jobs import trigger_pipeline_via_rq
    from ccas.storage.database import get_engine, get_session_factory

    current_time = (
        now
        if now is not None
        else datetime.now(apscheduler_astimezone(get_localzone()))
    )
    settings = get_settings()

    async def _run() -> MissedIngestion | None:
        try:
            async with get_session_factory()() as session:
                return await detect_and_record(
                    session,
                    now=current_time,
                    catch_up_enabled=settings.scheduler_catchup_missed_pipeline,
                    missed_slot=missed_slot,
                )
        finally:
            await get_engine().dispose()

    result = asyncio.run(_run())
    if result is not None and result.catch_up:
        job_id = trigger_pipeline_via_rq()
        logger.info(
            "Scheduler catch-up run submitted for missed daily ingestion: job_id=%s",
            job_id,
        )
    return result
