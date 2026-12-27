"""ParseResult 與 parser contract 的單元測試。"""

from datetime import date

import pytest

from ccas.parser.base import BankParser, ParseError
from ccas.parser.pages import StatementPages
from ccas.parser.result import ParseResult, TransactionItem

from .conftest import make_mock_page, make_statement_pages


class TestTransactionItem:
    """TransactionItem 資料結構測試。"""

    def test_fields_defaults_and_immutability(self) -> None:
        """必要欄位、可選欄位預設值、完整欄位與不可變性。"""
        minimal = TransactionItem(
            trans_date=date(2026, 3, 15),
            merchant="全聯",
            amount=350,
        )
        assert minimal.trans_date == date(2026, 3, 15)
        assert minimal.merchant == "全聯"
        assert minimal.amount == 350
        assert minimal.posting_date is None
        assert minimal.currency == "TWD"
        assert minimal.original_amount is None
        assert minimal.card_last4 is None
        assert minimal.installment_current is None
        assert minimal.installment_total is None

        with pytest.raises(AttributeError):
            minimal.amount = 999  # type: ignore[misc]

        full = TransactionItem(
            trans_date=date(2026, 3, 15),
            posting_date=date(2026, 3, 17),
            merchant="Amazon",
            amount=1500,
            currency="USD",
            original_amount=50,
            card_last4="1234",
            installment_current=1,
            installment_total=3,
        )
        assert full.posting_date == date(2026, 3, 17)
        assert full.currency == "USD"
        assert full.original_amount == 50
        assert full.card_last4 == "1234"
        assert full.installment_current == 1
        assert full.installment_total == 3


class TestParseResult:
    """ParseResult 資料結構測試。"""

    def test_fields_empty_transactions_and_immutability(self) -> None:
        """ParseResult 欄位、空交易列表與不可變性。"""
        txns = (
            TransactionItem(trans_date=date(2026, 3, 1), merchant="星巴克", amount=150),
            TransactionItem(trans_date=date(2026, 3, 5), merchant="7-11", amount=85),
        )
        result = ParseResult(
            bank_code="CTBC",
            billing_month="2026-03",
            total_amount=235,
            due_date=date(2026, 4, 15),
            transactions=txns,
        )
        assert result.bank_code == "CTBC"
        assert result.billing_month == "2026-03"
        assert result.total_amount == 235
        assert result.due_date == date(2026, 4, 15)
        assert len(result.transactions) == 2

        with pytest.raises(AttributeError):
            result.total_amount = 999  # type: ignore[misc]

        empty_result = ParseResult(
            bank_code="CATHAY",
            billing_month="2026-02",
            total_amount=0,
            due_date=date(2026, 3, 20),
            transactions=(),
        )
        assert len(empty_result.transactions) == 0


class TestBankParserContract:
    """驗證 BankParser 介面的 contract。"""

    def test_abstract_and_incomplete_parsers_cannot_be_instantiated(self) -> None:
        """BankParser 與未實作必要方法的子類皆不可實例化。"""
        with pytest.raises(TypeError):
            BankParser()  # type: ignore[abstract]

        class IncompleteParser(BankParser):
            bank_code = "TEST"
            version = "v1"

        with pytest.raises(TypeError):
            IncompleteParser()  # type: ignore[abstract]

    def test_concrete_parser_and_parse_error(self) -> None:
        """完整實作的 parser 可正常運作，且 ParseError 可正確拋出。"""

        class ConcreteParser(BankParser):
            bank_code = "TEST"
            version = "v1"

            def can_parse(self, pages: StatementPages) -> bool:
                return True

            def parse(self, pages: StatementPages) -> ParseResult:
                return ParseResult(
                    bank_code="TEST",
                    billing_month="2026-01",
                    total_amount=100,
                    due_date=date(2026, 2, 15),
                    transactions=(),
                )

        parser = ConcreteParser()
        pages = make_statement_pages(make_mock_page("test"))
        assert parser.can_parse(pages)
        result = parser.parse(pages)
        assert result.bank_code == "TEST"
        assert parser.quality_checks(result) == ()

        with pytest.raises(ParseError, match="test error"):
            raise ParseError("test error")
