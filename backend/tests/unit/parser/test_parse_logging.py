import logging
from datetime import date

from ccas.parser.base import BankParser, ParseError
from ccas.parser.candidate_gate import Accepted, Rejected, evaluate_rules
from ccas.parser.pages import StatementPages
from ccas.parser.result import ParseResult


class _FakeParser(BankParser):
    def __init__(
        self,
        bank_code: str = "TEST",
        version: str = "v1",
        can_parse_result: bool = True,
        parse_error: Exception | None = None,
    ):
        self.bank_code = bank_code
        self.version = version
        self._can_parse_result = can_parse_result
        self._parse_error = parse_error

    def can_parse(self, pages: StatementPages) -> bool:
        return self._can_parse_result

    def parse(self, pages: StatementPages) -> ParseResult:
        if self._parse_error:
            raise self._parse_error
        return ParseResult(
            bank_code=self.bank_code,
            billing_month="2026-03",
            total_amount=0,
            due_date=date(2026, 4, 15),
            transactions=(),
        )


class TestRulesLogging:
    def test_successful_match_logs_info(self, caplog):
        parser = _FakeParser()
        with caplog.at_level(logging.INFO, logger="ccas.parser.candidate_gate"):
            verdict = evaluate_rules(
                StatementPages((), "test.pdf"), [parser], pdf_filename="test.pdf"
            )

        assert isinstance(verdict, Accepted)
        assert any("parser 匹配成功" in r.message for r in caplog.records)

    def test_parse_error_logs_structured_fields(self, caplog):
        parser = _FakeParser(
            parse_error=ParseError("帳單摘要缺失", reason="找不到帳單月份"),
        )
        with caplog.at_level(logging.ERROR, logger="ccas.parser.candidate_gate"):
            verdict = evaluate_rules(
                StatementPages((), "bill.pdf"), [parser], pdf_filename="bill.pdf"
            )

        assert isinstance(verdict, Rejected)
        error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(error_records) >= 1
        record = error_records[0]
        assert record.pdf_filename == "bill.pdf"  # type: ignore[attr-defined]
        assert record.bank_code == "TEST"  # type: ignore[attr-defined]
        assert record.error_type == "ParseError"  # type: ignore[attr-defined]

    def test_unexpected_error_logs_with_traceback(self, caplog):
        parser = _FakeParser(parse_error=RuntimeError("crash"))
        with caplog.at_level(logging.ERROR, logger="ccas.parser.candidate_gate"):
            verdict = evaluate_rules(
                StatementPages((), "crash.pdf"), [parser], pdf_filename="crash.pdf"
            )

        assert isinstance(verdict, Rejected)
        error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(error_records) >= 1
        record = error_records[0]
        assert record.error_type == "RuntimeError"  # type: ignore[attr-defined]
        assert record.exc_info is not None

    def test_all_parsers_fail_logs_warning(self, caplog):
        parsers = [
            _FakeParser(bank_code="A", can_parse_result=False),
            _FakeParser(bank_code="B", can_parse_result=False),
        ]
        with caplog.at_level(logging.WARNING, logger="ccas.parser.candidate_gate"):
            verdict = evaluate_rules(
                StatementPages((), "unknown.pdf"), parsers, pdf_filename="unknown.pdf"
            )

        assert isinstance(verdict, Rejected)
        warn_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warn_records) >= 1
        record = warn_records[0]
        assert record.pdf_filename == "unknown.pdf"  # type: ignore[attr-defined]
        assert "A/v1" in str(record.attempted_parsers)  # type: ignore[attr-defined]

    def test_can_parse_false_logs_debug(self, caplog):
        parser = _FakeParser(can_parse_result=False)
        with caplog.at_level(logging.DEBUG, logger="ccas.parser.candidate_gate"):
            evaluate_rules(
                StatementPages((), "skip.pdf"), [parser], pdf_filename="skip.pdf"
            )

        debug_records = [r for r in caplog.records if r.levelno == logging.DEBUG]
        assert any("can_parse=False" in r.message for r in debug_records)

    def test_can_parse_exception_logs_error_and_tries_next_parser(self, caplog):
        class BrokenParser(_FakeParser):
            def can_parse(self, pages: StatementPages) -> bool:
                raise RuntimeError("broken pages")

        verdict = evaluate_rules(
            StatementPages((), "bill.pdf"),
            [BrokenParser(), _FakeParser(bank_code="NEXT")],
            pdf_filename="bill.pdf",
        )

        assert isinstance(verdict, Accepted)
        assert verdict.candidate.bank_code == "NEXT"
        assert any(
            r.levelno == logging.ERROR and "TEST/v1" in r.message and r.exc_info
            for r in caplog.records
        )

    def test_parse_error_with_can_parse_suffix_is_not_a_format_mismatch(self, caplog):
        parser = _FakeParser(parse_error=ParseError("x: can_parse=False"))
        with caplog.at_level(logging.DEBUG, logger="ccas.parser.candidate_gate"):
            verdict = evaluate_rules(
                StatementPages((), "bill.pdf"), [parser], pdf_filename="bill.pdf"
            )

        assert isinstance(verdict, Rejected)
        assert verdict.reason == "TEST/v1: [Parse] x: can_parse=False"
        assert any(
            r.levelno == logging.ERROR and "parse 失敗" in r.message
            for r in caplog.records
        )
        assert not any(
            r.levelno == logging.DEBUG and "can_parse=False" in r.message
            for r in caplog.records
        )
