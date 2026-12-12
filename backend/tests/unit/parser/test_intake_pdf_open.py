# This module is deliberately separate from test_intake.py's autouse fake-pages fixture.
"""Regression coverage for statement PDF open and close errors in intake."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pytest

from ccas.parser.base import BankParser, InMemoryPdf
from ccas.parser.candidate_gate import Accepted, Rejected, parse_rules
from ccas.parser.pages import StatementPages, open_statement_pages
from ccas.parser.result import ParseResult, StatementBalance

from .conftest import make_mock_page, make_statement_pages


class _NeverCalledParser(BankParser):
    def __init__(self, bank_code: str, version: str = "v1") -> None:
        self.bank_code = bank_code
        self.version = version

    def can_parse(self, pages: StatementPages) -> bool:
        raise AssertionError("can_parse must not run when the PDF cannot open")

    def parse(self, pages: StatementPages) -> ParseResult:
        raise AssertionError("parse must not run when the PDF cannot open")


class _SuccessfulParser(BankParser):
    bank_code = "CTBC"
    version = "v1"

    def __init__(self, result: ParseResult) -> None:
        self.result = result

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:
        return self.result


class _InterruptingParser(BankParser):
    bank_code = "CTBC"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:
        raise KeyboardInterrupt


def _parse_result() -> ParseResult:
    return ParseResult(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=5000,
        due_date=date(2026, 4, 15),
        transactions=(),
        statement_balance=StatementBalance(5000, 0),
    )


def test_real_open_failure_is_a_can_parse_false_for_each_candidate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="ccas.parser.candidate_gate")
    candidates = [_NeverCalledParser("FUBON"), _NeverCalledParser("CTBC", "v2")]

    verdict = parse_rules(
        candidates,
        InMemoryPdf(b"this is not a PDF", "garbage.pdf"),
        open_pages=open_statement_pages,
    )

    assert isinstance(verdict, Rejected)
    assert verdict.candidate is None
    assert verdict.reason == "FUBON/v1: can_parse=False; CTBC/v2: can_parse=False"
    open_failure_logs = [
        record
        for record in caplog.records
        if record.levelno == logging.DEBUG
        and record.getMessage().startswith("無法開啟 PDF:")
    ]
    assert len(open_failure_logs) == len(candidates)
    assert all(record.exc_info is not None for record in open_failure_logs)
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)


def test_close_failure_does_not_discard_successful_parse(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="ccas.parser.candidate_gate")
    pages = make_statement_pages(make_mock_page("fixture"), source_name="bill.pdf")
    expected = _parse_result()

    @contextmanager
    def close_fails_after_yield(_pdf) -> Iterator[StatementPages]:
        yield pages
        raise RuntimeError("close failed")

    verdict = parse_rules(
        [_SuccessfulParser(expected)],
        Path("bill.pdf"),
        open_pages=close_fails_after_yield,
    )

    assert isinstance(verdict, Accepted)
    assert verdict.candidate == expected
    assert any(
        record.levelno == logging.DEBUG
        and record.getMessage() == "無法關閉 PDF 頁面: pdf=bill.pdf"
        for record in caplog.records
    )


def test_keyboard_interrupt_still_closes_statement_pages() -> None:
    pages = make_statement_pages(make_mock_page("fixture"), source_name="bill.pdf")
    closed: list[bool] = []
    managers = []

    @contextmanager
    def closeable_pages(_pdf) -> Iterator[StatementPages]:
        try:
            yield pages
        finally:
            closed.append(True)

    def open_pages(_pdf):
        manager = closeable_pages(_pdf)
        managers.append(manager)
        return manager

    with pytest.raises(KeyboardInterrupt):
        parse_rules(
            [_InterruptingParser()],
            Path("bill.pdf"),
            open_pages=open_pages,
        )

    assert closed == [True]
