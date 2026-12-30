"""A timed-out PDF parse must stop running, not only stop being awaited (#328).

These tests run the real child process, so every parser here is a module-level
class the child can import.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from fpdf import FPDF
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.parser import banks as _banks  # noqa: F401 -- defines every parser class
from ccas.parser.base import BankParser
from ccas.parser.intake import ParserIntake
from ccas.parser.pages import StatementPages
from ccas.parser.registry import _ParserRegistry
from ccas.parser.result import ParseResult, TransactionItem
from ccas.shared.isolated import run_isolated
from ccas.storage.models import StagedAttachment, StagedAttachmentStatus
from ccas.storage.secrets import MasterKeyManager
from tests.hang_guard import HANG_GUARD_SECONDS, time_out_once_started

BACKEND_ROOT = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.real_isolation


class HeartbeatParser(BankParser):
    """Hang on a "poison" PDF, appending to a file for as long as it runs."""

    bank_code = "CTBC"
    version = "v1"

    def __init__(self, heartbeat: Path) -> None:
        self.heartbeat = heartbeat

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:
        if "crash" in pages[0].text():
            os._exit(9)
        if "poison" in pages[0].text():
            for _ in range(200):
                with self.heartbeat.open("a") as beat:
                    beat.write(".")
                time.sleep(0.05)
        return ParseResult(
            bank_code="CTBC",
            billing_month="2026-03",
            total_amount=150,
            due_date=date(2026, 4, 15),
            transactions=(
                TransactionItem(
                    trans_date=date(2026, 3, 1), merchant="Synthetic", amount=150
                ),
            ),
        )


def _pdf(text: str) -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("helvetica", size=12)
    pdf.cell(0, 10, text)
    return bytes(pdf.output())


def _attachment(session: AsyncSession, name: str) -> StagedAttachment:
    row = StagedAttachment(
        bank_code="CTBC",
        staged_path=f"CTBC/{name}.pdf",
        original_filename=f"{name}.pdf",
        gmail_message_id=name,
        gmail_attachment_id=name,
        message_date=datetime(2026, 3, 10),
        status=StagedAttachmentStatus.DECRYPTED,
    )
    session.add(row)
    return row


@pytest.fixture
def staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Staging root; also lets the child import this test module."""
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))
    (tmp_path / "CTBC").mkdir()
    return tmp_path


def _intake(root: Path, registry: _ParserRegistry, timeout: float) -> ParserIntake:
    return ParserIntake(
        registry=registry,
        staging_root=str(root),
        master_key_manager=MasterKeyManager(root / "master.key"),
        timeout=timeout,
    )


async def test_timed_out_parse_stops_and_the_batch_continues(
    db_session: AsyncSession, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (staging / "CTBC" / "poison.pdf").write_bytes(_pdf("poison"))
    (staging / "CTBC" / "good.pdf").write_bytes(_pdf("good"))
    heartbeat = staging / "heartbeat"
    registry = _ParserRegistry()
    registry.register(HeartbeatParser(heartbeat))
    poison = _attachment(db_session, "poison")
    await db_session.commit()
    good = _attachment(db_session, "good")
    await db_session.commit()

    async def run_until_poison_hangs(
        *args: Any, pdf_filename: str, **kwargs: Any
    ) -> object:
        """Time out the poison only, and only once its parser is running."""
        call = run_isolated(*args, pdf_filename=pdf_filename, **kwargs)
        if pdf_filename == "poison.pdf":
            return await time_out_once_started(call, heartbeat)
        return await call

    monkeypatch.setattr("ccas.parser.intake.run_isolated", run_until_poison_hangs)

    summary = await _intake(staging, registry, timeout=HANG_GUARD_SECONDS).run(
        db_session
    )

    beats = heartbeat.stat().st_size
    assert beats > 0
    await asyncio.sleep(0.5)
    assert heartbeat.stat().st_size == beats, "the parser is still running"
    assert (summary.failed_count, summary.parsed_count) == (1, 1)
    assert "逾時" in summary.errors[0]
    await db_session.refresh(poison)
    await db_session.refresh(good)
    assert poison.status == StagedAttachmentStatus.PARSE_FAILED
    assert good.status == StagedAttachmentStatus.PARSED


async def test_crashed_parse_is_reported_and_the_batch_continues(
    db_session: AsyncSession, staging: Path
) -> None:
    (staging / "CTBC" / "crash.pdf").write_bytes(_pdf("crash"))
    (staging / "CTBC" / "good.pdf").write_bytes(_pdf("good"))
    registry = _ParserRegistry()
    registry.register(HeartbeatParser(staging / "heartbeat"))
    crash = _attachment(db_session, "crash")
    await db_session.commit()
    _attachment(db_session, "good")
    await db_session.commit()

    summary = await _intake(staging, registry, timeout=30.0).run(db_session)

    assert (summary.failed_count, summary.parsed_count) == (1, 1)
    await db_session.refresh(crash)
    assert crash.status == StagedAttachmentStatus.PARSE_FAILED
    assert "子行程異常結束" in (crash.error_reason or "")
    assert "code 9" in (crash.error_reason or "")


async def test_every_bank_parser_runs_in_the_child(
    db_session: AsyncSession, staging: Path
) -> None:
    """Real parsers cross the process boundary and report their own rejection."""
    (staging / "CTBC" / "other.pdf").write_bytes(_pdf("not a statement"))
    registry = _ParserRegistry()
    bank_parsers = [
        cls
        for cls in BankParser.__subclasses__()
        if cls.__module__.startswith("ccas.parser.banks.")
    ]
    versions = []
    for number, cls in enumerate(bank_parsers):
        # Register all banks under CTBC so that one child tries each of them.
        parser = cls()
        parser.bank_code, parser.version = "CTBC", f"v{number}"
        versions.append(f"CTBC/v{number}: can_parse=False")
        registry.register(parser)
    row = _attachment(db_session, "other")
    await db_session.commit()

    summary = await _intake(staging, registry, timeout=30.0).run(db_session)

    assert summary.failed_count == 1
    assert len(versions) >= 7
    for expected in versions:
        assert expected in (row.error_reason or "")
