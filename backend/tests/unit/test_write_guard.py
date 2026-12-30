"""The guard that keeps shared-row writes inside ``write_transaction``."""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.ingestor.staging import create_staged_record
from ccas.storage.models import StagedAttachment, StagedAttachmentStatus
from ccas.storage.write_transaction import write_transaction
from tests import write_guard


async def _production_insert(session: AsyncSession, message_id: str) -> None:
    await create_staged_record(
        session,
        bank_code="CTBC",
        message_id=message_id,
        attachment_id="a",
        message_date=datetime(2026, 3, 1),
        original_filename="s.pdf",
        staged_path=None,
        status=StagedAttachmentStatus.STAGED,
    )


async def test_rejects_a_production_write_outside(db_session: AsyncSession) -> None:
    with write_guard.expect_unguarded_write() as found:
        with pytest.raises(write_guard.UnguardedWriteError):
            await _production_insert(db_session, "outside")
    assert len(found) == 1
    assert "ccas/ingestor/staging.py" in found[0]
    assert "ccas.storage.write_transaction" in found[0]


async def test_records_a_write_the_caller_swallowed(db_session: AsyncSession) -> None:
    with write_guard.expect_unguarded_write() as found:
        try:
            await _production_insert(db_session, "swallowed")
        except Exception:
            await db_session.rollback()
    assert len(found) == 1


async def test_allows_a_production_write_inside(db_session: AsyncSession) -> None:
    async with write_transaction(db_session):
        await _production_insert(db_session, "inside")


async def test_allows_a_write_by_the_test(db_session: AsyncSession) -> None:
    db_session.add(
        StagedAttachment(
            bank_code="CTBC",
            gmail_message_id="setup",
            gmail_attachment_id="a",
            message_date=datetime(2026, 3, 1),
            original_filename="s.pdf",
            status=StagedAttachmentStatus.STAGED,
        )
    )
    await db_session.commit()
