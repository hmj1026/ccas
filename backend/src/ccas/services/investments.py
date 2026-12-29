"""Broker statement queries and single-statement retry shared by the CLI and MCP.

Every string that comes from a mail or a PDF is masked here (ADR-0007).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ccas.config import Settings
from ccas.investments.config import (
    BrokersConfig,
    BrokersConfigError,
    load_brokers_config,
)
from ccas.investments.runs import (
    CollectorFn,
    InvestmentRunInProgressError,
    execute_investment_run,
)
from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.services.redaction import (
    RedactionSecretsError,
    load_redaction_secrets,
    redact_text,
)
from ccas.services.schemas import (
    INVESTMENT_TEXT_DEFAULT_LIMIT,
    InvestmentStatementItem,
    InvestmentStatementsPage,
    InvestmentStatementText,
    InvestmentStatementTextResult,
    PageMeta,
    RetryInvestmentStatementOutcome,
    RetryInvestmentStatementResult,
    ServiceProjection,
)
from ccas.storage.investments import read_statement_text
from ccas.storage.models import (
    InvestmentErrorCode,
    InvestmentStatement,
    InvestmentStatementStatus,
    PipelineRunStatus,
)
from ccas.storage.secrets import MasterKeyMismatchError

logger = logging.getLogger(__name__)

_PASSWORD_PROBLEM_STATUSES = frozenset(
    {
        InvestmentStatementStatus.PASSWORD_MISSING,
        InvestmentStatementStatus.DECRYPT_FAILED,
    }
)
_PASSWORD_PROBLEM_ERRORS = frozenset(
    {
        InvestmentErrorCode.PASSWORD_MISSING,
        InvestmentErrorCode.PASSWORD_REJECTED,
    }
)
_RETRY_FAILED_MESSAGE = (
    "Broker collection failed; check the statement status and the server log."
)


async def _load_secrets(session: AsyncSession, settings: Settings) -> tuple[str, ...]:
    try:
        return await load_redaction_secrets(session, settings)
    except RedactionSecretsError:
        raise AgentQueryError(QueryErrorKind.REDACTION_SECRETS_UNAVAILABLE) from None


def _hints_by_source(config: BrokersConfig) -> dict[str, str]:
    return {source.source_code: source.password_rule_hint for source in config.sources}


def _stored_hints(settings: Settings) -> dict[str, str]:
    try:
        return _hints_by_source(load_brokers_config(settings))
    except BrokersConfigError:
        logger.warning("brokers.yaml is invalid; password hints are omitted")
        return {}


def _to_item(
    row: InvestmentStatement, secrets: tuple[str, ...], hints: Mapping[str, str]
) -> InvestmentStatementItem:
    def _masked(value: str | None) -> str | None:
        return None if value is None else redact_text(value, secrets)

    needs_hint = (
        row.status in _PASSWORD_PROBLEM_STATUSES
        or row.error_code in _PASSWORD_PROBLEM_ERRORS
    )
    return InvestmentStatementItem(
        id=row.id,
        source_code=row.source_code,
        broker_code=row.broker_code,
        document_type=row.document_type,
        subject=_masked(row.subject),
        original_filename=_masked(row.original_filename),
        message_date=row.message_date,
        status=row.status.value,
        error_code=row.error_code.value if row.error_code is not None else None,
        password_rule_hint=_masked(hints.get(row.source_code)) if needs_hint else None,
        candidate_count=row.candidate_count,
        attempt_count=row.attempt_count,
        page_count=row.page_count,
        text_chars=row.text_chars,
        updated_at=row.updated_at,
    )


async def list_investment_statements(
    session: AsyncSession,
    settings: Settings,
    *,
    source_code: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> ServiceProjection[InvestmentStatementsPage]:
    """List stored broker statements, newest first; works while collection is off."""
    filters: list[Any] = []
    if source_code is not None:
        filters.append(InvestmentStatement.source_code == source_code)
    if status is not None:
        filters.append(InvestmentStatement.status == InvestmentStatementStatus(status))

    secrets = await _load_secrets(session, settings)
    total = int(
        await session.scalar(
            select(func.count()).select_from(InvestmentStatement).where(*filters)
        )
        or 0
    )
    rows = (
        await session.scalars(
            select(InvestmentStatement)
            .where(*filters)
            .order_by(
                desc(
                    func.coalesce(
                        InvestmentStatement.message_date,
                        InvestmentStatement.created_at,
                    )
                ),
                desc(InvestmentStatement.id),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    hints = _stored_hints(settings)
    total_pages = max(1, math.ceil(total / page_size))
    return ServiceProjection(
        payload=InvestmentStatementsPage(
            data=[_to_item(row, secrets, hints) for row in rows],
            pagination=PageMeta(
                page=page,
                page_size=page_size,
                total=total,
                total_pages=total_pages,
                has_next=page < total_pages,
            ),
        )
    )


async def get_investment_statement_text(
    session: AsyncSession,
    settings: Settings,
    *,
    statement_id: int,
    offset: int = 0,
    limit: int = INVESTMENT_TEXT_DEFAULT_LIMIT,
) -> ServiceProjection[InvestmentStatementTextResult]:
    """Return one slice of the masked statement text."""
    row = await session.get(InvestmentStatement, statement_id)
    if row is None:
        raise AgentQueryError(
            QueryErrorKind.INVESTMENT_STATEMENT_NOT_FOUND, id=statement_id
        )
    secrets = await _load_secrets(session, settings)
    try:
        raw_text = read_statement_text(row, settings.master_key_manager)
    except MasterKeyMismatchError, ValueError:
        raise AgentQueryError(QueryErrorKind.INVESTMENT_TEXT_DECRYPT_FAILED) from None
    if raw_text is None:
        raise AgentQueryError(QueryErrorKind.INVESTMENT_STATEMENT_TEXT_NOT_AVAILABLE)

    masked = redact_text(raw_text, secrets)
    end = offset + limit
    return ServiceProjection(
        payload=InvestmentStatementTextResult(
            data=InvestmentStatementText(
                statement=_to_item(row, secrets, _stored_hints(settings)),
                text=masked[offset:end],
                offset=offset,
                total_chars=len(masked),
                next_offset=end if end < len(masked) else None,
            )
        )
    )


async def retry_investment_statement(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    statement_id: int,
    confirm: bool = False,
    collector: CollectorFn | None = None,
    gmail_service: Any = None,
) -> ServiceProjection[RetryInvestmentStatementResult]:
    """Collect one statement again inline; terminal statements stay as they are."""
    if confirm is not True:
        raise AgentQueryError(QueryErrorKind.INVESTMENT_CONFIRMATION_REQUIRED)
    try:
        config = load_brokers_config(settings)
    except BrokersConfigError:
        raise AgentQueryError(QueryErrorKind.INVALID_BROKERS_CONFIG) from None
    if not config.enabled:
        raise AgentQueryError(QueryErrorKind.INVESTMENTS_DISABLED)

    async with session_factory() as session:
        row = await session.get(InvestmentStatement, statement_id)
        if row is None:
            raise AgentQueryError(
                QueryErrorKind.INVESTMENT_STATEMENT_NOT_FOUND, id=statement_id
            )
        if not any(
            source.enabled and source.source_code == row.source_code
            for source in config.sources
        ):
            raise AgentQueryError(QueryErrorKind.INVESTMENT_SOURCE_UNAVAILABLE)
        # Before the run: without them its result could not be returned.
        secrets = await _load_secrets(session, settings)

    try:
        run = await execute_investment_run(
            session_factory,
            settings,
            triggered_by="mcp",
            statement_id=statement_id,
            collector=collector,
            gmail_service=gmail_service,
        )
    except InvestmentRunInProgressError:
        raise AgentQueryError(QueryErrorKind.INVESTMENT_RUN_ALREADY_RUNNING) from None

    async with session_factory() as session:
        row = await session.get(InvestmentStatement, statement_id)
        if row is None:
            raise AgentQueryError(
                QueryErrorKind.INVESTMENT_STATEMENT_NOT_FOUND, id=statement_id
            )
        statement = _to_item(row, secrets, _hints_by_source(config))

    succeeded = run.status == PipelineRunStatus.SUCCEEDED
    return ServiceProjection(
        payload=RetryInvestmentStatementResult(
            data=RetryInvestmentStatementOutcome(
                run_id=run.id,
                status=run.status.value,
                error_message=None if succeeded else _RETRY_FAILED_MESSAGE,
                statement=statement,
            )
        )
    )
