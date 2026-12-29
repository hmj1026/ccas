"""Integration tests for broker investment CLI commands."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml
from click.testing import CliRunner
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.cli import cli
from ccas.storage.models import (
    Base,
    InvestmentErrorCode,
    InvestmentRun,
    InvestmentStatement,
    InvestmentStatementStatus,
    PipelineRunStatus,
)
from tests.conftest import build_test_settings


def _write_cfg(
    tmp_path: Path,
    *,
    enabled: bool = True,
    source_enabled: bool = True,
    hint: str = "ID uppercase",
) -> Path:
    path = tmp_path / "brokers.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "enabled": enabled,
                "lookback_days": 120,
                "sources": [
                    {
                        "source_code": "YUANTA_SEC_MONTHLY",
                        "enabled": source_enabled,
                        "broker_code": "YUANTA_SEC",
                        "broker_name": "Synthetic Broker",
                        "document_type": "monthly_statement",
                        "content": "pdf",
                        "gmail_filter": "from:broker@example.invalid subject:synth",
                        "password_ref": "YUANTA_SEC",
                        "password_rule_hint": hint,
                        "parser": "text_export",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


async def _setup_db(db_path: Path) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )


def _invoke_with_env(
    args: list[str], db_path: Path, tmp_path: Path, cfg_path: Path
) -> Any:
    settings = build_test_settings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    with patch("ccas.investments.cli.get_settings", return_value=settings):
        with (
            patch("ccas.config.get_settings", return_value=settings),
            patch("ccas.storage.database.get_settings", return_value=settings),
        ):
            from ccas.storage.database import get_engine, get_session_factory

            get_engine.cache_clear()
            get_session_factory.cache_clear()
            try:
                return CliRunner().invoke(cli, args)
            finally:
                get_engine.cache_clear()
                get_session_factory.cache_clear()


def test_collect_investments_envelopes_and_exit_codes(tmp_path: Path) -> None:
    db_path = tmp_path / "cli.db"
    engine, factory = asyncio.run(_setup_db(db_path))
    try:
        # Missing config -> investments_disabled (exit 2), no run row
        res = _invoke_with_env(
            ["collect-investments"], db_path, tmp_path, tmp_path / "missing.yaml"
        )
        assert res.exit_code == 2
        assert json.loads(res.stdout)["code"] == "investments_disabled"

        # Invalid config -> invalid_brokers_config (exit 2)
        bad_cfg = tmp_path / "bad.yaml"
        bad_cfg.write_text("enabled: [broken", encoding="utf-8")
        res = _invoke_with_env(["collect-investments"], db_path, tmp_path, bad_cfg)
        assert res.exit_code == 2
        assert json.loads(res.stdout)["code"] == "invalid_brokers_config"

        # Global off -> investments_disabled (exit 2)
        off_cfg = _write_cfg(tmp_path, enabled=False)
        res = _invoke_with_env(["collect-investments"], db_path, tmp_path, off_cfg)
        assert res.exit_code == 2
        assert json.loads(res.stdout)["code"] == "investments_disabled"

        on_cfg = _write_cfg(tmp_path, enabled=True)

        # Invalid flag combinations -> invalid_argument (exit 2)
        for bad_args in (
            [
                "collect-investments",
                "--statement-id",
                "1",
                "--source",
                "YUANTA_SEC_MONTHLY",
            ],
            ["collect-investments", "--statement-id", "1", "--year", "2026"],
            ["collect-investments", "--statement-id", "1", "--month", "5"],
            ["collect-investments", "--force"],
            ["collect-investments", "--source", "bad!source"],
        ):
            res = _invoke_with_env(bad_args, db_path, tmp_path, on_cfg)
            assert res.exit_code == 2, bad_args
            assert json.loads(res.stdout)["code"] == "invalid_argument"

        # Unknown / disabled source -> unknown_source (exit 2)
        res = _invoke_with_env(
            ["collect-investments", "--source", "NO_SUCH_SOURCE"],
            db_path,
            tmp_path,
            on_cfg,
        )
        assert res.exit_code == 2
        assert json.loads(res.stdout)["code"] == "unknown_source"

        # Unknown statement id -> statement_not_found (exit 2)
        res = _invoke_with_env(
            ["collect-investments", "--statement-id", "999"],
            db_path,
            tmp_path,
            on_cfg,
        )
        assert res.exit_code == 2
        assert json.loads(res.stdout)["code"] == "statement_not_found"

        # No run rows created by any rejected call
        async def _count_runs() -> int:
            async with factory() as session:
                return len((await session.scalars(select(InvestmentRun))).all())

        assert asyncio.run(_count_runs()) == 0

        # Active run -> run_in_progress (exit 2)
        async def _seed_active() -> None:
            async with factory() as session:
                session.add(
                    InvestmentRun(
                        id="active-run",
                        job_id="active-job",
                        status=PipelineRunStatus.RUNNING,
                        triggered_by="scheduler",
                        params={},
                        source_summary=[],
                        started_at=datetime.now(UTC),
                        created_at=datetime.now(UTC),
                    )
                )
                await session.commit()

        asyncio.run(_seed_active())
        res = _invoke_with_env(["collect-investments"], db_path, tmp_path, on_cfg)
        assert res.exit_code == 2
        assert json.loads(res.stdout)["code"] == "run_in_progress"
    finally:
        asyncio.run(engine.dispose())


def test_list_investment_statements_works_disabled_and_redacts_fields(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "list.db"
    engine, factory = asyncio.run(_setup_db(db_path))
    off_cfg = _write_cfg(tmp_path, enabled=False, hint="Uppercase ID")
    try:

        async def _seed() -> None:
            now = datetime.now(UTC)
            async with factory() as session:
                session.add_all(
                    [
                        InvestmentStatement(
                            source_code="YUANTA_SEC_MONTHLY",
                            broker_code="YUANTA_SEC",
                            document_type="monthly_statement",
                            gmail_message_id="m-old",
                            gmail_part_id="1",
                            message_date=now - timedelta(days=5),
                            subject="SECRET_SUBJECT_1",
                            original_filename="SECRET_FILE_1.pdf",
                            status=InvestmentStatementStatus.EXPORTED,
                            encrypted_text="gAAAASECRET_CIPHER",
                            page_count=2,
                            text_chars=120,
                            candidate_count=1,
                            attempt_count=1,
                        ),
                        InvestmentStatement(
                            source_code="YUANTA_SEC_MONTHLY",
                            broker_code="YUANTA_SEC",
                            document_type="monthly_statement",
                            gmail_message_id="m-new",
                            gmail_part_id="1",
                            message_date=now - timedelta(days=1),
                            subject="SECRET_SUBJECT_2",
                            original_filename="SECRET_FILE_2.pdf",
                            status=InvestmentStatementStatus.PASSWORD_MISSING,
                            error_code=InvestmentErrorCode.PASSWORD_MISSING,
                            candidate_count=0,
                            attempt_count=0,
                        ),
                    ]
                )
                await session.commit()

        asyncio.run(_seed())
        res = _invoke_with_env(
            [
                "list-investment-statements",
                "--source",
                "yuanta_sec_monthly",
                "--page",
                "1",
                "--page-size",
                "10",
            ],
            db_path,
            tmp_path,
            off_cfg,
        )
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload["pagination"] == {
            "page": 1,
            "page_size": 10,
            "total": 2,
            "total_pages": 1,
            "has_next": False,
        }
        items = payload["data"]
        assert len(items) == 2
        # Newest first
        assert items[0]["status"] == "password_missing"
        assert items[0]["password_rule_hint"] == "Uppercase ID"
        assert items[1]["status"] == "exported"
        assert items[1]["password_rule_hint"] is None
        expected_keys = {
            "id",
            "source_code",
            "broker_code",
            "document_type",
            "subject",
            "original_filename",
            "message_date",
            "status",
            "error_code",
            "password_rule_hint",
            "candidate_count",
            "attempt_count",
            "page_count",
            "text_chars",
            "updated_at",
        }
        assert set(items[0]) == expected_keys
        for forbidden in (
            "SECRET_CIPHER",
            "example.invalid",
        ):
            assert forbidden not in res.stdout
    finally:
        asyncio.run(engine.dispose())


def test_collect_investments_exit_zero_and_one(tmp_path: Path) -> None:
    db_path = tmp_path / "exec.db"
    engine, _factory = asyncio.run(_setup_db(db_path))
    on_cfg = _write_cfg(tmp_path, enabled=True)
    try:

        async def _fake_succeed(*_args: Any, **_kwargs: Any) -> InvestmentRun:
            return InvestmentRun(
                id="run-ok",
                job_id="run-ok",
                status=PipelineRunStatus.SUCCEEDED,
                triggered_by="cli",
                params={},
                source_summary=[
                    {
                        "source_code": "YUANTA_SEC_MONTHLY",
                        "found": 1,
                        "new": 1,
                        "skipped": 0,
                        "status_counts": {"exported": 1},
                        "error": None,
                    }
                ],
            )

        async def _fake_fail(*_args: Any, **_kwargs: Any) -> InvestmentRun:
            return InvestmentRun(
                id="run-fail",
                job_id="run-fail",
                status=PipelineRunStatus.FAILED,
                triggered_by="cli",
                params={},
                source_summary=[],
                error_message="Gmail authentication failed (GmailAuthError)",
            )

        with patch(
            "ccas.investments.cli.execute_investment_run", side_effect=_fake_succeed
        ):
            res = _invoke_with_env(
                ["collect-investments", "--source", "yuanta_sec_monthly"],
                db_path,
                tmp_path,
                on_cfg,
            )
        assert res.exit_code == 0, res.output
        assert json.loads(res.stdout)["status"] == "succeeded"

        with patch(
            "ccas.investments.cli.execute_investment_run", side_effect=_fake_fail
        ):
            res = _invoke_with_env(["collect-investments"], db_path, tmp_path, on_cfg)
        assert res.exit_code == 1, res.output
        assert json.loads(res.stdout)["status"] == "failed"
    finally:
        asyncio.run(engine.dispose())


def test_collect_investments_statement_id_disabled_source_returns_unknown_source(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cli_disabled_src.db"
    engine, factory = asyncio.run(_setup_db(db_path))
    cfg = _write_cfg(tmp_path, enabled=True, source_enabled=False)
    try:

        async def _seed() -> int:
            async with factory() as session:
                row = InvestmentStatement(
                    source_code="YUANTA_SEC_MONTHLY",
                    broker_code="YUANTA_SEC",
                    document_type="monthly_statement",
                    gmail_message_id="m-dis",
                    gmail_part_id="1",
                    status=InvestmentStatementStatus.PENDING,
                )
                session.add(row)
                await session.commit()
                return row.id

        stmt_id = asyncio.run(_seed())
        res = _invoke_with_env(
            ["collect-investments", "--statement-id", str(stmt_id)],
            db_path,
            tmp_path,
            cfg,
        )
        assert res.exit_code == 2
        assert json.loads(res.stdout)["code"] == "unknown_source"
    finally:
        asyncio.run(engine.dispose())
