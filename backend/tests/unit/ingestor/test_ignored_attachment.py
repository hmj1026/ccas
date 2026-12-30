"""Failed staged-source records retry; completed records remain deduplicated."""

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

from ccas.ingestor.gmail_client import GmailAttachmentMeta, GmailMessage
from ccas.ingestor.job import _process_attachment, _process_web_fetch
from ccas.ingestor.lifecycle import StagingDisposition
from ccas.storage.models import StagedAttachment
from tests.conftest import build_test_settings


@pytest.fixture
def attachment() -> GmailAttachmentMeta:
    return GmailAttachmentMeta(
        message_id="msg123",
        attachment_id="att456",
        filename="statement.pdf",
        message_date=datetime(2026, 3, 15),
        size=1024,
        part_id="1",
    )


async def _check_attachment(
    session, tmp_path, attachment, status, *, ignored=True, force=False
):
    stamp = datetime(2026, 4, 1) if ignored else None
    row = StagedAttachment(
        bank_code="CTBC",
        gmail_message_id=attachment.message_id,
        gmail_attachment_id=attachment.attachment_id,
        gmail_part_id=attachment.part_id,
        message_date=attachment.message_date,
        original_filename=attachment.filename,
        status=status,
        ignored_at=stamp,
        staged_path="CTBC/old.pdf" if force else None,
    )
    session.add(row)
    await session.commit()
    original_id = row.id
    with patch(
        "ccas.ingestor.job.download_attachment", return_value=b"%PDF retry"
    ) as download:
        result = await _process_attachment(
            session, MagicMock(), "CTBC", attachment, str(tmp_path), force=force
        )
    stored = (await session.scalars(select(StagedAttachment))).one()
    if ignored:
        assert result.disposition == StagingDisposition.SKIPPED
        download.assert_not_called()
        assert (stored.id, stored.status, stored.ignored_at) == (
            original_id,
            status,
            stamp,
        )
    else:
        download.assert_called_once()
        assert (
            result.disposition == StagingDisposition.STAGED
            and stored.status == "staged"
        )


async def test_ignored_failed_record_is_not_retried(db_session, tmp_path, attachment):
    await _check_attachment(db_session, tmp_path, attachment, "failed")


async def test_ignored_record_is_skipped_even_with_force(
    db_session, tmp_path, attachment
):
    await _check_attachment(
        db_session, tmp_path, attachment, "parse_failed", force=True
    )


async def test_unignored_failed_record_is_still_retried(
    db_session, tmp_path, attachment
):
    await _check_attachment(db_session, tmp_path, attachment, "failed", ignored=False)


async def test_ignored_missing_credentials_web_fetch_is_not_retried(
    db_session, tmp_path
):
    now = datetime(2026, 3, 15)
    db_session.add(
        StagedAttachment(
            bank_code="FUBON",
            gmail_message_id="m",
            gmail_part_id="web:m",
            gmail_attachment_id="web_fetch_m",
            message_date=now,
            original_filename="FUBON_m.pdf",
            source_type="web_fetch",
            status="fetch_credentials_missing",
            ignored_at=now,
        )
    )
    await db_session.commit()
    fetcher = MagicMock()
    result = await _process_web_fetch(
        db_session,
        "FUBON",
        GmailMessage("m", now, (), "html"),
        str(tmp_path),
        build_test_settings(),
        fetcher=fetcher,
    )
    assert (
        result
        and result.disposition == StagingDisposition.SKIPPED
        and result.warning_message is None
    )
    fetcher.fetch_pdf.assert_not_called()
