"""Opt-in Agent operational services (Gmail auth check & single-bank pipeline)."""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings, get_settings
from ccas.ingestor.auth import GMAIL_SCOPES
from ccas.ingestor.gmail_connection import (
    GmailConnectionService,
    GmailOAuthConfig,
    TokenExchange,
)
from ccas.pipeline.lifecycle import (
    AsyncSessionFactory,
    DbLifecycleStore,
    LifecycleResult,
    RunLifecycle,
)
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.orchestrator import STAGE_ORDER, NotifyJob, run_pipeline
from ccas.pipeline.progress import DbProgressReporter, ProgressReporter
from ccas.pipeline.summary import PipelineSummary
from ccas.services.pipeline import (
    _derive_pipeline_error_message,
    _sanitize_stage_errors,
)
from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.services.schemas import (
    BANK_CODE_PATTERN,
    GmailAuthStatus,
    GmailAuthStatusResult,
    PipelineStageName,
    ServiceProjection,
    TriggerBankPipelineOutcome,
    TriggerBankPipelineResult,
    TriggerBankPipelineStage,
)
from ccas.storage.models import (
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)

logger = logging.getLogger(__name__)

_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105
_STATE_TTL_MINUTES = 10
_CALLBACK_PATH = "/setup/gmail/callback"


class PipelineRunner(Protocol):
    """Callable shape matching ``ccas.pipeline.orchestrator.run_pipeline``."""

    async def __call__(
        self,
        session: AsyncSession,
        options: PipelineOptions | None = None,
        progress_reporter: ProgressReporter | None = None,
        *,
        notify_job: NotifyJob,
    ) -> PipelineSummary: ...


class _NoopGoogleOAuth:
    """Fail-closed OAuth port: MCP status checks must never mutate OAuth state."""

    async def exchange_code(
        self,
        code: str,
        client_id: str,
        client_secret: str,
        verifier: str,
        redirect_uri: str,
    ) -> TokenExchange:
        raise RuntimeError("OAuth code exchange is unavailable in MCP operations")

    async def fetch_email(self, access_token: str) -> str | None:
        raise RuntimeError("OAuth profile fetch is unavailable in MCP operations")

    async def revoke(self, token: str) -> None:
        raise RuntimeError("OAuth revoke is unavailable in MCP operations")


def _build_gmail_connection_service(settings: Settings) -> GmailConnectionService:
    config = GmailOAuthConfig(
        redirect_uri=f"{settings.get_public_base_url()}{_CALLBACK_PATH}",
        scopes=GMAIL_SCOPES,
        state_ttl=timedelta(minutes=_STATE_TTL_MINUTES),
        token_uri=_GOOGLE_TOKEN_URL,
    )
    return GmailConnectionService(
        credentials_path=Path(settings.gmail_credentials_path),
        token_path=Path(settings.gmail_token_path),
        manager=settings.master_key_manager,
        google=_NoopGoogleOAuth(),
        config=config,
    )


async def get_gmail_auth_status(
    *,
    verify: bool = False,
    settings: Settings | None = None,
    gmail_service: GmailConnectionService | None = None,
) -> ServiceProjection[GmailAuthStatusResult]:
    """Return safe Gmail OAuth connection and validity status without secrets."""
    service = (
        gmail_service
        if gmail_service is not None
        else _build_gmail_connection_service(settings or get_settings())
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


def _validate_bank_code(bank_code: str) -> str:
    normalized = bank_code.strip().upper()
    if not BANK_CODE_PATTERN.fullmatch(normalized):
        raise AgentQueryError(QueryErrorKind.INVALID_ARGUMENT)
    return normalized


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
    pipeline_runner: PipelineRunner | None = None,
    notify_job: NotifyJob | None = None,
) -> ServiceProjection[TriggerBankPipelineResult]:
    """Run one single-bank pipeline synchronously and record it in ``pipeline_runs``.

    Mirrors the CLI lifecycle (#309) with ``triggered_by="mcp"`` while keeping
    the returned DTO strictly redacted and secret-free.
    """
    normalized_bank = _validate_bank_code(bank_code)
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

    runner: PipelineRunner = (
        pipeline_runner if pipeline_runner is not None else run_pipeline
    )
    if notify_job is None:
        from ccas.bot.job import run_notify_job

        resolved_notify_job: NotifyJob = run_notify_job
    else:
        resolved_notify_job = notify_job

    run_id = str(uuid4())
    store = DbLifecycleStore(session_factory)
    async with session_factory() as session:
        session.add(
            PipelineRun(
                id=run_id,
                job_id=run_id,
                status=PipelineRunStatus.QUEUED,
                triggered_by="mcp",
                params=options.to_dict(),
                stage_summary=[],
            )
        )
        await session.commit()

    await store.persist_progress(run_id)
    reporter = DbProgressReporter(run_id, session_factory)
    try:
        async with session_factory() as session:
            summary = await runner(
                session,
                options,
                progress_reporter=reporter,
                notify_job=resolved_notify_job,
            )
    except BaseException as exc:
        # Deliberately catch BaseException (including CancelledError /
        # KeyboardInterrupt) so the run never leaks in RUNNING state.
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
                "Failed to mark MCP pipeline run %s as failed",
                run_id,
                exc_info=True,
            )
        raise

    lifecycle_result = RunLifecycle.classify(summary)
    await store.persist_terminal(run_id, lifecycle_result)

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
