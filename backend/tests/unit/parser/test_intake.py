"""Parser intake with SQLite and synthetic statements."""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fpdf import FPDF
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

import ccas.parser.intake as intake_module
from ccas.parser.base import BankParser, ParseError, PdfInput
from ccas.parser.candidate_gate import Accepted, OcrFallbackResult, parse_rules
from ccas.parser.intake import ParserIntake, ParseSummary
from ccas.parser.pages import StatementPages
from ccas.parser.registry import _ParserRegistry
from ccas.parser.result import (
    ParseResult,
    QualityFinding,
    StatementBalance,
    TransactionItem,
)
from ccas.parser.zero_balance import ZeroBalanceStatement
from ccas.storage.models import (
    BankConfig,
    Bill,
    StagedAttachment,
    StagedAttachmentStatus,
    Transaction,
)
from ccas.storage.secrets import MasterKeyManager, MasterKeyMismatchError
from tests.hang_guard import HANG_GUARD_SECONDS

from .conftest import make_mock_page, make_statement_pages


class FakeParser(BankParser):
    """成功解析的假 parser。"""

    def __init__(
        self,
        bank_code: str,
        version: str,
        result: ParseResult | None = None,
        quality_findings: tuple[QualityFinding, ...] = (),
    ) -> None:
        self.bank_code = bank_code
        self.version = version
        self._result = result
        self._quality_findings = quality_findings

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:
        assert self._result is not None
        return self._result

    def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
        return self._quality_findings


class FakeCannotParseParser(BankParser):
    """can_parse=False 的假 parser。"""

    def __init__(self, bank_code: str, version: str) -> None:
        self.bank_code = bank_code
        self.version = version

    def can_parse(self, pages: StatementPages) -> bool:
        return False

    def parse(self, pages: StatementPages) -> ParseResult:
        raise ParseError("不應被呼叫")


class FakeZeroBalanceParser(BankParser):
    """parse() 拋出零結帳單 outcome 的假 parser。"""

    def __init__(self, bank_code: str, version: str) -> None:
        self.bank_code = bank_code
        self.version = version

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:

        raise ZeroBalanceStatement(
            "zero-balance historical bill", reason="測試零結帳單略過"
        )


class SlowParser(BankParser):
    """parse() 阻塞至 release event 被設定的假 parser（模擬毒藥 PDF）。"""

    def __init__(self, bank_code: str, version: str, release: threading.Event) -> None:
        self.bank_code = bank_code
        self.version = version
        self._release = release

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:
        self._release.wait(timeout=HANG_GUARD_SECONDS)
        return _make_parse_result()


def _make_parse_result(
    bank_code: str = "CTBC", billing_month: str = "2026-03"
) -> ParseResult:
    return ParseResult(
        bank_code=bank_code,
        billing_month=billing_month,
        total_amount=5000,
        due_date=date(2026, 4, 15),
        transactions=(
            TransactionItem(trans_date=date(2026, 3, 1), merchant="星巴克", amount=150),
        ),
        statement_balance=StatementBalance(carried_balance=4850, new_charges=150),
    )


def test_parse_rules_opens_once_and_shares_statement_pages() -> None:
    pages = make_statement_pages(make_mock_page("shared page"), source_name="bill.pdf")
    result = _make_parse_result()
    opened_inputs: list[PdfInput] = []
    seen_pages: list[StatementPages] = []

    @contextmanager
    def open_pages(pdf: PdfInput):
        opened_inputs.append(pdf)
        yield pages

    class RecordingParser(BankParser):
        def __init__(self, bank_code: str, matches: bool) -> None:
            self.bank_code = bank_code
            self.version = "v1"
            self.matches = matches

        def can_parse(self, pages: StatementPages) -> bool:
            seen_pages.append(pages)
            return self.matches

        def parse(self, pages: StatementPages) -> ParseResult:
            seen_pages.append(pages)
            return result

    verdict = parse_rules(
        [RecordingParser("ESUN", False), RecordingParser("CTBC", True)],
        Path("/tmp/bill.pdf"),
        open_pages=open_pages,
    )

    assert isinstance(verdict, Accepted)
    assert verdict.candidate == replace(
        result, parse_method="rules", parse_confidence=1.0
    )
    assert len(opened_inputs) == 1
    assert all(candidate_pages is pages for candidate_pages in seen_pages)


class FakeOcrFallback:
    """可控的 OCR fallback port。"""

    def __init__(self, result: ParseResult | None, calls: list[str]) -> None:
        self.result = result
        self.calls = calls

    async def parse(self, pdf_path: PdfInput, candidates) -> OcrFallbackResult:
        self.calls.append("ocr")
        return OcrFallbackResult(result=self.result, text="ocr text")


class FakeLlmReference:
    """可控的 LLM reference port。"""

    def __init__(self, result: ParseResult | None, calls: list[str]) -> None:
        self.result = result
        self.calls = calls

    async def parse(
        self,
        *,
        bank_code: str,
        source_text: str,
        candidate: ParseResult | None,
    ) -> ParseResult | None:
        self.calls.append("llm")
        return self.result


def _make_attachment(
    db_session: AsyncSession,
    *,
    bank_code="CTBC",
    staged_path: str | None = "CTBC/bill.pdf",
    original_filename="bill.pdf",
) -> StagedAttachment:
    row = StagedAttachment(
        bank_code=bank_code,
        staged_path=staged_path,
        original_filename=original_filename,
        gmail_message_id=original_filename,
        gmail_attachment_id=original_filename,
        message_date=datetime(2026, 3, 10),
        status=StagedAttachmentStatus.DECRYPTED,
    )
    db_session.add(row)
    return row


async def _bill(session: AsyncSession) -> Bill:
    return (await session.scalars(select(Bill))).one()


@pytest.fixture(autouse=True)
def _store_attachment_before_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The parse stage only ever hands ``process_one`` a committed row."""
    real = ParserIntake.process_one

    async def process_one(
        self: ParserIntake,
        session: AsyncSession,
        attachment: StagedAttachment,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        if session.new:
            await session.commit()
        await real(self, session, attachment, *args, **kwargs)

    monkeypatch.setattr(ParserIntake, "process_one", process_one)

    real_run = ParserIntake.run

    async def run(
        self: ParserIntake, session: AsyncSession, *args: Any, **kwargs: Any
    ) -> Any:
        # Only close a set-up transaction: some tests listen for the next commit.
        if session.new or session.in_transaction():
            await session.commit()
        return await real_run(self, session, *args, **kwargs)

    monkeypatch.setattr(ParserIntake, "run", run)


@pytest.fixture
def make_intake(tmp_path: Path):
    pdf = FPDF()
    pdf.add_page()
    folder = tmp_path / "CTBC"
    folder.mkdir()
    for name in ("bill", "staged", "a", "b", "c"):
        (folder / f"{name}.pdf").write_bytes(bytes(pdf.output()))

    def build(
        registry=None,
        timeout=30.0,
        ocr_fallback=None,
        llm_reference=None,
        llm_enabled=False,
    ):
        return ParserIntake(
            registry=registry or _ParserRegistry(),
            staging_root=str(tmp_path),
            master_key_manager=MasterKeyManager(tmp_path / "master.key"),
            timeout=timeout,
            ocr_fallback=ocr_fallback or FakeOcrFallback(None, []),
            llm_reference=llm_reference,
            llm_enabled=llm_enabled,
        )

    return build


async def test_legacy_and_encrypted_staged_pdfs_parse_to_the_same_result(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """The parser sees identical in-memory PDF bytes, including during force parse."""
    synthetic_pdf = FPDF()
    synthetic_pdf.add_page()
    synthetic_pdf.set_font("helvetica", size=12)
    synthetic_pdf.cell(0, 10, "Synthetic statement layout 2026-03")
    plaintext = bytes(synthetic_pdf.output())
    staging_root = tmp_path / "staging"
    bank_dir = staging_root / "CTBC"
    bank_dir.mkdir(parents=True)
    (bank_dir / "legacy.pdf").write_bytes(plaintext)
    manager = MasterKeyManager(tmp_path / "secrets" / "master.key")
    (bank_dir / "encrypted.pdf").write_bytes(manager.encrypt_bytes(plaintext))

    class ContentParser(BankParser):
        bank_code = "CTBC"
        version = "v1"

        def __init__(self) -> None:
            self.parsed_text: list[str] = []

        def can_parse(self, pages: StatementPages) -> bool:
            return "Synthetic statement layout" in pages[0].text()

        def parse(self, pages: StatementPages) -> ParseResult:
            self.parsed_text.append(pages[0].text())
            return _make_parse_result()

    parser = ContentParser()
    registry = _ParserRegistry()
    registry.register(parser)
    intake = ParserIntake(
        registry=registry,
        timeout=30.0,
        staging_root=str(staging_root),
        master_key_manager=manager,
    )
    summary = ParseSummary()

    await intake.process_one(
        db_session,
        _make_attachment(
            db_session, staged_path="CTBC/legacy.pdf", original_filename="legacy.pdf"
        ),
        summary,
        None,
    )
    await intake.process_one(
        db_session,
        _make_attachment(
            db_session,
            staged_path="CTBC/encrypted.pdf",
            original_filename="encrypted.pdf",
        ),
        summary,
        None,
        force=True,
    )

    assert summary.parsed_count == 2
    assert summary.failed_count == 0
    assert len(parser.parsed_text) == 2
    assert parser.parsed_text[0] == parser.parsed_text[1]
    assert "Synthetic statement layout" in parser.parsed_text[0]
    assert (await _bill(db_session)).total_amount == 5000


@pytest.mark.parametrize("initialize_wrong_key", [False, True])
async def test_parse_missing_or_wrong_master_key_reports_explicit_mismatch(
    db_session: AsyncSession, initialize_wrong_key: bool, tmp_path: Path
) -> None:
    staging_root = tmp_path / "staging"
    bank_dir = staging_root / "CTBC"
    bank_dir.mkdir(parents=True)
    writer = MasterKeyManager(tmp_path / "writer.key")
    encrypted = writer.encrypt_bytes(b"%PDF-1.7\nsynthetic statement\n")
    (bank_dir / "bill.pdf").write_bytes(encrypted)
    wrong_manager = MasterKeyManager(tmp_path / "wrong.key")
    if initialize_wrong_key:
        wrong_manager.get_fernet()
    registry = _ParserRegistry()
    registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
    intake = ParserIntake(
        registry=registry,
        timeout=30.0,
        staging_root=str(staging_root),
        master_key_manager=wrong_manager,
    )
    summary = ParseSummary()

    attachment = _make_attachment(db_session)
    await intake.process_one(db_session, attachment, summary, None, force=True)

    assert summary.failed_count == 1
    assert summary.parsed_count == 0
    assert "master.key" in summary.errors[0]
    assert "不匹配" in summary.errors[0]
    assert attachment.status == StagedAttachmentStatus.PARSE_FAILED
    assert "master.key" in (attachment.error_reason or "")


# -- process_one: early-exit failure branches --


class TestProcessOneFailures:
    async def test_missing_staged_path_marks_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        intake = make_intake()
        attachment = _make_attachment(db_session, staged_path=None)
        summary = ParseSummary()

        await intake.process_one(db_session, attachment, summary, None)

        assert summary.failed_count == 1
        assert any("缺少 staged_path" in e for e in summary.errors)
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED

    async def test_path_escape_marks_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        intake = make_intake()
        attachment = _make_attachment(db_session, staged_path="../../etc/passwd")
        summary = ParseSummary()

        await intake.process_one(db_session, attachment, summary, None)

        assert summary.failed_count == 1
        assert any("逃逸" in e for e in summary.errors)
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED

    async def test_no_parser_registered_marks_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        intake = make_intake()
        attachment = _make_attachment(
            db_session, bank_code="UNKNOWN", staged_path="UNKNOWN/bill.pdf"
        )
        summary = ParseSummary()

        await intake.process_one(db_session, attachment, summary, None)

        assert summary.failed_count == 1
        assert any("找不到 parser" in e for e in summary.errors)
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED

    async def test_parse_timeout_marks_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        registry = _ParserRegistry()
        release = threading.Event()
        registry.register(SlowParser("CTBC", "v1", release))
        intake = make_intake(registry=registry, timeout=0.05)
        attachment = _make_attachment(db_session)
        summary = ParseSummary()

        try:
            await intake.process_one(db_session, attachment, summary, None)
        finally:
            release.set()  # let the leaked background thread finish

        assert summary.failed_count == 1
        assert any("逾時" in e for e in summary.errors)
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED

    async def test_active_version_forwarded_to_registry_resolve(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        registry.register(
            FakeParser("CTBC", "v2", _make_parse_result(billing_month="2026-02"))
        )
        db_session.add(
            BankConfig(
                bank_code="CTBC",
                bank_name="中國信託",
                gmail_filter="from:ctbc",
                active_parser_version="v1",
            )
        )
        _make_attachment(db_session)
        summary = await make_intake(registry).run(db_session)
        assert summary.parsed_count == 1
        assert (await _bill(db_session)).billing_month == "2026-03"


class TestProcessOneParseOutcomes:
    async def test_zero_balance_is_skipped_not_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        registry = _ParserRegistry()
        registry.register(FakeZeroBalanceParser("CTBC", "v1"))
        calls: list[str] = []
        intake = make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(None, calls),
            llm_reference=FakeLlmReference(None, calls),
            llm_enabled=True,
        )
        attachment = _make_attachment(db_session)
        summary = ParseSummary()

        await intake.process_one(db_session, attachment, summary, None)

        assert summary.skipped_count == 1
        assert summary.failed_count == 0
        assert calls == []
        await db_session.refresh(attachment)
        assert attachment.status == StagedAttachmentStatus.PARSE_SKIPPED

    async def test_all_parsers_fail_marks_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        registry = _ParserRegistry()
        registry.register(FakeCannotParseParser("CTBC", "v1"))
        intake = make_intake(registry=registry)
        attachment = _make_attachment(db_session)
        summary = ParseSummary()

        await intake.process_one(db_session, attachment, summary, None)

        assert summary.failed_count == 1
        assert any("所有 parser 皆失敗" in e for e in summary.errors)
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED

    async def test_rules_statement_balance_passes_with_full_confidence(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        calls: list[str] = []
        intake = make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(None, calls),
            llm_reference=FakeLlmReference(None, calls),
            llm_enabled=True,
        )

        await intake.process_one(
            db_session,
            _make_attachment(db_session),
            ParseSummary(),
            None,
        )

        assert calls == []
        saved = await _bill(db_session)
        assert saved.parse_method == "rules"
        assert saved.parse_confidence == 1.0
        assert saved.review_reasons == []

    async def test_rules_statement_balance_mismatch_reaches_ocr(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        raw_result = replace(
            _make_parse_result(),
            statement_balance=StatementBalance(carried_balance=0, new_charges=151),
        )
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", raw_result))
        calls: list[str] = []
        intake = make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(_make_parse_result(), calls),
        )

        await intake.process_one(
            db_session,
            _make_attachment(db_session),
            ParseSummary(),
            None,
        )

        assert calls == ["ocr"]
        assert (await _bill(db_session)).parse_method == "ocr"

    async def test_rules_without_summary_and_empty_nonzero_result_reaches_ocr(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        raw_result = replace(
            _make_parse_result(), transactions=(), statement_balance=None
        )
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", raw_result))
        calls: list[str] = []
        intake = make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(_make_parse_result(), calls),
        )

        await intake.process_one(
            db_session,
            _make_attachment(db_session),
            ParseSummary(),
            None,
        )

        assert calls == ["ocr"]
        assert (await _bill(db_session)).parse_method == "ocr"

    async def test_rules_without_summary_and_transactions_is_persisted_for_review(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        raw_result = replace(_make_parse_result(), statement_balance=None)
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", raw_result))
        calls: list[str] = []
        intake = make_intake(
            registry=registry, ocr_fallback=FakeOcrFallback(None, calls)
        )

        await intake.process_one(
            db_session,
            _make_attachment(db_session),
            ParseSummary(),
            None,
        )

        saved = await _bill(db_session)
        assert calls == []
        assert saved.parse_method == "rules"
        assert saved.parse_confidence == 1.0
        assert saved.needs_review is True
        assert saved.review_reasons == ["讀不到帳單摘要，未執行摘要勾稽"]

    async def test_rules_transaction_after_due_date_reaches_ocr(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        raw_result = _make_parse_result()
        future_transaction = replace(
            raw_result.transactions[0], trans_date=date(2026, 4, 16)
        )
        raw_result = replace(raw_result, transactions=(future_transaction,))
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", raw_result))
        calls: list[str] = []
        intake = make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(_make_parse_result(), calls),
        )

        await intake.process_one(
            db_session,
            _make_attachment(db_session),
            ParseSummary(),
            None,
        )

        assert calls == ["ocr"]
        assert (await _bill(db_session)).parse_method == "ocr"

    async def test_reviewable_rules_result_is_persisted_without_ocr(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        base = _make_parse_result()
        reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
        finding = QualityFinding(reason, blocking=False)
        result = replace(
            base,
            total_amount=150,
            transactions=(replace(base.transactions[0], merchant="商家名稱無法辨識"),),
            statement_balance=StatementBalance(carried_balance=0, new_charges=150),
        )
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", result, quality_findings=(finding,)))
        calls: list[str] = []
        intake = make_intake(
            registry=registry, ocr_fallback=FakeOcrFallback(None, calls)
        )
        summary = ParseSummary()

        attachment = _make_attachment(db_session)
        await intake.process_one(db_session, attachment, summary, None)

        assert calls == []
        assert summary.parsed_count == 1
        saved = await _bill(db_session)
        assert saved.needs_review is True
        assert saved.parse_method == "rules"
        assert saved.parse_confidence == 1.0
        assert saved.review_reasons == [reason]

    async def test_invalid_billing_month_rules_result_reaches_ocr(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        invalid = replace(_make_parse_result(), billing_month="2026-13")
        high = _make_parse_result()
        reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
        registry = _ParserRegistry()
        registry.register(
            FakeParser(
                "CTBC",
                "v1",
                invalid,
                quality_findings=(QualityFinding(reason, blocking=False),),
            )
        )
        calls: list[str] = []
        intake = make_intake(
            registry=registry, ocr_fallback=FakeOcrFallback(high, calls)
        )

        await intake.process_one(
            db_session,
            _make_attachment(db_session),
            ParseSummary(),
            None,
        )

        assert calls == ["ocr"]
        saved = await _bill(db_session)
        assert saved.parse_method == "ocr"
        assert saved.review_reasons == [reason]

    async def test_low_confidence_ocr_reaches_llm_only_when_enabled(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        low = _make_parse_result()
        low = low.__class__(
            **{
                **low.__dict__,
                "parse_confidence": 0.83,
                "needs_review": True,
                "findings": (QualityFinding("低信心", blocking=True),),
            }
        )
        llm_result = _make_parse_result()
        reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
        registry = _ParserRegistry()
        registry.register(
            FakeParser(
                "CTBC",
                "v1",
                low,
                quality_findings=(QualityFinding(reason, blocking=False),),
            )
        )
        calls: list[str] = []
        intake = make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(low, calls),
            llm_reference=FakeLlmReference(llm_result, calls),
            llm_enabled=True,
        )

        await intake.process_one(
            db_session,
            _make_attachment(db_session),
            ParseSummary(),
            None,
        )

        assert calls == ["ocr", "llm"]
        saved = await _bill(db_session)
        assert saved.parse_method == "llm"
        assert saved.review_reasons == [reason]

    async def test_llm_off_stops_after_low_confidence_ocr(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        low = _make_parse_result()
        low = low.__class__(
            **{
                **low.__dict__,
                "parse_confidence": 0.83,
                "needs_review": True,
                "findings": (QualityFinding("低信心", blocking=True),),
            }
        )
        registry = _ParserRegistry()
        registry.register(FakeCannotParseParser("CTBC", "v1"))
        calls: list[str] = []
        intake = make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(low, calls),
            llm_reference=FakeLlmReference(_make_parse_result(), calls),
            llm_enabled=False,
        )
        summary = ParseSummary()

        attachment = _make_attachment(db_session)
        await intake.process_one(db_session, attachment, summary, None)

        assert calls == ["ocr"]
        assert summary.failed_count == 1
        assert await db_session.scalar(select(Bill)) is None
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED

    async def test_cathay_zero_transactions_with_no_fallback_is_parse_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        reason = "CATHAY 帳單總額非零但未擷取到交易明細"
        cathay_result = ParseResult(
            bank_code="CATHAY",
            billing_month="2026-03",
            total_amount=5000,
            due_date=date(2026, 4, 15),
            transactions=(),
        )
        registry = _ParserRegistry()
        registry.register(
            FakeParser(
                "CATHAY",
                "v1",
                cathay_result,
                quality_findings=(QualityFinding(reason, blocking=True),),
            )
        )
        calls: list[str] = []
        intake = make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(None, calls),
            llm_reference=FakeLlmReference(None, calls),
            llm_enabled=True,
        )
        summary = ParseSummary()

        attachment = _make_attachment(db_session, bank_code="CATHAY")
        await intake.process_one(db_session, attachment, summary, None)
        assert calls == ["ocr", "llm"]
        assert summary.parsed_count == 0
        assert summary.failed_count == 1
        assert await db_session.scalar(select(Bill)) is None
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED

    @pytest.mark.parametrize("force", [False, True])
    async def test_existing_bill(
        self, db_session: AsyncSession, make_intake, force: bool
    ) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        intake = make_intake(registry)
        _make_attachment(db_session)
        assert (await intake.run(db_session)).parsed_count == 1
        existing = await _bill(db_session)
        existing.total_amount = 123
        await db_session.commit()
        attachment = _make_attachment(db_session, original_filename="second.pdf")
        summary = ParseSummary()
        await intake.process_one(db_session, attachment, summary, None, force=force)
        assert summary.parsed_count == int(force)
        assert summary.skipped_count == int(not force)
        assert attachment.status == StagedAttachmentStatus.PARSED
        assert (await _bill(db_session)).total_amount == (5000 if force else 123)

    async def test_new_bill_is_created_with_file_path(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        intake = make_intake(registry=registry)
        attachment = _make_attachment(db_session)
        summary = ParseSummary()

        await intake.process_one(db_session, attachment, summary, None)

        assert summary.parsed_count == 1
        assert (await _bill(db_session)).file_path == "CTBC/bill.pdf"

    async def test_ocr_fallback_timeout_marks_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ) -> None:
        import asyncio

        elapsed: list[float] = []

        class HangingOcr:
            async def parse(self, pdf_path: PdfInput, candidates) -> OcrFallbackResult:
                started = asyncio.get_running_loop().time()
                try:
                    await asyncio.sleep(5.0)
                finally:
                    elapsed.append(asyncio.get_running_loop().time() - started)
                return OcrFallbackResult(None)

        registry = _ParserRegistry()
        registry.register(FakeCannotParseParser("CTBC", "v1"))
        intake = make_intake(registry=registry, timeout=0.05, ocr_fallback=HangingOcr())
        attachment = _make_attachment(db_session)
        summary = ParseSummary()

        await intake.process_one(db_session, attachment, summary, None)

        assert summary.failed_count == 1
        assert any("逾時" in e for e in summary.errors)
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED
        # OCR 的上限比規則解析寬，多頁掃描帳單才不會在 0.05 秒就被中止。
        assert elapsed[0] > 0.05 * 2


# -- registry ordering (active-version-first + fallback) --


class TestRegistryOrdering:
    async def test_active_version_first_then_fallback_order(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1"))
        registry.register(FakeParser("CTBC", "v2"))
        registry.register(FakeParser("CTBC", "v3"))

        candidates = registry.resolve("CTBC", active_version="v2")
        assert [p.version for p in candidates] == ["v2", "v3", "v1"]


# -- run(): batch orchestration --


class TestRun:
    async def test_empty_batch_returns_early(
        self,
        db_session: AsyncSession,
        make_intake,
    ):
        assert await make_intake().run(db_session) == ParseSummary()

    async def test_run_batches_bank_config_lookup_across_multiple_banks(
        self,
        db_session: AsyncSession,
        make_intake,
        tmp_path: Path,
    ) -> None:
        pdf = FPDF()
        pdf.add_page()
        raw_pdf = bytes(pdf.output())
        registry = _ParserRegistry()
        for bank_code, version in (("CTBC", "v1"), ("ESUN", "v2")):
            folder = tmp_path / bank_code
            folder.mkdir(exist_ok=True)
            (folder / "stmt.pdf").write_bytes(raw_pdf)
            db_session.add(
                BankConfig(
                    bank_code=bank_code,
                    bank_name=bank_code,
                    gmail_filter=f"from:{bank_code.lower()}",
                    active_parser_version=version,
                )
            )
            registry.register(
                FakeParser(
                    bank_code,
                    version,
                    _make_parse_result(bank_code=bank_code),
                )
            )
            _make_attachment(
                db_session,
                bank_code=bank_code,
                staged_path=f"{bank_code}/stmt.pdf",
                original_filename=f"{bank_code}_stmt.pdf",
            )
        await db_session.commit()

        bank_config_queries: list[str] = []

        sync_engine = db_session.bind.sync_engine  # type: ignore[union-attr]

        @event.listens_for(sync_engine, "before_cursor_execute")
        def _count(_conn, _cursor, statement, *_args):
            if "FROM bank_configs" in statement:
                bank_config_queries.append(statement)

        try:
            summary = await make_intake(registry).run(db_session)
        finally:
            event.remove(sync_engine, "before_cursor_execute", _count)

        assert summary.parsed_count == 2
        assert len(bank_config_queries) == 1

    async def test_reporter_guard_swallows_reporter_failure(
        self, db_session: AsyncSession, make_intake, caplog
    ):
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        attachment = _make_attachment(db_session)
        reporter = AsyncMock()
        reporter.stage_item_done.side_effect = RuntimeError("reporter boom")
        summary = await make_intake(registry).run(db_session, reporter=reporter)
        assert summary.parsed_count == 1
        await db_session.refresh(attachment)
        assert attachment.status == StagedAttachmentStatus.PARSED
        assert "parse progress reporting failed" in caplog.text

    async def test_persistence_failure_on_second_item_preserves_first_and_continues(
        self, db_session: AsyncSession, make_intake, caplog
    ):
        class MonthlyParser(FakeParser):
            def parse(self, pages: StatementPages) -> ParseResult:
                month = {"a.pdf": "03", "b.pdf": "04", "c.pdf": "05"}[pages.source_name]
                return _make_parse_result(billing_month=f"2026-{month}")

        registry = _ParserRegistry()
        registry.register(MonthlyParser("CTBC", "v1"))
        for name in ("a.pdf", "b.pdf", "c.pdf"):
            _make_attachment(
                db_session, staged_path=f"CTBC/{name}", original_filename=name
            )
        await db_session.execute(
            text("""
            CREATE TRIGGER fail_second BEFORE UPDATE ON staged_attachments
            WHEN NEW.original_filename = 'b.pdf' AND NEW.status = 'parsed'
            BEGIN SELECT RAISE(ABORT, 'persistence boom'); END
        """)
        )
        await db_session.commit()
        summary = await make_intake(registry).run(db_session)
        assert summary.parsed_count == 2
        assert summary.failed_count == 1
        assert "persistence boom" in summary.errors[0]
        assert "parse item failed unexpectedly" in caplog.text
        db_session.expire_all()
        rows = (
            await db_session.scalars(
                select(StagedAttachment).order_by(StagedAttachment.original_filename)
            )
        ).all()
        assert [row.status for row in rows] == ["parsed", "parse_failed", "parsed"]
        assert "persistence boom" in (rows[1].error_reason or "")
        assert set(await db_session.scalars(select(Bill.billing_month))) == {
            "2026-03",
            "2026-05",
        }
        assert len((await db_session.scalars(select(Transaction))).all()) == 2

    async def test_commit_failure_reclassifies_item_from_parsed_to_failed(
        self,
        db_session: AsyncSession,
        make_intake,
    ):
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        attachment = _make_attachment(db_session)
        await db_session.commit()

        @event.listens_for(db_session.sync_session, "before_commit", once=True)
        def fail_commit(session):
            raise RuntimeError("commit boom")

        summary = await make_intake(registry).run(db_session)
        assert summary.parsed_count == 0
        assert summary.failed_count == 1
        assert "commit boom" in summary.errors[0]
        await db_session.refresh(attachment)
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED
        assert await db_session.scalar(select(Bill)) is None


@pytest.mark.parametrize("method", ["rules", "ocr", "llm"])
async def test_bill_candidate_bank_finding_is_score_neutral(
    db_session: AsyncSession, make_intake, method: str
) -> None:
    raw = replace(_make_parse_result(), parse_confidence=0.91)
    invalid = replace(raw, billing_month="")
    registry = _ParserRegistry()
    finding = QualityFinding("商家名稱無法辨識", blocking=False)
    registry.register(
        FakeParser(
            "CTBC",
            "v1",
            raw if method == "rules" else invalid,
            quality_findings=(finding,),
        )
    )
    calls: list[str] = []
    intake = make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(raw if method == "ocr" else None, calls),
        llm_reference=FakeLlmReference(raw, calls),
        llm_enabled=True,
    )
    await intake.process_one(
        db_session,
        _make_attachment(db_session),
        ParseSummary(),
        None,
    )
    saved = await _bill(db_session)
    assert saved.parse_method == method
    assert saved.parse_confidence == 1.0
    assert saved.review_reasons == [finding.reason]


# Patches internals because acceptability is idempotent: deciding once vs twice
# has no observable outcome difference, so only the call count can pin it.
async def test_llm_bill_candidate_is_decided_once(
    db_session: AsyncSession,
    make_intake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from ccas.parser import candidate_gate, llm_reference, result
    from ccas.parser.result_schema import BillParseResultSchema

    decide = Mock(wraps=result.assess_parse_result)
    for module in (candidate_gate, result, llm_reference, intake_module):
        if hasattr(module, "assess_parse_result"):
            monkeypatch.setattr(module, "assess_parse_result", decide)
    adapter = llm_reference.BillLlmReference(lambda: "test", lambda: 1.0)
    response = BillParseResultSchema(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=0,
        due_date=date(2026, 4, 15),
        transactions=[],
    )
    monkeypatch.setattr(
        adapter, "_request", AsyncMock(return_value=response.model_dump_json())
    )
    registry = _ParserRegistry()
    registry.register(
        FakeParser("CTBC", "v1", replace(_make_parse_result(), billing_month=""))
    )
    intake = make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(None, []),
        llm_reference=adapter,
        llm_enabled=True,
    )
    await intake.process_one(
        db_session,
        _make_attachment(db_session),
        ParseSummary(),
        None,
    )
    assert (await _bill(db_session)).parse_method == "llm"
    assert [c.kwargs["method"] for c in decide.call_args_list] == ["rules", "llm"]


@pytest.mark.parametrize(
    "error", [MasterKeyMismatchError("wrong key"), OSError("read failed")]
)
async def test_statement_read_failure_logs_traceback(
    db_session: AsyncSession,
    make_intake,
    monkeypatch,
    error: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = _ParserRegistry()
    registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
    intake = make_intake(registry=registry)
    monkeypatch.setattr(
        intake_module, "read_statement_pdf", MagicMock(side_effect=error)
    )
    await intake.process_one(
        db_session,
        _make_attachment(db_session, staged_path="CTBC/staged.pdf"),
        ParseSummary(),
        None,
    )
    record = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert record.exc_info and record.exc_info[1] is error
    assert vars(record)["bank_code"] == "CTBC"
    assert vars(record)["pdf"] == "bill.pdf"
    if isinstance(error, MasterKeyMismatchError):
        assert "bank_code=CTBC" in record.message
        assert "pdf=bill.pdf" in record.message


async def test_rejected_ocr_candidate_text_is_llm_source_text(
    db_session: AsyncSession,
    make_intake,
) -> None:
    class RecordingLlm(FakeLlmReference):
        source_texts: list[str] = []

        async def parse(self, *, bank_code, source_text, candidate):
            self.source_texts.append(source_text)
            return await super().parse(
                bank_code=bank_code, source_text=source_text, candidate=candidate
            )

    low = replace(_make_parse_result(), parse_confidence=0.83, needs_review=True)
    registry = _ParserRegistry()
    registry.register(FakeCannotParseParser("CTBC", "v1"))
    calls: list[str] = []
    llm = RecordingLlm(_make_parse_result(), calls)
    intake = make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(low, calls),
        llm_reference=llm,
        llm_enabled=True,
    )

    await intake.process_one(
        db_session,
        _make_attachment(db_session),
        ParseSummary(),
        None,
    )

    assert calls == ["ocr", "llm"]
    assert llm.source_texts == ["ocr text"]


@pytest.mark.parametrize("method", ["ocr", "llm"])
async def test_fallback_bank_check_error_propagates(
    db_session: AsyncSession, make_intake, method: str
) -> None:
    class BrokenChecks(FakeCannotParseParser):
        def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
            raise RuntimeError(f"broken {result.parse_method} check")

    registry = _ParserRegistry()
    registry.register(BrokenChecks("CTBC", "v1"))
    calls: list[str] = []
    intake = make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(
            _make_parse_result() if method == "ocr" else None, calls
        ),
        llm_reference=FakeLlmReference(_make_parse_result(), calls),
        llm_enabled=True,
    )
    with pytest.raises(RuntimeError, match=f"broken {method} check"):
        await intake.process_one(
            db_session,
            _make_attachment(db_session, staged_path="CTBC/staged.pdf"),
            ParseSummary(),
            None,
        )
    assert calls == (["ocr"] if method == "ocr" else ["ocr", "llm"])


async def test_rejected_matching_rules_with_zero_balance_text_reaches_ocr(
    db_session: AsyncSession,
    make_intake,
) -> None:
    registry = _ParserRegistry()
    raw = replace(
        _make_parse_result(),
        findings=(QualityFinding("zero-balance", blocking=True),),
        needs_review=True,
    )
    registry.register(FakeParser("CTBC", "v1", raw))
    calls: list[str] = []
    intake = make_intake(
        registry=registry, ocr_fallback=FakeOcrFallback(_make_parse_result(), calls)
    )
    summary = ParseSummary()
    await intake.process_one(
        db_session,
        _make_attachment(db_session, staged_path="CTBC/staged.pdf"),
        summary,
        None,
    )
    assert calls == ["ocr"]
    assert summary.skipped_count == 0
    assert (await _bill(db_session)).parse_method == "ocr"


async def test_ocr_exception_logs_pdf_and_error_type(
    db_session: AsyncSession,
    make_intake,
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = _ParserRegistry()
    registry.register(FakeCannotParseParser("CTBC", "v1"))
    ocr = AsyncMock()
    ocr.parse.side_effect = RuntimeError("OCR unavailable")
    intake = make_intake(registry=registry, ocr_fallback=ocr)
    await intake.process_one(
        db_session,
        _make_attachment(db_session, staged_path="CTBC/staged.pdf"),
        ParseSummary(),
        None,
    )
    record = next(r for r in caplog.records if "OCR fallback 發生例外" in r.message)
    assert getattr(record, "pdf", None) == "bill.pdf"
    assert vars(record)["error_type"] == "RuntimeError"


@pytest.mark.parametrize("low_score", [True, False])
async def test_llm_rejection_preserves_request_audit(
    db_session: AsyncSession,
    make_intake,
    low_score: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ccas.parser.llm_reference import BillLlmReference
    from ccas.parser.result_schema import BillParseResultSchema, TransactionItemSchema

    registry = _ParserRegistry()
    registry.register(
        FakeParser("CTBC", "v1", replace(_make_parse_result(), total_amount=1))
    )
    adapter = BillLlmReference(lambda: "test", lambda: 1.0)
    response = BillParseResultSchema(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=100,
        due_date=date(2026, 4, 15),
        transactions=[
            TransactionItemSchema(
                trans_date=date(2026, 3, 1),
                merchant="A",
                amount=100 if low_score else 99,
            )
        ],
        parse_confidence=0.8 if low_score else 1.0,
        review_reasons=["one", "two"] if low_score else [],
    )
    monkeypatch.setattr(
        adapter, "_request", AsyncMock(return_value=response.model_dump_json())
    )
    intake = make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(None, []),
        llm_reference=adapter,
        llm_enabled=True,
    )
    with caplog.at_level(logging.INFO):
        await intake.process_one(
            db_session,
            _make_attachment(db_session, staged_path="CTBC/staged.pdf"),
            ParseSummary(),
            None,
        )
    request = next(
        r for r in caplog.records if r.message == "bill_parse_llm_reference_requested"
    )
    event = (
        "bill_parse_llm_reference_gate_rejected"
        if low_score
        else "bill_parse_llm_reference_cross_check_rejected"
    )
    records = [r for r in caplog.records if getattr(r, "event", None) == event]
    assert len(records) == 1
    rejection = records[0]
    assert vars(rejection)["bill_identifier"] == vars(request)["bill_identifier"]
    assert vars(rejection)["audit_timestamp"] == vars(request)["audit_timestamp"]
    assert vars(rejection)["reason_count"] == (2 if low_score else 1)
    assert vars(rejection)["pdf"] == "bill.pdf"
    assert all(
        vars(r)["pdf"] == "bill.pdf"
        for r in caplog.records
        if "候選未通過解析 gate" in r.message
    )


@pytest.mark.asyncio
async def test_rejected_with_zero_balance_substring_still_reaches_ocr(
    db_session: AsyncSession, make_intake
) -> None:
    registry = _ParserRegistry()

    class LegacyZeroBalanceParseErrorParser(BankParser):
        bank_code = "CTBC"
        version = "legacy"

        def can_parse(self, pages: StatementPages) -> bool:
            return True

        def parse(self, pages: StatementPages) -> ParseResult:
            raise ParseError("zero-balance historical bill", reason="legacy tag")

    registry.register(LegacyZeroBalanceParseErrorParser())
    registry.register(FakeCannotParseParser("CTBC", "v1"))
    calls: list[str] = []
    intake = make_intake(
        registry=registry, ocr_fallback=FakeOcrFallback(_make_parse_result(), calls)
    )
    summary = ParseSummary()
    await intake.process_one(
        db_session,
        _make_attachment(db_session, staged_path="CTBC/staged.pdf"),
        summary,
        None,
    )
    assert calls == ["ocr"]
    assert summary.skipped_count == 0
    assert (await _bill(db_session)).parse_method == "ocr"


@pytest.mark.asyncio
async def test_mixed_zero_balance_statement_and_parse_error_reaches_ocr(
    db_session: AsyncSession, make_intake
) -> None:
    registry = _ParserRegistry()

    class OtherParseErrorParser(BankParser):
        bank_code = "CTBC"
        version = "v2"

        def can_parse(self, pages: StatementPages) -> bool:
            return True

        def parse(self, pages: StatementPages) -> ParseResult:
            raise ParseError("帳單摘要缺失", reason="找不到帳單月份")

    class ZeroBalanceParser(BankParser):
        bank_code = "CTBC"
        version = "v1"

        def can_parse(self, pages: StatementPages) -> bool:
            return True

        def parse(self, pages: StatementPages) -> ParseResult:
            raise ZeroBalanceStatement("zero-balance historical bill", reason="略過")

    registry.register(ZeroBalanceParser())
    registry.register(OtherParseErrorParser())
    registry.register(FakeCannotParseParser("CTBC", "v3"))
    calls: list[str] = []
    intake = make_intake(
        registry=registry, ocr_fallback=FakeOcrFallback(_make_parse_result(), calls)
    )
    summary = ParseSummary()
    await intake.process_one(
        db_session,
        _make_attachment(db_session, staged_path="CTBC/staged.pdf"),
        summary,
        None,
    )
    assert calls == ["ocr"]
    assert summary.skipped_count == 0
    assert (await _bill(db_session)).parse_method == "ocr"


async def test_parsed_attachment_missing_staged_pdf_skips_without_overwriting(
    db_session: AsyncSession,
    make_intake,
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = _ParserRegistry()
    registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
    intake = make_intake(registry=registry)
    db_session.add(
        Bill(
            bank_code="CTBC",
            billing_month="2026-03",
            total_amount=5000,
            due_date=date(2026, 4, 15),
        )
    )
    attachment = _make_attachment(
        db_session,
        staged_path="CTBC/missing.pdf",
        original_filename="secret-owner-2026-03.pdf",
    )
    attachment.status = StagedAttachmentStatus.PARSED
    attachment.error_reason = "kept"
    await db_session.commit()

    summary = ParseSummary()
    with caplog.at_level(logging.WARNING, logger="ccas.parser.intake"):
        await intake.process_one(db_session, attachment, summary, None, force=True)

    assert attachment.status == StagedAttachmentStatus.PARSED
    assert attachment.error_reason == "kept"
    assert summary.skipped_count == 1
    assert summary.failed_count == 0
    assert summary.parsed_count == 0
    assert summary.errors == []
    assert (await _bill(db_session)).total_amount == 5000
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert "staging 檔缺失，未重解析" in msg
    assert "bank_code=CTBC" in msg
    assert f"attachment_id={attachment.id}" in msg
    assert "status=parsed" in msg
    assert "missing.pdf" not in msg
    assert "secret-owner" not in msg


@pytest.mark.parametrize(
    "status",
    [
        StagedAttachmentStatus.DECRYPTED,
        StagedAttachmentStatus.PARSE_FAILED,
        StagedAttachmentStatus.PARSE_SKIPPED,
    ],
)
async def test_non_parsed_attachment_missing_staged_pdf_marks_failed(
    db_session: AsyncSession,
    make_intake,
    status: StagedAttachmentStatus,
) -> None:
    registry = _ParserRegistry()
    registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
    intake = make_intake(registry=registry)
    attachment = _make_attachment(db_session, staged_path="CTBC/missing.pdf")
    attachment.status = status
    await db_session.commit()

    summary = ParseSummary()
    await intake.process_one(db_session, attachment, summary, None, force=True)

    assert attachment.status == StagedAttachmentStatus.PARSE_FAILED
    assert summary.failed_count == 1
    assert summary.skipped_count == 0
    assert len(summary.errors) == 1
    assert "讀取 staged PDF 失敗" in summary.errors[0]


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("unavailable", "OCR_UNAVAILABLE_REASON"),
        ("failed", "OCR_FAILED_REASON"),
        (None, "OCR_NO_TEXT_REASON"),
    ],
)
async def test_default_ocr_fallback_maps_each_ocr_outcome(monkeypatch, kind, reason):
    from ccas.parser.ocr import OcrFailure, PdfOcrResult

    outcome = PdfOcrResult("", OcrFailure(kind) if kind else None)
    monkeypatch.setattr(intake_module, "ocr_statement_pdf", lambda pdf: outcome)
    result = await intake_module._DefaultOcrFallback().parse(Path("a.pdf"), [])
    assert result.error == getattr(intake_module, reason)
    assert result.result is None


async def test_ocr_unavailable_and_no_text_store_different_error_reasons(
    db_session, make_intake, monkeypatch
):
    from ccas.parser.ocr import OcrFailure, PdfOcrResult

    registry = _ParserRegistry()
    registry.register(FakeCannotParseParser("CTBC", "v1"))
    intake = make_intake(
        registry=registry, ocr_fallback=intake_module._DefaultOcrFallback()
    )
    reasons = set()
    for name, kind, reason in [
        ("a", OcrFailure.UNAVAILABLE, "OCR 不可用"),
        ("b", None, "OCR 未產出文字"),
        ("c", OcrFailure.FAILED, "OCR 執行失敗"),
    ]:
        monkeypatch.setattr(
            intake_module,
            "ocr_statement_pdf",
            MagicMock(return_value=PdfOcrResult("", kind)),
        )
        row = _make_attachment(
            db_session, original_filename=f"{name}.pdf", staged_path=f"CTBC/{name}.pdf"
        )
        await intake.process_one(db_session, row, ParseSummary(), None)
        assert row.status == "parse_failed"
        assert row.error_reason and reason in row.error_reason
        reasons.add(row.error_reason)
    assert len(reasons) == 3
