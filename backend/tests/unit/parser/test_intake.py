"""Seam tests for ``ccas.parser.intake.ParserIntake`` using fake ports.

Covers process_one branch handling (missing path, path escape, no parser,
timeout, zero-balance skip, all-fail, dedupe skip, force re-parse, fresh
create, active-version-first ordering) and run() batch orchestration (empty
batch, item-exception rollback+continue, reporter-guard swallow, and the
"persistence failure on 2nd item preserves 1st item" semantics) — all against
in-memory fakes, no real DB.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest
from fpdf import FPDF

import ccas.parser.intake as intake_module
from ccas.parser.base import BankParser, ParseError, PdfInput
from ccas.parser.candidate_gate import Accepted, OcrFallbackResult, parse_rules
from ccas.parser.intake import ParserIntake, ParseSummary
from ccas.parser.pages import StatementPages
from ccas.parser.registry import _ParserRegistry
from ccas.parser.result import (
    AdvisoryReason,
    ParseResult,
    QualityFinding,
    StatementBalance,
    StatementWriteOutcome,
    TransactionItem,
)
from ccas.storage.models import StagedAttachmentStatus
from ccas.storage.paths import resolve_staged_path
from ccas.storage.secrets import MasterKeyManager, MasterKeyMismatchError

from .conftest import make_mock_page, make_statement_pages

TEST_STAGING_DIR = "/tmp/test-staging-intake"


@pytest.fixture(autouse=True)
def _provide_statement_pages_for_fixture_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the real adapter for valid PDFs and fixture pages for fake bytes."""
    real_open = intake_module.open_statement_pages

    @contextmanager
    def open_test_pages(pdf: PdfInput):
        opened = False
        try:
            with real_open(pdf) as pages:
                opened = True
                yield pages
        except Exception:
            if opened:
                raise
            source_name = getattr(pdf, "name", Path(str(pdf)).name)
            yield make_statement_pages(
                make_mock_page("test parser fixture"), source_name=source_name
            )

    monkeypatch.setattr(intake_module, "open_statement_pages", open_test_pages)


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
        from ccas.parser.zero_balance import ZeroBalanceStatement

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
        self._release.wait(timeout=5.0)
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
    *,
    bank_code: str = "CTBC",
    staged_path: str | None = "CTBC/bill.pdf",
    original_filename: str = "bill.pdf",
) -> MagicMock:
    return MagicMock(
        bank_code=bank_code,
        staged_path=staged_path,
        original_filename=original_filename,
    )


class InMemoryBankConfigPort:
    """記憶體內的 BankConfigPort 假件。"""

    def __init__(self, versions: dict[str, str | None] | None = None) -> None:
        self.versions = versions or {}

    async def get_active_version(self, session: Any, bank_code: str) -> str | None:
        return self.versions.get(bank_code)


class StatementWrite(NamedTuple):
    result: ParseResult
    file_path: str | None
    force: bool


class InMemoryParsePersistencePort:
    """記憶體內的 ParsePersistencePort 假件。

    帳單寫入規則（查重、略過、強制重建）由 ``staging.write_parsed_statement``
    負責並以 SQLite 測試；這裡只回傳預先指定的寫入結果，讓 intake 測試專注
    於「寫入結果 → 統計與日誌」的對應。
    """

    def __init__(
        self,
        attachments: list | None = None,
        *,
        outcome: StatementWriteOutcome = StatementWriteOutcome.CREATED,
    ) -> None:
        self.attachments = list(attachments or [])
        self.outcome = outcome
        self.writes: list[StatementWrite] = []
        self.status_calls: list[tuple[Any, StagedAttachmentStatus, str | None]] = []

    async def fetch_parseable(self, session: Any, options: Any = None) -> list:
        return self.attachments

    async def write_statement(
        self,
        session: Any,
        attachment: Any,
        result: ParseResult,
        *,
        file_path: str | None,
        force: bool,
    ) -> StatementWriteOutcome:
        self.writes.append(StatementWrite(result, file_path, force))
        return self.outcome

    async def set_status(
        self,
        session: Any,
        attachment: Any,
        *,
        status: StagedAttachmentStatus,
        error_reason: str | None = None,
    ) -> None:
        self.status_calls.append((attachment, status, error_reason))


def _make_intake(
    registry: _ParserRegistry | None = None,
    config: InMemoryBankConfigPort | None = None,
    persistence: InMemoryParsePersistencePort | None = None,
    timeout: float = 30.0,
    ocr_fallback=None,
    llm_reference=None,
    llm_enabled: bool = False,
) -> tuple[ParserIntake, InMemoryBankConfigPort, InMemoryParsePersistencePort]:
    reg = registry if registry is not None else _ParserRegistry()
    cfg = config if config is not None else InMemoryBankConfigPort()
    persist = persistence if persistence is not None else InMemoryParsePersistencePort()
    intake = ParserIntake(
        registry=reg,
        config=cfg,
        persistence=persist,
        timeout_provider=lambda: timeout,
        staging_root_provider=lambda: TEST_STAGING_DIR,
        master_key_manager_provider=lambda: MasterKeyManager(
            Path("/tmp/test-master.key")
        ),
        statement_pdf_reader=lambda _path, _manager: b"%PDF-test fixture",
        ocr_fallback=ocr_fallback,
        llm_reference=llm_reference,
        llm_enabled_provider=lambda: llm_enabled,
    )
    return intake, cfg, persist


async def test_legacy_and_encrypted_staged_pdfs_parse_to_the_same_result(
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
    persistence = InMemoryParsePersistencePort()
    intake = ParserIntake(
        registry=registry,
        config=InMemoryBankConfigPort(),
        persistence=persistence,
        timeout_provider=lambda: 30.0,
        staging_root_provider=lambda: str(staging_root),
        master_key_manager_provider=lambda: manager,
    )
    summary = ParseSummary()

    await intake.process_one(
        AsyncMock(),
        _make_attachment(staged_path="CTBC/legacy.pdf", original_filename="legacy.pdf"),
        summary,
        None,
    )
    await intake.process_one(
        AsyncMock(),
        _make_attachment(
            staged_path="CTBC/encrypted.pdf", original_filename="encrypted.pdf"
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
    assert persistence.writes[0].result == persistence.writes[1].result
    assert [write.force for write in persistence.writes] == [False, True]


@pytest.mark.parametrize("initialize_wrong_key", [False, True])
async def test_parse_missing_or_wrong_master_key_reports_explicit_mismatch(
    initialize_wrong_key: bool, tmp_path: Path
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
    persistence = InMemoryParsePersistencePort()
    intake = ParserIntake(
        registry=registry,
        config=InMemoryBankConfigPort(),
        persistence=persistence,
        timeout_provider=lambda: 30.0,
        staging_root_provider=lambda: str(staging_root),
        master_key_manager_provider=lambda: wrong_manager,
    )
    summary = ParseSummary()

    await intake.process_one(AsyncMock(), _make_attachment(), summary, None, force=True)

    assert summary.failed_count == 1
    assert summary.parsed_count == 0
    assert "master.key" in summary.errors[0]
    assert "不匹配" in summary.errors[0]
    assert persistence.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED
    assert "master.key" in (persistence.status_calls[-1][2] or "")


# -- process_one: early-exit failure branches --


class TestProcessOneFailures:
    async def test_missing_staged_path_marks_failed(self) -> None:
        intake, _cfg, persist = _make_intake()
        attachment = _make_attachment(staged_path=None)
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, None)

        assert summary.failed_count == 1
        assert any("缺少 staged_path" in e for e in summary.errors)
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED

    async def test_path_escape_marks_failed(self) -> None:
        intake, _cfg, persist = _make_intake()
        attachment = _make_attachment(staged_path="../../etc/passwd")
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, None)

        assert summary.failed_count == 1
        assert any("逃逸" in e for e in summary.errors)
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED

    async def test_no_parser_registered_marks_failed(self) -> None:
        intake, _cfg, persist = _make_intake()
        attachment = _make_attachment(
            bank_code="UNKNOWN", staged_path="UNKNOWN/bill.pdf"
        )
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, None)

        assert summary.failed_count == 1
        assert any("找不到 parser" in e for e in summary.errors)
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED

    async def test_parse_timeout_marks_failed(self) -> None:
        registry = _ParserRegistry()
        release = threading.Event()
        registry.register(SlowParser("CTBC", "v1", release))
        intake, _cfg, persist = _make_intake(registry=registry, timeout=0.05)
        attachment = _make_attachment()
        summary = ParseSummary()

        try:
            await intake.process_one(AsyncMock(), attachment, summary, None)
        finally:
            release.set()  # let the leaked background thread finish

        assert summary.failed_count == 1
        assert any("逾時" in e for e in summary.errors)
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED

    async def test_active_version_forwarded_to_registry_resolve(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        registry.register(FakeParser("CTBC", "v2", _make_parse_result()))
        intake, _cfg, persist = _make_intake(registry=registry)
        attachment = _make_attachment()
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, "v2")

        assert summary.parsed_count == 1
        assert persist.writes[-1].result.bank_code == "CTBC"


# -- process_one: parse-result branches --


class TestProcessOneParseOutcomes:
    async def test_zero_balance_is_skipped_not_failed(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeZeroBalanceParser("CTBC", "v1"))
        intake, _cfg, persist = _make_intake(registry=registry)
        attachment = _make_attachment()
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, None)

        assert summary.skipped_count == 1
        assert summary.failed_count == 0
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_SKIPPED

    async def test_all_parsers_fail_marks_failed(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeCannotParseParser("CTBC", "v1"))
        intake, _cfg, persist = _make_intake(registry=registry)
        attachment = _make_attachment()
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, None)

        assert summary.failed_count == 1
        assert any("所有 parser 皆失敗" in e for e in summary.errors)
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED

    async def test_rules_statement_balance_passes_with_full_confidence(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        calls: list[str] = []
        intake, _cfg, persist = _make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(None, calls),
            llm_reference=FakeLlmReference(None, calls),
            llm_enabled=True,
        )

        await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)

        assert calls == []
        assert persist.writes
        saved = persist.writes[-1].result
        assert saved.parse_method == "rules"
        assert saved.parse_confidence == 1.0
        assert saved.statement_balance == StatementBalance(4850, 150)
        assert saved.review_reasons == ()

    async def test_rules_statement_balance_mismatch_reaches_ocr(self) -> None:
        raw_result = replace(
            _make_parse_result(),
            statement_balance=StatementBalance(carried_balance=0, new_charges=151),
        )
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", raw_result))
        calls: list[str] = []
        intake, _cfg, persist = _make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(_make_parse_result(), calls),
        )

        await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)

        assert calls == ["ocr"]
        assert persist.writes[-1].result.parse_method == "ocr"

    async def test_rules_without_summary_and_empty_nonzero_result_reaches_ocr(
        self,
    ) -> None:
        raw_result = replace(
            _make_parse_result(), transactions=(), statement_balance=None
        )
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", raw_result))
        calls: list[str] = []
        intake, _cfg, persist = _make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(_make_parse_result(), calls),
        )

        await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)

        assert calls == ["ocr"]
        assert persist.writes[-1].result.parse_method == "ocr"

    async def test_rules_without_summary_and_transactions_is_persisted_for_review(
        self,
    ) -> None:
        raw_result = replace(_make_parse_result(), statement_balance=None)
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", raw_result))
        calls: list[str] = []
        intake, _cfg, persist = _make_intake(
            registry=registry, ocr_fallback=FakeOcrFallback(None, calls)
        )

        await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)

        saved = persist.writes[-1].result
        assert calls == []
        assert saved.parse_method == "rules"
        assert saved.parse_confidence == 1.0
        assert saved.needs_review is True
        assert saved.review_reasons == ("讀不到帳單摘要，未執行摘要勾稽",)
        assert all(isinstance(r, AdvisoryReason) for r in saved.review_reasons)

    async def test_rules_transaction_after_due_date_reaches_ocr(self) -> None:
        raw_result = _make_parse_result()
        future_transaction = replace(
            raw_result.transactions[0], trans_date=date(2026, 4, 16)
        )
        raw_result = replace(raw_result, transactions=(future_transaction,))
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", raw_result))
        calls: list[str] = []
        intake, _cfg, persist = _make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(_make_parse_result(), calls),
        )

        await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)

        assert calls == ["ocr"]
        assert persist.writes[-1].result.parse_method == "ocr"

    async def test_reviewable_rules_result_is_persisted_without_ocr(self) -> None:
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
        intake, _cfg, persist = _make_intake(
            registry=registry, ocr_fallback=FakeOcrFallback(None, calls)
        )
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), _make_attachment(), summary, None)

        assert calls == []
        assert summary.parsed_count == 1
        assert persist.writes[-1].result.needs_review is True
        assert persist.writes[-1].result.parse_method == "rules"
        assert persist.writes[-1].result.parse_confidence == 1.0
        assert persist.writes[-1].result.review_reasons == (reason,)
        assert isinstance(persist.writes[-1].result.review_reasons[0], AdvisoryReason)

    async def test_invalid_billing_month_rules_result_reaches_ocr(self) -> None:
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
        intake, _cfg, persist = _make_intake(
            registry=registry, ocr_fallback=FakeOcrFallback(high, calls)
        )

        await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)

        assert calls == ["ocr"]
        assert persist.writes[-1].result.parse_method == "ocr"
        assert persist.writes[-1].result.review_reasons == (reason,)
        assert isinstance(persist.writes[-1].result.review_reasons[0], AdvisoryReason)

    async def test_low_confidence_ocr_reaches_llm_only_when_enabled(self) -> None:
        low = _make_parse_result()
        low = low.__class__(
            **{
                **low.__dict__,
                "parse_confidence": 0.83,
                "needs_review": True,
                "review_reasons": ("低信心",),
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
        intake, _cfg, persist = _make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(low, calls),
            llm_reference=FakeLlmReference(llm_result, calls),
            llm_enabled=True,
        )

        await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)

        assert calls == ["ocr", "llm"]
        assert persist.writes[-1].result.parse_method == "llm"
        assert persist.writes[-1].result.review_reasons == (reason,)
        assert isinstance(persist.writes[-1].result.review_reasons[0], AdvisoryReason)

    async def test_llm_off_stops_after_low_confidence_ocr(self) -> None:
        low = _make_parse_result()
        low = low.__class__(
            **{
                **low.__dict__,
                "parse_confidence": 0.83,
                "needs_review": True,
                "review_reasons": ("低信心",),
            }
        )
        registry = _ParserRegistry()
        registry.register(FakeCannotParseParser("CTBC", "v1"))
        calls: list[str] = []
        intake, _cfg, persist = _make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(low, calls),
            llm_reference=FakeLlmReference(_make_parse_result(), calls),
            llm_enabled=False,
        )
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), _make_attachment(), summary, None)

        assert calls == ["ocr"]
        assert summary.failed_count == 1
        assert persist.writes == []
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED

    async def test_cathay_zero_transactions_with_no_fallback_is_parse_failed(
        self,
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
        intake, _cfg, persist = _make_intake(
            registry=registry,
            ocr_fallback=FakeOcrFallback(None, calls),
            llm_reference=FakeLlmReference(None, calls),
            llm_enabled=True,
        )
        summary = ParseSummary()

        await intake.process_one(
            AsyncMock(), _make_attachment(bank_code="CATHAY"), summary, None
        )

        assert calls == ["ocr", "llm"]
        assert summary.parsed_count == 0
        assert summary.failed_count == 1
        assert persist.writes == []
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED

    async def test_existing_bill_without_force_is_skipped(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        persistence = InMemoryParsePersistencePort(
            outcome=StatementWriteOutcome.SKIPPED
        )
        intake, _cfg, persist = _make_intake(registry=registry, persistence=persistence)
        attachment = _make_attachment()
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, None, force=False)

        assert summary.skipped_count == 1
        assert summary.parsed_count == 0
        assert [w.force for w in persist.writes] == [False]
        # 附件狀態由寫入模組負責，intake 不另外改寫。
        assert persist.status_calls == []

    async def test_existing_bill_with_force_deletes_and_recreates(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        persistence = InMemoryParsePersistencePort(
            outcome=StatementWriteOutcome.REBUILT
        )
        intake, _cfg, persist = _make_intake(registry=registry, persistence=persistence)
        attachment = _make_attachment()
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, None, force=True)

        assert summary.parsed_count == 1
        assert summary.skipped_count == 0
        assert [w.force for w in persist.writes] == [True]
        assert persist.status_calls == []

    async def test_new_bill_is_created_with_file_path(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        intake, _cfg, persist = _make_intake(registry=registry)
        attachment = _make_attachment()
        summary = ParseSummary()

        await intake.process_one(AsyncMock(), attachment, summary, None)

        assert summary.parsed_count == 1
        assert len(persist.writes) == 1
        assert persist.writes[-1].file_path == str(
            resolve_staged_path(TEST_STAGING_DIR, "CTBC/bill.pdf")
        )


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
    async def test_empty_batch_returns_early(self) -> None:
        intake, _cfg, _persist = _make_intake()
        session = AsyncMock()

        summary = await intake.run(session)

        assert summary == ParseSummary()
        session.commit.assert_not_awaited()

    async def test_item_exception_rolls_back_and_continues(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        registry = _ParserRegistry()
        persistence = InMemoryParsePersistencePort(
            attachments=[
                _make_attachment(bank_code="CTBC", original_filename="a.pdf"),
                _make_attachment(bank_code="CTBC", original_filename="b.pdf"),
            ]
        )
        intake, _cfg, _persist = _make_intake(
            registry=registry, persistence=persistence
        )
        intake.process_one = AsyncMock(side_effect=RuntimeError("boom"))
        session = AsyncMock()

        with caplog.at_level(logging.ERROR, logger="ccas.parser.intake"):
            summary = await intake.run(session)

        assert session.rollback.await_count == 2
        assert session.commit.await_count == 2
        assert summary.failed_count == 2
        assert len(summary.errors) == 2
        assert "parse item failed unexpectedly" in caplog.text

    async def test_reporter_guard_swallows_reporter_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        persistence = InMemoryParsePersistencePort(
            attachments=[_make_attachment(bank_code="CTBC")]
        )
        intake, _cfg, _persist = _make_intake(
            registry=registry, persistence=persistence
        )
        session = AsyncMock()

        class RaisingReporter:
            async def stage_started(self, stage: str, total: int) -> None:
                pass

            async def stage_item_done(self, stage: str, processed: int) -> None:
                raise RuntimeError("reporter boom")

            async def stage_finished(self, *args: object, **kwargs: object) -> None:
                pass

        with caplog.at_level(logging.WARNING, logger="ccas.parser.intake"):
            summary = await intake.run(session, reporter=RaisingReporter())

        assert summary.parsed_count == 1
        assert session.commit.await_count == 1
        session.rollback.assert_not_awaited()
        assert "parse progress reporting failed" in caplog.text

    async def test_persistence_failure_on_second_item_preserves_first(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A 2nd-item persistence failure is visible without undoing item 1."""

        class DistinctBillingMonthParser(BankParser):
            """billing_month 依 pdf 檔名而異，避免第二筆命中去重複略過。"""

            bank_code = "CTBC"
            version = "v1"

            def can_parse(self, pages: StatementPages) -> bool:
                return True

            def parse(self, pages: StatementPages) -> ParseResult:
                month = "03" if pages.source_name == "a.pdf" else "04"
                return _make_parse_result(billing_month=f"2026-{month}")

        registry = _ParserRegistry()
        registry.register(DistinctBillingMonthParser())
        persistence = InMemoryParsePersistencePort(
            attachments=[
                _make_attachment(
                    bank_code="CTBC",
                    staged_path="CTBC/a.pdf",
                    original_filename="a.pdf",
                ),
                _make_attachment(
                    bank_code="CTBC",
                    staged_path="CTBC/b.pdf",
                    original_filename="b.pdf",
                ),
            ]
        )
        intake, _cfg, persist = _make_intake(registry=registry, persistence=persistence)
        session = AsyncMock()

        call_count = 0
        original_write = persist.write_statement

        async def flaky_write_statement(session, attachment, result, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("persistence boom")
            return await original_write(session, attachment, result, **kwargs)

        persist.write_statement = flaky_write_statement  # type: ignore[method-assign]

        with caplog.at_level(logging.ERROR, logger="ccas.parser.intake"):
            summary = await intake.run(session)

        # 1st item preserved: parsed_count bumped once, one bill created.
        assert summary.parsed_count == 1
        assert len(persist.writes) == 1
        assert summary.failed_count == 1
        assert any("persistence boom" in error for error in summary.errors)
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED
        # First item + durable failure status for the second item.
        assert session.commit.await_count == 2
        assert session.rollback.await_count == 1
        assert "parse item failed unexpectedly" in caplog.text

    async def test_commit_failure_reclassifies_item_from_parsed_to_failed(self) -> None:
        registry = _ParserRegistry()
        registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
        attachment = _make_attachment(bank_code="CTBC")
        persistence = InMemoryParsePersistencePort(attachments=[attachment])
        intake, _cfg, persist = _make_intake(registry=registry, persistence=persistence)
        session = AsyncMock()
        session.commit.side_effect = [RuntimeError("commit boom"), None]

        summary = await intake.run(session)

        assert summary.parsed_count == 0
        assert summary.failed_count == 1
        assert any("commit boom" in error for error in summary.errors)
        assert persist.status_calls[-1][1] == StagedAttachmentStatus.PARSE_FAILED


@pytest.mark.parametrize("method", ["rules", "ocr", "llm"])
async def test_bill_candidate_bank_finding_is_score_neutral(method: str) -> None:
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
    intake, _, persist = _make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(raw if method == "ocr" else None, calls),
        llm_reference=FakeLlmReference(raw, calls),
        llm_enabled=True,
    )
    await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)
    saved = persist.writes[-1].result
    assert saved.parse_method == method
    assert saved.parse_confidence == 1.0
    assert saved.review_reasons == (finding.reason,)


# Patches internals because acceptability is idempotent: deciding once vs twice
# has no observable outcome difference, so only the call count can pin it.
async def test_llm_bill_candidate_is_decided_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from ccas.parser import candidate_gate, llm_reference, result
    from ccas.parser.result_schema import BillParseResultSchema

    decide = Mock(wraps=result.is_parse_result_acceptable)
    for module in (candidate_gate, result, llm_reference, intake_module):
        if hasattr(module, "is_parse_result_acceptable"):
            monkeypatch.setattr(module, "is_parse_result_acceptable", decide)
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
    intake, _, persist = _make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(None, []),
        llm_reference=adapter,
        llm_enabled=True,
    )
    await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)
    assert persist.writes[-1].result.parse_method == "llm"
    assert [c.args[0].parse_method for c in decide.call_args_list] == ["rules", "llm"]


@pytest.mark.parametrize(
    "error", [MasterKeyMismatchError("wrong key"), OSError("read failed")]
)
async def test_statement_read_failure_logs_traceback(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    registry = _ParserRegistry()
    registry.register(FakeParser("CTBC", "v1", _make_parse_result()))
    intake, _, _ = _make_intake(registry=registry)
    intake.statement_pdf_reader = MagicMock(side_effect=error)
    await intake.process_one(
        AsyncMock(),
        _make_attachment(staged_path="CTBC/staged.pdf"),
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


async def test_rejected_ocr_candidate_text_is_llm_source_text() -> None:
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
    intake, _, _ = _make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(low, calls),
        llm_reference=llm,
        llm_enabled=True,
    )

    await intake.process_one(AsyncMock(), _make_attachment(), ParseSummary(), None)

    assert calls == ["ocr", "llm"]
    assert llm.source_texts == ["ocr text"]


@pytest.mark.parametrize("method", ["ocr", "llm"])
async def test_fallback_bank_check_error_propagates(method: str) -> None:
    class BrokenChecks(FakeCannotParseParser):
        def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
            raise RuntimeError(f"broken {result.parse_method} check")

    registry = _ParserRegistry()
    registry.register(BrokenChecks("CTBC", "v1"))
    calls: list[str] = []
    intake, _, _ = _make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(
            _make_parse_result() if method == "ocr" else None, calls
        ),
        llm_reference=FakeLlmReference(_make_parse_result(), calls),
        llm_enabled=True,
    )
    with pytest.raises(RuntimeError, match=f"broken {method} check"):
        await intake.process_one(
            AsyncMock(),
            _make_attachment(staged_path="CTBC/staged.pdf"),
            ParseSummary(),
            None,
        )
    assert calls == (["ocr"] if method == "ocr" else ["ocr", "llm"])


async def test_rejected_matching_rules_with_zero_balance_text_reaches_ocr() -> None:
    registry = _ParserRegistry()
    raw = replace(
        _make_parse_result(), review_reasons=("zero-balance",), needs_review=True
    )
    registry.register(FakeParser("CTBC", "v1", raw))
    calls: list[str] = []
    intake, _, persist = _make_intake(
        registry=registry, ocr_fallback=FakeOcrFallback(_make_parse_result(), calls)
    )
    summary = ParseSummary()
    await intake.process_one(
        AsyncMock(), _make_attachment(staged_path="CTBC/staged.pdf"), summary, None
    )
    assert calls == ["ocr"]
    assert summary.skipped_count == 0
    assert persist.writes[0].result.parse_method == "ocr"


async def test_ocr_exception_logs_pdf_and_error_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = _ParserRegistry()
    registry.register(FakeCannotParseParser("CTBC", "v1"))
    ocr = AsyncMock()
    ocr.parse.side_effect = RuntimeError("OCR unavailable")
    intake, _, _ = _make_intake(registry=registry, ocr_fallback=ocr)
    await intake.process_one(
        AsyncMock(),
        _make_attachment(staged_path="CTBC/staged.pdf"),
        ParseSummary(),
        None,
    )
    record = next(r for r in caplog.records if "OCR fallback 發生例外" in r.message)
    assert getattr(record, "pdf", None) == "bill.pdf"
    assert vars(record)["error_type"] == "RuntimeError"


@pytest.mark.parametrize("low_score", [True, False])
async def test_llm_rejection_preserves_request_audit(
    low_score: bool, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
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
    intake, _, _ = _make_intake(
        registry=registry,
        ocr_fallback=FakeOcrFallback(None, []),
        llm_reference=adapter,
        llm_enabled=True,
    )
    with caplog.at_level(logging.INFO):
        await intake.process_one(
            AsyncMock(),
            _make_attachment(staged_path="CTBC/staged.pdf"),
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
