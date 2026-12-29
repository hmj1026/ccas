"""Broker statement collection and listing CLI commands (JSON-only stdout)."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

import click
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ccas.config import get_settings
from ccas.investments.config import (
    BrokersConfigError,
    load_brokers_config,
)
from ccas.investments.runs import (
    InvestmentRunInProgressError,
    execute_investment_run,
)
from ccas.services.investments import (
    get_investment_statement_text,
    list_investment_statements,
)
from ccas.services.query_errors import (
    AgentQueryError,
    public_query_error,
    public_unexpected_error,
)
from ccas.services.schemas import (
    INVESTMENT_TEXT_DEFAULT_LIMIT,
    INVESTMENT_TEXT_MAX_LIMIT,
    ServiceProjection,
)
from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.models import (
    InvestmentStatement,
    InvestmentStatementStatus,
    PipelineRunStatus,
)
from ccas.storage.paths import normalize_bank_code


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


async def _run_with_db[T](
    coro_factory: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]],
) -> T:
    from ccas.storage.database import get_engine, get_session_factory

    session_factory = get_session_factory()
    engine = get_engine()
    try:
        return await coro_factory(session_factory)
    finally:
        await engine.dispose()
        get_engine.cache_clear()
        get_session_factory.cache_clear()


def _run_query(
    query: Callable[[AsyncSession], Awaitable[ServiceProjection[Any]]],
) -> None:
    async def _execute(
        session_factory: async_sessionmaker[AsyncSession],
    ) -> ServiceProjection[Any]:
        async with session_factory() as session:
            return await query(session)

    try:
        projection = asyncio.run(_run_with_db(_execute))
    except AgentQueryError as exc:
        _emit_json(public_query_error(exc))
        sys.exit(2)
    except Exception as exc:
        # The exception text may hold SQL parameters or stored values.
        _emit_json(public_unexpected_error(exc))
        sys.exit(2)
    _emit_json(projection.payload.model_dump(mode="json"))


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

    async def _execute(
        session_factory: async_sessionmaker[AsyncSession],
    ) -> tuple[str | None, Any]:
        if statement_id is not None:
            async with session_factory() as session:
                row = await session.get(InvestmentStatement, statement_id)
                if row is None:
                    return "statement_not_found", None
                if row.source_code not in enabled_codes:
                    return "unknown_source", None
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

    error_code, run = asyncio.run(_run_with_db(_execute))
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
    settings = get_settings()
    _run_query(
        lambda session: list_investment_statements(
            session,
            settings,
            source_code=normalized_source,
            status=status_value,
            page=page,
            page_size=page_size,
        )
    )


@click.command(
    "get-investment-statement-text",
    help="Print one slice of a stored statement's masked text as JSON.",
)
@click.argument("statement_id", type=click.IntRange(min=1))
@click.option(
    "--offset", type=click.IntRange(min=0), default=0, help="First character."
)
@click.option(
    "--limit",
    type=click.IntRange(min=1, max=INVESTMENT_TEXT_MAX_LIMIT),
    default=INVESTMENT_TEXT_DEFAULT_LIMIT,
    help="Maximum number of characters.",
)
def get_investment_statement_text_command(
    statement_id: int, offset: int, limit: int
) -> None:
    settings = get_settings()
    _run_query(
        lambda session: get_investment_statement_text(
            session, settings, statement_id=statement_id, offset=offset, limit=limit
        )
    )
