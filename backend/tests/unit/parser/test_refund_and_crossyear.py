"""Cross-bank tests for the Stage-1 parser-correctness fixes.

Covers:
- Cathay total amount prefers 本期應繳總額 over 本期最低應繳金額
- Cathay / Fubon cross-year MM/DD (a January bill listing December transactions)
- Refund-merchant rows kept as negative across Cathay / Fubon / Taishin
- Parenthesised table-cell amounts parsed as credits
- Fubon's deliberate payment-line skip stays intact
"""

from __future__ import annotations

from datetime import date
from typing import cast

import pytest

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
from ccas.parser.banks.fubon_v1 import FubonV1Parser
from ccas.parser.banks.taishin_v1 import TaishinV1Parser
from ccas.parser.base import ParseError
from ccas.parser.pages import StatementPage

from .conftest import (
    CATHAY_TABLE_HEADER_ROW,
    CTBC_TABLE_HEADER_ROW,
    FUBON_TABLE_HEADER_ROW,
    TAISHIN_TABLE_HEADER_ROW,
    make_mock_page,
    make_statement_pages,
    parse_fixture_result,
    parse_fixture_transactions,
)


def _pages_with_table(header: list[str], rows: list[list[str]]) -> list[StatementPage]:
    table = [header, *rows]
    return cast(list[StatementPage], [make_mock_page("", tables=[table])])


def _pages_with_text(text: str) -> list[StatementPage]:
    return cast(list[StatementPage], [make_mock_page(text)])


# -- Cathay total amount precision --


class TestCathayTotalAmountPrecision:
    def test_prefers_total_over_minimum_even_when_minimum_first(self) -> None:
        parser = CathayV1Parser()
        text = (
            "國泰世華銀行 信用卡\n"
            "帳單月份：2026年03月\n"
            "繳費截止日：2026/04/15\n"
            "本期最低應繳金額：NT$ 1,000\n"
            "本期應繳總額：NT$ 12,345\n"
        )
        result = parse_fixture_result(parser, _pages_with_text(text))
        assert result.total_amount == 12345

    def test_minimum_only_does_not_match(self) -> None:
        parser = CathayV1Parser()
        text = (
            "國泰世華銀行 信用卡\n"
            "帳單月份：2026年03月\n"
            "繳費截止日：2026/04/15\n"
            "本期最低應繳金額：NT$ 1,000\n"
        )
        with pytest.raises(ParseError, match="找不到應繳總額"):
            parser.parse(make_statement_pages(*_pages_with_text(text)))


# -- Cross-year MM/DD --


class TestCrossYearMmdd:
    def test_cathay_january_bill_dec_transaction_is_prior_year(self) -> None:
        parser = CathayV1Parser()
        rows = [["12/15", "12/17", "2345", "誠品書店", "980"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(CATHAY_TABLE_HEADER_ROW, rows), 2026, 1
        )
        assert len(txns) == 1
        assert txns[0].trans_date == date(2025, 12, 15)

    def test_cathay_same_month_not_shifted(self) -> None:
        parser = CathayV1Parser()
        rows = [["01/15", "01/17", "2345", "誠品書店", "980"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(CATHAY_TABLE_HEADER_ROW, rows), 2026, 1
        )
        assert txns[0].trans_date == date(2026, 1, 15)

    def test_fubon_january_bill_dec_transaction_is_prior_year(self) -> None:
        parser = FubonV1Parser()
        rows = [["12/20", "12/22", "8899", "全聯福利中心", "680"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(FUBON_TABLE_HEADER_ROW, rows), 2026, 1
        )
        assert txns[0].trans_date == date(2025, 12, 20)

    def test_ctbc_january_bill_dec_transaction_is_prior_year(self) -> None:
        parser = CtbcV1Parser()
        rows = [["12/27", "12/28", "2345", "誠品書店", "980"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(CTBC_TABLE_HEADER_ROW, rows), 2026, 1
        )
        assert len(txns) == 1
        assert txns[0].trans_date == date(2025, 12, 27)

    def test_ctbc_same_month_not_shifted(self) -> None:
        parser = CtbcV1Parser()
        rows = [["01/15", "01/17", "2345", "誠品書店", "980"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(CTBC_TABLE_HEADER_ROW, rows), 2026, 1
        )
        assert txns[0].trans_date == date(2026, 1, 15)

    def test_ctbc_no_billing_month_num_keeps_billing_year(self) -> None:
        # 向下相容：未傳 billing_month_num（預設 0）時不做跨年調整。
        parser = CtbcV1Parser()
        rows = [["12/27", "12/28", "2345", "誠品書店", "980"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(CTBC_TABLE_HEADER_ROW, rows), 2026
        )
        assert txns[0].trans_date == date(2026, 12, 27)


# -- Refund negation --


class TestRefundNegation:
    def test_cathay_table_refund_merchant_is_negative(self) -> None:
        parser = CathayV1Parser()
        rows = [["03/05", "03/07", "2345", "退款－誠品書店", "980"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(CATHAY_TABLE_HEADER_ROW, rows), 2026
        )
        assert txns[0].amount == -980

    def test_cathay_parenthesised_amount_is_negative(self) -> None:
        parser = CathayV1Parser()
        rows = [["03/05", "03/07", "2345", "誠品書店", "(980)"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(CATHAY_TABLE_HEADER_ROW, rows), 2026
        )
        assert txns[0].amount == -980

    def test_cathay_text_refund_merchant_is_negative(self) -> None:
        parser = CathayV1Parser()
        txns = parse_fixture_transactions(
            parser, _pages_with_text("2026/03/05 退款處理 980\n"), 2026, 3
        )
        assert txns[0].amount == -980

    def test_cathay_lookalike_merchant_stays_positive(self) -> None:
        # 「退休俱樂部」mid-word 「退」 must not be treated as a refund.
        parser = CathayV1Parser()
        rows = [["03/05", "03/07", "2345", "退休俱樂部", "980"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(CATHAY_TABLE_HEADER_ROW, rows), 2026
        )
        assert txns[0].amount == 980

    def test_fubon_table_refund_merchant_is_negative(self) -> None:
        parser = FubonV1Parser()
        rows = [["03/05", "03/07", "8899", "退費－某商家", "680"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(FUBON_TABLE_HEADER_ROW, rows), 2026
        )
        assert txns[0].amount == -680

    def test_fubon_payment_line_is_kept_as_negative_transaction(self) -> None:
        parser = FubonV1Parser()
        txns = parse_fixture_transactions(
            parser,
            _pages_with_text("115/03/25 自動扣繳 115/03/26 -3,793\n"),
            2026,
            3,
        )
        assert len(txns) == 1
        assert txns[0].merchant == "自動扣繳"
        assert txns[0].amount == -3793

    def test_taishin_table_refund_merchant_is_negative(self) -> None:
        parser = TaishinV1Parser()
        rows = [["03/03", "03/05", "6789", "退款－某商家", "520"]]
        txns = parse_fixture_transactions(
            parser, _pages_with_table(TAISHIN_TABLE_HEADER_ROW, rows), 2026
        )
        assert txns[0].amount == -520

    def test_taishin_real_positive_refund_is_negative(self) -> None:
        parser = TaishinV1Parser()
        txns = parse_fixture_transactions(
            parser, _pages_with_text("109/01/05 109/01/06 退款處理 500\n"), 2026, 3
        )
        assert len(txns) == 1
        assert txns[0].amount == -500

    def test_taishin_real_payment_already_negative_preserved(self) -> None:
        parser = TaishinV1Parser()
        txns = parse_fixture_transactions(
            parser,
            _pages_with_text("108/12/27 108/12/27 您的付款已收到，謝謝您！ -18,901\n"),
            2026,
            3,
        )
        assert len(txns) == 1
        assert txns[0].amount == -18901
