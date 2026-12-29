"""Brokerage statement storage."""

import sqlite3
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from ccas.storage.investments import (
    export_statement_text,
    password_ref_conflicts,
    read_statement_text,
)
from ccas.storage.models import (
    BankConfig,
    Base,
    InvestmentErrorCode,
    InvestmentRun,
    InvestmentStatement,
    InvestmentStatementStatus,
    PipelineRunStatus,
)
from ccas.storage.secrets import MasterKeyManager


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
    await engine.dispose()


def statement(source: str, part: str = "1") -> InvestmentStatement:
    return InvestmentStatement(
        source_code=source,
        broker_code="yuanta_sec",
        document_type="monthly_statement",
        gmail_message_id="msg",
        gmail_part_id=part,
    )


async def test_unique_across_sources(session: AsyncSession) -> None:
    row = statement("first")
    session.add_all([row, statement("first", "2")])
    await session.commit()
    assert row.status == InvestmentStatementStatus.PENDING and row.attempt_count == 0
    assert row.source_code == "FIRST" and row.broker_code == "YUANTA_SEC"
    session.add(statement("second"))
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_encrypted_export(session: AsyncSession, tmp_path: Path) -> None:
    manager = MasterKeyManager(tmp_path / "master.key")
    row = statement("monthly")
    row.error_code = InvestmentErrorCode.TEXT_TIMEOUT
    row.error_reason = "timeout"
    session.add(row)
    await session.flush()
    assert read_statement_text(row, manager) is None
    plaintext = "交易明細\nA123456789"
    export_statement_text(row, manager, plaintext, page_count=2)
    await session.commit()
    await session.refresh(row)
    token = await session.scalar(select(InvestmentStatement.encrypted_text))
    assert token and plaintext not in token and manager.decrypt(token) == plaintext
    assert row.status == InvestmentStatementStatus.EXPORTED
    assert row.error_code is None and row.error_reason is None
    assert row.page_count == 2 and row.text_chars == len(plaintext)
    assert read_statement_text(row, manager) == plaintext


async def test_run_and_bank_isolation(session: AsyncSession) -> None:
    run = InvestmentRun(id="run", job_id="job", triggered_by="manual")
    session.add_all(
        [
            run,
            BankConfig(
                bank_code="FUBON", bank_name="富邦", gmail_filter="", is_active=False
            ),
        ]
    )
    await session.commit()
    assert run.status == PipelineRunStatus.QUEUED and run.source_summary == []
    assert await password_ref_conflicts(session, "fubon")
    assert not await password_ref_conflicts(session, "fubon_sec")


def test_statement_accepts_encrypted_token(tmp_path: Path) -> None:
    token = MasterKeyManager(tmp_path / "master.key").encrypt("text")
    assert InvestmentStatement(encrypted_text=token).encrypted_text == token


def test_investment_constraints_at_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "investments.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    command.upgrade(
        Config(str(Path(__file__).resolve().parents[3] / "alembic.ini")), "head"
    )

    with closing(sqlite3.connect(path)) as db:
        insert = """
            INSERT INTO investment_statements
            (source_code, broker_code, document_type, gmail_message_id, gmail_part_id,
             created_at, updated_at)
            VALUES (?, 'YUANTA_SEC', 'monthly_statement', 'msg', ?,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """
        db.execute(insert, ("FIRST", "1"))
        db.execute(insert, ("FIRST", "2"))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(insert, ("SECOND", "1"))
        for status in InvestmentStatementStatus:
            db.execute("UPDATE investment_statements SET status = ?", (status.value,))
        for code in InvestmentErrorCode:
            db.execute("UPDATE investment_statements SET error_code = ?", (code.value,))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute("UPDATE investment_statements SET status = 'unknown'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute("UPDATE investment_statements SET error_code = 'unknown'")
        db.execute("""
            INSERT INTO investment_runs
            (id, job_id, triggered_by, params, source_summary, created_at, updated_at)
            VALUES ('run', 'job', 'manual', '{}', '[]',
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """)
        assert db.execute("SELECT status FROM investment_runs").fetchone() == (
            "queued",
        )


def test_retryable_statuses() -> None:
    assert {s.value for s in InvestmentStatementStatus if s.retryable} == {
        "pending",
        "password_missing",
        "decrypt_failed",
        "failed",
    }
