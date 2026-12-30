"""Own the committed run → queue → job-id submission lifecycle."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import uuid4

from rq import Queue
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.pipeline.run_lock import PIPELINE_JOB_TIMEOUT_SECONDS
from ccas.storage.models import (
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)
from ccas.storage.write_transaction import write_transaction

logger = logging.getLogger(__name__)


class PipelineQueue(Protocol):
    """Queue seam; the worker must receive a previously committed run id."""

    def enqueue(self, params: dict[str, Any], *, run_id: str) -> str: ...


@dataclass
class RqPipelineQueue:
    """RQ adapter owns worker arguments, retry, timeout and failure callback."""

    queue: Queue

    def enqueue(self, params: dict[str, Any], *, run_id: str) -> str:
        from ccas.pipeline.worker import (
            get_retry,
            on_failure_handler,
            run_pipeline_sync,
        )

        # on_failure_handler reads bank_code from job.args[0].
        job = self.queue.enqueue(
            run_pipeline_sync,
            params,
            run_id=run_id,
            retry=get_retry(),
            on_failure=on_failure_handler,
            job_timeout=PIPELINE_JOB_TIMEOUT_SECONDS,
        )
        return job.id


@dataclass(frozen=True)
class PipelineSubmission:
    run_id: str
    job_id: str


class PipelineEnqueueError(Exception):
    """Queue rejected submission after its failed run was persisted."""

    def __init__(self, run_id: str, message: str, cause: Exception) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.cause = cause


async def submit_pipeline(
    session: AsyncSession,
    queue: PipelineQueue,
    params: dict[str, Any],
    *,
    triggered_by: str,
    pre_insert: Callable[[AsyncSession], Awaitable[object]] | None = None,
) -> PipelineSubmission:
    """Commit a queued run, submit it, then persist the queue's job id.

    Only enqueue exceptions become ENQUEUE_FAILURE. Database failures propagate
    unchanged: a job-id write failure must not label a possibly running job as
    rejected. This does not make SQLite and Redis one atomic transaction.

    Redis can accept a job although the reply times out. The run is therefore
    rejected only while it is still QUEUED; if a worker already has it, the
    submission counts as accepted, with the run id as job id.

    ``pre_insert`` rejects the submission by raising. It runs in the same write
    transaction as the insert of the QUEUED run, so two submissions cannot both
    pass it; that transaction expires objects loaded before. Enqueue is outside.
    """
    run_id = str(uuid4())
    run = PipelineRun(
        id=run_id,
        job_id=run_id,
        status=PipelineRunStatus.QUEUED,
        triggered_by=triggered_by,
        params=params,
        stage_summary=[],
    )
    if pre_insert is None:
        session.add(run)
        await session.commit()
    else:
        async with write_transaction(session):
            await pre_insert(session)
            session.add(run)

    try:
        job_id = await asyncio.to_thread(queue.enqueue, params, run_id=run_id)
    except Exception as exc:
        logger.exception("Pipeline enqueue failed (run_id=%s)", run_id)
        # Preserve each existing entry point's stored/public error text.
        message = (
            "Pipeline enqueue failed (scheduler)"
            if triggered_by == "scheduler"
            else f"Pipeline enqueue failed: {exc}"
        )
        rejected = await session.scalar(
            update(PipelineRun)
            .where(
                PipelineRun.id == run_id,
                PipelineRun.status == PipelineRunStatus.QUEUED,
            )
            .values(
                status=PipelineRunStatus.FAILED,
                terminal_reason=PipelineRunTerminalReason.ENQUEUE_FAILURE,
                error_message=message,
            )
            .returning(PipelineRun.id)
        )
        await session.commit()
        if rejected is None:
            logger.warning(
                "A worker already has run %s; treating the submission as accepted",
                run_id,
            )
            return PipelineSubmission(run_id=run_id, job_id=run_id)
        raise PipelineEnqueueError(run_id, message, exc) from exc

    await session.execute(
        update(PipelineRun).where(PipelineRun.id == run_id).values(job_id=job_id)
    )
    await session.commit()
    return PipelineSubmission(run_id=run_id, job_id=job_id)
