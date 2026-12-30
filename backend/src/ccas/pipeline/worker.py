"""RQ job 封裝與重試邏輯。

將 async run_pipeline() 包裝為 RQ 可執行的同步函式，
並實作指數退避重試（最多 3 次）。
"""

from __future__ import annotations

import asyncio
import logging
from types import TracebackType

from redis import Redis
from rq import Retry
from rq.job import Job

from ccas.pipeline import run_lock
from ccas.pipeline.lifecycle import (
    DbLifecycleStore,
    LifecycleResult,
    execute_running_pipeline,
)
from ccas.pipeline.summary import PipelineSummary
from ccas.storage.models import PipelineRunTerminalReason

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
_LOCK_TIMEOUT_MESSAGE = "等待前一個帳單處理執行結束逾時，本次沒有執行。"


def _calculate_retry_delays() -> list[int]:
    """計算指數退避延遲秒數：2^0, 2^1, 2^2 = 1, 2, 4（上限 60）。"""
    return [min(2**i, 60) for i in range(MAX_RETRIES)]


def get_retry() -> Retry:
    """建立 RQ Retry 設定：最多 3 次，指數退避。"""
    return Retry(max=MAX_RETRIES, interval=_calculate_retry_delays())


def run_pipeline_sync(opts: dict | None, run_id: str) -> dict:
    """RQ worker 執行的同步入口。

    建立 async event loop 執行 run_pipeline()，
    回傳可序列化的摘要 dict 作為 RQ job result。

    Args:
        opts: 可選的 pipeline 參數 dict（由 API 端序列化傳入）。
        run_id: PipelineRun id（送出端建 row 後傳入）。

    先取得帳單處理執行鎖（最多等 ``WORKER_WAIT_SECONDS``），才認領 run 並執行；
    等待期間 run 保持 QUEUED。等待逾時或 run 已因入列失敗結束時不執行，且正常
    回傳：拋出例外會讓 RQ 重試，最後由 ``on_failure_handler`` 把沒有處理過的
    附件標為 manual_review_needed。

    若執行失敗且重試次數已達上限，將所有 staging 項目
    標記為 manual_review_needed；單筆重試（opts 含 attachment_id）
    不會將其他列標記為 manual_review_needed。
    """
    from ccas.bot.job import run_notify_job
    from ccas.pipeline.options import PipelineOptions
    from ccas.pipeline.orchestrator import run_pipeline
    from ccas.storage.database import get_engine, get_session_factory

    options = PipelineOptions.from_dict(opts)

    async def _run() -> PipelineSummary:
        session_factory = get_session_factory()
        try:
            store = DbLifecycleStore(session_factory)
            try:
                async with run_lock.hold_pipeline_lock(
                    session_factory, wait_seconds=run_lock.WORKER_WAIT_SECONDS
                ) as lease:
                    # 佇列送出前已建立 run，重試也沿用同一筆並清除前次終態。
                    if not await store.claim(run_id):
                        logger.warning(
                            "Pipeline run %s is missing or was rejected at "
                            "enqueue; not running it",
                            run_id,
                        )
                        return PipelineSummary(stages=(), total_seconds=0.0)
                    tracked = await execute_running_pipeline(
                        session_factory,
                        options,
                        run_id=run_id,
                        store=store,
                        pipeline_runner=run_pipeline,
                        lease=lease,
                        notify_job=run_notify_job,
                    )
                    return tracked.summary
            except run_lock.PipelineAlreadyRunningError as exc:
                logger.error(
                    "Pipeline run %s gave up waiting for run %s", run_id, exc.run_id
                )
                await store.persist_lock_timeout(run_id, _LOCK_TIMEOUT_MESSAGE)
                return PipelineSummary(stages=(), total_seconds=0.0)
        finally:
            await get_engine().dispose()

    summary = asyncio.run(_run())
    return {
        "total_seconds": summary.total_seconds,
        "stages": [
            {"stage": s.stage, "counts": s.counts, "errors": s.errors}
            for s in summary.stages
        ],
        "failures": [
            {"item_id": f.item_id, "error": f.error} for f in summary.failures
        ],
    }


async def mark_manual_review(session, bank_code: str | None = None) -> int:
    """將進行中的 staging 項目標記為 manual_review_needed。

    當 RQ job 重試達上限後呼叫。

    Args:
        session: 非同步 DB Session。
        bank_code: 失敗 run 的目標銀行；有值時僅標記該銀行的項目，
            避免污染其他 run 正在處理的 staging 記錄。``None`` 表示
            全銀行 run，維持原行為。

    Returns:
        受影響的記錄數。
    """
    from sqlalchemy import update

    from ccas.storage.models import StagedAttachment, StagedAttachmentStatus
    from ccas.storage.write_transaction import write_transaction

    stmt = (
        update(StagedAttachment)
        .where(
            StagedAttachment.status.in_(
                [StagedAttachmentStatus.STAGED, StagedAttachmentStatus.DECRYPTED]
            )
        )
        .values(status=StagedAttachmentStatus.MANUAL_REVIEW_NEEDED)
    )
    if bank_code is not None:
        stmt = stmt.where(StagedAttachment.bank_code == bank_code)
    async with write_transaction(session):
        result = await session.execute(stmt)
    return result.rowcount  # type: ignore[return-value]


def _extract_job_opts(job: Job) -> dict | None:
    """從 RQ job 取出 opts dict（可能位於 kwargs['opts'] 或第一個位置參數）。"""
    opts = (getattr(job, "kwargs", None) or {}).get("opts")
    if opts is None:
        args = getattr(job, "args", None) or ()
        opts = args[0] if args else None
    return opts if isinstance(opts, dict) else None


def _extract_bank_code(job: Job) -> str | None:
    """從 RQ job 取出觸發時的 bank_code（opts 以第一個位置參數 enqueue）。"""
    opts = _extract_job_opts(job)
    if opts is not None:
        bank_code = opts.get("bank_code")
        return bank_code if isinstance(bank_code, str) else None
    return None


def _extract_attachment_id(job: Job) -> int | None:
    """從 RQ job 取出單筆重試的 attachment_id。"""
    opts = _extract_job_opts(job)
    if opts is not None:
        attachment_id = opts.get("attachment_id")
        if isinstance(attachment_id, int) and not isinstance(attachment_id, bool):
            return attachment_id
    return None


def on_failure_handler(
    job: Job,
    connection: Redis,  # noqa: ARG001
    typ: type[BaseException],
    value: BaseException,
    traceback: TracebackType | None,  # noqa: ARG001
) -> None:
    """RQ job 失敗 handler：重試達上限後標記 staging 項目。

    兩個標記步驟各自使用獨立 session 與獨立錯誤處理，
    確保 mark_manual_review 失敗不會阻斷 lifecycle 的 terminal 標記。
    單筆重試（opts 含 attachment_id）因 ingest 可能已重建列並更換 id，
    不執行整家銀行的批次標記，只記錄警告並更新 run 終態。
    """
    if not hasattr(job, "retries_left") or job.retries_left == 0:
        attachment_id = _extract_attachment_id(job)
        if attachment_id is not None:
            logger.warning(
                "Single attachment retry job %s failed after all retries "
                "(attachment_id=%d); no attachment status was changed",
                job.id,
                attachment_id,
            )
        else:
            logger.error(
                "Pipeline job %s failed after all retries, "
                "marking items for manual review",
                job.id,
            )
        from ccas.storage.database import get_engine, get_session_factory

        async def _mark() -> int:
            session_factory = get_session_factory()
            count = 0
            try:
                if attachment_id is None:
                    try:
                        async with session_factory() as session:
                            count = await mark_manual_review(
                                session, bank_code=_extract_bank_code(job)
                            )
                    except Exception:
                        logger.error(
                            "Failed to mark staging items for manual review",
                            exc_info=True,
                        )

                run_id = (getattr(job, "kwargs", None) or {}).get("run_id")
                if run_id:
                    try:
                        await DbLifecycleStore(session_factory).persist_terminal(
                            run_id,
                            LifecycleResult.failed(
                                f"{typ.__name__}: {value}",
                                terminal_reason=PipelineRunTerminalReason.RETRIES_EXHAUSTED,
                            ),
                        )
                    except Exception:
                        logger.error(
                            "Failed to mark pipeline run %s as failed",
                            run_id,
                            exc_info=True,
                        )
            finally:
                await get_engine().dispose()
            return count

        try:
            # asyncio.run() relies on RQ's fork-per-job model (no running
            # loop in this process). Switching to an async worker class
            # requires reworking this handler first, or the RuntimeError
            # would be swallowed below and the run would stay RUNNING.
            count = asyncio.run(_mark())
            if attachment_id is None:
                logger.info("Marked %d staging items as manual_review_needed", count)
        except Exception:
            logger.error(
                "Failed to mark staging items for manual review", exc_info=True
            )
