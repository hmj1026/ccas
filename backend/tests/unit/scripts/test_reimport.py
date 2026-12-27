"""Unit tests for backend/scripts/reimport.py missing-staging-file guard."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.classifier.job import ClassifySummary
from ccas.config import get_settings
from ccas.parser.intake import ParseSummary
from ccas.storage.models import (
    Base,
    Bill,
    StagedAttachment,
    StagedAttachmentStatus,
    Transaction,
)
from scripts import reimport


def _configure_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[str, Path]:
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'ccas.db'}"
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("STAGING_DIR", str(staging_dir))
    get_settings.cache_clear()
    return db_url, staging_dir


async def _seed_data(
    db_url: str,
    attachments: list[tuple[str, str | None, StagedAttachmentStatus]],
) -> None:
    engine = create_async_engine(db_url, echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        async with session_factory() as session:
            bill = Bill(
                bank_code="CTBC",
                billing_month="2026-03",
                total_amount=1500,
                due_date=date(2026, 4, 15),
            )
            session.add(bill)
            await session.flush()
            session.add(
                Transaction(
                    bill_id=bill.id,
                    trans_date=date(2026, 3, 1),
                    merchant="Coffee",
                    amount=1500,
                )
            )
            for idx, (bank_code, staged_path, status) in enumerate(attachments):
                session.add(
                    StagedAttachment(
                        bank_code=bank_code,
                        staged_path=staged_path,
                        original_filename=f"bill_{idx}.pdf",
                        gmail_message_id=f"msg_{idx}",
                        gmail_attachment_id=f"att_{idx}",
                        message_date=datetime(2026, 3, 10),
                        status=status,
                    )
                )
            await session.commit()
    finally:
        await engine.dispose()


async def _read_counts(db_url: str) -> tuple[int, int, list[str]]:
    engine = create_async_engine(db_url, echo=False)
    try:
        session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        async with session_factory() as session:
            bills = (await session.scalars(select(Bill))).all()
            txns = (await session.scalars(select(Transaction))).all()
            statuses = (
                await session.scalars(
                    select(StagedAttachment.status).order_by(StagedAttachment.id)
                )
            ).all()
            return len(bills), len(txns), list(statuses)
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "missing_path",
    [
        "CTBC/missing.pdf",
        None,
        "../../outside.pdf",
    ],
)
async def test_reimport_aborts_before_clearing_when_staged_pdf_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing_path: str | None,
) -> None:
    db_url, staging_dir = _configure_env(monkeypatch, tmp_path)
    existing_pdf = staging_dir / "CTBC" / "present.pdf"
    existing_pdf.parent.mkdir(parents=True, exist_ok=True)
    existing_pdf.write_bytes(b"%PDF-1.7\n")
    await _seed_data(
        db_url,
        [
            ("CTBC", "CTBC/present.pdf", StagedAttachmentStatus.PARSED),
            ("CTBC", missing_path, StagedAttachmentStatus.PARSE_FAILED),
        ],
    )
    parse_mock = AsyncMock(return_value=ParseSummary())
    classify_mock = AsyncMock(
        return_value=ClassifySummary(classified_count=0, skipped_count=0, total_count=0)
    )
    monkeypatch.setattr(reimport, "run_parse_job", parse_mock)
    monkeypatch.setattr(reimport, "run_classify_job", classify_mock)

    result = await reimport.main()

    assert result == 1
    out = capsys.readouterr().out
    assert "1" in out
    assert "--from ingest" in out
    bill_count, txn_count, statuses = await _read_counts(db_url)
    assert bill_count == 1
    assert txn_count == 1
    assert statuses == [
        StagedAttachmentStatus.PARSED,
        StagedAttachmentStatus.PARSE_FAILED,
    ]
    parse_mock.assert_not_awaited()
    classify_mock.assert_not_awaited()


async def test_reimport_proceeds_when_all_target_staged_pdfs_exist(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_url, staging_dir = _configure_env(monkeypatch, tmp_path)
    existing_pdf = staging_dir / "CTBC" / "present.pdf"
    existing_pdf.parent.mkdir(parents=True, exist_ok=True)
    existing_pdf.write_bytes(b"%PDF-1.7\n")
    await _seed_data(
        db_url,
        [
            ("CTBC", "CTBC/present.pdf", StagedAttachmentStatus.PARSED),
            ("CTBC", "CTBC/ignored_failed.pdf", StagedAttachmentStatus.FAILED),
        ],
    )
    parse_mock = AsyncMock(return_value=ParseSummary(parsed_count=1))
    classify_mock = AsyncMock(
        return_value=ClassifySummary(classified_count=0, skipped_count=0, total_count=0)
    )
    monkeypatch.setattr(reimport, "run_parse_job", parse_mock)
    monkeypatch.setattr(reimport, "run_classify_job", classify_mock)

    result = await reimport.main()

    assert result == 0
    bill_count, txn_count, statuses = await _read_counts(db_url)
    assert bill_count == 0
    assert txn_count == 0
    assert statuses == [
        StagedAttachmentStatus.DECRYPTED,
        StagedAttachmentStatus.FAILED,
    ]
    parse_mock.assert_awaited_once()
    classify_mock.assert_awaited_once()


async def test_reimport_bank_filter_ignores_other_bank_missing_pdf(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_url, staging_dir = _configure_env(monkeypatch, tmp_path)
    ctbc_pdf = staging_dir / "CTBC" / "present.pdf"
    ctbc_pdf.parent.mkdir(parents=True, exist_ok=True)
    ctbc_pdf.write_bytes(b"%PDF-1.7\n")
    await _seed_data(
        db_url,
        [
            ("CTBC", "CTBC/present.pdf", StagedAttachmentStatus.PARSED),
            ("ESUN", "ESUN/missing.pdf", StagedAttachmentStatus.DECRYPTED),
        ],
    )
    parse_mock = AsyncMock(return_value=ParseSummary())
    classify_mock = AsyncMock(
        return_value=ClassifySummary(classified_count=0, skipped_count=0, total_count=0)
    )
    monkeypatch.setattr(reimport, "run_parse_job", parse_mock)
    monkeypatch.setattr(reimport, "run_classify_job", classify_mock)

    result = await reimport.main(bank_code="CTBC")

    assert result == 0
    bill_count, txn_count, statuses = await _read_counts(db_url)
    assert bill_count == 0
    assert txn_count == 0
    assert statuses == [
        StagedAttachmentStatus.DECRYPTED,
        StagedAttachmentStatus.DECRYPTED,
    ]
    parse_mock.assert_awaited_once()
    classify_mock.assert_awaited_once()
