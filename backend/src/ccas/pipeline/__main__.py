"""CLI 模組入口：python -m ccas.pipeline

同步呼叫 run_pipeline()，比照 RQ worker 寫入 pipeline_runs，
並將摘要輸出至 stdout。
"""

import argparse
import asyncio
import json
import sys

from ccas.bot.job import run_notify_job
from ccas.log import configure_logging
from ccas.pipeline.lifecycle import TrackedPipelineResult, run_tracked_pipeline
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.orchestrator import STAGE_ORDER, run_pipeline
from ccas.pipeline.run_lock import PipelineAlreadyRunningError
from ccas.pipeline.summary import PipelineSummary
from ccas.storage.database import get_engine, get_session_factory
from ccas.storage.models import PipelineRunStatus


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


async def _main(options: PipelineOptions) -> TrackedPipelineResult:
    session_factory = get_session_factory()
    try:
        return await run_tracked_pipeline(
            session_factory,
            options,
            triggered_by="cli",
            notify_job=run_notify_job,
            pipeline_runner=run_pipeline,
        )
    finally:
        await get_engine().dispose()


def main() -> None:
    """CLI 入口：同步執行 pipeline 並輸出 JSON 摘要。"""
    configure_logging()
    options = _parse_args()
    try:
        tracked = asyncio.run(_main(options))
    except PipelineAlreadyRunningError as exc:
        which = f"（run id：{exc.run_id}）" if exc.run_id else ""
        print(
            f"已有帳單處理執行進行中{which}，本次沒有執行；請等它結束後再試。",
            file=sys.stderr,
        )
        sys.exit(1)
    print(json.dumps(_summary_to_dict(tracked.summary), ensure_ascii=False, indent=2))
    if tracked.lifecycle.status == PipelineRunStatus.FAILED:
        sys.exit(1)


if __name__ == "__main__":
    main()
