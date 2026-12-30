"""``scripts/dedupe_staged_attachments.py`` finds files below the staging root."""

import argparse
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from ccas.storage.models import (
    Base,
    Bill,
    StagedAttachment,
    StagedAttachmentStatus,
)
from scripts import dedupe_staged_attachments


def _row(id_: int, staged_path: str | None) -> StagedAttachment:
    return StagedAttachment(
        id=id_,
        bank_code="CTBC",
        gmail_message_id="m1",
        gmail_attachment_id=f"a{id_}",
        message_date=datetime(2026, 3, 1, tzinfo=UTC),
        original_filename="bill.pdf",
        staged_path=staged_path,
        status=StagedAttachmentStatus.STAGED,
    )


@pytest.mark.parametrize(
    ("duplicate_path", "kept_path", "bill_path", "files_left"),
    [
        ("CTBC/old.pdf", "CTBC/new.pdf", None, ["new.pdf"]),
        # One file under its legacy absolute and its relative path.
        ("/data/staging/CTBC/new.pdf", "CTBC/new.pdf", None, ["new.pdf", "old.pdf"]),
        # Outside the staging root: the row goes, the file is not touched.
        ("../CTBC/../other.pdf", "CTBC/new.pdf", None, ["new.pdf", "old.pdf"]),
        # A later download failed, so only the bill still points to the file.
        ("CTBC/old.pdf", None, "CTBC/old.pdf", ["new.pdf", "old.pdf"]),
    ],
    ids=["orphan", "same_file", "outside_root", "used_by_bill"],
)
async def test_removes_only_orphans_below_the_staging_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    duplicate_path: str,
    kept_path: str | None,
    bill_path: str | None,
    files_left: list[str],
) -> None:
    staging = tmp_path / "staging"
    (staging / "CTBC").mkdir(parents=True)
    for name in ("new.pdf", "old.pdf"):
        (staging / "CTBC" / name).write_bytes(b"%PDF")
    outside = tmp_path / "other.pdf"
    outside.write_bytes(b"%PDF")
    url = f"sqlite+aiosqlite:///{tmp_path / 'ccas.db'}"
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine) as session:
        session.add_all([_row(1, duplicate_path), _row(2, kept_path)])
        session.add(
            Bill(
                bank_code="CTBC",
                billing_month="2026-03",
                total_amount=100,
                due_date=date(2026, 3, 20),
                file_path=bill_path,
            )
        )
        await session.commit()
    monkeypatch.setattr(
        dedupe_staged_attachments,
        "get_settings",
        lambda: SimpleNamespace(database_url=url, staging_dir=str(staging)),
    )

    await dedupe_staged_attachments.main_async(
        argparse.Namespace(apply=True, keep_files=False)
    )

    async with AsyncSession(engine) as session:
        assert (await session.scalars(select(StagedAttachment.id))).all() == [2]
    await engine.dispose()
    assert sorted(p.name for p in (staging / "CTBC").iterdir()) == files_left
    assert outside.exists()
