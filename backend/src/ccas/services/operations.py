"""Opt-in Agent operational services (Gmail auth check & single-bank pipeline)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings, get_settings
from ccas.ingestor.gmail_connection import GmailStatusService
from ccas.pipeline.lifecycle import (
    AsyncSessionFactory,
    RunLifecycle,
    TrackedPipelineRunner,
    run_tracked_pipeline,
)
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.orchestrator import STAGE_ORDER, NotifyJob, run_pipeline
from ccas.pipeline.run_lock import (
    PIPELINE_JOB_TIMEOUT_SECONDS,
    PipelineAlreadyRunningError,
    is_pipeline_lock_held,
)
from ccas.services.pipeline import (
    _derive_pipeline_error_message,
    _sanitize_stage_errors,
)
from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.services.schemas import (
    GmailAuthStatus,
    GmailAuthStatusResult,
    PipelineStageName,
    ServiceProjection,
    TriggerBankPipelineOutcome,
    TriggerBankPipelineResult,
    TriggerBankPipelineStage,
)
from ccas.storage.models import (
    BankConfig,
    PipelineRun,
    PipelineRunStatus,
)
from ccas.storage.paths import normalize_bank_code

# 與 RQ job_timeout 相同。更舊的 QUEUED 列代表 job 已遺失（例如 Redis 重啟），
# 不得永久擋住後續觸發。
_QUEUED_RUN_MAX_AGE = timedelta(seconds=PIPELINE_JOB_TIMEOUT_SECONDS)


async def get_gmail_auth_status(
    *,
    verify: bool = False,
    settings: Settings | None = None,
    gmail_service: GmailStatusService | None = None,
) -> ServiceProjection[GmailAuthStatusResult]:
    """Return safe Gmail OAuth connection and validity status without secrets."""
    service = (
        gmail_service
        if gmail_service is not None
        else GmailStatusService.from_settings(settings or get_settings())
    )
    status = await service.verify_status() if verify else service.get_status()
    payload = GmailAuthStatus(
        connected=status.connected,
        credential_valid=status.credential_valid,
        email=status.email,
        granted_scopes=list(status.granted_scopes),
        last_auth_error=status.last_auth_error,
        last_auth_error_at=status.last_auth_error_at,
    )
    return ServiceProjection(payload=GmailAuthStatusResult(data=payload))


def _validate_stage_order(
    from_stage: str | None,
    to_stage: str | None,
) -> None:
    if (from_stage is not None and from_stage not in STAGE_ORDER) or (
        to_stage is not None and to_stage not in STAGE_ORDER
    ):
        raise AgentQueryError(QueryErrorKind.INVALID_STAGE_RANGE)
    if (
        from_stage is not None
        and to_stage is not None
        and STAGE_ORDER.index(from_stage) > STAGE_ORDER.index(to_stage)
    ):
        raise AgentQueryError(QueryErrorKind.INVALID_STAGE_RANGE)


async def active_pipeline_run_id(
    session: AsyncSession, *, holding_lock: bool = False
) -> str | None:
    """回傳擋住新執行的 run id；沒有則為 ``None``。

    RUNNING 列只在有人持有帳單處理執行鎖時算數，否則是被終止的行程遺留的。
    近期的 QUEUED 列（等待 worker）一律算數。

    Args:
        session: 非同步 DB Session。
        holding_lock: 呼叫端自己持有鎖時設為 ``True``：遺留的 RUNNING 列在取得鎖
            時已改標失敗，只需看 QUEUED 列。
    """
    if not holding_lock:
        running = await session.scalar(
            select(PipelineRun.id)
            .where(PipelineRun.status == PipelineRunStatus.RUNNING)
            .limit(1)
        )
        if running is not None and is_pipeline_lock_held():
            return running
    return await session.scalar(
        select(PipelineRun.id)
        .where(
            PipelineRun.status == PipelineRunStatus.QUEUED,
            PipelineRun.created_at >= datetime.now(UTC) - _QUEUED_RUN_MAX_AGE,
        )
        .limit(1)
    )


async def trigger_bank_pipeline(
    session_factory: AsyncSessionFactory,
    *,
    bank_code: str,
    from_stage: PipelineStageName | None = None,
    to_stage: PipelineStageName | None = None,
    force: bool = False,
    year: int | None = None,
    month: int | None = None,
    confirm: bool = False,
    pipeline_runner: TrackedPipelineRunner | None = None,
    notify_job: NotifyJob | None = None,
) -> ServiceProjection[TriggerBankPipelineResult]:
    """Run one single-bank pipeline synchronously and record it in ``pipeline_runs``.

    Mirrors the CLI lifecycle (#309) with ``triggered_by="mcp"`` while keeping
    the returned DTO strictly redacted and secret-free.
    """
    try:
        normalized_bank = normalize_bank_code(bank_code)
    except ValueError as exc:
        raise AgentQueryError(QueryErrorKind.INVALID_ARGUMENT) from exc
    if confirm is not True:
        raise AgentQueryError(QueryErrorKind.PIPELINE_CONFIRMATION_REQUIRED)
    _validate_stage_order(from_stage, to_stage)

    try:
        options = PipelineOptions(
            force=force,
            bank_code=normalized_bank,
            year=year,
            month=month,
            from_stage=from_stage,
            to_stage=to_stage,
        )
    except ValueError as exc:
        raise AgentQueryError(QueryErrorKind.INVALID_ARGUMENT) from exc

    if notify_job is None:
        from ccas.bot.job import run_notify_job

        resolved_notify_job: NotifyJob = run_notify_job
    else:
        resolved_notify_job = notify_job

    async def _before_start(session: AsyncSession) -> None:
        known_bank = await session.scalar(
            select(BankConfig.bank_code).where(BankConfig.bank_code == normalized_bank)
        )
        if known_bank is None:
            raise AgentQueryError(QueryErrorKind.INVALID_ARGUMENT)
        active_id = await active_pipeline_run_id(session, holding_lock=True)
        if active_id is not None:
            raise AgentQueryError(QueryErrorKind.PIPELINE_ALREADY_RUNNING, id=active_id)

    try:
        tracked = await run_tracked_pipeline(
            session_factory,
            options,
            triggered_by="mcp",
            notify_job=resolved_notify_job,
            pipeline_runner=pipeline_runner
            if pipeline_runner is not None
            else run_pipeline,
            before_start=_before_start,
        )
    except PipelineAlreadyRunningError as exc:
        raise AgentQueryError(
            QueryErrorKind.PIPELINE_ALREADY_RUNNING, id=exc.run_id
        ) from exc
    run_id = tracked.run_id
    summary = tracked.summary
    lifecycle_result = tracked.lifecycle

    status_val = lifecycle_result.status.value
    term_val = (
        lifecycle_result.terminal_reason.value
        if lifecycle_result.terminal_reason is not None
        else None
    )
    stages: list[TriggerBankPipelineStage] = []
    for ss in summary.stages:
        ok, fail = RunLifecycle.stage_progress(ss)
        stages.append(
            TriggerBankPipelineStage(
                stage=ss.stage,
                ok=ok,
                fail=fail,
                counts=dict(ss.counts),
                errors=_sanitize_stage_errors(fail, ss.errors),
            )
        )

    outcome = TriggerBankPipelineOutcome(
        run_id=run_id,
        bank_code=normalized_bank,
        status=status_val,  # type: ignore[arg-type]
        terminal_reason=term_val,
        total_seconds=summary.total_seconds,
        stages=stages,
        error_message=_derive_pipeline_error_message(
            status_val, term_val, bool(lifecycle_result.error_message)
        ),
    )
    return ServiceProjection(payload=TriggerBankPipelineResult(data=outcome))
