"""Cross-bank tests for the Stage-1 parser-correctness fixes.

Covers:
- Cathay total amount prefers 本期應繳總額 over 本期最低應繳金額
- Cathay / Fubon / CTBC cross-year MM/DD (a January bill listing December transactions)
- Refund-merchant rows kept as negative across Cathay / Fubon / Taishin
- Parenthesised table-cell amounts parsed as credits
- Fubon's deliberate payment-line preservation stays intact
"""

from __future__ import annotations

from datetime import date
from typing import cast

import pytest

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
from ccas.parser.banks.fubon_v1 import FubonV1Parser
from ccas.parser.banks.taishin_v1 import TaishinV1Parser
from ccas.parser.base import BankParser, ParseError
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


def test_cathay_total_amount_prefers_total_over_minimum() -> None:
    parser = CathayV1Parser()
    both_text = (
        "國泰世華銀行 信用卡\n"
        "帳單月份：2026年03月\n"
        "繳費截止日：2026/04/15\n"
        "本期最低應繳金額：NT$ 1,000\n"
        "本期應繳總額：NT$ 12,345\n"
    )
    result = parse_fixture_result(parser, _pages_with_text(both_text))
    assert result.total_amount == 12345

    minimum_only = (
        "國泰世華銀行 信用卡\n"
        "帳單月份：2026年03月\n"
        "繳費截止日：2026/04/15\n"
        "本期最低應繳金額：NT$ 1,000\n"
    )
    with pytest.raises(ParseError, match="找不到應繳總額"):
        parser.parse(make_statement_pages(*_pages_with_text(minimum_only)))


def test_cross_year_mmdd_across_banks() -> None:
    cases: tuple[
        tuple[str, BankParser, list[str], list[str], int | None, date], ...
    ] = (
        (
            "cathay-jan-dec",
            CathayV1Parser(),
            CATHAY_TABLE_HEADER_ROW,
            ["12/15", "12/17", "2345", "誠品書店", "980"],
            1,
            date(2025, 12, 15),
        ),
        (
            "cathay-jan-same",
            CathayV1Parser(),
            CATHAY_TABLE_HEADER_ROW,
            ["01/15", "01/17", "2345", "誠品書店", "980"],
            1,
            date(2026, 1, 15),
        ),
        (
            "fubon-jan-dec",
            FubonV1Parser(),
            FUBON_TABLE_HEADER_ROW,
            ["12/20", "12/22", "8899", "全聯福利中心", "680"],
            1,
            date(2025, 12, 20),
        ),
        (
            "ctbc-jan-dec",
            CtbcV1Parser(),
            CTBC_TABLE_HEADER_ROW,
            ["12/27", "12/28", "2345", "誠品書店", "980"],
            1,
            date(2025, 12, 27),
        ),
        (
            "ctbc-jan-same",
            CtbcV1Parser(),
            CTBC_TABLE_HEADER_ROW,
            ["01/15", "01/17", "2345", "誠品書店", "980"],
            1,
            date(2026, 1, 15),
        ),
        (
            "ctbc-default-billing-month",
            CtbcV1Parser(),
            CTBC_TABLE_HEADER_ROW,
            ["12/27", "12/28", "2345", "誠品書店", "980"],
            None,
            date(2026, 12, 27),
        ),
    )
    for label, parser, header, row, billing_month, expected_date in cases:
        pages = _pages_with_table(header, [row])
        txns = (
            parse_fixture_transactions(parser, pages, 2026)
            if billing_month is None
            else parse_fixture_transactions(parser, pages, 2026, billing_month)
        )
        assert len(txns) == 1, label
        assert txns[0].trans_date == expected_date, label


def test_refund_negation_across_banks() -> None:
    table_cases: tuple[tuple[str, BankParser, list[str], list[str], int], ...] = (
        (
            "cathay-table-refund",
            CathayV1Parser(),
            CATHAY_TABLE_HEADER_ROW,
            ["03/05", "03/07", "2345", "退款－誠品書店", "980"],
            -980,
        ),
        (
            "cathay-parenthesised",
            CathayV1Parser(),
            CATHAY_TABLE_HEADER_ROW,
            ["03/05", "03/07", "2345", "誠品書店", "(980)"],
            -980,
        ),
        (
            "cathay-lookalike-positive",
            CathayV1Parser(),
            CATHAY_TABLE_HEADER_ROW,
            ["03/05", "03/07", "2345", "退休俱樂部", "980"],
            980,
        ),
        (
            "fubon-table-refund",
            FubonV1Parser(),
            FUBON_TABLE_HEADER_ROW,
            ["03/05", "03/07", "8899", "退費－某商家", "680"],
            -680,
        ),
        (
            "taishin-table-refund",
            TaishinV1Parser(),
            TAISHIN_TABLE_HEADER_ROW,
            ["03/03", "03/05", "6789", "退款－某商家", "520"],
            -520,
        ),
    )
    for label, parser, header, row, expected_amount in table_cases:
        txns = parse_fixture_transactions(
            parser, _pages_with_table(header, [row]), 2026
        )
        assert len(txns) == 1, label
        assert txns[0].amount == expected_amount, label

    text_cases: tuple[tuple[str, BankParser, str, int, str | None], ...] = (
        (
            "cathay-text-refund",
            CathayV1Parser(),
            "2026/03/05 退款處理 980\n",
            -980,
            None,
        ),
        (
            "fubon-payment-line",
            FubonV1Parser(),
            "115/03/25 自動扣繳 115/03/26 -3,793\n",
            -3793,
            "自動扣繳",
        ),
        (
            "taishin-positive-refund",
            TaishinV1Parser(),
            "109/01/05 109/01/06 退款處理 500\n",
            -500,
            None,
        ),
        (
            "taishin-negative-payment",
            TaishinV1Parser(),
            "108/12/27 108/12/27 您的付款已收到，謝謝您！ -18,901\n",
            -18901,
            None,
        ),
    )
    for label, parser, text, expected_amount, expected_merchant in text_cases:
        txns = parse_fixture_transactions(parser, _pages_with_text(text), 2026, 3)
        assert len(txns) == 1, label
        assert txns[0].amount == expected_amount, label
        if expected_merchant is not None:
            assert txns[0].merchant == expected_merchant, label
