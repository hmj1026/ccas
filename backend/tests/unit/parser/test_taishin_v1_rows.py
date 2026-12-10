"""Unit tests for TAISHIN v1 parser row edge cases (issue #214)."""

import logging
from datetime import date
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pdfplumber.page
import pytest

from ccas.parser.banks.ctbc_v1 import _UNREADABLE_MERCHANT_PLACEHOLDER
from ccas.parser.banks.taishin_v1 import (
    TaishinV1Parser,
    _is_taishin_merchant_name_candidate,
)

from .conftest import make_mock_page


def _parse_pages(*page_texts: str):
    parser = TaishinV1Parser()
    mock_pdf = MagicMock()
    mock_pdf.pages = [make_mock_page(text) for text in page_texts]
    mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
    mock_pdf.__exit__ = MagicMock(return_value=False)

    with patch("ccas.parser.banks.taishin_v1.pdfplumber.open", return_value=mock_pdf):
        return parser.parse(Path("taishin-214-fixture.pdf"))


_SUMMARY_HEADER = (
    "台新銀行\n"
    "113年 07月 信用卡電子帳單\n"
    "帳單結帳日 113/07/12\n"
    "繳款截止日 113/07/30\n"
    "=本期累計應繳金額 1,000\n"
)


class TestTaishinV1Issue214Rows:
    """Test table T1-T7 for GitHub issue #214."""

    def test_t1_split_installment_interest_description(self):
        parser = TaishinV1Parser()
        page = make_mock_page(
            "連加＊店家甲－ 05/06期利\n113/02/07 113/06/14 39 TW\n息 /TW\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2024,
        )

        assert len(txns) == 1
        assert txns[0].amount == 39
        assert txns[0].merchant == "連加＊店家甲－ 05/06期利息"

    def test_t2_split_fullwidth_reward_description(self):
        parser = TaishinV1Parser()
        page = make_mock_page(
            "１１０＠ＧｏＧｏ權益類數位加碼回\n110/02/23 110/02/23 -29 TW\n饋\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2021,
        )

        assert len(txns) == 1
        assert txns[0].amount == -29
        assert "加碼回饋" in txns[0].merchant

    def test_t3_split_fullwidth_number_merchant_and_city(self):
        parser = TaishinV1Parser()
        page = make_mock_page(
            "聯信－台灣餐廳－５３０\n112/05/12 112/05/16 70 TW\nTAICHU\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2023,
        )

        assert len(txns) == 1
        assert txns[0].amount == 70
        assert "台灣餐廳" in txns[0].merchant

    def test_t4_non_merchant_neighbours_are_not_used(self):
        parser = TaishinV1Parser()
        page = make_mock_page(
            "113/08/01 113/08/02 商家甲 100 TW\n"
            "113/08/03 113/08/04 200 TW\n"
            "ＧｏＧｏ卡 (卡號末四碼:1234)\n"
            "113/08/05 113/08/06 300 TW\n"
            "本期累計應繳金額 600\n"
            "113/08/07 113/08/08 400 TW\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2024,
        )

        assert len(txns) == 4
        assert [t.merchant for t in txns] == [
            "商家甲",
            _UNREADABLE_MERCHANT_PLACEHOLDER,
            _UNREADABLE_MERCHANT_PLACEHOLDER,
            _UNREADABLE_MERCHANT_PLACEHOLDER,
        ]

    def test_t5_undated_interest_row_uses_closing_date_once(self):
        txn_page = (
            "消費日 入帳起息日消費明細 新臺幣金額 外幣折算日 消費地 幣別 外幣金額\n"
            "循環信用利息 246\n"
            "113/07/01 113/07/02 店家乙 500 TW\n"
        )
        result = _parse_pages(_SUMMARY_HEADER, txn_page)

        interest_txns = [t for t in result.transactions if t.merchant == "循環信用利息"]
        assert len(interest_txns) == 1
        assert interest_txns[0].amount == 246
        assert interest_txns[0].trans_date == date(2024, 7, 12)

    def test_t6_negative_foreign_rows_with_and_without_inline_merchant(self):
        parser = TaishinV1Parser()
        page = make_mock_page(
            "113/08/20 113/08/22 SHOPJP -99 1234 JP JPY -456.00\n"
            "店家丙\n"
            "114/03/20 114/03/22 -999 1234 JP JPY -4,560.00\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2025,
        )

        assert len(txns) == 2
        assert txns[0].amount == -99
        assert txns[0].merchant == "SHOPJP"
        assert txns[1].amount == -999
        assert txns[1].merchant == "店家丙"

    def test_t7_reconciliation_sum_with_payment_interest_and_rows(self):
        txn_page = (
            "消費日 入帳起息日消費明細 新臺幣金額 外幣折算日 消費地 幣別 外幣金額\n"
            "113/06/27 113/06/27 您的付款已收到，謝謝您！ -4,656\n"
            "循環信用利息 246\n"
            "113/07/01 113/07/02 店家甲 500 TW\n"
            "113/07/05 113/07/06 店家乙 993 TW\n"
        )
        result = _parse_pages(_SUMMARY_HEADER, txn_page)

        assert sum(t.amount for t in result.transactions) == -2917

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("113/07/12 113/07/30", False),
            ("1/3", False),
            ("頁次 1/3", False),
            ("100%", False),
            ("新臺幣 100%", False),
            ("連加＊店家甲－ 05/06期利", True),
            ("聯信－台灣餐廳－５３０", True),
        ],
    )
    def test_merchant_name_candidate_rules(self, line: str, expected: bool):
        assert _is_taishin_merchant_name_candidate(line) is expected

    def test_zero_interest_row_does_not_create_transaction(self):
        txn_page = (
            "消費日 入帳起息日消費明細 新臺幣金額 外幣折算日 消費地 幣別 外幣金額\n"
            "循環信用利息 0\n"
            "113/07/01 113/07/02 店家乙 500 TW\n"
        )
        result = _parse_pages(_SUMMARY_HEADER, txn_page)

        assert [t.merchant for t in result.transactions] == ["店家乙"]

    def test_interest_row_without_closing_date_warns_with_page_and_line(self, caplog):
        parser = TaishinV1Parser()
        page = make_mock_page("循環信用利息 246\n113/07/01 113/07/02 店家乙 500 TW\n")

        with caplog.at_level(logging.WARNING):
            txns = parser._extract_transactions(
                cast(list[pdfplumber.page.Page], [page]),
                2024,
            )

        assert [t.merchant for t in txns] == ["店家乙"]
        assert any(
            "page=0" in rec.message
            and "line=0" in rec.message
            and "246" not in rec.message
            for rec in caplog.records
            if rec.levelno == logging.WARNING
        )

    def test_skipped_dated_row_warns_with_page_and_line_without_details(self, caplog):
        parser = TaishinV1Parser()
        page = make_mock_page("113/13/45 113/07/02 秘密商家 999 TW\n")

        with caplog.at_level(logging.WARNING):
            txns = parser._extract_transactions(
                cast(list[pdfplumber.page.Page], [page]),
                2024,
            )

        assert txns == ()
        assert any(
            "page=0" in rec.message
            and "line=0" in rec.message
            and "秘密商家" not in rec.message
            and "999" not in rec.message
            for rec in caplog.records
            if rec.levelno == logging.WARNING
        )
