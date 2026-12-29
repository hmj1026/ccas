"""Broker statement collection and listing CLI commands (JSON-only stdout)."""

from __future__ import annotations

import asyncio
import json
import math
import sys
from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

import click
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import get_settings
from ccas.investments.config import (
    BrokersConfig,
    BrokersConfigError,
    load_brokers_config,
)
from ccas.investments.runs import (
    InvestmentRunInProgressError,
    execute_investment_run,
    has_active_run,
)
from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.models import (
    InvestmentErrorCode,
    InvestmentStatement,
    InvestmentStatementStatus,
    PipelineRunStatus,
)
from ccas.storage.paths import normalize_bank_code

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


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _emit_error(code: str, message: str) -> NoReturn:
    _emit_json({"code": code, "message": message})
    sys.exit(2)


def _normalize_source_option(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return normalize_bank_code(value)
    except ValueError as exc:
        raise click.UsageError("Invalid broker source code.") from exc


async def _run_with_session[T](
    coro_factory: Callable[[AsyncSession], Awaitable[T]],
) -> T:
    from ccas.storage.database import get_engine, get_session_factory

    session_factory = get_session_factory()
    engine = get_engine()
    try:
        async with session_factory() as session:
            return await coro_factory(session)
    finally:
        await engine.dispose()
        get_engine.cache_clear()
        get_session_factory.cache_clear()


@click.command(
    "collect-investments",
    help="Collect enabled broker statements inline and output JSON.",
)
@click.option(
    "--source", "source_code", type=str, default=None, help="Broker source code."
)
@click.option("--statement-id", type=int, default=None, help="Single statement ID.")
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help=(
        "Re-collect a terminal statement (requires --statement-id; excludes app_only)."
    ),
)
@click.option("--year", type=int, default=None, help="Filter year (2000-2099).")
@click.option("--month", type=int, default=None, help="Filter month (1-12).")
def collect_investments_command(
    source_code: str | None,
    statement_id: int | None,
    force: bool,
    year: int | None,
    month: int | None,
) -> None:
    normalized_source = _normalize_source_option(source_code)
    if statement_id is not None and (
        normalized_source is not None or year is not None or month is not None
    ):
        raise click.UsageError(
            "--statement-id cannot be combined with --source, --year, or --month."
        )
    if force and statement_id is None:
        raise click.UsageError("--force requires --statement-id.")
    if year is not None or month is not None:
        try:
            PipelineOptions(year=year, month=month)
        except ValueError as exc:
            raise click.UsageError("Invalid --year or --month value.") from exc

    settings = get_settings()
    try:
        config = load_brokers_config(settings)
    except BrokersConfigError as exc:
        _emit_error("invalid_brokers_config", str(exc))

    if not config.enabled:
        _emit_error(
            "investments_disabled",
            "Broker statement collection is disabled.",
        )

    enabled_codes = {source.source_code for source in config.sources if source.enabled}
    if normalized_source is not None and normalized_source not in enabled_codes:
        _emit_error(
            "unknown_source",
            "Broker source is not configured or not enabled.",
        )

    async def _execute() -> tuple[str | None, Any]:
        from ccas.storage.database import get_engine, get_session_factory

        session_factory = get_session_factory()
        engine = get_engine()
        try:
            async with session_factory() as session:
                if statement_id is not None:
                    row = await session.get(InvestmentStatement, statement_id)
                    if row is None:
                        return "statement_not_found", None
                    if row.source_code not in enabled_codes:
                        return "unknown_source", None
                if await has_active_run(session):
                    return "run_in_progress", None

            try:
                run = await execute_investment_run(
                    session_factory,
                    settings,
                    triggered_by="cli",
                    source_code=normalized_source,
                    statement_id=statement_id,
                    force=force,
                    year=year,
                    month=month,
                )
            except InvestmentRunInProgressError:
                return "run_in_progress", None
            return None, run
        finally:
            await engine.dispose()
            get_engine.cache_clear()
            get_session_factory.cache_clear()

    error_code, run = asyncio.run(_execute())
    if error_code == "statement_not_found":
        _emit_error("statement_not_found", "Investment statement not found.")
    if error_code == "unknown_source":
        _emit_error(
            "unknown_source",
            "Broker source is not configured or not enabled.",
        )
    if error_code == "run_in_progress":
        _emit_error(
            "run_in_progress",
            "Another broker collection run is already in progress.",
        )

    _emit_json(
        {
            "run_id": run.id,
            "status": run.status.value,
            "source_summary": run.source_summary,
            "error_message": run.error_message,
        }
    )
    if run.status != PipelineRunStatus.SUCCEEDED:
        sys.exit(1)


@click.command(
    "list-investment-statements",
    help="List stored broker statements as JSON (works while collection is disabled).",
)
@click.option(
    "--source", "source_code", type=str, default=None, help="Broker source code."
)
@click.option(
    "--status",
    "status_value",
    type=click.Choice(
        [s.value for s in InvestmentStatementStatus], case_sensitive=False
    ),
    default=None,
    help="Filter by statement status.",
)
@click.option("--page", type=int, default=1, help="Page number (>= 1).")
@click.option("--page-size", type=int, default=20, help="Page size (1-100).")
def list_investment_statements_command(
    source_code: str | None,
    status_value: str | None,
    page: int,
    page_size: int,
) -> None:
    normalized_source = _normalize_source_option(source_code)
    if page < 1:
        raise click.UsageError("--page must be >= 1.")
    if not (1 <= page_size <= 100):
        raise click.UsageError("--page-size must be between 1 and 100.")
    status_filter = (
        InvestmentStatementStatus(status_value.lower())
        if status_value is not None
        else None
    )

    settings = get_settings()
    config: BrokersConfig | None
    try:
        config = load_brokers_config(settings)
    except BrokersConfigError:
        config = None
    hints_by_source = (
        {source.source_code: source.password_rule_hint for source in config.sources}
        if config is not None
        else {}
    )

    async def _query(session: AsyncSession) -> dict[str, Any]:
        filters: list[Any] = []
        if normalized_source is not None:
            filters.append(InvestmentStatement.source_code == normalized_source)
        if status_filter is not None:
            filters.append(InvestmentStatement.status == status_filter)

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

        items: list[dict[str, Any]] = []
        for row in rows:
            needs_hint = (
                row.status in _PASSWORD_PROBLEM_STATUSES
                or row.error_code in _PASSWORD_PROBLEM_ERRORS
            )
            hint = hints_by_source.get(row.source_code) if needs_hint else None
            # Omit subject, original_filename, and encrypted_text until redaction lands.
            items.append(
                {
                    "id": row.id,
                    "source_code": row.source_code,
                    "broker_code": row.broker_code,
                    "document_type": row.document_type,
                    "message_date": (
                        row.message_date.isoformat()
                        if row.message_date is not None
                        else None
                    ),
                    "status": row.status.value,
                    "error_code": (
                        row.error_code.value if row.error_code is not None else None
                    ),
                    "password_rule_hint": hint,
                    "candidate_count": row.candidate_count,
                    "attempt_count": row.attempt_count,
                    "page_count": row.page_count,
                    "text_chars": row.text_chars,
                    "updated_at": row.updated_at.isoformat(),
                }
            )

        total_pages = max(1, math.ceil(total / page_size))
        return {
            "data": items,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages,
            },
        }

    _emit_json(asyncio.run(_run_with_session(_query)))
