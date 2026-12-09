"""UbotV1Parser unit tests.

Tests internal methods (_identify, _extract_summary, _extract_transactions)
using text fixtures, not real PDFs.
"""

import logging
from datetime import date
from typing import cast
from unittest.mock import MagicMock, patch

import pdfplumber.page
import pytest
from pdfplumber.utils.exceptions import PdfminerException

from ccas.parser.banks.ubot_v1 import _parse_date, _parse_mmdd
from ccas.parser.base import ParseError

from .conftest import (
    EXPECTED_UBOT_BILLING_MONTH,
    EXPECTED_UBOT_DUE_DATE,
    EXPECTED_UBOT_REAL_BILLING_MONTH,
    EXPECTED_UBOT_REAL_DUE_DATE,
    EXPECTED_UBOT_REAL_TOTAL_AMOUNT,
    EXPECTED_UBOT_TOTAL_AMOUNT,
    UBOT_FIRST_PAGE_TEXT,
    UBOT_NON_UBOT_PAGE_TEXT,
    UBOT_REAL_NOVEMBER_SUMMARY_TEXT,
    UBOT_REAL_SUMMARY_MISSING_MONTH_MARKER_TEXT,
    UBOT_REAL_SUMMARY_TEXT,
    UBOT_REAL_TRANSACTIONS_TEXT,
    UBOT_REAL_ZERO_BALANCE_TEXT,
    UBOT_SUMMARY_MISSING_DUE_DATE_TEXT,
    UBOT_SUMMARY_MISSING_TOTAL_TEXT,
    UBOT_TABLE_HEADER_ROW,
    UBOT_TRANSACTION_ROWS,
    make_mock_page,
)


def _make_parser():
    """Import and instantiate UbotV1Parser (deferred import)."""
    from ccas.parser.banks.ubot_v1 import UbotV1Parser

    return UbotV1Parser()


def _parse_summary_text(parser, text: str):
    mock_pdf = MagicMock()
    mock_pdf.pages = [make_mock_page(text)]
    mock_pdf.__enter__.return_value = mock_pdf
    mock_pdf.__exit__.return_value = False

    with patch("ccas.parser.banks.ubot_v1.pdfplumber.open", return_value=mock_pdf):
        return parser.parse("synthetic-statement.pdf")


# -- _identify tests --


class TestIdentify:
    def test_identifies_ubot_statement(self):
        parser = _make_parser()
        assert parser._identify(UBOT_FIRST_PAGE_TEXT) is True

    def test_rejects_non_ubot_statement(self):
        parser = _make_parser()
        assert parser._identify(UBOT_NON_UBOT_PAGE_TEXT) is False

    def test_rejects_empty_text(self):
        parser = _make_parser()
        assert parser._identify("") is False

    def test_rejects_partial_match(self):
        parser = _make_parser()
        assert parser._identify("聯邦銀行 一般服務") is False


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_billing_month_total_due_date(self):
        parser = _make_parser()
        page = make_mock_page(UBOT_FIRST_PAGE_TEXT)

        billing_month, total_amount, due_date = parser._extract_summary([page])

        assert billing_month == EXPECTED_UBOT_BILLING_MONTH
        assert total_amount == EXPECTED_UBOT_TOTAL_AMOUNT
        assert due_date == EXPECTED_UBOT_DUE_DATE

    def test_raises_on_missing_due_date(self):
        parser = _make_parser()
        page = make_mock_page(UBOT_SUMMARY_MISSING_DUE_DATE_TEXT)

        with pytest.raises(ParseError, match="繳費截止日"):
            parser._extract_summary([page])

    def test_raises_on_missing_total_amount(self):
        parser = _make_parser()
        page = make_mock_page(UBOT_SUMMARY_MISSING_TOTAL_TEXT)

        with pytest.raises(ParseError, match="應繳總額"):
            parser._extract_summary([page])

    def test_raises_on_missing_billing_month(self):
        parser = _make_parser()
        text = "聯邦銀行 信用卡帳單\n繳費截止日：2026/04/18\n本期應繳總額：NT$ 100\n"
        page = make_mock_page(text)

        with pytest.raises(ParseError, match="帳單月份"):
            parser._extract_summary([page])


class TestTotalAmountMinimumDueGuard:
    """fallback 不得把『本期最低應繳金額』誤判為應繳總額（無優惠 anchor 時）。"""

    def test_minimum_due_not_mistaken_for_total(self):
        parser = _make_parser()
        text = "本期最低應繳金額 1,000\n本期應繳總額：NT$ 8,500\n"
        assert parser._extract_total_amount(text) == 8500

    def test_minimum_due_alone_returns_none(self):
        parser = _make_parser()
        # 只有最低應繳、無真實應繳總額 → 不得回傳最低應繳值。
        assert parser._extract_total_amount("本期最低應繳金額 1,000\n") is None

    def test_plain_total_still_parsed(self):
        parser = _make_parser()
        assert parser._extract_total_amount("本期應繳總額：NT$ 6,530\n") == 6530


class TestMinPayment:
    def test_extracts_second_amount_from_real_header_row(self):
        parser = _make_parser()
        text = "9,860 9,410 3,500,000 優惠注意事項\n"

        assert parser._extract_min_payment(text) == 9410

    def test_equal_header_amounts_keep_minimum_equal_to_total(self):
        parser = _make_parser()
        text = "9,860 9,860 3,500,000 優惠注意事項\n"

        assert parser._extract_min_payment(text) == 9860

    def test_two_amounts_before_header_anchor_return_none(self):
        parser = _make_parser()
        text = "9,860 9,410 優惠注意事項\n"

        assert parser._extract_min_payment(text) is None

    def test_missing_header_row_returns_none(self):
        parser = _make_parser()

        assert parser._extract_min_payment("沒有優惠列\n") is None

    def test_header_row_with_fewer_than_two_amounts_returns_none(self):
        parser = _make_parser()
        text = "9,860 優惠注意事項\n"

        assert parser._extract_min_payment(text) is None

    def test_second_header_amount_greater_than_total_returns_none(self):
        parser = _make_parser()
        text = "9,860 9,861 3,500,000 優惠注意事項\n"

        assert parser._extract_min_payment(text) is None

    def test_numbers_only_line_above_header_does_not_shift_amounts(self):
        parser = _make_parser()
        text = "20,000\n9,860 9,410 3,500,000 優惠注意事項\n"

        assert parser._extract_total_amount(text) == 9860
        assert parser._extract_min_payment(text) == 9410

    def test_single_number_line_above_header_does_not_shift_amounts(self):
        parser = _make_parser()
        text = "1,000\n9,860 9,410 3,500,000 優惠注意事項\n"

        assert parser._extract_total_amount(text) == 9860
        assert parser._extract_min_payment(text) == 9410

    def test_extra_number_after_three_amounts_rejects_min_payment(self):
        parser = _make_parser()
        text = "9,860 9,410 3,500,000 1 優惠\n"

        assert parser._extract_total_amount(text) is None
        assert parser._extract_min_payment(text) is None

    def test_header_anchor_on_next_line_rejects_min_payment(self):
        parser = _make_parser()
        text = "9,860 9,410\n優惠注意事項\n"

        assert parser._extract_total_amount(text) is None
        assert parser._extract_min_payment(text) is None

    def test_parse_with_greater_min_payment_keeps_quality_unchanged(self, caplog):
        parser = _make_parser()
        text = UBOT_REAL_SUMMARY_TEXT.replace(
            "6,850 6,850 4,000,000", "9,860 9,861 3,500,000", 1
        )
        caplog.set_level(logging.DEBUG, logger="ccas.parser.banks.ubot_v1")

        result = _parse_summary_text(parser, text)

        assert result.total_amount == 9860
        assert result.min_payment is None
        assert result.needs_review is False
        assert result.parse_confidence == 1.0
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "ccas.parser.banks.ubot_v1"
        ]
        assert (
            "UBOT header-row minimum payment ignored because it exceeds total"
            in messages
        )
        assert all(
            "9,860" not in message and "9,861" not in message for message in messages
        )


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(
        self, rows: list[list[str]]
    ) -> list[pdfplumber.page.Page]:
        table = [UBOT_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[pdfplumber.page.Page], [page])

    def test_extracts_basic_transactions(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(UBOT_TRANSACTION_ROWS)

        txns = parser._extract_transactions(pages, 2026)

        assert len(txns) == 3
        assert txns[0].merchant == "7-ELEVEN"
        assert txns[0].amount == 120
        assert txns[0].trans_date == date(2026, 3, 5)
        assert txns[0].posting_date == date(2026, 3, 7)
        assert txns[0].card_last4 == "3456"

    def test_extracts_transaction_with_comma_amount(self):
        parser = _make_parser()
        pages = self._make_pages_with_table([UBOT_TRANSACTION_ROWS[1]])

        txns = parser._extract_transactions(pages, 2026)

        assert len(txns) == 1
        assert txns[0].amount == 1850

    def test_returns_empty_tuple_for_no_tables(self):
        parser = _make_parser()
        page = make_mock_page("no table content")

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert txns == ()

    def test_skips_malformed_row_with_warning(self, caplog):
        parser = _make_parser()
        bad_row = ["03/01", "", "", "", "not-a-number"]
        pages = self._make_pages_with_table([bad_row])

        txns = parser._extract_transactions(pages, 2026)

        assert len(txns) == 0
        assert "Skipping" in caplog.text or "warning" in caplog.text.lower()

    def test_multi_page_transactions(self):
        parser = _make_parser()
        table1 = [UBOT_TABLE_HEADER_ROW, UBOT_TRANSACTION_ROWS[0]]
        table2 = [UBOT_TABLE_HEADER_ROW, UBOT_TRANSACTION_ROWS[1]]
        page1 = make_mock_page("", tables=[table1])
        page2 = make_mock_page("", tables=[table2])

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page1, page2]),
            2026,
        )

        assert len(txns) == 2

    def test_3_column_table_fallback(self):
        parser = _make_parser()
        header = ["交易日", "交易說明", "金額"]
        rows = [["03/05", "7-ELEVEN", "120"]]
        table = [header, *rows]
        page = make_mock_page("", tables=[table])

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert len(txns) == 1
        assert txns[0].merchant == "7-ELEVEN"
        assert txns[0].amount == 120
        assert txns[0].posting_date is None
        assert txns[0].card_last4 is None

    def test_text_line_extraction_fallback(self):
        parser = _make_parser()
        text = (
            "交易明細\n"
            "2026/03/05 2026/03/07 7-ELEVEN 120\n"
            "2026/03/12 2026/03/14 全聯福利中心 1850\n"
        )
        page = make_mock_page(text)

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert len(txns) == 2
        assert txns[0].merchant == "7-ELEVEN"
        assert txns[0].amount == 120
        assert txns[0].posting_date == date(2026, 3, 7)

    def test_simple_text_line_extraction(self):
        parser = _make_parser()
        text = "2026/03/05 7-ELEVEN 120\n2026/03/12 全聯福利中心 1850\n"
        page = make_mock_page(text)

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert len(txns) == 2
        assert txns[0].merchant == "7-ELEVEN"
        assert txns[0].posting_date is None

    def test_full_text_fallback_cashback_is_negative(self):
        """Full-format text fallback must negate cashback/refund rows (R26).

        Regression: only the real-format path applied _is_cashback_row, so a
        refund posted as a positive amount via the legacy text path stayed +ve.
        """
        parser = _make_parser()
        text = "2026/03/05 2026/03/07 退款手續費 100\n"
        page = make_mock_page(text)

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert len(txns) == 1
        assert txns[0].amount == -100

    def test_simple_text_fallback_cashback_is_negative(self):
        """Simple-format text fallback must negate cashback/refund rows (R26)."""
        parser = _make_parser()
        text = "2026/03/05 現金回饋入帳 100\n"
        page = make_mock_page(text)

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert len(txns) == 1
        assert txns[0].amount == -100

    def test_table_path_cashback_is_negative(self):
        """Table extraction path must also negate cashback/refund rows (R26).

        Dispatch tries tables before text, so the table path needs the same
        _is_cashback_row guard the real/text paths have.
        """
        parser = _make_parser()
        header = ["交易日", "入帳日", "卡號末四碼", "交易說明", "金額"]
        rows = [["03/05", "03/07", "1234", "現金回饋入帳", "100"]]
        table = [header, *rows]
        page = make_mock_page("", tables=[table])

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert len(txns) == 1
        assert txns[0].amount == -100

    def test_table_path_3col_cashback_is_negative(self):
        """3-column table fallback also negates cashback rows."""
        parser = _make_parser()
        header = ["交易日", "交易說明", "金額"]
        rows = [["03/05", "退款手續費", "100"]]
        table = [header, *rows]
        page = make_mock_page("", tables=[table])

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert len(txns) == 1
        assert txns[0].amount == -100

    def test_skips_non_transaction_table(self):
        parser = _make_parser()
        non_txn_table = [["帳戶資訊", "值"], ["帳號", "1234567890"]]
        page = make_mock_page("", tables=[non_txn_table])

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]), 2026
        )

        assert txns == ()


# -- _parse_date / _parse_mmdd tests --


class TestParseDate:
    def test_western_date(self):
        assert _parse_date("2026/03/05", 2026) == date(2026, 3, 5)

    def test_roc_date(self):
        assert _parse_date("115/03/05", 2026) == date(2026, 3, 5)

    def test_mmdd_two_parts(self):
        assert _parse_date("03/05", 2026) == date(2026, 3, 5)

    def test_invalid_returns_none(self):
        assert _parse_date("abc", 2026) is None

    def test_single_part_returns_none(self):
        assert _parse_date("2026", 2026) is None

    def test_invalid_date_values_returns_none(self):
        assert _parse_date("2026/13/40", 2026) is None

    def test_mmdd_cross_year_december_in_march_statement(self):
        # billing_month=2026-03; December transaction belongs to 2025
        assert _parse_date("12/30", 2026, 3) == date(2025, 12, 30)

    def test_mmdd_same_year_within_billing_month(self):
        assert _parse_date("03/05", 2026, 3) == date(2026, 3, 5)

    def test_mmdd_no_cross_year_when_billing_month_num_zero(self):
        # billing_month_num=0 disables cross-year logic
        assert _parse_date("12/30", 2026, 0) == date(2026, 12, 30)


class TestParseMmdd:
    def test_valid_mmdd(self):
        assert _parse_mmdd("03/05", 2026) == date(2026, 3, 5)

    def test_invalid_format_returns_none(self):
        assert _parse_mmdd("2026/03/05", 2026) is None

    def test_non_date_returns_none(self):
        assert _parse_mmdd("abc", 2026) is None

    def test_cross_year_december_in_march_statement(self):
        assert _parse_mmdd("12/30", 2026, 3) == date(2025, 12, 30)

    def test_same_year_within_billing_month(self):
        assert _parse_mmdd("02/15", 2026, 3) == date(2026, 2, 15)


# -- ROC date format tests --


class TestRocDateSupport:
    def test_roc_billing_month(self):
        parser = _make_parser()
        text = (
            "聯邦銀行 信用卡帳單\n"
            "115年03月份帳單\n"
            "繳費截止日：2026/04/18\n"
            "本期應繳總額：NT$ 6,530\n"
        )
        page = make_mock_page(text)

        billing_month, _, _ = parser._extract_summary([page])

        assert billing_month == "2026-03"

    def test_roc_due_date(self):
        parser = _make_parser()
        text = (
            "聯邦銀行 信用卡帳單\n"
            "2026年03月份帳單\n"
            "繳費截止日：115/04/18\n"
            "本期應繳總額：NT$ 6,530\n"
        )
        page = make_mock_page(text)

        _, _, due_date = parser._extract_summary([page])

        assert due_date == date(2026, 4, 18)


# -- can_parse tests --


class TestCanParse:
    def test_can_parse_returns_true_for_ubot(self, tmp_path):
        parser = _make_parser()
        pdf_path = tmp_path / "test.pdf"

        with patch("pdfplumber.open") as mock_open:
            mock_pdf = MagicMock()
            mock_page = make_mock_page(UBOT_FIRST_PAGE_TEXT)
            mock_pdf.pages = [mock_page]
            mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
            mock_pdf.__exit__ = MagicMock(return_value=False)
            mock_open.return_value = mock_pdf

            assert parser.can_parse(pdf_path) is True

    def test_can_parse_returns_false_for_non_ubot(self, tmp_path):
        parser = _make_parser()
        pdf_path = tmp_path / "test.pdf"

        with patch("pdfplumber.open") as mock_open:
            mock_pdf = MagicMock()
            mock_page = make_mock_page(UBOT_NON_UBOT_PAGE_TEXT)
            mock_pdf.pages = [mock_page]
            mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
            mock_pdf.__exit__ = MagicMock(return_value=False)
            mock_open.return_value = mock_pdf

            assert parser.can_parse(pdf_path) is False

    def test_can_parse_returns_false_on_corrupt_pdf(self, tmp_path):
        parser = _make_parser()
        pdf_path = tmp_path / "corrupt.pdf"

        with patch(
            "pdfplumber.open",
            side_effect=PdfminerException("corrupt"),
        ):
            assert parser.can_parse(pdf_path) is False

    def test_can_parse_returns_false_on_file_not_found(self, tmp_path):
        parser = _make_parser()
        pdf_path = tmp_path / "missing.pdf"

        with patch("pdfplumber.open", side_effect=FileNotFoundError("missing")):
            assert parser.can_parse(pdf_path) is False

    def test_can_parse_returns_false_for_empty_pages(self, tmp_path):
        parser = _make_parser()
        pdf_path = tmp_path / "empty.pdf"

        with patch("pdfplumber.open") as mock_open:
            mock_pdf = MagicMock()
            mock_pdf.pages = []
            mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
            mock_pdf.__exit__ = MagicMock(return_value=False)
            mock_open.return_value = mock_pdf

            assert parser.can_parse(pdf_path) is False


# -- parse full flow test --


class TestParse:
    def test_parse_returns_complete_result(self, tmp_path):
        parser = _make_parser()
        pdf_path = tmp_path / "test.pdf"

        table = [UBOT_TABLE_HEADER_ROW, *UBOT_TRANSACTION_ROWS]
        mock_page = make_mock_page(UBOT_FIRST_PAGE_TEXT, tables=[table])

        with patch("pdfplumber.open") as mock_open:
            mock_pdf = MagicMock()
            mock_pdf.pages = [mock_page]
            mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
            mock_pdf.__exit__ = MagicMock(return_value=False)
            mock_open.return_value = mock_pdf

            result = parser.parse(pdf_path)

        assert result.bank_code == "UBOT"
        assert result.billing_month == EXPECTED_UBOT_BILLING_MONTH
        assert result.total_amount == EXPECTED_UBOT_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_UBOT_DUE_DATE
        assert len(result.transactions) == 3


# -- Real-format PDF tests (unlabeled grid layout) --


class TestRealPdfFormat:
    def test_parse_extracts_november_closing_date_from_rate_row(self):
        result = _parse_summary_text(_make_parser(), UBOT_REAL_NOVEMBER_SUMMARY_TEXT)

        assert result.billing_month == "2026-11"
        assert result.total_amount == 8350
        assert result.due_date == date(2026, 12, 12)
        assert result.closing_date == date(2026, 11, 27)
        assert result.min_payment == 8350

    def test_parse_without_rate_row_keeps_closing_date_unknown(self):
        text = UBOT_REAL_NOVEMBER_SUMMARY_TEXT.replace("115/11/27 3.4% 起\n", "")

        result = _parse_summary_text(_make_parser(), text)

        assert result.billing_month == "2026-11"
        assert result.total_amount == 8350
        assert result.due_date == date(2026, 12, 12)
        assert result.closing_date is None
        assert result.min_payment == 8350
        assert result.needs_review is False
        assert result.parse_confidence == 1.0

    def test_parse_without_rate_row_wraps_december_billing_year(self):
        text = UBOT_REAL_SUMMARY_TEXT.replace(
            "以下為您01月份", "以下為您12月份", 1
        ).replace("115/02/11 已申請自動轉帳", "116/01/11 已申請自動轉帳", 1)
        text = text.replace("115/01/27 2.1% 起\n", "", 1)

        result = _parse_summary_text(_make_parser(), text)

        assert result.billing_month == "2026-12"
        assert result.total_amount == EXPECTED_UBOT_REAL_TOTAL_AMOUNT
        assert result.due_date == date(2027, 1, 11)
        assert result.closing_date is None
        assert result.min_payment == 6850

    def test_parse_with_impossible_rate_row_date_keeps_closing_date_unknown(self):
        text = UBOT_REAL_NOVEMBER_SUMMARY_TEXT.replace("115/11/27", "115/11/31")

        result = _parse_summary_text(_make_parser(), text)

        assert result.billing_month == "2026-11"
        assert result.total_amount == 8350
        assert result.due_date == date(2026, 12, 12)
        assert result.closing_date is None
        assert result.min_payment == 8350
        assert result.needs_review is False
        assert result.parse_confidence == 1.0

    def test_extracts_real_summary(self):
        parser = _make_parser()
        page = make_mock_page(UBOT_REAL_SUMMARY_TEXT)

        billing_month, total_amount, due_date = parser._extract_summary([page])

        assert billing_month == EXPECTED_UBOT_REAL_BILLING_MONTH
        assert total_amount == EXPECTED_UBOT_REAL_TOTAL_AMOUNT
        assert due_date == EXPECTED_UBOT_REAL_DUE_DATE

    def test_degrades_to_rate_row_year_when_month_marker_missing(self, caplog):
        """缺少月份 marker 時，從利率列取得帳單月份年份。

        韌性修補：避免整張帳單僅因 month marker 缺失就 ParseError 且原因不明。
        """
        import logging

        parser = _make_parser()
        page = make_mock_page(UBOT_REAL_SUMMARY_MISSING_MONTH_MARKER_TEXT)

        with caplog.at_level(logging.WARNING):
            billing_month, total_amount, due_date = parser._extract_summary([page])

        # The rate row's 115/01/27 anchors ROC 115=2026, month=01.
        assert billing_month == "2026-01"
        assert total_amount == EXPECTED_UBOT_REAL_TOTAL_AMOUNT
        assert due_date == EXPECTED_UBOT_REAL_DUE_DATE
        assert "marker" in caplog.text.lower() or "月份" in caplog.text

    def test_four_digit_rate_row_does_not_become_billing_month_anchor(self):
        parser = _make_parser()
        text = UBOT_REAL_SUMMARY_MISSING_MONTH_MARKER_TEXT.replace(
            "115/01/27", "2026/01/27"
        )

        assert parser._extract_billing_month(text) is None

    def test_zero_balance_raises_parse_error(self):
        parser = _make_parser()
        page = make_mock_page(UBOT_REAL_ZERO_BALANCE_TEXT)

        with pytest.raises(ParseError, match="zero-balance"):
            parser._extract_summary([page])

    def test_extracts_real_local_transaction(self):
        parser = _make_parser()
        page = make_mock_page(
            "12/30 12/26 某保險公司 ＸＸＸＸＸＸＸＸＸＸＸ TW 12,152\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2026,
        )

        assert len(txns) == 1
        assert txns[0].amount == 12152
        assert txns[0].trans_date == date(2026, 12, 30)

    def test_cross_year_december_in_march_statement(self):
        # billing_month=2026-03 (March): December transaction → 2025
        parser = _make_parser()
        page = make_mock_page(
            "12/30 12/26 某保險公司 ＸＸＸＸＸＸＸＸＸＸＸ TW 12,152\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2026,
            3,
        )

        assert len(txns) == 1
        assert txns[0].trans_date == date(2025, 12, 30)

    def test_extracts_real_foreign_transaction(self):
        parser = _make_parser()
        page = make_mock_page(
            "01/07 12/31 PRIME MEMBERSHIP MEGURO-KU JP 01/02 JPY 600.00 120\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2026,
        )

        assert len(txns) == 1
        assert txns[0].amount == 120

    def test_extracts_mobile_payment_transaction(self):
        parser = _make_parser()
        page = make_mock_page(
            "+ 02/23 02/17 台灣大創百貨（股）南港ＬａＬａｐｏｒｔ TW 98\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2026,
        )

        assert len(txns) == 1
        assert txns[0].amount == 98

    def test_keeps_negative_refund_as_negative(self):
        """退款政策（R26）：保留退款列為負數明細，而非整筆丟棄。"""
        parser = _make_parser()
        page = make_mock_page("12/31 12/26 專案：想分調整某保險公司 ＸＸＸＸ -12,152\n")

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2026,
        )

        assert len(txns) == 1
        assert txns[0].amount == -12152

    def test_card_header_tracking(self):
        parser = _make_parser()
        page = make_mock_page(
            "聯邦Ｍ悠遊鈦商卡 －正卡 8000\n"
            "12/30 12/26 某保險公司 ＸＸＸＸＸＸＸＸＸＸＸ TW 12,152\n"
        )

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2026,
        )

        assert len(txns) == 1
        assert txns[0].card_last4 == "8000"

    def test_full_mixed_transactions(self):
        parser = _make_parser()
        page = make_mock_page(UBOT_REAL_TRANSACTIONS_TEXT)

        txns = parser._extract_transactions(
            cast(list[pdfplumber.page.Page], [page]),
            2026,
        )

        # 退款列（-12152）保留為負數明細（R26）；其餘為分期、本地、外幣、行支等列。
        amounts = [t.amount for t in txns]
        assert 2603 in amounts
        assert 12152 in amounts
        assert -12152 in amounts
        assert 120 in amounts
        assert 98 in amounts
