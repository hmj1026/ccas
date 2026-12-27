"""Unit tests for TAISHIN v1 parser row edge cases (issue #214)."""

import logging
from datetime import date

from ccas.parser.banks.taishin_v1 import (
    TaishinV1Parser,
)
from ccas.parser.transaction_rows import UNREADABLE_MERCHANT_PLACEHOLDER

from .conftest import make_mock_page, make_statement_pages


def _parse_pages(*page_texts: str):
    parser = TaishinV1Parser()
    pages = make_statement_pages(*(make_mock_page(text) for text in page_texts))
    return parser.parse(pages)


_SUMMARY_HEADER = (
    "台新銀行\n"
    "113年 07月 信用卡電子帳單\n"
    "帳單結帳日 113/07/12\n"
    "繳款截止日 113/07/30\n"
    "=本期累計應繳金額 1,000元\n"
)


class TestTaishinV1Issue214Rows:
    """Test table T1-T7 for GitHub issue #214."""

    def test_t1_to_t3_split_multiline_merchant_descriptions(self):
        cases = [
            (
                "t1-installment-interest",
                "連加＊店家甲－ 05/06期利\n113/02/07 113/06/14 39 TW\n息 /TW\n",
                39,
                "連加＊店家甲－ 05/06期利息",
                True,
            ),
            (
                "t2-fullwidth-reward",
                "１１０＠ＧｏＧｏ權益類數位加碼回\n110/02/23 110/02/23 -29 TW\n饋\n",
                -29,
                "加碼回饋",
                False,
            ),
            (
                "t3-fullwidth-number-and-city",
                "聯信－台灣餐廳－５３０\n112/05/12 112/05/16 70 TW\nTAICHU\n",
                70,
                "台灣餐廳",
                False,
            ),
        ]
        for label, text, expected_amount, expected_merchant, exact in cases:
            page = make_mock_page(text)
            txns = _parse_pages(_SUMMARY_HEADER, page.text()).transactions
            assert len(txns) == 1, f"case {label!r}: expected 1 txn"
            assert txns[0].amount == expected_amount, f"case {label!r}: amount"
            if exact:
                assert txns[0].merchant == expected_merchant, (
                    f"case {label!r}: merchant"
                )
            else:
                assert expected_merchant in txns[0].merchant, (
                    f"case {label!r}: merchant"
                )

    def test_t4_non_merchant_neighbours_and_candidate_rules(self):
        page = make_mock_page(
            "113/08/01 113/08/02 商家甲 100 TW\n"
            "113/08/03 113/08/04 200 TW\n"
            "ＧｏＧｏ卡 (卡號末四碼:1234)\n"
            "113/08/05 113/08/06 300 TW\n"
            "本期累計應繳金額 600\n"
            "113/08/07 113/08/08 400 TW\n"
        )
        txns = _parse_pages(_SUMMARY_HEADER, page.text()).transactions
        assert [t.merchant for t in txns] == [
            "商家甲",
            UNREADABLE_MERCHANT_PLACEHOLDER,
            UNREADABLE_MERCHANT_PLACEHOLDER,
            UNREADABLE_MERCHANT_PLACEHOLDER,
        ]

        candidate_cases = [
            ("113/07/12 113/07/30", False),
            ("1/3", False),
            ("頁次 1/3", False),
            ("100%", False),
            ("新臺幣 100%", False),
            ("連加＊店家甲－ 05/06期利", True),
            ("聯信－台灣餐廳－５３０", True),
        ]
        for line, expected in candidate_cases:
            candidate_page = make_mock_page(f"{line}\n113/07/01 113/07/02 100 TW\n")
            candidate_txns = _parse_pages(
                _SUMMARY_HEADER, candidate_page.text()
            ).transactions
            assert len(candidate_txns) == 1, f"case {line!r}: expected 1 txn"
            if expected:
                assert candidate_txns[0].merchant.startswith(line), (
                    f"case {line!r}: expected merchant prefix"
                )
            else:
                assert candidate_txns[0].merchant == UNREADABLE_MERCHANT_PLACEHOLDER, (
                    f"case {line!r}: expected placeholder"
                )

    def test_t5_undated_interest_row_uses_closing_date_and_skips_zero(self):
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

        zero_page = (
            "消費日 入帳起息日消費明細 新臺幣金額 外幣折算日 消費地 幣別 外幣金額\n"
            "循環信用利息 0\n"
            "113/07/01 113/07/02 店家乙 500 TW\n"
        )
        zero_result = _parse_pages(_SUMMARY_HEADER, zero_page)
        assert [t.merchant for t in zero_result.transactions] == ["店家乙"]

    def test_t6_negative_foreign_rows_with_and_without_inline_merchant(self):
        page = make_mock_page(
            "113/08/20 113/08/22 SHOPJP -99 1234 JP JPY -456.00\n"
            "店家丙\n"
            "114/03/20 114/03/22 -999 1234 JP JPY -4,560.00\n"
        )

        txns = _parse_pages(_SUMMARY_HEADER, page.text()).transactions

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

    def test_skipped_rows_warn_with_page_and_line_without_sensitive_details(
        self, caplog
    ):
        summary_without_closing_date = _SUMMARY_HEADER.replace(
            "帳單結帳日 113/07/12\n", ""
        )
        interest_page = make_mock_page(
            "循環信用利息 246\n113/07/01 113/07/02 店家乙 500 TW\n"
        )
        with caplog.at_level(logging.WARNING):
            txns = _parse_pages(
                summary_without_closing_date, interest_page.text()
            ).transactions
        assert [t.merchant for t in txns] == ["店家乙"]
        assert any(
            "page=1" in rec.message
            and "line=0" in rec.message
            and "246" not in rec.message
            for rec in caplog.records
            if rec.levelno == logging.WARNING
        )

        caplog.clear()
        invalid_date_page = make_mock_page("113/13/45 113/07/02 秘密商家 999 TW\n")
        with caplog.at_level(logging.WARNING):
            invalid_txns = _parse_pages(
                _SUMMARY_HEADER, invalid_date_page.text()
            ).transactions
        assert invalid_txns == ()
        assert any(
            "page=1" in rec.message
            and "line=0" in rec.message
            and "秘密商家" not in rec.message
            and "999" not in rec.message
            for rec in caplog.records
            if rec.levelno == logging.WARNING
        )
