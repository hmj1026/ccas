"""CLI 模組入口：python -m ccas.pipeline

同步呼叫 run_pipeline()，比照 RQ worker 寫入 pipeline_runs，
並將摘要輸出至 stdout。
"""

import argparse
import asyncio
import json
import logging
import sys
from uuid import uuid4

from ccas.bot.job import run_notify_job
from ccas.log import configure_logging
from ccas.pipeline.lifecycle import DbLifecycleStore, LifecycleResult, RunLifecycle
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.orchestrator import STAGE_ORDER, run_pipeline
from ccas.pipeline.progress import DbProgressReporter
from ccas.pipeline.summary import PipelineSummary
from ccas.storage.database import get_engine, get_session_factory
from ccas.storage.models import (
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)

logger = logging.getLogger(__name__)


def _summary_to_dict(summary: PipelineSummary) -> dict:
    """將 PipelineSummary 轉為可序列化的 dict。"""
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


def _parse_args(argv: list[str] | None = None) -> PipelineOptions:
    """解析 CLI 參數並回傳 PipelineOptions。"""
    parser = argparse.ArgumentParser(
        prog="python -m ccas.pipeline",
        description="Execute the CCAS bill processing pipeline.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Force re-download and re-parse, bypassing deduplication.",
    )
    parser.add_argument(
        "--bank",
        type=str,
        default=None,
        metavar="BANK_CODE",
        help="Only process the specified bank (e.g., CTBC).",
    )
    parser.add_argument(
        "--year",
        type=int,
        default=None,
        metavar="YYYY",
        help="Filter Gmail messages by year.",
    )
    parser.add_argument(
        "--month",
        type=int,
        default=None,
        choices=range(1, 13),
        metavar="MM",
        help="Filter Gmail messages by month (1-12).",
    )
    stage_names = ", ".join(STAGE_ORDER)
    parser.add_argument(
        "--from",
        type=str,
        default=None,
        dest="from_stage",
        metavar="STAGE",
        help=f"Start from this stage (inclusive). Stages: {stage_names}",
    )
    parser.add_argument(
        "--to",
        type=str,
        default=None,
        dest="to_stage",
        metavar="STAGE",
        help=f"Stop after this stage (inclusive). Stages: {stage_names}",
    )
    args = parser.parse_args(argv)
    if args.year is not None and not (2000 <= args.year <= 2099):
        parser.error(f"year must be between 2000 and 2099, got {args.year}")
    return PipelineOptions(
        force=args.force,
        bank_code=args.bank,
        year=args.year,
        month=args.month,
        from_stage=args.from_stage,
        to_stage=args.to_stage,
    )


async def _main(options: PipelineOptions) -> PipelineSummary:
    session_factory = get_session_factory()
    run_id = str(uuid4())
    store = DbLifecycleStore(session_factory)
    try:
        async with session_factory() as session:
            session.add(
                PipelineRun(
                    id=run_id,
                    job_id=run_id,
                    status=PipelineRunStatus.QUEUED,
                    triggered_by="cli",
                    params=options.to_dict(),
                    stage_summary=[],
                )
            )
            await session.commit()

        await store.persist_progress(run_id)
        reporter = DbProgressReporter(run_id, session_factory)
        try:
            async with session_factory() as session:
                summary = await run_pipeline(
                    session,
                    options,
                    progress_reporter=reporter,
                    notify_job=run_notify_job,
                )
        except BaseException as exc:
            # Deliberately catch BaseException (including KeyboardInterrupt /
            # CancelledError) so the run never leaks in RUNNING state.
            try:
                await store.persist_terminal(
                    run_id,
                    LifecycleResult.failed(
                        f"{type(exc).__name__}: {exc}",
                        terminal_reason=PipelineRunTerminalReason.WORKER_EXCEPTION,
                    ),
                )
            except Exception:
                logger.error(
                    "Failed to mark pipeline run %s as failed",
                    run_id,
                    exc_info=True,
                )
            raise

        await store.persist_terminal(run_id, RunLifecycle.classify(summary))
        return summary
    finally:
        await get_engine().dispose()


def main() -> None:
    """CLI 入口：同步執行 pipeline 並輸出 JSON 摘要。"""
    configure_logging()
    options = _parse_args()
    summary = asyncio.run(_main(options))
    print(json.dumps(_summary_to_dict(summary), ensure_ascii=False, indent=2))
    # Non-zero exit if the run's lifecycle classification is FAILED
    if RunLifecycle.classify(summary).status == PipelineRunStatus.FAILED:
        sys.exit(1)


if __name__ == "__main__":
    main()
