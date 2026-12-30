"""排程工作的同步封裝。

提供 APScheduler 與 RQ 可呼叫的同步函式。
"""

import asyncio
import logging

from redis import Redis
from rq import Queue

from ccas.config import get_settings
from ccas.pipeline.submission import (
    PipelineEnqueueError,
    RqPipelineQueue,
    submit_pipeline,
)

logger = logging.getLogger(__name__)


_REDIS_TIMEOUT_SECONDS = 5.0


def trigger_pipeline_via_rq(opts: dict | None = None) -> str:
    """Submit through the shared lifecycle from APScheduler's sync thread."""
    from ccas.storage.database import get_engine, get_session_factory

    params = opts or {}
    redis_client = Redis.from_url(
        get_settings().redis_url,
        socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
        socket_timeout=_REDIS_TIMEOUT_SECONDS,
    )
    queue = RqPipelineQueue(Queue(connection=redis_client))

    async def _run() -> str:
        try:
            async with get_session_factory()() as session:
                result = await submit_pipeline(
                    session, queue, params, triggered_by="scheduler"
                )
                return result.job_id
        except PipelineEnqueueError as exc:
            # Preserve the scheduler's original queue exception contract.
            raise exc.cause from None
        finally:
            # asyncio.run closes its loop; release connections on both outcomes.
            await get_engine().dispose()

    try:
        job_id = asyncio.run(_run())
    except Exception:
        logger.exception("Scheduler pipeline trigger failed (opts=%s)", params)
        raise
    finally:
        redis_client.close()
    logger.info("Pipeline job enqueued by scheduler: %s (opts=%s)", job_id, params)
    return job_id


def run_payment_reminders_sync() -> dict[str, int]:
    """同步執行付款提醒（供 APScheduler 呼叫）。"""
    from ccas.scheduler.reminders import send_payment_reminders
    from ccas.storage.database import get_engine, get_session_factory

    async def _run() -> dict[str, int]:
        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                return await send_payment_reminders(session)
        finally:
            await get_engine().dispose()

    try:
        result = asyncio.run(_run())
    except Exception:
        # APScheduler swallows unhandled exceptions into framework logs; surface
        # them explicitly so operators can act on a failed reminder run.
        logger.exception("Scheduler payment reminders failed")
        raise
    logger.info(
        "Payment reminders: sent=%d, skipped=%d, banners=%d",
        result["sent"],
        result["skipped"],
        result.get("banners", 0),
    )
    return result


def run_budget_evaluator_sync() -> dict[str, int]:
    """同步執行預算評估（供 APScheduler 呼叫）。"""
    from ccas.scheduler.budget_evaluator import evaluate_budgets
    from ccas.storage.database import get_engine, get_session_factory

    async def _run() -> dict[str, int]:
        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                return await evaluate_budgets(session)
        finally:
            await get_engine().dispose()

    try:
        result = asyncio.run(_run())
    except Exception:
        # APScheduler swallows unhandled exceptions into framework logs; surface
        # them explicitly so operators can act on a failed evaluator run.
        logger.exception("Scheduler budget evaluator failed")
        raise
    logger.info(
        "Budget evaluator: alerts_triggered=%d, skipped=%d",
        result["alerts_triggered"],
        result["skipped"],
    )
    return result


def trigger_broker_collection_via_rq() -> str | None:
    """Enqueue broker collection if enabled, unless a run is already QUEUED."""
    from ccas.ingestor.gmail_client import safe_error_label
    from ccas.investments.config import BrokersConfigError, load_brokers_config
    from ccas.investments.run_lock import BROKER_JOB_TIMEOUT_SECONDS
    from ccas.investments.runs import (
        InvestmentRunInProgressError,
        create_queued_run,
        mark_queued_run_failed,
    )
    from ccas.investments.worker import collect_investments_sync
    from ccas.storage.database import get_engine, get_session_factory

    settings = get_settings()
    try:
        config = load_brokers_config(settings)
    except BrokersConfigError as exc:
        logger.error("Invalid broker configuration: %s", exc)
        raise

    if not config.enabled or not any(source.enabled for source in config.sources):
        logger.info("Broker collection disabled; skipping scheduled run")
        return None

    async def _submit() -> str | None:
        session_factory = get_session_factory()
        try:
            async with session_factory() as session:
                try:
                    run = await create_queued_run(
                        session,
                        triggered_by="scheduler",
                        params={},
                    )
                except InvestmentRunInProgressError:
                    logger.warning(
                        "Broker collection already active; skipping scheduled run"
                    )
                    return None

                run_id = run.id
                redis_client: Redis | None = None
                try:
                    try:
                        redis_client = Redis.from_url(
                            settings.redis_url,
                            socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
                            socket_timeout=_REDIS_TIMEOUT_SECONDS,
                        )
                        queue = Queue(connection=redis_client)
                        job = await asyncio.to_thread(
                            queue.enqueue,
                            collect_investments_sync,
                            run_id=run_id,
                            job_id=run_id,
                            job_timeout=BROKER_JOB_TIMEOUT_SECONDS,
                        )
                    except Exception as exc:
                        # Redis can accept a job although the reply times out.
                        if await mark_queued_run_failed(
                            session_factory,
                            run_id,
                            error_message=(
                                "Broker collection enqueue failed "
                                f"({safe_error_label(exc)})"
                            ),
                        ):
                            raise
                        logger.warning(
                            "A worker already has broker run %s; treating the "
                            "submission as accepted",
                            run_id,
                        )
                        return run_id
                finally:
                    if redis_client is not None:
                        redis_client.close()

                logger.info(
                    "Broker collection job enqueued by scheduler: job_id=%s run_id=%s",
                    job.id,
                    run_id,
                )
                return job.id
        finally:
            await get_engine().dispose()

    return asyncio.run(_submit())


def run_gmail_auth_check_sync() -> dict[str, int]:
    """同步執行 Gmail 授權驗證與告警投遞（供 APScheduler 呼叫）；不觸發帳單匯入。"""

    from ccas.gmail_auth_alerts import run_gmail_auth_check
    from ccas.outbox import Outbox
    from ccas.storage.database import get_engine, get_session_factory

    async def _run() -> dict[str, int]:
        try:
            settings = get_settings()
            async with get_session_factory()() as session:
                result = await run_gmail_auth_check(
                    settings, Outbox.from_settings(settings, session)
                )
            if result is None:
                return {"sent": 0, "failed": 0, "skipped": 1}
            return {"sent": result.sent, "failed": result.failed, "skipped": 0}
        finally:
            await get_engine().dispose()

    try:
        counts = asyncio.run(_run())
    except Exception:
        logger.exception("Scheduler Gmail auth check failed")
        raise
    logger.info(
        "Gmail auth check: sent=%d, failed=%d, skipped=%d",
        counts["sent"],
        counts["failed"],
        counts["skipped"],
    )
    return counts
