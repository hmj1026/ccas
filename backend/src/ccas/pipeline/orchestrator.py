"""五階段 pipeline 協調器。

依序執行 ingest -> decrypt -> parse -> classify -> notify，
每階段部分失敗不阻斷後續階段。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace

from rq.timeouts import BaseTimeoutException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.classifier.job import ClassifySummary, run_classify_job
from ccas.decryptor.job import DecryptionSummary, run_decryption_job
from ccas.ingestor.job import IngestionSummary, run_ingestion_job
from ccas.ingestor.staging import find_existing_staged
from ccas.parser.job import ParseSummary, run_parse_job
from ccas.pipeline.lifecycle import RunLifecycle
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.progress import NoopProgressReporter, ProgressReporter
from ccas.pipeline.run_lock import PipelineRunLease
from ccas.pipeline.summary import (
    FailedItem,
    NotifySummary,
    PipelineSummary,
    StageSummary,
)
from ccas.storage.models import StagedAttachment

logger = logging.getLogger(__name__)

STAGE_ORDER: tuple[str, ...] = ("ingest", "decrypt", "parse", "classify", "notify")

# Interface of the notify stage: orchestrator only depends on this callable
# shape; the concrete run_notify_job binding is injected by the caller
# (pipeline/worker.py / pipeline/__main__.py). orchestrator never imports bot.
NotifyJob = Callable[..., Awaitable[NotifySummary]]


def _validate_stage_range(
    from_stage: str | None = None,
    to_stage: str | None = None,
) -> tuple[str, ...]:
    """Validate from/to stage names and return the stages to execute.

    Args:
        from_stage: Start stage (inclusive). None means first stage.
        to_stage: End stage (inclusive). None means last stage.

    Returns:
        Tuple of stage names to execute, in order.

    Raises:
        ValueError: If stage names are invalid or from_stage is after to_stage.
    """
    valid_names = ", ".join(STAGE_ORDER)

    from_idx = 0
    if from_stage is not None:
        if from_stage not in STAGE_ORDER:
            raise ValueError(f"無效的階段名稱: '{from_stage}'。有效名稱: {valid_names}")
        from_idx = STAGE_ORDER.index(from_stage)

    to_idx = len(STAGE_ORDER) - 1
    if to_stage is not None:
        if to_stage not in STAGE_ORDER:
            raise ValueError(f"無效的階段名稱: '{to_stage}'。有效名稱: {valid_names}")
        to_idx = STAGE_ORDER.index(to_stage)

    if from_idx > to_idx:
        raise ValueError(
            f"from_stage '{from_stage}' 必須在 to_stage '{to_stage}' 之前或相同"
        )

    return STAGE_ORDER[from_idx : to_idx + 1]


def _ingest_stage_summary(s: IngestionSummary) -> StageSummary:
    return StageSummary(
        stage="ingest",
        counts={
            "staged": s.staged_count,
            "skipped": s.skipped_count,
            "failed": s.failed_count,
        },
        errors=list(s.errors),
    )


def _decrypt_stage_summary(s: DecryptionSummary) -> StageSummary:
    return StageSummary(
        stage="decrypt",
        counts={
            "decrypted": s.decrypted_count,
            "passthrough": s.passthrough_count,
            "failed": s.failed_count,
        },
        errors=list(s.errors),
    )


def _parse_stage_summary(s: ParseSummary) -> StageSummary:
    return StageSummary(
        stage="parse",
        counts={
            "parsed": s.parsed_count,
            "skipped": s.skipped_count,
            "failed": s.failed_count,
        },
        errors=list(s.errors),
    )


def _classify_stage_summary(s: ClassifySummary) -> StageSummary:
    return StageSummary(
        stage="classify",
        counts={"classified": s.classified_count},
    )


def _notify_stage_summary(s: NotifySummary) -> StageSummary:
    return StageSummary(
        stage="notify",
        counts={
            "sent": s.sent_count,
            "failed": s.failed_count,
        },
        errors=list(s.errors),
    )


def _collect_failures(*stage_summaries: StageSummary) -> tuple[FailedItem, ...]:
    """從所有階段的 errors 中收集失敗項目。"""
    items: list[FailedItem] = []
    for ss in stage_summaries:
        for i, error in enumerate(ss.errors):
            items.append(FailedItem(item_id=f"{ss.stage}:{i}", error=error))
    return tuple(items)


async def _run_stage(
    stage_name: str,
    session: AsyncSession,
    options: PipelineOptions | None,
    stage_num: int,
    total_stages: int,
    reporter: ProgressReporter,
    notify_job: NotifyJob,
) -> StageSummary:
    """Execute a single pipeline stage and return its summary.

    On either success or per-stage exception, SHALL emit
    ``reporter.stage_finished`` exactly once with the stage's final stats
    (spec D8 / §3.4 / §3.5). Stage-level exceptions are converted into a
    failed StageSummary so subsequent stages still run, matching the
    pre-existing CLI / scheduler contract. A job timeout is the exception: it
    propagates without ``stage_finished`` and ends the run.
    """
    logger.info("Pipeline stage %d/%d: %s", stage_num, total_stages, stage_name)

    started = time.monotonic()
    try:
        summary = await _dispatch_stage(
            stage_name, session, options, reporter, notify_job
        )
    except BaseTimeoutException:
        # The job is out of time; the next stages must not start.
        raise
    except Exception as exc:
        logger.error("Pipeline stage %s crashed: %s", stage_name, exc, exc_info=True)
        summary = StageSummary(
            stage=stage_name,
            counts={"failed": 1},
            errors=[f"{type(exc).__name__}: {exc}"],
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    ok, fail = RunLifecycle.stage_progress(summary)
    await reporter.stage_finished(
        stage_name,
        ok=ok,
        fail=fail,
        elapsed_ms=elapsed_ms,
        counts=summary.counts,
        errors=summary.errors,
    )
    return summary


async def _dispatch_stage(
    stage_name: str,
    session: AsyncSession,
    options: PipelineOptions | None,
    reporter: ProgressReporter,
    notify_job: NotifyJob,
) -> StageSummary:
    """Dispatch to the appropriate stage handler.

    Each stage job receives the reporter so it can emit ``stage_started``
    (with accurate per-stage total) and ``stage_item_done`` from inside
    its inner loop (pipeline-operations-center §3A).
    """
    if stage_name == "ingest":
        result = await run_ingestion_job(session, options, reporter=reporter)
        return _ingest_stage_summary(result)
    if stage_name == "decrypt":
        result = await run_decryption_job(session, options, reporter=reporter)
        return _decrypt_stage_summary(result)
    if stage_name == "parse":
        result = await run_parse_job(session, options, reporter=reporter)
        return _parse_stage_summary(result)
    if stage_name == "classify":
        result = await run_classify_job(session, reporter=reporter)
        return _classify_stage_summary(result)
    # notify
    result = await notify_job(session, reporter=reporter)
    return _notify_stage_summary(result)


async def _single_retry_key(
    session: AsyncSession, attachment_id: int
) -> tuple[str, str, str] | None:
    row = await session.get(StagedAttachment, attachment_id)
    if row is None:
        return None
    return row.gmail_message_id, row.gmail_part_id or "", row.original_filename


async def _retarget_single_retry(
    session: AsyncSession, options: PipelineOptions, key: tuple[str, str, str]
) -> PipelineOptions:
    """Ingest replaces the row; follow its stable source key."""
    row = await find_existing_staged(session, *key)
    if row is None and not key[1]:
        # A legacy NULL part id may now have a Gmail part id.
        # Only follow a unique filename match.
        candidates = (
            await session.scalars(
                select(StagedAttachment)
                .where(
                    StagedAttachment.gmail_message_id == key[0],
                    StagedAttachment.original_filename == key[2],
                )
                .limit(2)
            )
        ).all()
        if len(candidates) == 1:
            row = candidates[0]
    if row is None:
        logger.warning(
            "單筆重試：重新下載後找不到帳單附件 id=%d", options.attachment_id
        )
        return options
    return replace(options, attachment_id=row.id)


async def run_pipeline(
    session: AsyncSession,
    options: PipelineOptions | None = None,
    progress_reporter: ProgressReporter | None = None,
    *,
    lease: PipelineRunLease,
    notify_job: NotifyJob,
) -> PipelineSummary:
    """執行 pipeline 並回傳結構化摘要。

    根據 options.from_stage / to_stage 決定執行範圍，
    預設執行全部五階段：ingest -> decrypt -> parse -> classify -> notify。
    每階段部分失敗不阻斷後續階段。

    Args:
        session: 非同步 DB Session。
        options: Pipeline 執行參數（可選）。
        progress_reporter: 進度回報實作。``None`` 預設包成
            :class:`NoopProgressReporter`，CLI / scheduler 路徑 stdout
            summary 行為完全不變（pipeline-operations-center §3.6 / D10）。
        lease: 帳單處理執行鎖的憑證，由
            :func:`ccas.pipeline.run_lock.hold_pipeline_lock` 取得。
        notify_job: 通知階段實作（:data:`NotifyJob` 介面），必填且 keyword-only。
            由呼叫端注入（worker / CLI 注入 :func:`ccas.bot.job.run_notify_job`）；
            orchestrator 不再 import bot 層（解除反向相依）。

    Returns:
        PipelineSummary 包含各階段統計與總耗時。

    Raises:
        RuntimeError: ``lease`` 的鎖已釋放。
    """
    lease.require_held()
    reporter: ProgressReporter = progress_reporter or NoopProgressReporter()

    from_stage = options.from_stage if options else None
    to_stage = options.to_stage if options else None
    stages_to_run = _validate_stage_range(from_stage, to_stage)

    start = time.monotonic()

    retry_key = (
        await _single_retry_key(session, options.attachment_id)
        if options is not None and options.attachment_id is not None
        else None
    )
    stage_summaries: list[StageSummary] = []
    for i, stage_name in enumerate(stages_to_run, 1):
        ss = await _run_stage(
            stage_name, session, options, i, len(stages_to_run), reporter, notify_job
        )
        if stage_name == "ingest" and retry_key is not None and options is not None:
            options = await _retarget_single_retry(session, options, retry_key)
        stage_summaries.append(ss)

    elapsed = time.monotonic() - start
    failures = _collect_failures(*stage_summaries)

    summary = PipelineSummary(
        stages=tuple(stage_summaries),
        total_seconds=round(elapsed, 2),
        failures=failures,
    )

    counts_str = " ".join(
        f"{ss.stage}={sum(ss.counts.values())}" for ss in stage_summaries
    )
    logger.info("Pipeline completed in %.2fs: %s", elapsed, counts_str)

    return summary
