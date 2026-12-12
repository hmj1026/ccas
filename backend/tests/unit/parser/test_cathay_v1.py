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


# -- _identify tests --


class TestIdentify:
    def test_identifies_cathay_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(CATHAY_FIRST_PAGE_TEXT))
            )
            is True
        )

    def test_rejects_non_cathay_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(CATHAY_NON_CATHAY_PAGE_TEXT))
            )
            is False
        )

    def test_rejects_empty_text(self):
        parser = _make_parser()
        assert parser.can_parse(make_statement_pages(make_mock_page(""))) is False

    def test_rejects_partial_match(self):
        parser = _make_parser()
        assert (
            parser.can_parse(make_statement_pages(make_mock_page("國泰世華 一般服務")))
            is False
        )


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_billing_month_total_due_date(self):
        parser = _make_parser()
        page = make_mock_page(CATHAY_FIRST_PAGE_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == EXPECTED_CATHAY_BILLING_MONTH
        assert result.total_amount == EXPECTED_CATHAY_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_CATHAY_DUE_DATE

    def test_raises_on_missing_due_date(self):
        parser = _make_parser()
        page = make_mock_page(CATHAY_SUMMARY_MISSING_DUE_DATE_TEXT)

        with pytest.raises(ParseError, match="繳費截止日"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_total_amount(self):
        parser = _make_parser()
        page = make_mock_page(CATHAY_SUMMARY_MISSING_TOTAL_TEXT)

        with pytest.raises(ParseError, match="應繳總額"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_billing_month(self):
        parser = _make_parser()
        text = (
            "國泰世華銀行 信用卡帳單\n繳費截止日：2026/04/12\n本期應繳總額：NT$ 100\n"
        )
        page = make_mock_page(text)

        with pytest.raises(ParseError, match="帳單月份"):
            parse_fixture_result(parser, [page])

    def test_extracts_roc_billing_month_and_due_date(self):
        parser = _make_parser()
        text = (
            "國泰世華銀行 信用卡帳單\n"
            "115年03月份帳單\n"
            "繳費截止日：115/04/12\n"
            "本期應繳總額：NT$ 9,200\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == "2026-03"
        assert result.total_amount == 9200
        assert result.due_date == date(2026, 4, 12)


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [CATHAY_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_basic_transactions(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(CATHAY_TRANSACTION_ROWS)

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 3
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 180
        assert txns[0].trans_date == date(2026, 3, 2)
        assert txns[0].posting_date == date(2026, 3, 4)
        assert txns[0].card_last4 == "2345"

    def test_extracts_transaction_with_comma_amount(self):
        parser = _make_parser()
        pages = self._make_pages_with_table([CATHAY_TRANSACTION_ROWS[1]])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 1
        assert txns[0].amount == 1450

    def test_returns_empty_tuple_for_no_tables(self):
        parser = _make_parser()
        page = make_mock_page("no table content")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert txns == ()

    def test_skips_malformed_row_with_warning(self, caplog):
        parser = _make_parser()
        bad_row = ["03/01", "", "", "", "not-a-number"]
        pages = self._make_pages_with_table([bad_row])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 0
        assert "跳過" in caplog.text or "warning" in caplog.text.lower()

    def test_multi_page_transactions(self):
        parser = _make_parser()
        table1 = [CATHAY_TABLE_HEADER_ROW, CATHAY_TRANSACTION_ROWS[0]]
        table2 = [CATHAY_TABLE_HEADER_ROW, CATHAY_TRANSACTION_ROWS[1]]
        page1 = make_mock_page("", tables=[table1])
        page2 = make_mock_page("", tables=[table2])

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page1, page2]), 2026, 3
        )

        assert len(txns) == 2

    def test_extracts_three_column_table(self):
        parser = _make_parser()
        header = ["交易日", "交易說明", "金額"]
        rows = [["03/02", "全家便利商店", "180"]]
        table = [header, *rows]
        page = make_mock_page("", tables=[table])

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 180
        assert txns[0].posting_date is None
        assert txns[0].card_last4 is None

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

    @pytest.mark.parametrize("card_last4", ["1234", ""])
    def test_dated_table_payment_subtotal_is_skipped_without_warning(
        self, card_last4, caplog
    ):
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

        assert txns == ()
        assert "跳過無法解析的交易行" not in caplog.text

    @pytest.mark.parametrize(
        ("row", "expected_merchant", "expected_amount"),
        [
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
        ],
    )
    def test_legacy_wide_row_with_four_digit_amount_uses_legacy_columns(
        self, row, expected_merchant, expected_amount
    ):
        page = make_mock_page("", tables=[[CATHAY_TABLE_HEADER_ROW, row]])

        txns = parse_fixture_transactions(
            _make_parser(), cast(list[StatementPage], [page]), 2026, 1
        )

        assert len(txns) == 1
        assert txns[0].merchant == expected_merchant
        assert txns[0].amount == expected_amount
        assert txns[0].card_last4 is None

    def test_text_line_extraction_full_format(self):
        parser = _make_parser()
        text = "2026/03/02  2026/03/04  全家便利商店  180\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].trans_date == date(2026, 3, 2)
        assert txns[0].posting_date == date(2026, 3, 4)
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 180

    def test_text_line_extraction_simple_format(self):
        parser = _make_parser()
        text = "2026/03/02  全家便利商店  180\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].trans_date == date(2026, 3, 2)
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 180


# -- can_parse tests --


class TestCanParse:
    def test_can_parse_returns_true_for_cathay(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(CATHAY_FIRST_PAGE_TEXT)
        assert parser.can_parse(make_statement_pages(mock_page)) is True

    def test_can_parse_returns_false_for_non_cathay(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(CATHAY_NON_CATHAY_PAGE_TEXT)
        assert parser.can_parse(make_statement_pages(mock_page)) is False

    def test_can_parse_returns_false_on_error(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page("")
        mock_page.text.side_effect = Exception("page read failure")
        assert parser.can_parse(make_statement_pages(mock_page)) is False

    def test_can_parse_returns_false_for_empty_pdf(self, tmp_path):
        parser = _make_parser()

        assert parser.can_parse(make_statement_pages()) is False


# -- parse full flow test --


class TestParse:
    def test_parse_returns_complete_result(self, tmp_path):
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


# -- Real PDF format tests --


class TestRealPdfFormat:
    """真實國泰世華 PDF 文字佈局覆蓋（108、112 grid、115 header、106 ancient）。"""

    def _mock_pages(self, text: str) -> list[StatementPage]:
        return [cast(StatementPage, make_mock_page(text))]

    def test_can_parse_scans_all_pages_for_keyword(self):
        """page 0 被 CID 遮蔽，但 page 1 含關鍵字時 can_parse 回傳 True。"""
        parser = _make_parser()
        page0 = make_mock_page("VZ000013-TW-03/18 1/3\n王小明 先生\n")
        page1 = make_mock_page("國泰世華\n信用卡\n")
        assert parser.can_parse(make_statement_pages(page0, page1)) is True  # type: ignore[arg-type]

    def test_identify_fallback_keyword_duoli(self):
        """Ancient PDF 無「國泰」字串但有「多利金」也應辨識為 CATHAY。"""
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(
                    make_mock_page("COSTCO多利金 0 28 0 0 28\n信用卡消費明細\n")
                )
            )
            is True
        )

    def test_extract_summary_old_format_108(self):
        parser = _make_parser()
        result = parse_fixture_result(parser, self._mock_pages(CATHAY_REAL_OLD_TEXT))
        assert result.billing_month == EXPECTED_CATHAY_REAL_OLD_MONTH
        assert result.total_amount == EXPECTED_CATHAY_REAL_OLD_TOTAL
        assert result.due_date == EXPECTED_CATHAY_REAL_OLD_DUE

    def test_extract_summary_grid_format_112(self):
        parser = _make_parser()
        result = parse_fixture_result(parser, self._mock_pages(CATHAY_REAL_GRID_TEXT))
        assert result.billing_month == EXPECTED_CATHAY_REAL_GRID_MONTH
        assert result.total_amount == EXPECTED_CATHAY_REAL_GRID_TOTAL
        assert result.due_date == EXPECTED_CATHAY_REAL_GRID_DUE

    def test_extract_summary_new_header_115(self):
        parser = _make_parser()
        result = parse_fixture_result(parser, self._mock_pages(CATHAY_REAL_NEW_TEXT))
        assert result.billing_month == EXPECTED_CATHAY_REAL_NEW_MONTH
        assert result.total_amount == EXPECTED_CATHAY_REAL_NEW_TOTAL
        assert result.due_date == EXPECTED_CATHAY_REAL_NEW_DUE

    def test_extract_summary_ancient_106(self):
        parser = _make_parser()
        result = parse_fixture_result(
            parser, self._mock_pages(CATHAY_REAL_ANCIENT_TEXT)
        )
        assert result.billing_month == EXPECTED_CATHAY_REAL_ANCIENT_MONTH
        assert result.total_amount == EXPECTED_CATHAY_REAL_ANCIENT_TOTAL
        assert result.due_date == EXPECTED_CATHAY_REAL_ANCIENT_DUE


class TestExtractTransactionsTextMultiPage:
    """R12：text fallback 守衛須在頁迴圈外，避免多頁帳單漏算交易。"""

    def test_simple_format_collected_across_all_pages(self):
        """兩頁皆 simple-format：兩頁交易都要被收集（舊碼只會收到第 1 頁）。"""
        page1 = make_mock_page("2026/03/05 星巴克 150\n")
        page2 = make_mock_page("2026/03/18 誠品書店 980\n")
        items = parse_cathay_fixture_transactions([page1, page2], 2026)
        merchants = {i.merchant for i in items}
        assert len(items) == 2
        assert "星巴克" in merchants
        assert "誠品書店" in merchants

    def test_full_format_match_suppresses_simple_fallback(self):
        """有任一頁命中 full-format 時，simple fallback 不應再啟動（避免重複/雜訊）。"""
        page1 = make_mock_page("2026/03/05 2026/03/07 誠品書店 980\n")
        page2 = make_mock_page("2026/03/18 星巴克 150\n")
        items = parse_cathay_fixture_transactions([page1, page2], 2026)
        assert len(items) == 1
        assert items[0].merchant == "誠品書店"


class TestShortDateTextTransactions:
    def test_unrecognized_dated_row_warns_without_text_and_keeps_neighbor_rows(
        self, caplog
    ):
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

    @pytest.mark.parametrize("trailing_columns", ["1234 5678 TW TWD", "5678 TW TWD"])
    def test_dated_payment_subtotal_is_skipped_without_warning(
        self, trailing_columns, caplog
    ):
        text = f"01/05 01/05 繳款小計 -5,000 {trailing_columns}\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert items == ()
        assert "跳過無法解析的交易行" not in caplog.text

    def test_extracts_amount_with_thousands_separator(self):
        text = "01/02 01/03 LOCAL SHOP 1,234 1234 5678 TW TWD\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert len(items) == 1
        assert items[0].merchant == "LOCAL SHOP"
        assert items[0].amount == 1234

    def test_description_can_contain_digits_and_spaces(self):
        text = "01/02 01/03 FOO 2024 99 1234 5678 TW TWD\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert len(items) == 1
        assert items[0].merchant == "FOO 2024"
        assert items[0].amount == 99

    def test_foreign_currency_row_uses_twd_amount_and_captures_card(self):
        text = "01/02 01/03 FOREIGN SHOP 980 1234 5678 JP JPY 6,500 12/31\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert len(items) == 1
        assert items[0].merchant == "FOREIGN SHOP"
        assert items[0].amount == 980
        assert items[0].card_last4 == "1234"

    def test_foreign_currency_refund_row_preserves_amount_and_card_last4(self):
        text = "11/13 11/15 Disney PLUS -2,790 2887 SG TWD -2,790.00 11/13\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 11)

        assert len(items) == 1
        assert items[0].merchant == "Disney PLUS"
        assert items[0].amount == -2790
        assert items[0].card_last4 == "2887"

    def test_fractional_twd_row_with_mixed_dates_is_logged_without_row_data(
        self, caplog
    ):
        text = "12/31 2026/01/02 SHOP 12.50 1234 5678 TW TWD\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert items == ()
        assert "忽略無法辨識的交易列" in caplog.text
        assert "頁次 1" in caplog.text
        assert "行次 1" in caplog.text
        assert "SHOP" not in caplog.text
        assert "12.50" not in caplog.text

    def test_installment_interest_with_card_but_without_currency_columns(self):
        text = "09/27 10/15 刷卡樂分期利息 05/06 45 2887\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 11)

        assert len(items) == 1
        assert items[0].merchant == "刷卡樂分期利息 05/06"
        assert items[0].amount == 45
        assert items[0].card_last4 == "2887"

    def test_split_foreign_fee_rows_keep_prefix_suffix_and_signed_amounts(self):
        text = (
            "國外交易手續費 -\n"
            "11/13 11/15 42 2887\n"
            "Disney\n"
            "國外退貨手續費 -\n"
            "11/13 11/15 -42 2887\n"
            "Disney\n"
        )

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 11)

        assert [(item.merchant, item.amount, item.card_last4) for item in items] == [
            ("國外交易手續費 -Disney", 42, "2887"),
            ("國外退貨手續費 -Disney", -42, "2887"),
        ]

    def test_split_foreign_fee_with_three_line_description_is_kept(self):
        text = "國外交易手續費 -\n04/13 04/15 6 2887\nNETFLI\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 4)

        assert len(items) == 1
        assert items[0].merchant == "國外交易手續費 -NETFLI"
        assert items[0].amount == 6
        assert items[0].card_last4 == "2887"

    def test_split_foreign_fee_does_not_consume_following_transaction(self):
        text = (
            "國外交易手續費 -\n"
            "11/13 11/15 42 2888\n"
            "11/14 11/16 STARBUCKS 100 2888 TW TWD\n"
        )

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 11)

        assert [(item.merchant, item.amount) for item in items] == [
            ("國外交易手續費 -", 42),
            ("STARBUCKS", 100),
        ]

    def test_split_foreign_fee_does_not_use_page_footer_as_merchant(self):
        text = "國外交易手續費 -\n11/13 11/15 42 2888\n第 2 頁 / 共 3 頁\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 11)

        assert [(item.merchant, item.amount) for item in items] == [
            ("國外交易手續費 -", 42),
        ]

    def test_split_foreign_fee_rows_preserve_dates_across_year_boundary(self):
        text = (
            "國外交易手續費 -\n"
            "12/31 01/02 6 2888\n"
            "SHOP\n"
            "01/03 01/04 NEXT SHOP 100 1234 5678 TW TWD\n"
        )

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert [
            (item.trans_date, item.posting_date, item.merchant, item.amount)
            for item in items
        ] == [
            (date(2025, 12, 31), date(2026, 1, 2), "國外交易手續費 -SHOP", 6),
            (date(2026, 1, 3), date(2026, 1, 4), "NEXT SHOP", 100),
        ]

    def test_foreign_return_fee_and_foreign_refund_rows_are_kept(self):
        text = (
            "03/13 04/15 國外退貨手續費 -COUPAN -4 7495\n"
            "03/13 03/21 COUPANG -235 7495 KR TWD -235.00 03/20\n"
        )

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 4)

        assert [(item.merchant, item.amount, item.card_last4) for item in items] == [
            ("國外退貨手續費 -COUPAN", -4, "7495"),
            ("COUPANG", -235, "7495"),
        ]

    def test_row_without_card_last4_still_extracts(self):
        text = "01/02 01/03 NO CARD 99 5678 TW TWD\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert len(items) == 1
        assert items[0].merchant == "NO CARD"
        assert items[0].amount == 99
        assert items[0].card_last4 is None

    def test_refund_row_preserves_negative_amount(self):
        text = "01/04 01/05 退款商店 -200 1234 5678 TW TWD\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert len(items) == 1
        assert items[0].amount == -200

    def test_unpadded_short_date_is_parsed(self):
        text = "1/6 01/06 SHORTDATE 99 1234 5678 TW TWD\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert len(items) == 1
        assert items[0].trans_date == date(2026, 1, 6)
        assert items[0].merchant == "SHORTDATE"

    def test_december_transaction_uses_previous_year(self):
        text = "12/29 12/30 YEAR END 100 1234 5678 TW TWD\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert len(items) == 1
        assert items[0].trans_date == date(2025, 12, 29)
        assert items[0].posting_date == date(2025, 12, 30)

    def test_invalid_matched_short_date_is_logged(self, caplog):
        text = "13/40 13/40 INVALID DATE 100 1234 5678 TW TWD\n"

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2026, 1)

        assert items == ()
        assert "跳過無法解析的交易行" in caplog.text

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

    def test_fallback_does_not_turn_page1_summary_numbers_into_transactions(self):
        page1_text = "112/03/15 112/04/01\n130,000\n13,000\n130,000\n"
        page2_text = "本期無消費明細\n"

        items = parse_cathay_fixture_transactions(
            cast(
                list[StatementPage],
                [make_mock_page(page1_text), make_mock_page(page2_text)],
            ),
            2023,
            4,
        )

        assert all(item.amount != 130000 for item in items)

    def test_installment_heading_section_is_not_extracted_as_transactions(self):
        text = (
            "113/01/15 星巴克 120\n"
            "帳單分期資訊\n"
            "113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n"
        )

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2024, 1)

        assert [(item.merchant, item.amount) for item in items] == [("星巴克", 120)]

    def test_extracts_descriptionless_rows_with_placeholder_and_card_last4(self):
        text = (
            "04/21 04/24 55 2887 TW TWD\n"
            "05/01 05/06 1,035 2887 TW TWD\n"
            "04/21 04/24 55 2887 8878 TW TWD\n"
        )

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2019, 5)

        assert [item.amount for item in items] == [55, 1035, 55]
        assert [item.card_last4 for item in items] == ["2887", "2887", "2887"]
        assert all(not item.merchant.isdigit() for item in items)

    def test_crop_before_table_does_not_drop_rows_and_parses_lost_card_fee(self):
        text = (
            "紅利點數 0 0 0 0 0\n"
            "上期帳單總額 2,192\n"
            "05/01 05/02 國泰世華網路轉帳繳款 -2,192\n"
            "04/28 04/29 好市多台中店 2,207 3049 TW TWD\n"
            "05/02 05/02 掛失費 200 3049\n"
            "04/21 04/24 55 2887 TW TWD\n"
            "◎台端本期帳單分期未到期本金總餘額合計為新臺幣9,999元\n"
        )

        items = parse_cathay_fixture_transactions([make_mock_page(text)], 2019, 5)

        assert [item.amount for item in items] == [-2192, 2207, 200, 55]
        fee_row = next(item for item in items if item.amount == 200)
        assert fee_row.merchant == "掛失費"
        assert fee_row.card_last4 == "3049"

    @pytest.mark.parametrize(
        "summary_only_page",
        [
            "帳單分期資訊\n113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n",
            (
                "◎台端本期帳單分期未到期本金總餘額合計為新臺幣22,192元\n"
                "113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n"
            ),
        ],
    )
    def test_summary_only_installment_page_yields_zero_transactions(
        self, summary_only_page: str
    ):
        items = parse_cathay_fixture_transactions(
            [make_mock_page(summary_only_page)], 2024, 12
        )

        assert items == ()


# internal seam


class TestExtractClosingDate:
    def test_labelled_closing_date_stays_first(self):
        summary_text = "帳單結帳日：116/06/12\n116/06/14\n繳款截止日：116/07/05"

        result = _extract_closing_date(
            summary_text,
            page1_text="116/06/14 150,000\n繳款截止日：116/07/05",
            due_date=date(2027, 7, 5),
        )

        assert result == date(2027, 6, 12)

    def test_uses_first_verified_date_and_amount_line_on_page_one(self):
        page1_text = "116/06/14 150,000\n14.50% 116/07\n繳款截止日：116/07/05"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=date(2027, 7, 5),
        )

        assert result == date(2027, 6, 14)

    @pytest.mark.parametrize("first_date", ["116/07/05", "116/07/06"])
    def test_rejects_first_date_equal_to_or_later_than_due_date(self, first_date):
        page1_text = f"{first_date} 150,000\n繳款截止日：116/07/05"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=date(2027, 7, 5),
        )

        assert result is None

    @pytest.mark.parametrize(
        ("candidate_line", "due_date", "due_text"),
        [
            ("116/06/14", date(2027, 7, 5), "116/07/05"),
            ("116/06/14 closing", date(2027, 7, 5), "116/07/05"),
        ],
    )
    def test_rejects_lines_without_one_date_followed_by_one_amount(
        self, candidate_line, due_date, due_text
    ):
        page1_text = f"{candidate_line}\n繳款截止日：{due_text}"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=due_date,
        )

        assert result is None

    @pytest.mark.parametrize(
        ("candidate_line", "due_date"),
        [
            ("000/06/14 150,000", date(2027, 7, 5)),
            ("999/06/14 150,000", date(2999, 7, 5)),
        ],
    )
    def test_rejects_roc_years_outside_statement_range(self, candidate_line, due_date):
        result = _extract_closing_date(
            candidate_line,
            page1_text=candidate_line,
            due_date=due_date,
        )

        assert result is None

    @pytest.mark.parametrize(
        "candidate_line",
        [
            "116/06/14\n150,000",
            "text 116/06/14 150,000",
        ],
    )
    def test_rejects_date_split_from_amount_or_prefixed_line(self, candidate_line):
        result = _extract_closing_date(
            candidate_line,
            page1_text=candidate_line,
            due_date=date(2027, 7, 5),
        )

        assert result is None

    def test_rejected_first_candidate_prevents_using_later_valid_line(self):
        page1_text = "116/07/06 150,000\n116/06/14 150,000"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=date(2027, 7, 5),
        )

        assert result is None

    def test_split_label_does_not_supply_a_closing_date(self):
        page1_text = "帳單結帳日\n108/05/15"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=date(2019, 6, 1),
        )

        assert result is None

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

    def test_ignores_month_only_token_and_dates_outside_page_one(self):
        summary_text = (
            "利率 14.50% 116/07\n繳款截止日：116/07/05\n第二頁日期：116/06/14"
        )

        result = _extract_closing_date(
            summary_text,
            page1_text="利率 14.50% 116/07",
            due_date=date(2027, 7, 5),
        )

        assert result is None

    def test_uses_closing_due_pair_line_on_page_one(self):
        page1_text = "112/03/15 112/04/01\n繳款截止日：112/04/01"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=date(2023, 4, 1),
        )

        assert result == date(2023, 3, 15)

    def test_rejects_closing_due_pair_when_closing_not_before_due(self):
        page1_text = "112/04/02 112/04/01"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=date(2023, 4, 1),
        )

        assert result is None

    def test_returns_none_when_no_pair_line_and_no_date_amount_line(self):
        page1_text = "信用卡帳單 112年3月\n繳款截止日：112/04/01"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=date(2023, 4, 1),
        )

        assert result is None

    def test_uses_matching_closing_due_pair_after_earlier_pair_line(self):
        page1_text = "112/02/16 112/03/15\n112/03/15 112/04/01\n"

        result = _extract_closing_date(
            page1_text,
            page1_text=page1_text,
            due_date=date(2023, 4, 1),
        )

        assert result == date(2023, 3, 15)


@pytest.mark.parametrize(
    "notice",
    [
        "115/03/01 115/03/02",
        "03/01 03/02 CUBE 卡年費優惠 0 1234",
        "03/01 03/02 KOKOicash 卡年費優惠 0 1234",
        "03/01 03/02 好市多御璽卡年費優惠 0 1234",
        "CUBE 卡年費優\n03/01 03/02 0 1234\n惠",
    ],
    ids=["date-pair", "cube", "koko", "costco", "split"],
)
def test_cathay_notice_leaves_unmatched_transactions_visible(notice: str) -> None:
    def parse(extra: str):
        return _make_parser().parse(
            make_statement_pages(
                make_mock_page(CATHAY_FIRST_PAGE_TEXT),
                make_mock_page(
                    f"頁首\n{notice}\n03/03 03/04 SHOP 100 1234 TW TWD\n{extra}"
                ),
            )
        )

    result = parse("")
    assert result.unmatched_row_count == 0
    assert result.transactions == (
        TransactionItem(date(2026, 3, 3), "SHOP", 100, posting_date=date(2026, 3, 4)),
    )
    for bad in (
        "115/03/01 115/03/02 UNKNOWN",
        "03/01 03/02 CUBE 卡年費優惠 100 1234",
        "03/01 03/02 UNKNOWN 卡年費優惠 0 1234",
        "03/01 03/02 非指定年費優惠 0 1234",
        "CUBE 卡年費優\n03/01 03/02 100 1234\n惠",
        "OTHER\n03/01 03/02 0 1234\n惠",
        "CUBE 卡年費優\n03/01 03/02 0 1234\nOTHER",
    ):
        assert parse(bad).unmatched_row_count == 1
