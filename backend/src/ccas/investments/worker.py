"""RQ worker entry point for broker statement collection."""

from __future__ import annotations

import asyncio
from typing import Any

from ccas.config import get_settings
from ccas.investments.runs import execute_investment_run


def collect_investments_sync(
    params: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Run broker statement collection in an RQ worker and dispose the DB engine."""
    from ccas.storage.database import get_engine, get_session_factory

    settings = get_settings()
    options = params or {}

    async def _run() -> dict[str, Any]:
        session_factory = get_session_factory()
        try:
            run = await execute_investment_run(
                session_factory,
                settings,
                run_id=run_id,
                triggered_by="scheduler",
                source_code=options.get("source_code"),
                statement_id=options.get("statement_id"),
                force=bool(options.get("force", False)),
                year=options.get("year"),
                month=options.get("month"),
            )
            return {
                "run_id": run.id,
                "status": run.status.value,
                "source_summary": run.source_summary,
                "error_message": run.error_message,
            }
        finally:
            await get_engine().dispose()

    return asyncio.run(_run())
