"""CathayV1Parser unit tests.

Tests internal methods (_identify, _extract_summary, _extract_transactions)
using text fixtures, not real PDFs.
"""

import logging
from datetime import date
from typing import cast

import pytest

from ccas.parser.banks.cathay_v1 import (
    _extract_closing_date,
)
from ccas.parser.base import ParseError
from ccas.parser.pages import StatementPage
from ccas.parser.result import TransactionItem

from .conftest import (
    CATHAY_FIRST_PAGE_TEXT,
    CATHAY_NON_CATHAY_PAGE_TEXT,
    CATHAY_REAL_ANCIENT_TEXT,
    CATHAY_REAL_GRID_TEXT,
    CATHAY_REAL_NEW_TEXT,
    CATHAY_REAL_OLD_TEXT,
    CATHAY_SHORT_DATE_TRANSACTIONS_TEXT,
    CATHAY_SUMMARY_MISSING_DUE_DATE_TEXT,
    CATHAY_SUMMARY_MISSING_TOTAL_TEXT,
    CATHAY_TABLE_HEADER_ROW,
    CATHAY_TRANSACTION_ROWS,
    EXPECTED_CATHAY_BILLING_MONTH,
    EXPECTED_CATHAY_DUE_DATE,
    EXPECTED_CATHAY_REAL_ANCIENT_DUE,
    EXPECTED_CATHAY_REAL_ANCIENT_MONTH,
    EXPECTED_CATHAY_REAL_ANCIENT_TOTAL,
    EXPECTED_CATHAY_REAL_GRID_DUE,
    EXPECTED_CATHAY_REAL_GRID_MONTH,
    EXPECTED_CATHAY_REAL_GRID_TOTAL,
    EXPECTED_CATHAY_REAL_NEW_DUE,
    EXPECTED_CATHAY_REAL_NEW_MONTH,
    EXPECTED_CATHAY_REAL_NEW_TOTAL,
    EXPECTED_CATHAY_REAL_OLD_DUE,
    EXPECTED_CATHAY_REAL_OLD_MONTH,
    EXPECTED_CATHAY_REAL_OLD_TOTAL,
    EXPECTED_CATHAY_TOTAL_AMOUNT,
    make_mock_page,
    make_statement_pages,
    parse_cathay_fixture_transactions,
    parse_fixture_result,
    parse_fixture_transactions,
)


def _make_parser():
    """Import and instantiate CathayV1Parser (deferred import)."""
    from ccas.parser.banks.cathay_v1 import CathayV1Parser

    return CathayV1Parser()


# -- _identify & can_parse tests --


class TestIdentifyAndCanParse:
    def test_can_parse_identifies_cathay_variants_and_rejects_non_matching(self):
        parser = _make_parser()
        cases = [
            ("cathay", (CATHAY_FIRST_PAGE_TEXT,), True),
            ("non-cathay", (CATHAY_NON_CATHAY_PAGE_TEXT,), False),
            ("empty-text", ("",), False),
            ("partial-match", ("國泰世華 一般服務",), False),
            (
                "keyword-on-second-page",
                ("VZ000013-TW-03/18 1/3\n王小明 先生\n", "國泰世華\n信用卡\n"),
                True,
            ),
            (
                "ancient-duoli-keyword",
                ("COSTCO多利金 0 28 0 0 28\n信用卡消費明細\n",),
                True,
            ),
            ("empty-pdf", (), False),
        ]
        for label, page_texts, expected in cases:
            pages = make_statement_pages(*(make_mock_page(t) for t in page_texts))
            actual = parser.can_parse(pages)
            assert actual is expected, (
                f"case {label!r}: expected {expected}, got {actual}"
            )

    def test_can_parse_returns_false_on_error(self):
        parser = _make_parser()
        mock_page = make_mock_page("")
        mock_page.text.side_effect = Exception("page read failure")
        assert parser.can_parse(make_statement_pages(mock_page)) is False


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_standard_and_roc_summaries(self):
        parser = _make_parser()

        result = parse_fixture_result(parser, [make_mock_page(CATHAY_FIRST_PAGE_TEXT)])
        assert result.billing_month == EXPECTED_CATHAY_BILLING_MONTH
        assert result.total_amount == EXPECTED_CATHAY_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_CATHAY_DUE_DATE

        roc_text = (
            "國泰世華銀行 信用卡帳單\n"
            "115年03月份帳單\n"
            "繳費截止日：115/04/12\n"
            "本期應繳總額：NT$ 9,200\n"
        )
        roc_result = parse_fixture_result(parser, [make_mock_page(roc_text)])
        assert roc_result.billing_month == "2026-03"
        assert roc_result.total_amount == 9200
        assert roc_result.due_date == date(2026, 4, 12)

    def test_raises_on_missing_summary_fields(self):
        parser = _make_parser()
        cases = [
            ("missing-due-date", CATHAY_SUMMARY_MISSING_DUE_DATE_TEXT, "繳費截止日"),
            ("missing-total", CATHAY_SUMMARY_MISSING_TOTAL_TEXT, "應繳總額"),
            (
                "missing-billing-month",
                "國泰世華銀行 信用卡帳單\n"
                "繳費截止日：2026/04/12\n"
                "本期應繳總額：NT$ 100\n",
                "帳單月份",
            ),
        ]
        for label, text, pattern in cases:
            with pytest.raises(ParseError, match=pattern):
                parse_fixture_result(parser, [make_mock_page(text)])

    def test_extracts_real_pdf_format_summaries(self):
        """真實國泰世華 PDF 文字佈局覆蓋（108、112 grid、115 header、106 ancient）。"""
        parser = _make_parser()
        cases = [
            (
                "old-108",
                CATHAY_REAL_OLD_TEXT,
                EXPECTED_CATHAY_REAL_OLD_MONTH,
                EXPECTED_CATHAY_REAL_OLD_TOTAL,
                EXPECTED_CATHAY_REAL_OLD_DUE,
            ),
            (
                "grid-112",
                CATHAY_REAL_GRID_TEXT,
                EXPECTED_CATHAY_REAL_GRID_MONTH,
                EXPECTED_CATHAY_REAL_GRID_TOTAL,
                EXPECTED_CATHAY_REAL_GRID_DUE,
            ),
            (
                "new-115",
                CATHAY_REAL_NEW_TEXT,
                EXPECTED_CATHAY_REAL_NEW_MONTH,
                EXPECTED_CATHAY_REAL_NEW_TOTAL,
                EXPECTED_CATHAY_REAL_NEW_DUE,
            ),
            (
                "ancient-106",
                CATHAY_REAL_ANCIENT_TEXT,
                EXPECTED_CATHAY_REAL_ANCIENT_MONTH,
                EXPECTED_CATHAY_REAL_ANCIENT_TOTAL,
                EXPECTED_CATHAY_REAL_ANCIENT_DUE,
            ),
        ]
        for label, text, expected_month, expected_total, expected_due in cases:
            result = parse_fixture_result(
                parser, [cast(StatementPage, make_mock_page(text))]
            )
            assert result.billing_month == expected_month, f"case {label!r}: month"
            assert result.total_amount == expected_total, f"case {label!r}: total"
            assert result.due_date == expected_due, f"case {label!r}: due"


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [CATHAY_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_basic_multi_page_and_three_column_tables(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser, self._make_pages_with_table(CATHAY_TRANSACTION_ROWS), 2026, 3
        )
        assert len(txns) == 3
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 180
        assert txns[0].trans_date == date(2026, 3, 2)
        assert txns[0].posting_date == date(2026, 3, 4)
        assert txns[0].card_last4 == "2345"
        assert txns[1].amount == 1450

        table1 = [CATHAY_TABLE_HEADER_ROW, CATHAY_TRANSACTION_ROWS[0]]
        table2 = [CATHAY_TABLE_HEADER_ROW, CATHAY_TRANSACTION_ROWS[1]]
        multi_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page("", tables=[table1]),
                    make_mock_page("", tables=[table2]),
                ],
            ),
            2026,
            3,
        )
        assert len(multi_txns) == 2

        three_col = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "",
                        tables=[
                            [
                                ["交易日", "交易說明", "金額"],
                                ["03/02", "全家便利商店", "180"],
                            ]
                        ],
                    )
                ],
            ),
            2026,
            3,
        )
        assert len(three_col) == 1
        assert three_col[0].merchant == "全家便利商店"
        assert three_col[0].amount == 180
        assert three_col[0].posting_date is None
        assert three_col[0].card_last4 is None

    def test_returns_empty_for_no_tables_and_skips_malformed_row_with_warning(
        self, caplog
    ):
        parser = _make_parser()

        no_table_txns = parse_fixture_transactions(
            parser,
            cast(list[StatementPage], [make_mock_page("no table content")]),
            2026,
            3,
        )
        assert no_table_txns == ()

        bad_row = ["03/01", "", "", "", "not-a-number"]
        bad_txns = parse_fixture_transactions(
            parser, self._make_pages_with_table([bad_row]), 2026, 3
        )
        assert len(bad_txns) == 0
        assert "跳過" in caplog.text or "warning" in caplog.text.lower()

    def test_extracts_short_date_table_with_trailing_columns(self):
        parser = _make_parser()
        header = [
            "消費日",
            "入帳日",
            "交易說明",
            "新臺幣金額",
            "卡號末四碼",
            "交易代碼",
            "國家",
            "幣別",
            "外幣金額",
            "外幣日期",
        ]
        table = [
            header,
            [
                "12/29",
                "12/30",
                "年末超市",
                "1,200",
                "1234",
                "5678",
                "TW",
                "TWD",
                "",
                "",
            ],
            [
                "01/03",
                "01/04",
                "海外商店",
                "980",
                "1234",
                "5678",
                "JP",
                "JPY",
                "6,500",
                "12/31",
            ],
            [
                "01/05",
                "01/06",
                "退款商店",
                "-200",
                "1234",
                "5678",
                "TW",
                "TWD",
                "",
                "",
            ],
            ["", "", "繳款小計", "-1,980", "", "", "", "", "", ""],
        ]
        page = make_mock_page("", tables=[table])

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 1
        )

        assert [
            (item.trans_date, item.posting_date, item.merchant, item.amount)
            for item in txns
        ] == [
            (date(2025, 12, 29), date(2025, 12, 30), "年末超市", 1200),
            (date(2026, 1, 3), date(2026, 1, 4), "海外商店", 980),
            (date(2026, 1, 5), date(2026, 1, 6), "退款商店", -200),
        ]
        assert txns[0].card_last4 == "1234"

    def test_dated_table_payment_subtotal_is_skipped_without_warning(self, caplog):
        parser = _make_parser()
        header = [
            "消費日",
            "入帳日",
            "交易說明",
            "新臺幣金額",
            "卡號末四碼",
            "交易代碼",
            "國家",
            "幣別",
        ]
        for card_last4 in ("1234", ""):
            caplog.clear()
            row = [
                "01/05",
                "01/05",
                "繳款小計",
                "-5,000",
                card_last4,
                "5678",
                "TW",
                "TWD",
            ]
            page = make_mock_page("", tables=[[header, row]])

            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2026, 1
            )

            assert txns == (), f"case card_last4={card_last4!r}: expected empty"
            assert "跳過無法解析的交易行" not in caplog.text, (
                f"case card_last4={card_last4!r}: unexpected warning"
            )

    def test_legacy_wide_row_with_four_digit_amount_uses_legacy_columns(self):
        parser = _make_parser()
        cases = [
            (
                ["01/05", "01/06", "legacy-card", "SHOP", "1234", "5678", "TW", "TWD"],
                "SHOP",
                1234,
            ),
            (
                ["01/05", "01/06", "legacy-card", "1234", "5678", "xx", "TW", "TWD"],
                "1234",
                5678,
            ),
        ]
        for row, expected_merchant, expected_amount in cases:
            page = make_mock_page("", tables=[[CATHAY_TABLE_HEADER_ROW, row]])
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2026, 1
            )
            assert len(txns) == 1, f"case {row!r}: expected 1 txn"
            assert txns[0].merchant == expected_merchant, f"case {row!r}: merchant"
            assert txns[0].amount == expected_amount, f"case {row!r}: amount"
            assert txns[0].card_last4 is None, f"case {row!r}: card_last4"


class TestExtractTransactionsTextMultiPage:
    """Text fallback extraction and R12 multi-page guard."""

    def test_text_line_extraction_full_and_simple_formats(self):
        parser = _make_parser()

        full_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [make_mock_page("2026/03/02  2026/03/04  全家便利商店  180\n")],
            ),
            2026,
            3,
        )
        assert len(full_txns) == 1
        assert full_txns[0].trans_date == date(2026, 3, 2)
        assert full_txns[0].posting_date == date(2026, 3, 4)
        assert full_txns[0].merchant == "全家便利商店"
        assert full_txns[0].amount == 180

        simple_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [make_mock_page("2026/03/02  全家便利商店  180\n")],
            ),
            2026,
            3,
        )
        assert len(simple_txns) == 1
        assert simple_txns[0].trans_date == date(2026, 3, 2)
        assert simple_txns[0].merchant == "全家便利商店"
        assert simple_txns[0].amount == 180

        # 兩頁皆 simple-format：兩頁交易都要被收集（舊碼只會收到第 1 頁）。
        page1 = make_mock_page("2026/03/05 星巴克 150\n")
        page2 = make_mock_page("2026/03/18 誠品書店 980\n")
        items = parse_cathay_fixture_transactions([page1, page2], 2026)
        merchants = {i.merchant for i in items}
        assert len(items) == 2
        assert {"星巴克", "誠品書店"} <= merchants

    def test_full_format_match_suppresses_simple_fallback(self):
        """有任一頁命中 full-format 時，simple fallback 不應再啟動（避免重複/雜訊）。"""
        page1 = make_mock_page("2026/03/05 2026/03/07 誠品書店 980\n")
        page2 = make_mock_page("2026/03/18 星巴克 150\n")
        items = parse_cathay_fixture_transactions([page1, page2], 2026)
        assert len(items) == 1
        assert items[0].merchant == "誠品書店"


# -- parse full flow test --


class TestParse:
    def test_parse_returns_complete_result(self):
        parser = _make_parser()
        table = [CATHAY_TABLE_HEADER_ROW, *CATHAY_TRANSACTION_ROWS]
        mock_page = make_mock_page(CATHAY_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "CATHAY"
        assert result.billing_month == EXPECTED_CATHAY_BILLING_MONTH
        assert result.total_amount == EXPECTED_CATHAY_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_CATHAY_DUE_DATE
        assert len(result.transactions) == 3
        assert result.closing_date is None
        assert result.needs_review is False
        assert result.parse_confidence == 1.0


class TestShortDateTextTransactions:
    def test_unrecognized_and_invalid_dated_rows_warn_without_pii(self, caplog):
        pages = [
            make_mock_page("01/02 01/03 FIRST SHOP 100 1234 5678 TW TWD\n"),
            make_mock_page(
                "01/03 01/04 SECOND SHOP 200 1234 5678 TW TWD\n"
                "01/04 01/05 SECRET MERCHANT 987654 invalid fields\n"
                "01/05 01/06 THIRD SHOP 300 1234 5678 TW TWD\n"
            ),
        ]
        items = parse_cathay_fixture_transactions(
            cast(list[StatementPage], pages), 2026, 1
        )
        assert [(item.merchant, item.amount) for item in items] == [
            ("FIRST SHOP", 100),
            ("SECOND SHOP", 200),
            ("THIRD SHOP", 300),
        ]
        assert "頁次 2" in caplog.text
        assert "行次 2" in caplog.text
        assert "SECRET MERCHANT" not in caplog.text
        assert "987654" not in caplog.text
        assert "01/04 01/05" not in caplog.text

        caplog.clear()
        frac_items = parse_cathay_fixture_transactions(
            [make_mock_page("12/31 2026/01/02 SHOP 12.50 1234 5678 TW TWD\n")], 2026, 1
        )
        assert frac_items == ()
        assert "忽略無法辨識的交易列" in caplog.text
        assert "頁次 1" in caplog.text
        assert "行次 1" in caplog.text
        assert "SHOP" not in caplog.text
        assert "12.50" not in caplog.text

        caplog.clear()
        invalid_items = parse_cathay_fixture_transactions(
            [make_mock_page("13/40 13/40 INVALID DATE 100 1234 5678 TW TWD\n")], 2026, 1
        )
        assert invalid_items == ()
        assert "跳過無法解析的交易行" in caplog.text

    def test_extracts_payment_purchases_and_foreign_fees_from_issue_179_sample(self):
        items = parse_cathay_fixture_transactions(
            [make_mock_page(CATHAY_SHORT_DATE_TRANSACTIONS_TEXT)], 2026, 11
        )

        assert [
            (
                item.trans_date,
                item.posting_date,
                item.merchant,
                item.amount,
                item.card_last4,
            )
            for item in items
        ] == [
            (date(2026, 11, 3), date(2026, 11, 3), "本行自動扣繳", -4160, None),
            (
                date(2026, 10, 18),
                date(2026, 10, 20),
                "某某ＯＵＴＬＥＴ（餐廳",
                2350,
                "0000",
            ),
            (
                date(2026, 10, 30),
                date(2026, 11, 13),
                "國外交易手續費 -SHOPAA",
                25,
                "0000",
            ),
            (
                date(2026, 10, 30),
                date(2026, 11, 2),
                "SHOPSTORE* SHOPAA SUB",
                3140,
                "0000",
            ),
            (
                date(2026, 10, 31),
                date(2026, 11, 13),
                "國外交易手續費 -STORE.",
                6,
                "0000",
            ),
            (date(2026, 10, 31), date(2026, 11, 2), "STORE.COM/BILL", 720, None),
            (
                date(2026, 11, 1),
                date(2026, 11, 13),
                "國外交易手續費 -STORE.",
                2,
                "0000",
            ),
            (date(2026, 11, 1), date(2026, 11, 2), "STORE.COM/BILL", 80, None),
            (
                date(2026, 11, 1),
                date(2026, 11, 13),
                "國外交易手續費 -SHOPBB",
                4,
                "0000",
            ),
            (date(2026, 11, 1), date(2026, 11, 3), "SHOPAA . SHOPBB", 540, None),
            (
                date(2026, 11, 5),
                date(2026, 11, 13),
                "國外交易手續費 -SHOPCC",
                8,
                "0000",
            ),
            (
                date(2026, 11, 5),
                date(2026, 11, 6),
                "SHOPCC *SHOPAAA SUBSCR",
                610,
                "0000",
            ),
        ]
        assert len(items) == 12
        assert (
            sum(item.amount for item in items if item.merchant != "本行自動扣繳")
            == 7485
        )

    def test_dated_payment_subtotal_is_skipped_without_warning(self, caplog):
        for trailing_columns in ("1234 5678 TW TWD", "5678 TW TWD"):
            caplog.clear()
            text = f"01/05 01/05 繳款小計 -5,000 {trailing_columns}\n"
            items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)
            assert items == (), f"case {trailing_columns!r}: expected empty"
            assert "跳過無法解析的交易行" not in caplog.text, (
                f"case {trailing_columns!r}: unexpected warning"
            )

    def test_short_date_row_field_variations(self):
        cases = [
            (
                "thousands-separator",
                "01/02 01/03 LOCAL SHOP 1,234 1234 5678 TW TWD\n",
                2026,
                1,
                date(2026, 1, 2),
                date(2026, 1, 3),
                "LOCAL SHOP",
                1234,
                "1234",
            ),
            (
                "digits-and-spaces-desc",
                "01/02 01/03 FOO 2024 99 1234 5678 TW TWD\n",
                2026,
                1,
                date(2026, 1, 2),
                date(2026, 1, 3),
                "FOO 2024",
                99,
                "1234",
            ),
            (
                "foreign-currency-twd-and-card",
                "01/02 01/03 FOREIGN SHOP 980 1234 5678 JP JPY 6,500 12/31\n",
                2026,
                1,
                date(2026, 1, 2),
                date(2026, 1, 3),
                "FOREIGN SHOP",
                980,
                "1234",
            ),
            (
                "foreign-currency-refund",
                "11/13 11/15 Disney PLUS -2,790 2887 SG TWD -2,790.00 11/13\n",
                2026,
                11,
                date(2026, 11, 13),
                date(2026, 11, 15),
                "Disney PLUS",
                -2790,
                "2887",
            ),
            (
                "installment-interest-no-currency",
                "09/27 10/15 刷卡樂分期利息 05/06 45 2887\n",
                2026,
                11,
                date(2026, 9, 27),
                date(2026, 10, 15),
                "刷卡樂分期利息 05/06",
                45,
                "2887",
            ),
            (
                "no-card-last4",
                "01/02 01/03 NO CARD 99 5678 TW TWD\n",
                2026,
                1,
                date(2026, 1, 2),
                date(2026, 1, 3),
                "NO CARD",
                99,
                None,
            ),
            (
                "refund-negative",
                "01/04 01/05 退款商店 -200 1234 5678 TW TWD\n",
                2026,
                1,
                date(2026, 1, 4),
                date(2026, 1, 5),
                "退款商店",
                -200,
                "1234",
            ),
            (
                "unpadded-short-date",
                "1/6 01/06 SHORTDATE 99 1234 5678 TW TWD\n",
                2026,
                1,
                date(2026, 1, 6),
                date(2026, 1, 6),
                "SHORTDATE",
                99,
                "1234",
            ),
            (
                "december-previous-year",
                "12/29 12/30 YEAR END 100 1234 5678 TW TWD\n",
                2026,
                1,
                date(2025, 12, 29),
                date(2025, 12, 30),
                "YEAR END",
                100,
                "1234",
            ),
        ]
        for (
            label,
            text,
            year,
            month,
            exp_trans,
            exp_post,
            exp_merchant,
            exp_amount,
            exp_card,
        ) in cases:
            items = parse_cathay_fixture_transactions(
                [make_mock_page(text)], year, month
            )
            assert len(items) == 1, f"case {label!r}: expected 1 item"
            item = items[0]
            assert item.trans_date == exp_trans, f"case {label!r}: trans_date"
            assert item.posting_date == exp_post, f"case {label!r}: posting_date"
            assert item.merchant == exp_merchant, f"case {label!r}: merchant"
            assert item.amount == exp_amount, f"case {label!r}: amount"
            assert item.card_last4 == exp_card, f"case {label!r}: card_last4"

    def test_split_foreign_fee_and_return_fee_rows(self):
        signed_text = (
            "國外交易手續費 -\n"
            "11/13 11/15 42 2887\n"
            "Disney\n"
            "國外退貨手續費 -\n"
            "11/13 11/15 -42 2887\n"
            "Disney\n"
        )
        signed_items = parse_cathay_fixture_transactions(
            [make_mock_page(signed_text)], 2026, 11
        )
        assert [
            (item.merchant, item.amount, item.card_last4) for item in signed_items
        ] == [
            ("國外交易手續費 -Disney", 42, "2887"),
            ("國外退貨手續費 -Disney", -42, "2887"),
        ]

        three_line = parse_cathay_fixture_transactions(
            [make_mock_page("國外交易手續費 -\n04/13 04/15 6 2887\nNETFLI\n")], 2026, 4
        )
        assert [(i.merchant, i.amount, i.card_last4) for i in three_line] == [
            ("國外交易手續費 -NETFLI", 6, "2887")
        ]

        return_fee = parse_cathay_fixture_transactions(
            [
                make_mock_page(
                    "03/13 04/15 國外退貨手續費 -COUPAN -4 7495\n"
                    "03/13 03/21 COUPANG -235 7495 KR TWD -235.00 03/20\n"
                )
            ],
            2026,
            4,
        )
        assert [
            (item.merchant, item.amount, item.card_last4) for item in return_fee
        ] == [
            ("國外退貨手續費 -COUPAN", -4, "7495"),
            ("COUPANG", -235, "7495"),
        ]

    def test_split_foreign_fee_boundaries_and_year_rollover(self):
        following_txn = parse_cathay_fixture_transactions(
            [
                make_mock_page(
                    "國外交易手續費 -\n"
                    "11/13 11/15 42 2888\n"
                    "11/14 11/16 STARBUCKS 100 2888 TW TWD\n"
                )
            ],
            2026,
            11,
        )
        assert [(item.merchant, item.amount) for item in following_txn] == [
            ("國外交易手續費 -", 42),
            ("STARBUCKS", 100),
        ]

        page_footer = parse_cathay_fixture_transactions(
            [
                make_mock_page(
                    "國外交易手續費 -\n11/13 11/15 42 2888\n第 2 頁 / 共 3 頁\n"
                )
            ],
            2026,
            11,
        )
        assert [(item.merchant, item.amount) for item in page_footer] == [
            ("國外交易手續費 -", 42),
        ]

        rollover = parse_cathay_fixture_transactions(
            [
                make_mock_page(
                    "國外交易手續費 -\n"
                    "12/31 01/02 6 2888\n"
                    "SHOP\n"
                    "01/03 01/04 NEXT SHOP 100 1234 5678 TW TWD\n"
                )
            ],
            2026,
            1,
        )
        assert [
            (item.trans_date, item.posting_date, item.merchant, item.amount)
            for item in rollover
        ] == [
            (date(2025, 12, 31), date(2026, 1, 2), "國外交易手續費 -SHOP", 6),
            (date(2026, 1, 3), date(2026, 1, 4), "NEXT SHOP", 100),
        ]

    def test_extracts_installment_principal_interest_and_regular_rows_2025_03(self):
        page2_text = (
            "上期帳單總額 5,968\n"
            "03/04 03/04 本行自動扣繳 -5,968\n"
            "繳款小計 -5,968\n"
            "12/09 03/14 帳單分期 04/12 2,774 TW TWD\n"
            "02/15 02/18 商店甲 156 1234 5678 TW TWD\n"
            "02/15 02/24 點數折抵＿商店甲 -46 1234 TW TWD\n"
            "02/28 03/14 國外交易手續費 -APPLE. 7 1234\n"
            "02/28 03/03 APPLE.COM/BILL 490 1234 IE TWD 490.00 03/01\n"
            "03/14 03/14 帳單分期利息 04/12 125\n"
            "正卡本期消費 4,476\n"
            "本期應繳總額 4,476\n"
        )

        items = parse_cathay_fixture_transactions(
            cast(list[StatementPage], [make_mock_page(page2_text)]),
            2025,
            3,
        )

        assert [item.amount for item in items] == [-5968, 2774, 156, -46, 7, 490, 125]
        row_2774 = next(item for item in items if item.amount == 2774)
        row_125 = next(item for item in items if item.amount == 125)
        assert row_2774.merchant.startswith("帳單分期")
        assert row_125.merchant.startswith("帳單分期利息")

    def test_extracts_2023_04_transfer_payment_installments_without_page1_limit(self):
        page1_text = "112/03/15 112/04/01\n130,000\n13,000\n130,000\n"
        page2_text = (
            "上期帳單總額 34,141\n"
            "03/29 03/30 ＣＵＢＥＡｐｐ轉帳繳款 -4,061\n"
            "繳款小計 -4,061\n"
            "03/16 04/11 帳單分期轉出款 -30,080\n"
            "03/18 03/20 商店乙 1,567 4060 TW TWD\n"
            "02/18 04/14 樂購蝦皮－ｔｗｅｌ 02/03 717 1234 TW TWD\n"
            "04/11 04/14 帳單分期 01/06 5,015 TW TWD\n"
            "04/14 04/14 帳單分期利息 01/06 150\n"
            "正卡本期消費 -11,918\n"
            "本期應繳總額 18,162\n"
            "● 台端本期帳單分期未到期本金總餘額合計為新臺幣25,782元，"
            "各分期產品未到期資訊如次：\n"
            "112/04/11 帳單分期 02-06 30,080 25,065 6.00% 1234\n"
        )

        items = parse_cathay_fixture_transactions(
            cast(
                list[StatementPage],
                [make_mock_page(page1_text), make_mock_page(page2_text)],
            ),
            2023,
            4,
        )

        assert [item.amount for item in items] == [-4061, -30080, 1567, 717, 5015, 150]
        assert all(abs(item.amount) < 100000 for item in items)

    def test_non_transaction_summary_and_installment_sections_are_excluded(self):
        page1_text = "112/03/15 112/04/01\n130,000\n13,000\n130,000\n"
        fallback_items = parse_cathay_fixture_transactions(
            cast(
                list[StatementPage],
                [make_mock_page(page1_text), make_mock_page("本期無消費明細\n")],
            ),
            2023,
            4,
        )
        assert all(item.amount != 130000 for item in fallback_items)

        heading_text = (
            "113/01/15 星巴克 120\n"
            "帳單分期資訊\n"
            "113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n"
        )
        heading_items = parse_cathay_fixture_transactions(
            [make_mock_page(heading_text)], 2024, 1
        )
        assert [(item.merchant, item.amount) for item in heading_items] == [
            ("星巴克", 120)
        ]

        summary_only_pages = [
            "帳單分期資訊\n113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n",
            (
                "◎台端本期帳單分期未到期本金總餘額合計為新臺幣22,192元\n"
                "113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n"
            ),
        ]
        for idx, summary_only_page in enumerate(summary_only_pages):
            items = parse_cathay_fixture_transactions(
                [make_mock_page(summary_only_page)], 2024, 12
            )
            assert items == (), f"case summary_only[{idx}]: expected empty, got {items}"

    def test_extracts_descriptionless_rows_and_lost_card_fee(self):
        descless = parse_cathay_fixture_transactions(
            [
                make_mock_page(
                    "04/21 04/24 55 2887 TW TWD\n"
                    "05/01 05/06 1,035 2887 TW TWD\n"
                    "04/21 04/24 55 2887 8878 TW TWD\n"
                )
            ],
            2019,
            5,
        )
        assert [item.amount for item in descless] == [55, 1035, 55]
        assert [item.card_last4 for item in descless] == ["2887", "2887", "2887"]
        assert all(not item.merchant.isdigit() for item in descless)

        cropped = parse_cathay_fixture_transactions(
            [
                make_mock_page(
                    "紅利點數 0 0 0 0 0\n"
                    "上期帳單總額 2,192\n"
                    "05/01 05/02 國泰世華網路轉帳繳款 -2,192\n"
                    "04/28 04/29 好市多台中店 2,207 3049 TW TWD\n"
                    "05/02 05/02 掛失費 200 3049\n"
                    "04/21 04/24 55 2887 TW TWD\n"
                    "◎台端本期帳單分期未到期本金總餘額合計為新臺幣9,999元\n"
                )
            ],
            2019,
            5,
        )
        assert [item.amount for item in cropped] == [-2192, 2207, 200, 55]
        fee_row = next(item for item in cropped if item.amount == 200)
        assert fee_row.merchant == "掛失費"
        assert fee_row.card_last4 == "3049"


# internal seam


class TestExtractClosingDate:
    def test_extracts_valid_closing_date_sources(self):
        cases = [
            (
                "labelled-first",
                "帳單結帳日：116/06/12\n116/06/14\n繳款截止日：116/07/05",
                "116/06/14 150,000\n繳款截止日：116/07/05",
                date(2027, 7, 5),
                date(2027, 6, 12),
            ),
            (
                "first-verified-date-and-amount",
                "116/06/14 150,000\n14.50% 116/07\n繳款截止日：116/07/05",
                "116/06/14 150,000\n14.50% 116/07\n繳款截止日：116/07/05",
                date(2027, 7, 5),
                date(2027, 6, 14),
            ),
            (
                "closing-due-pair",
                "112/03/15 112/04/01\n繳款截止日：112/04/01",
                "112/03/15 112/04/01\n繳款截止日：112/04/01",
                date(2023, 4, 1),
                date(2023, 3, 15),
            ),
            (
                "matching-pair-after-earlier-pair",
                "112/02/16 112/03/15\n112/03/15 112/04/01\n",
                "112/02/16 112/03/15\n112/03/15 112/04/01\n",
                date(2023, 4, 1),
                date(2023, 3, 15),
            ),
        ]
        for label, summary_text, page1_text, due_date, expected in cases:
            actual = _extract_closing_date(
                summary_text, page1_text=page1_text, due_date=due_date
            )
            assert actual == expected, (
                f"case {label!r}: expected {expected}, got {actual}"
            )

    def test_rejects_invalid_date_and_amount_candidates(self):
        cases = [
            (
                "equal-to-due-date",
                "116/07/05 150,000\n繳款截止日：116/07/05",
                "116/07/05 150,000\n繳款截止日：116/07/05",
                date(2027, 7, 5),
            ),
            (
                "later-than-due-date",
                "116/07/06 150,000\n繳款截止日：116/07/05",
                "116/07/06 150,000\n繳款截止日：116/07/05",
                date(2027, 7, 5),
            ),
            (
                "date-only-line",
                "116/06/14\n繳款截止日：116/07/05",
                "116/06/14\n繳款截止日：116/07/05",
                date(2027, 7, 5),
            ),
            (
                "date-with-word",
                "116/06/14 closing\n繳款截止日：116/07/05",
                "116/06/14 closing\n繳款截止日：116/07/05",
                date(2027, 7, 5),
            ),
            (
                "roc-year-000",
                "000/06/14 150,000",
                "000/06/14 150,000",
                date(2027, 7, 5),
            ),
            (
                "roc-year-999",
                "999/06/14 150,000",
                "999/06/14 150,000",
                date(2999, 7, 5),
            ),
            (
                "date-split-from-amount",
                "116/06/14\n150,000",
                "116/06/14\n150,000",
                date(2027, 7, 5),
            ),
            (
                "prefixed-line",
                "text 116/06/14 150,000",
                "text 116/06/14 150,000",
                date(2027, 7, 5),
            ),
            (
                "rejected-first-blocks-later",
                "116/07/06 150,000\n116/06/14 150,000",
                "116/07/06 150,000\n116/06/14 150,000",
                date(2027, 7, 5),
            ),
            (
                "split-label",
                "帳單結帳日\n108/05/15",
                "帳單結帳日\n108/05/15",
                date(2019, 6, 1),
            ),
            (
                "month-only-and-page2-date",
                "利率 14.50% 116/07\n繳款截止日：116/07/05\n第二頁日期：116/06/14",
                "利率 14.50% 116/07",
                date(2027, 7, 5),
            ),
            (
                "pair-closing-not-before-due",
                "112/04/02 112/04/01",
                "112/04/02 112/04/01",
                date(2023, 4, 1),
            ),
            (
                "no-pair-and-no-date-amount",
                "信用卡帳單 112年3月\n繳款截止日：112/04/01",
                "信用卡帳單 112年3月\n繳款截止日：112/04/01",
                date(2023, 4, 1),
            ),
        ]
        for label, summary_text, page1_text, due_date in cases:
            actual = _extract_closing_date(
                summary_text, page1_text=page1_text, due_date=due_date
            )
            assert actual is None, f"case {label!r}: expected None, got {actual}"

    def test_logs_rejected_candidate_without_statement_values(self, caplog):
        candidate_line = "116/07/06 150,000"

        with caplog.at_level(logging.DEBUG, logger="ccas.parser.banks.cathay_v1"):
            result = _extract_closing_date(
                candidate_line,
                page1_text=candidate_line,
                due_date=date(2027, 7, 5),
            )

        assert result is None
        assert "fallback candidate rejected" in caplog.text
        assert "116/07/06" not in caplog.text
        assert "150,000" not in caplog.text


def test_cathay_notice_leaves_unmatched_transactions_visible() -> None:
    notices = [
        ("date-pair", "115/03/01 115/03/02"),
        ("cube", "03/01 03/02 CUBE 卡年費優惠 0 1234"),
        ("koko", "03/01 03/02 KOKOicash 卡年費優惠 0 1234"),
        ("costco", "03/01 03/02 好市多御璽卡年費優惠 0 1234"),
        ("split", "CUBE 卡年費優\n03/01 03/02 0 1234\n惠"),
    ]
    bad_rows = (
        "115/03/01 115/03/02 UNKNOWN",
        "03/01 03/02 CUBE 卡年費優惠 100 1234",
        "03/01 03/02 UNKNOWN 卡年費優惠 0 1234",
        "03/01 03/02 非指定年費優惠 0 1234",
        "CUBE 卡年費優\n03/01 03/02 100 1234\n惠",
        "OTHER\n03/01 03/02 0 1234\n惠",
        "CUBE 卡年費優\n03/01 03/02 0 1234\nOTHER",
    )
    parser = _make_parser()
    for label, notice in notices:

        def _parse(extra: str, _notice: str = notice):
            return parser.parse(
                make_statement_pages(
                    make_mock_page(CATHAY_FIRST_PAGE_TEXT),
                    make_mock_page(
                        f"頁首\n{_notice}\n03/03 03/04 SHOP 100 1234 TW TWD\n{extra}"
                    ),
                )
            )

        result = _parse("")
        assert result.unmatched_row_count == 0, f"case {label!r}: clean unmatched count"
        assert result.transactions == (
            TransactionItem(
                date(2026, 3, 3), "SHOP", 100, posting_date=date(2026, 3, 4)
            ),
        ), f"case {label!r}: transactions mismatch"
        for bad in bad_rows:
            assert _parse(bad).unmatched_row_count == 1, (
                f"case {label!r} + {bad!r}: expected unmatched_row_count == 1"
            )
